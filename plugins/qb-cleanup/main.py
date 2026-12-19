"""Use existing host DB, scheduler and before_upload hook APIs for watcher-aware qB cleanup."""

import asyncio
import contextlib
import functools
import json
import logging
import os
import sys
import tempfile
import time
from collections import defaultdict
from pathlib import Path, PurePosixPath
from urllib.parse import urlsplit

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel, Field, field_validator, model_validator

from app.plugin.base import PluginInterface, PluginMeta

_plugin_dir = str(Path(__file__).parent)
if _plugin_dir not in sys.path:
    sys.path.insert(0, _plugin_dir)

from qb_cleanup import (DEFAULT_IGNORE_EXTENSIONS, QbClient, QbError, absolute_path, mapped_path,
                        normalize_extensions, torrent_files, torrent_vanished, valid_hash)
from qb_monitor import (Monitor, TASK_FIELDS, eligible_tasks, eligible_watchers, local_file_index,
                        match_inode_or_fingerprint)
from qb_state import State
from datetime import datetime, timezone


_active_monitor = None
HOOK_LOCK_SECONDS = 2  # Busy state database: skip this capture instead of risking the host hook timeout.


def hook_log(ctx):
    """Logger inside the hook sandbox. Newer hosts hand ctx.logger (carried back into the DriveCat log);
    older hosts have none and stdlib logging only reaches the host's console."""
    return getattr(ctx, "logger", None) or logging.getLogger(__name__)


def _hook_wants_capture(directory):
    """Lightweight config read in the sandbox process (no Pydantic): only capture when inode linking is on."""
    value = json.loads((Path(directory) / "config.json").read_text(encoding="utf-8"))
    return (isinstance(value, dict) and "watcher_ids" in value
            and value.get("enabled") is True and value.get("enable_inode") is True)


def before_upload(directory, ctx):
    """Synchronous, pickleable before_upload hook run by the host process sandbox.

    Records which inode the file version about to be uploaded is, so the hardlink can still be matched to the
    qB file after DriveCat's post-action deletes it. Never modifies ctx.data and never raises: three failures
    in a row would auto-disable the whole plugin, and a missed capture falls back to polling or fingerprints.
    """
    try:
        if getattr(ctx, "hook_name", "before_upload") == "before_upload" and _hook_wants_capture(directory):
            State(directory, migrate=False, lock_timeout=HOOK_LOCK_SECONDS).hook_capture(dict(ctx.data or {}), time.time())
    except FileNotFoundError:
        pass  # No config saved yet: the plugin has never been enabled.
    except Exception as exc:  # noqa: BLE001 - isolate plugin failures from the upload
        # Only the error type: raw messages may carry local paths.
        with contextlib.suppress(Exception):
            hook_log(ctx).warning(f"[qB 清理] 硬链接 inode 采集失败（{type(exc).__name__}），"
                                  "该文件将依赖轮询补采或 (大小, 修改时间) 指纹关联")
    return None


async def scheduled_poll():
    # APScheduler persists callable references: do not pickle a plugin with locks/DB context.
    monitor = _active_monitor
    if monitor is not None:
        await asyncio.to_thread(monitor.run)


def _auth_dependencies():
    """插件接口的登录校验（插件页面里 SDK 自动带上只能访问本插件的 token）。

    新版宿主在 register_router 时已统一加上同样的校验，这里再挂一次，保证旧版宿主上也不会
    免登录可访问（同一请求里 FastAPI 只执行一次）。DevRT / 单元测试注入的桩宿主没有鉴权层，
    此时不加；真实宿主里导入失败则直接报错，绝不悄悄放开。
    """
    try:
        from app.auth.deps import get_current_user
    except ImportError:
        base = sys.modules.get("app.plugin.base")
        if base is not None and getattr(base, "__name__", "") != "app.plugin.base":
            return []
        raise
    return [Depends(get_current_user)]


class PathMapping(BaseModel):
    local_path: str
    qb_path: str

    @field_validator("local_path", "qb_path")
    @classmethod
    def valid_path(cls, value):
        return absolute_path(value)


class Config(BaseModel):
    enabled: bool = False
    base_url: str = ""
    username: str = ""
    password: str | None = None
    timeout_seconds: int = Field(default=5, ge=1, le=10)
    watcher_ids: list[int] = Field(default_factory=list)
    poll_seconds: int = Field(default=10, ge=5, le=300)
    quiet_seconds: int = Field(default=60, ge=1, le=86400)
    path_mappings: list[PathMapping] = Field(default_factory=list)
    enable_inode: bool = False
    delete_files: bool = False
    ignore_extensions: list[str] = Field(default_factory=lambda: list(DEFAULT_IGNORE_EXTENSIONS))
    required_tags: list[str] = Field(default_factory=list)

    @field_validator("ignore_extensions")
    @classmethod
    def valid_extensions(cls, value):
        return normalize_extensions(value)

    @field_validator("required_tags")
    @classmethod
    def valid_tags(cls, value):
        result = []
        for tag in value:
            tag = tag.strip()
            if not tag:
                continue
            if "," in tag or "\x00" in tag:
                raise ValueError("Tag 不能包含逗号")
            if tag not in result:
                result.append(tag)
        return result

    @field_validator("base_url")
    @classmethod
    def valid_url(cls, value):
        value = value.strip().rstrip("/")
        if not value:
            return value
        parsed = urlsplit(value)
        if parsed.scheme not in ("http", "https") or not parsed.hostname or parsed.username is not None or parsed.password is not None or parsed.query or parsed.fragment:
            raise ValueError("请填写 http(s) WebUI 地址，账号密码请单独填写")
        try:
            parsed.port
        except ValueError:
            raise ValueError("端口无效") from None
        return value

    @model_validator(mode="after")
    def valid_config(self):
        sources = [m.local_path for m in self.path_mappings]
        if len(sources) != len(set(sources)):
            raise ValueError("DriveCat 映射路径不能重复")
        targets = [m.qb_path for m in self.path_mappings]
        if self.enable_inode and len(targets) != len(set(targets)):
            raise ValueError("启用硬链接关联时 qB 映射路径不能重复（反向映射会有歧义）")
        if any(i <= 0 for i in self.watcher_ids) or len(set(self.watcher_ids)) != len(self.watcher_ids):
            raise ValueError("watcher ID 必须是唯一正整数")
        if self.enabled and (not self.base_url or not self.path_mappings or not self.watcher_ids):
            raise ValueError("启用前请填写 qB 地址、路径映射并选择 watcher")
        return self


def load_config(directory):
    path = Path(directory) / "config.json"
    value = json.loads(path.read_text()) if path.exists() else {}
    if "watcher_ids" not in value:
        value["enabled"] = False
    config = Config.model_validate(value).model_dump()
    config["password"] = config["password"] or ""
    return config


def public_config(config):
    return {**{k: v for k, v in config.items() if k != "password"}, "password_set": bool(config["password"])}


def config_warnings(config, watchers):
    """Non-blocking hints shown after saving."""
    warnings = []
    mappings = [PurePosixPath(m["local_path"]) for m in config["path_mappings"]]
    if not config.get("enable_inode"):
        for watcher in watchers:
            if watcher["id"] not in config["watcher_ids"]:
                continue
            try:
                root = PurePosixPath(absolute_path(watcher["local_path"]))
            except ValueError:
                continue
            if not any(root.is_relative_to(m) or m.is_relative_to(root) for m in mappings):
                warnings.append(f"Watcher「{watcher['name']}」的目录 {root} 不在任何路径映射内；"
                                "若它监控的是硬链接目录，请开启「硬链接 Inode 关联」")
    if config.get("delete_files") and not config.get("ignore_extensions"):
        warnings.append("已开启删除下载数据且忽略后缀为空：NFO、图片等未上传的附属文件会阻止清理")
    return warnings


def host_snapshot(context, watcher_ids=None):
    from app.models.watch import WatchRule, UploadTarget, UploadTask

    def record(row, fields):
        result = {}
        for field in fields:
            value = getattr(row, field, None)
            if isinstance(value, datetime):
                value = value.replace(tzinfo=timezone.utc).timestamp() if value.tzinfo is None else value.timestamp()
            result[field] = value
        return result

    db = context.get_db()
    try:
        watchers = [record(w, ('id', 'name', 'local_path', 'is_enabled', 'post_action',
                               'exclude_patterns', 'delete_excluded', 'existing_files_policy', 'updated_at'))
                    for w in db.query(WatchRule).all()]
        targets = [record(t, ('id', 'watch_rule_id', 'is_enabled', 'target_type',
                              'drive_config_id', 'balance_rule_id', 'remote_path'))
                   for t in db.query(UploadTarget).all()]
        if any(t['target_type'] == 'balance_group' for t in targets):
            # Same rule as the host's upload_versions.target_rows: a balance group's success must sit on a
            # current member drive, because target ids are reused after a rule's targets are rebuilt.
            from app.models.balance import BalanceRuleMember
            members = defaultdict(set)
            for row in db.query(BalanceRuleMember).all():
                members[row.balance_rule_id].add(row.drive_config_id)
            for target in targets:
                if target['target_type'] == 'balance_group':
                    target['members'] = sorted(members.get(target['balance_rule_id'], ()))
        tasks = []
        for wid in watcher_ids or []:
            cursor = 0
            while True:
                rows = (db.query(UploadTask).filter(UploadTask.watch_rule_id == wid, UploadTask.id > cursor)
                        .order_by(UploadTask.id).limit(500).all())
                if not rows:
                    break
                tasks.extend(record(t, TASK_FIELDS) for t in rows)
                cursor = rows[-1].id
        return dict(watchers=watchers, targets=targets, tasks=tasks)
    finally:
        db.close()


def mapping_report(config, host, client, state, stat_fn=os.lstat):
    """Diagnostics only (never deletes): newest 100 eligible tasks against the first 40 torrents."""
    torrents = [t for t in client.json('torrents/info') if valid_hash(t.get('hash'))]
    enable_inode = config.get('enable_inode') is True
    inodes = state.inode_versions() if enable_inode else {}
    paths, diagnostics, indexes = set(), [], []
    for torrent in torrents[:40]:
        try:
            files = torrent_files(torrent, client.json('torrents/files', {'hash': torrent['hash']}))
        except ValueError as exc:
            diagnostics.append({'hash': torrent['hash'], 'name': torrent.get('name', ''), 'reason': str(exc)})
            continue
        except QbError as exc:
            if not torrent_vanished(exc):
                raise
            continue  # Removed between the two queries.
        paths.update(files)
        if enable_inode:
            indexes.append(local_file_index(files, config['path_mappings'], stat_fn))
    _, eligible = eligible_watchers(config, host)
    candidates = sorted(eligible_tasks(host, eligible), key=lambda item: item[0]['id'], reverse=True)
    fp_owners = {}
    for task, local in candidates:
        fp_owners.setdefault((task.get('file_size'), task.get('file_mtime')), set()).add((task['watch_rule_id'], local))
    samples = []
    for task, local in candidates[:100]:
        qb_path, kind = mapped_path(local, config['path_mappings']), None
        if qb_path in paths:
            kind = 'path'
        elif not enable_inode:
            kind = 'unmapped' if qb_path is None else 'unmatched'
        else:
            qb_path = None
            for index in indexes:
                hit, how = match_inode_or_fingerprint(local, task, inodes, index, fp_owners)
                if hit is not None:
                    qb_path, kind = hit, how
                    break
            if kind is None:
                recorded = inodes.get((local, task.get('file_size'), task.get('file_mtime')))
                kind = 'unmatched' if recorded else 'no_inode'
        samples.append(dict(local_path=task['local_path'], qb_path=qb_path, match_kind=kind,
                            matched=kind in ('path', 'inode', 'fingerprint')))
    return {'samples': samples, 'diagnostics': diagnostics, 'enable_inode': enable_inode,
            'partial': len(torrents) > 40 or len(candidates) > 100}


class QbCleanupPlugin(PluginInterface):
    def __init__(self):
        self._meta = PluginMeta(**json.loads((Path(__file__).parent / "manifest.json").read_text()))
        self.monitor = None

    def get_meta(self):
        return self._meta

    async def on_load(self, context):
        global _active_monitor
        directory = context.get_fs().root
        # Migrate the trial hook configuration to disabled if watcher selection is absent.
        self.config = load_config(directory)
        state = State(directory)
        self.monitor = Monitor(state, lambda: host_snapshot(context, self.config['watcher_ids']), lambda: self.config)
        # Captures which inode each uploaded file version is, before the post-action deletes the hardlink.
        context.hooks.register("before_upload", functools.partial(before_upload, str(directory)),
                               plugin_id=context.plugin_id)
        monitor = self.monitor
        _active_monitor = monitor
        router = APIRouter(dependencies=_auth_dependencies())

        def merged(body):
            config = body.model_dump()
            if config["password"] is None:
                config["password"] = self.config["password"]
            return config

        @router.get("/config")
        async def get_config():
            return {"config": public_config(self.config)}

        @router.post("/config")
        async def save_config(body: Config):
            def save():
                with monitor.lock:
                    config = merged(body)
                    name = None
                    try:
                        with tempfile.NamedTemporaryFile(mode="w", encoding="utf-8", dir=directory, delete=False) as file:
                            name = file.name
                            json.dump(config, file, ensure_ascii=False, indent=2)
                            file.flush()
                            os.fsync(file.fileno())
                        os.replace(name, Path(directory) / "config.json")
                    finally:
                        if name and os.path.exists(name):
                            os.unlink(name)
                    self.config = config
                    monitor.invalidate()
                    try:
                        warnings = config_warnings(config, host_snapshot(context)['watchers'])
                    except Exception:  # noqa: BLE001 - hints only; the configuration is already saved
                        warnings = []
                    return {"ok": True, "config": public_config(config), "warnings": warnings}
            return await asyncio.to_thread(save)

        @router.get("/watchers")
        async def watchers():
            return {"watchers": (await asyncio.to_thread(host_snapshot, context))['watchers']}

        @router.get("/status")
        async def status(limit: int = 100, offset: int = 0):
            return await asyncio.to_thread(monitor.status, max(1, min(limit, 100)), max(0, offset))

        @router.post("/check")
        async def check():
            await asyncio.to_thread(monitor.run, True)
            return await asyncio.to_thread(monitor.status)

        @router.post("/cancel/{key}")
        async def cancel(key: str):
            try:
                await asyncio.to_thread(monitor.cancel, key)
            except KeyError:
                raise HTTPException(404, "任务不存在") from None
            return {"ok": True}

        @router.post("/history/clear")
        async def clear():
            def clear_history():
                with monitor.lock:
                    state.clear_completed()
            await asyncio.to_thread(clear_history)
            return {"ok": True}

        @router.post("/mapping/check")
        async def check_mapping():
            def inspect():
                with monitor.lock:
                    config = self.config
                    if not config['base_url']:
                        return {'ok': False, 'error': '请先保存 qB 地址'}
                    host = host_snapshot(context, config['watcher_ids'])
                    client = QbClient(config)
                    client.login()
                    result = mapping_report(config, host, client, state)
                    return {'ok': True, **result, 'hook_probe': state.meta('hook_probe', {}),
                            'inode_count': state.inode_count()}
            try:
                return await asyncio.to_thread(inspect)
            except (QbError, ValueError) as exc:
                return {'ok': False, 'error': str(exc)}

        @router.post("/test")
        async def test_connection(body: Config):
            config = merged(body)
            if not config["base_url"]:
                raise HTTPException(422, "请填写 qB 地址")
            def probe():
                client = QbClient(config)
                client.login()
                return client.request("app/version").strip()
            try:
                return {"ok": True, "version": await asyncio.to_thread(probe)}
            except QbError as exc:
                return {"ok": False, "error": str(exc)}

        context.register_router(router, prefix="/qb-cleanup", tags=["qB 后处理"])
        context.register_job('monitor', scheduled_poll, trigger_type='interval', trigger_args={'seconds': 5}, name='qB 关联任务检查')

    async def on_unload(self):
        global _active_monitor
        if _active_monitor is self.monitor:
            _active_monitor = None
        if self.monitor:
            self.monitor.stopped.set()
            def drain():
                with self.monitor.lock:
                    self.monitor.invalidate()
            await asyncio.to_thread(drain)
