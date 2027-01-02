"""插件 REST API（挂在 /api/plugins/{plugin_id}/rapid 下）。

宿主不会替插件路由做鉴权，路由器统一挂 `Depends(get_current_user)`（iframe 的插件受限 token
只能访问本插件自己的路由）。DevRT 没有鉴权层时降级为不鉴权；真实宿主里导入失败则拒绝加载。
"""

import sys
from datetime import datetime
from typing import Any, Callable, Dict, List, Optional

from fastapi import APIRouter, Depends, Query
from fastapi.responses import JSONResponse, Response
from pydantic import BaseModel, Field, field_validator

from rapid_common import HostTooOld, UserError, host_method, is_auth_error, is_rate_limit_error, optional_host_method, scan_selection
from rapid_codec import code_path_error, format_code
from rapid_crypto import MAX_EMPTY_DIRS, MAX_ITEM_ID_CHARS, MAX_ITEMS, MAX_PATH_CHARS
from rapid_netguard import RelayAddressError, normalize_relay_url, same_origin
from rapid_relay import RelayClient, RelayError, describe_relay_error, session_for
from rapid_store import DEFAULT_SETTINGS, coerce_setting

MAX_TEXT_CHARS = 16_000_000  # 旧 115:// 分享码 / 链接文本输入上限（独立于 16 MiB 清单 UTF-8 明文上限）


def auth_dependencies() -> List[Any]:
    """返回挂在路由器上的鉴权依赖。"""
    try:
        from app.auth.deps import get_current_user
    except ImportError:
        base = sys.modules.get("app.plugin.base")
        if base is not None and getattr(base, "__name__", "") != "app.plugin.base":
            return []  # DevRT / 单元测试桩：没有宿主鉴权层
        raise
    return [Depends(get_current_user)]


# ── 请求体 ──


class SelectedItem(BaseModel):
    id: str = Field(min_length=1, max_length=200)
    name: str = Field(default="", max_length=1000)
    is_dir: bool = False
    parent_id: Optional[str] = Field(default=None, max_length=200)


class CreateShareBody(BaseModel):
    drive_id: int
    parent_id: str = Field(default="0", max_length=200)
    items: List[SelectedItem] = Field(min_length=1, max_length=MAX_ITEMS)
    title: str = Field(default="", max_length=1000)
    password: str = Field(default="", max_length=1000)
    ttl_seconds: int = 604800
    max_challenges: int = 0


class ExportBody(BaseModel):
    drive_id: int
    parent_id: str = Field(default="0", max_length=200)
    items: List[SelectedItem] = Field(min_length=1, max_length=MAX_ITEMS)


class PreviewBody(BaseModel):
    text: str = Field(max_length=MAX_TEXT_CHARS)
    password: str = Field(default="", max_length=1000)


class CreateTaskBody(BaseModel):
    text: str = Field(max_length=MAX_TEXT_CHARS)
    password: str = Field(default="", max_length=1000)
    drive_id: int
    parent_id: str = Field(default="0", max_length=200)
    target_label: str = Field(default="", max_length=1000)
    selected_item_ids: Optional[List[str]] = Field(default=None, max_length=MAX_ITEMS)
    selected_empty_dirs: Optional[List[str]] = Field(default=None, max_length=MAX_EMPTY_DIRS)

    @field_validator("selected_item_ids")
    @classmethod
    def _bounded_item_ids(cls, value: Optional[List[str]]) -> Optional[List[str]]:
        if value is not None and any(len(v) > MAX_ITEM_ID_CHARS for v in value):
            raise ValueError("选择的文件 ID 过长")
        return value

    @field_validator("selected_empty_dirs")
    @classmethod
    def _bounded_empty_dirs(cls, value: Optional[List[str]]) -> Optional[List[str]]:
        if value is not None and any(len(v) > MAX_PATH_CHARS for v in value):
            raise ValueError("选择的空目录路径过长")
        return value


class RelayTestBody(BaseModel):
    relay_url: str = Field(max_length=1000)
    # P0-05 C：目标不是当前配置的 Relay、且未通过 check_relay_url（https + 全部公网）时，
    # 只有用户显式勾选「允许测试局域网地址」才发 /healthz（不带任何凭证、禁止重定向）
    allow_private: bool = False


def _error(exc: UserError) -> JSONResponse:
    return JSONResponse(status_code=exc.status, content={"detail": exc.message, **exc.extra})


async def _guard(fn: Callable[[], Any]) -> Any:
    try:
        return await fn()
    except UserError as exc:
        return _error(exc)


def build_router(plugin: Any) -> APIRouter:
    router = APIRouter(dependencies=auth_dependencies())
    ctx = plugin.context

    def drives_115() -> List[Dict[str, Any]]:
        return [
            {"id": d["id"], "name": d["name"], "is_active": bool(d.get("is_active", True))}
            for d in ctx.list_drives() if str(d.get("drive_type")) == "115"
        ]

    # ── 状态 / 设置 ──

    @router.get("/status")
    async def status():
        settings = plugin.settings
        shares = plugin.shares
        active = sum(1 for rec in shares.shares.values() if shares.is_active(rec))
        return {
            "relay_url": settings.get("relay_url", ""),
            "connections": shares.hub.status(),
            "active_shares": active,
            "total_shares": len(shares.shares),
            "pending_challenges": shares.pending,
            "running_tasks": sum(1 for t in plugin.receiver.tasks.values()
                                 if t.get("status") in ("queued", "running")),
        }

    def public_settings() -> Dict[str, Any]:
        """对外返回的设置：建群口令不回显明文，只给出是否已设置。"""
        data = dict(plugin.settings)
        data["group_create_token_set"] = bool(data.get("group_create_token"))
        data["group_create_token"] = ""
        return data

    @router.get("/settings")
    async def get_settings():
        return {"settings": public_settings(), "defaults": DEFAULT_SETTINGS}

    def _origin(url: Any) -> str:
        try:
            return normalize_relay_url(url) if isinstance(url, str) and url else ""
        except RelayAddressError:
            return ""

    def _sync_create_tokens(old_relay: str, old_token: str, new_relay: str, token: str,
                            *, given: bool, clear: bool, relay_changed: bool) -> None:
        """P0-05 A：建群口令缓存严格按规范化 origin。旧 Relay 的口令只留在旧 origin 下；
        修改 / 清除设置里的口令同步更新 / 清除当前默认 Relay 的缓存。"""
        groups = getattr(plugin, "groups", None)
        gstore = getattr(groups, "gstore", None)
        if gstore is None:
            return
        config = gstore.load_config()
        tokens = config["create_tokens"]
        before = dict(tokens)
        if relay_changed and old_relay and old_token and not given:
            tokens[old_relay] = old_token
        if new_relay:
            if clear:
                tokens.pop(new_relay, None)
            elif given and token:
                tokens[new_relay] = token
        if tokens != before:
            gstore.save_config(config)

    @router.put("/settings")
    async def put_settings(body: Dict[str, Any]):
        async def run():
            updated = dict(plugin.settings)
            old_relay = _origin(updated.get("relay_url"))
            old_token = str(updated.get("group_create_token") or "").strip()
            clear_token = body.get("group_create_token_clear") is True
            token_given = False
            for key, value in body.items():
                if key not in DEFAULT_SETTINGS:
                    continue
                try:
                    value = coerce_setting(key, value)
                    if key == "relay_url" and value:
                        value = normalize_relay_url(value)
                except (ValueError, RelayAddressError) as exc:
                    raise UserError(str(exc)) from None
                if key == "group_create_token":
                    if not value:
                        # GET 不回显明文，前端回传空串表示“不修改”；清除需显式 group_create_token_clear
                        continue
                    token_given = True
                updated[key] = value
            new_relay = _origin(updated.get("relay_url"))
            relay_changed = new_relay != old_relay
            if clear_token:
                updated["group_create_token"] = ""
                token_given = False
            elif relay_changed and not token_given:
                # 换了 Relay 却没给新口令：旧口令不得被新 Relay 继承（只保留在旧 origin 的缓存下）
                updated["group_create_token"] = ""
            _sync_create_tokens(old_relay, old_token, new_relay,
                                str(updated.get("group_create_token") or "").strip(),
                                given=token_given, clear=clear_token, relay_changed=relay_changed)
            plugin.update_settings(updated)
            if relay_changed:
                # P0-05 C：立即断开现有连接，按新设置重新判定可信并重建
                hub = getattr(getattr(plugin, "shares", None), "hub", None)
                if hub is not None:
                    try:
                        await hub.reset()
                    except Exception as exc:  # noqa: BLE001 - 设置已落盘，重建失败只记日志
                        log = getattr(getattr(plugin, "context", None), "logger", None)
                        if log is not None:
                            log.warning(f"[RapidUpload] 切换 Relay 后重建连接失败: {type(exc).__name__}")
            return {"settings": public_settings()}
        return await _guard(run)

    @router.post("/settings/test-relay")
    async def test_relay(body: RelayTestBody):
        """P0-05 C：只请求 /healthz，不发送任何凭证；两个会话都禁止跟随重定向。
        目标是当前配置的 Relay → 可信会话；否则必须通过 check_relay_url（https + 全部公网地址）走受限会话；
        用户主动测试局域网 Relay 时须显式 allow_private=true。"""
        async def run():
            try:
                relay = normalize_relay_url(body.relay_url)
            except RelayAddressError as exc:
                raise UserError(str(exc)) from None
            configured = str(plugin.settings.get("relay_url") or "")
            if configured and same_origin(relay, configured):
                session = plugin.sessions.get(True)
            else:
                try:
                    session = await session_for(plugin.sessions, relay, configured)
                except RelayAddressError as exc:
                    if not getattr(body, "allow_private", False):
                        raise UserError(f"{exc}。如果这是你自己局域网里的 Relay，请确认后勾选「允许测试局域网地址」",
                                        400, extra={"can_allow_private": True}) from None
                    session = plugin.sessions.get(True)    # 用户显式授权；只发 /healthz，不带凭证
            client = RelayClient(session, relay)
            try:
                ok = await client.health()
            except RelayError as err:
                raise UserError(f"连接失败：{describe_relay_error(err)}", 502) from None
            if not ok:
                raise UserError("连接成功，但对方不像 dc115 Relay（/healthz 响应不对）", 502)
            return {"ok": True, "relay_url": relay}
        return await _guard(run)

    # ── 网盘浏览与最近秒存目录 ──

    def _has_cap(name: str) -> bool:
        return name in (getattr(ctx, "capabilities", None) or ())

    def _file_mtime(entry: Any) -> int:
        for attr in ("modified_at", "modified_time"):
            val = getattr(entry, attr, None)
            if val is None or isinstance(val, bool):
                continue
            if isinstance(val, (int, float)):
                return int(val) if val > 0 else 0
            if isinstance(val, str):
                s = val.strip()
                if not s:
                    continue
                try:
                    num = float(s)
                    return int(num) if num > 0 else 0
                except ValueError:
                    pass
                try:
                    ts = int(datetime.fromisoformat(s.replace("Z", "+00:00")).timestamp())
                    return ts if ts > 0 else 0
                except ValueError:
                    continue
        return 0

    @router.get("/drives")
    async def list_drives():
        return {"drives": drives_115(), "can_search": _has_cap("drive.search_files")}

    @router.get("/recent-targets")
    async def list_recent_targets():
        active = {int(d["id"]): d["name"] for d in drives_115() if d["is_active"]}
        return {"targets": plugin.receiver.list_recent_targets(active)}

    @router.delete("/recent-targets")
    async def delete_recent_target(drive_id: int = Query(..., ge=1),
                                   parent_id: str = Query("0", max_length=200)):
        active = {int(d["id"]): d["name"] for d in drives_115() if d["is_active"]}
        return {"targets": plugin.receiver.remove_recent_target(drive_id, parent_id, active)}

    _VALID_ORDER_BY = frozenset({"name", "modified_at", "size"})
    _VALID_ORDER_DIR = frozenset({"asc", "desc"})

    def _sort_browse_items(items: List[Dict[str, Any]], order_by: str, order_dir: str) -> None:
        desc = order_dir == "desc"
        # 文件夹始终排在文件前面，同类型内按 order_by + order_dir 排序
        dirs = [i for i in items if i["is_dir"]]
        reg = [i for i in items if not i["is_dir"]]

        def _sort_group(group: List[Dict[str, Any]]) -> None:
            if order_by == "modified_at":
                group.sort(key=lambda i: (i["modified_at"], i["name"].lower()), reverse=desc)
            elif order_by == "size":
                group.sort(key=lambda i: (i["size"], i["name"].lower()), reverse=desc)
            else:
                group.sort(key=lambda i: i["name"].lower(), reverse=desc)

        _sort_group(dirs)
        _sort_group(reg)
        items[:] = dirs + reg

    @router.get("/drives/{drive_id}/browse")
    async def browse(
        drive_id: int,
        parent_id: str = Query("0", max_length=200),
        files: bool = False,
        page_token: Optional[str] = Query(None, max_length=200),
        limit: int = Query(100, ge=1, le=500),
        order_by: str = Query("name", max_length=32),
        order_dir: str = Query("asc", max_length=8),
        include_ancestors: bool = False,
    ):
        async def run():
            if not any(d["id"] == drive_id for d in drives_115()):
                raise UserError("网盘不存在或不是 115 网盘", 404)
            ob = order_by if order_by in _VALID_ORDER_BY else "name"
            od = order_dir if order_dir in _VALID_ORDER_DIR else "asc"
            drive = await ctx.get_drive(drive_id)
            caps = getattr(ctx, "capabilities", None)
            page_fn = optional_host_method(drive, "list_files_page")
            if caps is not None and "drive.list_files_page" not in caps:
                page_fn = None

            ancestors = None
            next_token: Optional[str] = None
            paged = False
            try:
                if page_fn is not None:
                    res = await page_fn(
                        parent_id, page_token=page_token, limit=limit,
                        order_by=ob, order_dir=od,
                    )
                    raw_entries = list(getattr(res, "files", None) or [])
                    next_token = getattr(res, "next_page_token", None) or None
                    if files:
                        entries = raw_entries
                    else:
                        entries = [f for f in raw_entries if f.is_dir]
                        # 115 fc_mix=0 保证文件夹都在文件前面；本页一旦出现文件，后面不会再有子目录
                        if any(not f.is_dir for f in raw_entries):
                            next_token = None
                    paged = True
                    if include_ancestors and parent_id != "0" and not page_token:
                        anc_fn = optional_host_method(drive, "get_ancestors")
                        if anc_fn is not None and (caps is None or "drive.get_ancestors" in caps):
                            try:
                                raw_anc = await anc_fn(parent_id)
                                parsed = [
                                    {"id": str(a["id"]), "name": str(a.get("name") or "")}
                                    for a in (raw_anc or [])
                                    if isinstance(a, dict) and a.get("id") and str(a["id"]) != "0"
                                ]
                                if parsed:
                                    ancestors = parsed
                            except Exception as anc_exc:  # noqa: BLE001
                                if is_auth_error(anc_exc) or is_rate_limit_error(anc_exc):
                                    raise
                else:
                    detail_fn = (
                        optional_host_method(drive, "list_files_detail")
                        if include_ancestors and parent_id != "0" else None
                    )
                    if detail_fn is not None:
                        try:
                            res = await detail_fn(parent_id)
                            entries = res.files
                            raw_anc = getattr(res, "ancestors", None) or []
                            parsed = [
                                {"id": str(a["id"]), "name": str(a.get("name") or "")}
                                for a in raw_anc
                                if isinstance(a, dict) and a.get("id") and str(a["id"]) != "0"
                            ]
                            if parsed:
                                ancestors = parsed
                        except (AttributeError, NotImplementedError, PermissionError):
                            entries = await drive.list_files(parent_id)
                    else:
                        entries = await drive.list_files(parent_id)
            except Exception as exc:  # noqa: BLE001
                if is_auth_error(exc):
                    raise UserError("115 登录已失效，请先在 DriveCat 重新登录", 401) from None
                if is_rate_limit_error(exc):
                    raise UserError(str(exc) or "115 接口触发频率限制，请稍等几分钟再试", 429) from None
                raise UserError(f"读取目录失败：{exc}", 502) from None
            items = [
                {
                    "id": str(f.id), "name": f.name, "is_dir": bool(f.is_dir),
                    "size": f.size or 0, "modified_at": _file_mtime(f),
                }
                for f in entries if files or f.is_dir
            ]
            if not paged:
                _sort_browse_items(items, ob, od)
            out: Dict[str, Any] = {
                "items": items,
                "next_page_token": next_token,
                "paged": paged,
            }
            if ancestors is not None:
                out["ancestors"] = ancestors
            return out
        return await _guard(run)

    @router.get("/drives/{drive_id}/search")
    async def search_drive(drive_id: int, q: str = Query(..., min_length=1, max_length=200),
                           files: bool = False):
        async def run():
            if not any(d["id"] == drive_id for d in drives_115()):
                raise UserError("网盘不存在或不是 115 网盘", 404)
            keyword = q.strip()
            if not keyword:
                raise UserError("请输入搜索关键词", 400)
            drive = await ctx.get_drive(drive_id)
            caps = getattr(ctx, "capabilities", None)
            search_fn = optional_host_method(drive, "search_files")
            if search_fn is None or (caps is not None and "drive.search_files" not in caps):
                raise UserError("当前 DriveCat 版本不支持全盘搜索，请升级 DriveCat", 501)
            try:
                entries = await search_fn(keyword)
            except NotImplementedError:
                raise UserError("当前网盘不支持全盘搜索", 501) from None
            except Exception as exc:  # noqa: BLE001
                if is_auth_error(exc):
                    raise UserError("115 登录已失效，请先在 DriveCat 重新登录", 401) from None
                if is_rate_limit_error(exc):
                    raise UserError(str(exc) or "115 接口触发频率限制，请稍等几分钟再试", 429) from None
                raise UserError(f"搜索失败：{exc}", 502) from None
            items = [
                {
                    "id": str(f.id),
                    "name": f.name,
                    "is_dir": bool(f.is_dir),
                    "size": f.size or 0,
                    "modified_at": _file_mtime(f),
                    "parent_id": str(getattr(f, "parent_id", "0") or "0"),
                    "location": str(getattr(f, "location", "") or ""),
                }
                for f in entries if files or f.is_dir
            ]
            items.sort(key=lambda i: (not i["is_dir"], i["name"]))
            return {"items": items}
        return await _guard(run)

    # ── 分享方 A ──

    @router.get("/shares")
    async def list_shares():
        return {"shares": plugin.shares.list_shares()}

    @router.post("/shares")
    async def create_share(body: CreateShareBody):
        return await _guard(lambda: plugin.shares.create_share(
            drive_id=body.drive_id, parent_id=body.parent_id,
            items=[i.model_dump() for i in body.items], title=body.title,
            password=body.password, ttl_seconds=body.ttl_seconds,
            max_challenges=body.max_challenges,
        ))

    @router.post("/shares/{share_id}/pause")
    async def pause_share(share_id: str):
        return await _guard(lambda: plugin.shares.pause(share_id))

    @router.post("/shares/{share_id}/resume")
    async def resume_share(share_id: str):
        return await _guard(lambda: plugin.shares.resume(share_id))

    @router.delete("/shares/{share_id}")
    async def revoke_share(share_id: str, force: bool = False):
        async def run():
            await plugin.shares.revoke(share_id, force=force)
            return {"ok": True}
        return await _guard(run)

    # ── 接收方 B ──

    @router.post("/receive/preview")
    async def preview(body: PreviewBody):
        return await _guard(lambda: plugin.receiver.preview(body.text, body.password))

    @router.post("/receive/tasks")
    async def create_task(body: CreateTaskBody):
        return await _guard(lambda: plugin.receiver.create_task(
            text=body.text, password=body.password, drive_id=body.drive_id,
            parent_id=body.parent_id, target_label=body.target_label,
            selected_item_ids=body.selected_item_ids, selected_empty_dirs=body.selected_empty_dirs,
        ))

    @router.get("/receive/tasks")
    async def list_tasks():
        return {"tasks": plugin.receiver.list_tasks()}

    @router.get("/receive/tasks/{task_id}")
    async def get_task(
        task_id: str,
        include_items: bool = Query(default=True),
        exclude_status: Optional[str] = Query(default=None, max_length=32),
        items_limit: Optional[int] = Query(default=None, ge=1, le=5000),
    ):
        async def run():
            task = plugin.receiver.get_task(task_id)
            return plugin.receiver.public_task(
                task,
                include_items=include_items,
                exclude_status=exclude_status,
                items_limit=items_limit,
            )
        return await _guard(run)

    @router.post("/receive/tasks/{task_id}/retry")
    async def retry_task(task_id: str):
        return await _guard(lambda: plugin.receiver.retry(task_id))

    @router.post("/receive/tasks/{task_id}/cancel")
    async def cancel_task(task_id: str):
        return await _guard(lambda: plugin.receiver.cancel(task_id))

    @router.delete("/receive/tasks/{task_id}")
    async def delete_task(task_id: str):
        async def run():
            await plugin.receiver.delete_async(task_id)
            return Response(status_code=204)
        return await _guard(run)

    # ── 旧 115:// 分享码导出（导入走 /receive/*，同一个接收引擎） ──

    @router.post("/codes/export")
    async def export_codes(body: ExportBody):
        async def run():
            if not any(d["id"] == body.drive_id for d in drives_115()):
                raise UserError("网盘不存在或不是 115 网盘", 404)
            drive = await ctx.get_drive(body.drive_id)
            try:
                host_method(drive, "list_files")
                files, _, skipped = await scan_selection(
                    drive, body.parent_id, [i.model_dump() for i in body.items],
                    require_pickcode=False, strict_limits=False,
                )
            except HostTooOld as exc:
                raise UserError(exc.message) from None
            except UserError:
                raise
            except Exception as exc:  # noqa: BLE001
                if is_auth_error(exc):
                    raise UserError("115 登录已失效，请先在 DriveCat 重新登录", 401) from None
                if is_rate_limit_error(exc):
                    raise UserError(str(exc) or "115 接口触发频率限制，请稍等几分钟再试", 429) from None
                raise UserError(f"读取目录失败：{exc}", 502) from None
            lines: List[str] = []
            total_size = 0
            for f in files:
                reason = code_path_error(f["path"])
                if reason:
                    skipped.append({"path": f["path"], "reason": reason})
                    continue
                lines.append(format_code(f["path"], f["size"], f["sha1"]))
                total_size += f["size"]
            return {
                "text": "\n".join(lines),
                "count": len(lines),
                "total_size": total_size,
                "skipped": skipped,
            }
        return await _guard(run)

    # ── 群组（rapid_group_routes.py；_guard 作为参数传入，避免两个模块互相导入） ──
    from rapid_group_routes import build_group_routes
    build_group_routes(router, plugin, _guard)

    return router
