"""Runtime coordinator: config mutations, server tests/libraries, 实时刷新 rules, import previews, overview."""

import asyncio
import secrets
import time

import ps_config
import ps_cron
import ps_import
import ps_paths
import ps_refresh
from ps_client import MediaError, describe_error, make_client, test_server
from ps_config import Config, ConfigError, RefreshRule, validate
from ps_state import State

IMPORT_TTL = 15 * 60
MAX_IMPORTS = 5  # each preview holds up to ~1 MB of parsed yaml including plain credentials


class NotFound(LookupError):
    pass


class Runtime:
    def __init__(self, directory, logger=None, drives=None):
        """drives: blocking () -> [{id, name, drive_type, is_active}] from the host (None when unavailable)."""
        self.directory = str(directory)
        self.logger = logger
        self.state = None
        self.config = Config()
        self.lock = asyncio.Lock()
        self._imports = {}
        self.scheduler = None  # set by ps_scheduler.Scheduler when attached
        self.load_warning = None
        self.drives_provider = drives
        self._drives_failed = False  # warn once, not on every UI poll
        self.hooks_ready = False  # the host accepted our after_upload / after_transfer hooks
        self.refresher = ps_refresh.Refresher(self)

    # ── lifecycle ──

    async def start(self):
        self.state = await asyncio.to_thread(State, self.directory)
        await asyncio.to_thread(self.state.mark_interrupted)
        self.config, self.load_warning = await asyncio.to_thread(ps_config.load_config, self.directory)
        if self.load_warning:
            self.log("error", self.load_warning)

    async def close(self):
        if self.scheduler is not None:
            await self.scheduler.close()

    def log(self, level, message):
        if self.logger is not None:
            getattr(self.logger, level, self.logger.info)(f"[PrettyServer] {message}")

    # ── config mutation ──

    async def _commit(self, data):
        """Validate the whole config, persist atomically, then hot-apply."""
        config = data if isinstance(data, Config) else validate(Config, data)
        previous = self.config
        await asyncio.to_thread(ps_config.save_config, self.directory, config)
        self.config = config
        # Health and task status describe an endpoint: drop them once a server is gone or re-pointed.
        stale = [s.id for s in previous.servers
                 if config.server(s.id) is None
                 or ps_config.server_identity(config.server(s.id)) != ps_config.server_identity(s)]
        if self.scheduler is not None:
            # Runs against an endpoint that is gone or re-pointed would keep writing to it (and then report
            # its health for the new one): stop them first. Same for syncs whose server pair changed.
            for server_id in stale:
                await self.scheduler.cancel_owner(f"server:{server_id}")
            for task in previous.sync_tasks:
                now = config.sync_task(task.id)
                if now is None or ps_config.sync_pair_key(now, config) != ps_config.sync_pair_key(task, previous):
                    await self.scheduler.cancel_owner(f"sync:{task.id}")
        for server_id in stale:
            await asyncio.to_thread(self.state.forget_server, server_id)
            await asyncio.to_thread(self.state.drop_windows, server_id=server_id)  # its folders may differ now
        for rule in previous.refresh_rules:
            current = config.refresh_rule(rule.id)
            if current is None or not current.enabled or _mapping(current) != _mapping(rule):
                await asyncio.to_thread(self.state.drop_windows, rule_id=rule.id)
        for task in previous.sync_tasks:
            if config.sync_task(task.id) is None:
                await asyncio.to_thread(self.state.drop_watermark, task.id)
                await asyncio.to_thread(self.state.forget_tasks, f"sync:{task.id}")
        if self.scheduler is not None:
            self.scheduler.config_changed(previous, config)
        return config

    def _server(self, server_id):
        server = self.config.server(server_id)
        if server is None:
            raise NotFound("服务器不存在")
        return server

    async def add_server(self, body):
        async with self.lock:
            server = ps_config.merge_server(None, body)
            data = self.config.model_dump()
            data["servers"].append(server.model_dump())
            await self._commit(data)
            return server

    async def update_server(self, server_id, body):
        async with self.lock:
            existing = self._server(server_id)
            server = ps_config.merge_server(existing, body, server_id)
            data = self.config.model_dump()
            data["servers"] = [server.model_dump() if s["id"] == server_id else s for s in data["servers"]]
            await self._commit(data)
            return server

    async def delete_server(self, server_id):
        async with self.lock:
            server = self._server(server_id)
            users = [t.name for t in self.config.sync_tasks if server_id in t.server_ids]
            if users:
                raise ConfigError(f"服务器被同步任务「{'、'.join(users)}」使用，请先删除这些同步任务")
            rules = [r.drive_path for r in self.config.refresh_rules if r.server_id == server_id]
            if rules:
                raise ConfigError(f"服务器被 {len(rules)} 条实时刷新规则使用，请先删除这些规则")
            if self.scheduler is not None:
                await self.scheduler.cancel_owner(f"server:{server_id}")
            data = self.config.model_dump()
            data["servers"] = [s for s in data["servers"] if s["id"] != server_id]
            await self._commit(data)
            return server

    async def update_tasks(self, server_id, body):
        if not isinstance(body, dict) or not isinstance(body.get("tasks"), dict):
            raise ConfigError("请求格式错误")
        async with self.lock:
            self._server(server_id)
            data = self.config.model_dump()
            for server in data["servers"]:
                if server["id"] == server_id:
                    server["tasks"] = body["tasks"]
            await self._commit(data)
            return self.config.server(server_id)

    async def update_env(self, body):
        async with self.lock:
            env = ps_config.merge_env(self.config.env, body)
            data = self.config.model_dump()
            data["env"] = env.model_dump()
            await self._commit(data)
            return env

    # ── sync tasks ──

    def _sync_task(self, task_id):
        task = self.config.sync_task(task_id)
        if task is None:
            raise NotFound("同步任务不存在")
        return task

    @staticmethod
    def _sync_data(body, existing):
        if not isinstance(body, dict):
            raise ConfigError("请求格式错误")
        data = existing.model_dump() if existing else {"id": ps_config.new_id(), "enabled": True, "is_first": True,
                                                         "interval_minutes": 1}
        for key in ("name", "enabled", "is_first", "interval_minutes", "server_ids"):
            if key in body:
                data[key] = body[key]
        return data

    async def add_sync(self, body):
        async with self.lock:
            data = self.config.model_dump()
            task = self._sync_data(body, None)
            data["sync_tasks"].append(task)
            await self._commit(data)
            return self.config.sync_task(task["id"])

    async def update_sync(self, task_id, body):
        async with self.lock:
            existing = self._sync_task(task_id)
            task = self._sync_data(body, existing)
            data = self.config.model_dump()
            data["sync_tasks"] = [task if t["id"] == task_id else t for t in data["sync_tasks"]]
            config = validate(Config, data)
            if self.scheduler is not None and list(task["server_ids"]) != existing.server_ids:
                await self.scheduler.cancel_owner(f"sync:{task_id}")  # its watermarks belong to the old pair
            await self._commit(config)
            return config.sync_task(task_id)

    async def delete_sync(self, task_id):
        async with self.lock:
            self._sync_task(task_id)
            if self.scheduler is not None:
                await self.scheduler.cancel_owner(f"sync:{task_id}")
            data = self.config.model_dump()
            data["sync_tasks"] = [t for t in data["sync_tasks"] if t["id"] != task_id]
            await self._commit(data)

    async def clear_first(self, task_id):
        """After a completed full sync: later runs are incremental."""
        async with self.lock:
            task = self.config.sync_task(task_id)
            if task is None or not task.is_first:
                return
            data = self.config.model_dump()
            for item in data["sync_tasks"]:
                if item["id"] == task_id:
                    item["is_first"] = False
            await self._commit(data)

    def run_sync(self, task_id, full=False):
        return self._scheduler().run_sync_now(task_id, full)

    async def cancel_sync(self, task_id):
        self._sync_task(task_id)
        return await self._scheduler().cancel_owner(f"sync:{task_id}")

    async def sync_view(self):
        states = await asyncio.to_thread(self.state.task_states)
        marks = await asyncio.to_thread(self.state.watermark_times)
        running = self.scheduler.running_keys() if self.scheduler is not None else set()
        next_runs = self.scheduler.next_runs() if self.scheduler is not None else {}
        progress = self.scheduler.progress() if self.scheduler is not None else {}
        tasks = []
        for task in self.config.sync_tasks:
            key = f"sync:{task.id}"
            item = task.model_dump()
            item["servers"] = []
            problems = []
            for server_id in task.server_ids:
                server = self.config.server(server_id)
                item["servers"].append({"id": server_id, "name": server.name, "type": server.type} if server else
                                       {"id": server_id, "name": "（已删除）", "type": ""})
                if server is not None and server.type == "emby" and not server.has_login:
                    problems.append(f"Emby 服务器「{server.name}」需要填写用户名（账号登录）")
            mark = marks.get(task.id)
            item.update(
                state=states.get(key), running=key in running, next_run=next_runs.get(key),
                progress=progress.get(key), problems=problems,
                watermark_at=mark[1] if mark and mark[0] == ps_config.sync_pair_key(task, self.config) else None)
            tasks.append(item)
        servers = [{"id": s.id, "name": s.name, "type": s.type,
                    "sync_ok": s.type in ps_config.SYNC_SERVER_TYPES and (s.type != "emby" or s.has_login)}
                   for s in self.config.servers]
        return {"tasks": tasks, "servers": servers}

    # ── 实时刷新 ──

    async def drives(self):
        """Drive summaries from the host, or None when it cannot provide them."""
        if self.drives_provider is None:
            return None
        try:
            drives = await asyncio.to_thread(self.drives_provider)
        except Exception as exc:  # noqa: BLE001 - missing permission / host DB error: the UI says so
            if not self._drives_failed:
                self.log("warning", f"读取网盘列表失败：{type(exc).__name__}")
            self._drives_failed = True
            return None
        self._drives_failed = False
        return [{"id": d.get("id"), "name": d.get("name") or "", "drive_type": d.get("drive_type") or "",
                 "is_active": bool(d.get("is_active"))} for d in drives or [] if isinstance(d, dict)]

    def _refresh_rule(self, rule_id):
        rule = self.config.refresh_rule(rule_id)
        if rule is None:
            raise NotFound("实时刷新规则不存在")
        return rule

    @staticmethod
    def _rule_data(body, existing):
        if not isinstance(body, dict):
            raise ConfigError("请求格式错误")
        data = existing.model_dump() if existing else {"id": ps_config.new_id(), "enabled": True, "delay_minutes": 5}
        for key in ("enabled", "drive_id", "drive_path", "server_id", "server_path", "delay_minutes"):
            if key in body:
                data[key] = body[key]
        return validate(RefreshRule, data)

    async def _locations(self, server):
        client = make_client(server)
        try:
            return await client.library_locations()
        finally:
            await client.close()

    async def _check_rule(self, rule, existing):
        """Returns a warning (or None); raises ConfigError for a rule that cannot work."""
        if self.config.server(rule.server_id) is None:
            raise ConfigError("服务器不存在")
        if existing is None or rule.drive_id != existing.drive_id:
            drives = await self.drives()
            if drives is not None and not any(d["id"] == rule.drive_id for d in drives):
                raise ConfigError("网盘不存在")
        if existing is not None and (existing.server_id, existing.server_path) == (rule.server_id, rule.server_path):
            return None
        try:
            locations = await self._locations(self.config.server(rule.server_id))
        except MediaError as exc:
            raise ConfigError(f"无法读取服务器的媒体库文件夹来校验路径：{exc}") from None
        if locations is None:
            return "无法读取该服务器的媒体库文件夹（需要管理员账号或 API Key），没有校验服务器路径"
        folders = [p for lib in locations for p in lib["paths"]]
        if not any(ps_paths.overlaps(rule.server_path, folder) for folder in folders):
            listed = "、".join(folders)[:500] or "无"
            raise ConfigError(f"服务器路径不在任何媒体库的文件夹中。该服务器的媒体库文件夹：{listed}")
        return None

    async def add_refresh_rule(self, body):
        rule = self._rule_data(body, None)
        warning = await self._check_rule(rule, None)  # network: outside the config lock
        async with self.lock:
            data = self.config.model_dump()
            data["refresh_rules"].append(rule.model_dump())
            await self._commit(data)
        return rule, warning

    async def update_refresh_rule(self, rule_id, body):
        existing = self._refresh_rule(rule_id)
        rule = self._rule_data(body, existing)
        warning = await self._check_rule(rule, existing)
        async with self.lock:
            self._refresh_rule(rule_id)  # deleted meanwhile?
            data = self.config.model_dump()
            data["refresh_rules"] = [rule.model_dump() if r["id"] == rule_id else r for r in data["refresh_rules"]]
            await self._commit(data)
        return rule, warning

    async def delete_refresh_rule(self, rule_id):
        async with self.lock:
            self._refresh_rule(rule_id)
            data = self.config.model_dump()
            data["refresh_rules"] = [r for r in data["refresh_rules"] if r["id"] != rule_id]
            await self._commit(data)

    async def refresh_locations(self, server_id):
        """Library folders for the rule form; None when the account may not read them."""
        return await self._locations(self._server(server_id))

    async def test_refresh(self, body):
        if not isinstance(body, dict):
            raise ConfigError("请求格式错误")
        server = self._server(str(body.get("server_id") or ""))
        try:
            path = ps_paths.normalize_server_path(body.get("path"))
        except ValueError as exc:
            raise ConfigError(f"服务器路径：{exc}") from None
        client = make_client(server)
        try:
            locations = await client.library_locations()
            libraries = await ps_refresh.send(client, server, path, locations)
        finally:
            await client.close()
        if libraries == []:
            inside = [p for lib in locations for p in lib["paths"] if ps_paths.within(p, path)]
            if inside:
                return {"ok": False, "message": f"该路径是媒体库文件夹的上级目录，没有发送。只有媒体库文件夹里的文件会触发刷新；"
                                                f"测试请填写媒体库文件夹或其中的子文件夹，例如 {inside[0]}"}
            return {"ok": False, "message": "该路径不在任何媒体库的文件夹中，没有发送"}
        if libraries is None:
            return {"ok": True, "message": "已发送（无法读取媒体库文件夹，没有校验路径）。服务器稍后自行扫描"}
        names = "、".join(lib["name"] for lib in libraries)
        return {"ok": True, "message": f"已通知 {names} 扫描该文件夹"}

    async def retry_window(self, window_id):
        if not await asyncio.to_thread(self.state.retry_window, window_id, self.refresher.clock()):
            raise NotFound("刷新任务不存在，或不是失败状态")
        if self.scheduler is not None:
            self.scheduler.kick_refresh()

    async def cancel_window(self, window_id):
        if not await asyncio.to_thread(self.state.drop_windows, ids=[window_id]):
            raise NotFound("刷新任务不存在")

    async def refresh_view(self):
        drives = await self.drives()
        queue = await asyncio.to_thread(self.state.windows, 200)
        by_id = {d["id"]: d for d in drives or []}
        rules = []
        for rule in self.config.refresh_rules:
            item = rule.model_dump()
            server = self.config.server(rule.server_id)
            drive = by_id.get(rule.drive_id)
            item.update(server_name=server.name if server else "（已删除）", server_type=server.type if server else "",
                        drive_name=drive["name"] if drive else f"网盘 #{rule.drive_id}",
                        drive_missing=drives is not None and drive is None)
            rules.append(item)
        for item in queue["items"]:
            server = self.config.server(item["server_id"])
            item["server_name"] = server.name if server else "（已删除）"
        return {"rules": rules, "queue": queue, "drives": drives, "hooks": self.hooks_ready,
                "servers": [{"id": s.id, "name": s.name, "type": s.type} for s in self.config.servers],
                "retry_delays": list(ps_refresh.RETRY_DELAYS)}

    # ── servers: test / libraries / health ──

    def draft_server(self, body):
        """Server built from a test form; blank secrets reuse the saved server's only under R1 rules."""
        body = dict(body) if isinstance(body, dict) else {}
        server_id = body.get("server_id")
        existing = self.config.server(server_id) if server_id else None
        if server_id and existing is None:
            raise NotFound("服务器不存在")
        if not str(body.get("name") or "").strip():
            body["name"] = existing.name if existing else "测试"
        return ps_config.merge_server(existing, body, existing.id if existing else None), existing

    async def test(self, body):
        server, existing = self.draft_server(body)
        try:
            result = await test_server(server)
        except MediaError as exc:
            result = {"ok": False, "message": str(exc)}
        except Exception as exc:  # noqa: BLE001 - report any client failure as a test result
            result = {"ok": False, "message": describe_error(exc)}
        if existing is not None and existing.model_dump() == server.model_dump():
            message = "连接正常" if result["ok"] else result["message"]
            await asyncio.to_thread(self.state.set_health, existing.id, result["ok"], message)
        return result

    async def libraries(self, server_id):
        server = self._server(server_id)
        client = make_client(server)
        try:
            libraries = await client.libraries()
            await asyncio.to_thread(self.state.set_health, server_id, True, "连接正常")
            return libraries
        except MediaError as exc:
            await asyncio.to_thread(self.state.set_health, server_id, False, str(exc))
            raise
        finally:
            await client.close()

    # ── task runs / logs ──

    def _scheduler(self):
        if self.scheduler is None:
            raise ConfigError("调度器未启动")
        return self.scheduler

    def run_task(self, server_id, task_type, library_id=None):
        return self._scheduler().run_now(server_id, task_type, library_id)

    async def cancel_task(self, server_id, task_type, library_id=None):
        self._server(server_id)
        if task_type not in ps_config.TASK_TYPES:
            raise NotFound("任务类型不存在")
        key = f"server:{server_id}:{task_type}"
        if library_id is not None:
            if task_type != "scantask" or not ps_config.LIBRARY_ID.match(library_id):
                raise NotFound("媒体库不存在")
            key += f":{library_id}"
        return await self._scheduler().cancel_owner(key)

    async def runs(self, owner_id=None, task_type=None, limit=50, offset=0):
        return await asyncio.to_thread(self.state.runs, owner_id, task_type, limit, offset)

    async def logs(self, owner_id=None, task_type=None, level=None, limit=50, offset=0):
        return await asyncio.to_thread(self.state.logs, owner_id, task_type, level, limit, offset)

    async def clear_logs(self):
        await asyncio.to_thread(self.state.clear_logs)

    # ── views ──

    async def servers_view(self):
        healths = await asyncio.to_thread(self.state.healths)
        states = await asyncio.to_thread(self.state.task_states)
        running = self.scheduler.running_keys() if self.scheduler is not None else set()
        next_runs = self.scheduler.next_runs() if self.scheduler is not None else {}
        progress = self.scheduler.progress() if self.scheduler is not None else {}
        items = []
        for server in self.config.servers:
            prefix = f"server:{server.id}:"
            item = ps_config.public_server(server)
            item["health"] = healths.get(server.id)
            item["task_state"] = {k: v for k, v in states.items() if k.startswith(prefix)}
            item["running"] = sorted(k for k in running if k.startswith(prefix))
            item["next_runs"] = {k: v for k, v in next_runs.items() if k.startswith(prefix)}
            item["progress"] = {k: v for k, v in progress.items() if k.startswith(prefix)}
            items.append(item)
        return items

    async def overview(self):
        enabled = 0
        for server in self.config.servers:
            for task in ps_config.TASK_TYPES:
                cfg = getattr(server.tasks, task)
                if cfg.enabled and server.type in ps_config.TASK_SUPPORT[task]:
                    enabled += len(cfg.libraries) if task == "scantask" else 1
        enabled += sum(1 for t in self.config.sync_tasks if t.enabled)
        running = sorted(self.scheduler.running_keys()) if self.scheduler is not None else []
        return {
            "servers": len(self.config.servers),
            "sync_tasks": len(self.config.sync_tasks),
            "refresh_rules": sum(1 for r in self.config.refresh_rules if r.enabled),
            "enabled_jobs": enabled,
            "running": running,
            "timezone": ps_cron.zone_name(),
            "db_size": await asyncio.to_thread(self.state.size),
            "warning": self.load_warning,
        }

    # ── import (R11) ──

    def _prune_imports(self, now):
        for key in [k for k, (expires, _) in self._imports.items() if expires < now]:
            self._imports.pop(key, None)

    async def import_preview(self, text):
        result, private = await ps_import.preview(text, self.config)
        now = time.time()
        self._prune_imports(now)
        while len(self._imports) >= MAX_IMPORTS:  # oldest first (dict keeps insertion order)
            self._imports.pop(next(iter(self._imports)))
        preview_id = secrets.token_hex(8)
        self._imports[preview_id] = (now + IMPORT_TTL, private)
        return {"preview_id": preview_id, **result}

    async def import_apply(self, preview_id, decisions):
        now = time.time()
        self._prune_imports(now)
        entry = self._imports.get(str(preview_id or ""))
        if entry is None:
            raise ConfigError("预览已过期，请重新解析")
        async with self.lock:
            config, summary = ps_import.apply(self.config, entry[1], decisions)
            await self._commit(config)
        self._imports.pop(preview_id, None)
        return summary


def _mapping(rule):
    return rule.drive_id, rule.drive_path, rule.server_id, rule.server_path
