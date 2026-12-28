"""插件 REST API（挂在 /api/plugins/{plugin_id}/rapid 下）。

宿主不会替插件路由做鉴权，路由器统一挂 `Depends(get_current_user)`（iframe 的插件受限 token
只能访问本插件自己的路由）。DevRT 没有鉴权层时降级为不鉴权；真实宿主里导入失败则拒绝加载。
"""

import sys
from typing import Any, Callable, Dict, List, Optional

from fastapi import APIRouter, Depends, Query, Request
from fastapi.responses import JSONResponse, Response
from pydantic import BaseModel, Field

from rapid_common import HostTooOld, UserError, host_method, is_auth_error, scan_selection
from rapid_codec import code_path_error, format_code
from rapid_netguard import RelayAddressError, normalize_relay_url, same_origin
from rapid_relay import RelayClient, RelayError, describe_relay_error, session_for
from rapid_store import DEFAULT_SETTINGS, coerce_setting

MAX_TEXT_CHARS = 4_000_000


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
    items: List[SelectedItem] = Field(min_length=1, max_length=5000)
    title: str = Field(default="", max_length=1000)
    password: str = Field(default="", max_length=1000)
    ttl_seconds: int = 604800
    max_challenges: int = 0


class ExportBody(BaseModel):
    drive_id: int
    parent_id: str = Field(default="0", max_length=200)
    items: List[SelectedItem] = Field(min_length=1, max_length=5000)


class PreviewBody(BaseModel):
    text: str = Field(max_length=MAX_TEXT_CHARS)
    password: str = Field(default="", max_length=1000)


class CreateTaskBody(BaseModel):
    text: str = Field(max_length=MAX_TEXT_CHARS)
    password: str = Field(default="", max_length=1000)
    drive_id: int
    parent_id: str = Field(default="0", max_length=200)
    target_label: str = Field(default="", max_length=1000)
    selected_item_ids: Optional[List[str]] = None
    selected_empty_dirs: Optional[List[str]] = None


class RelayTestBody(BaseModel):
    relay_url: str = Field(max_length=1000)
    # P0-05 C：目标不是当前配置的 Relay、且未通过 check_relay_url（https + 全部公网）时，
    # 只有用户显式勾选「允许测试局域网地址」才发 /healthz（不带任何凭证、禁止重定向）
    allow_private: bool = False


class QuickReceiveBody(BaseModel):
    text: str = Field(max_length=MAX_TEXT_CHARS)
    password: str = Field(default="", max_length=1000)
    drive_id: Optional[int] = None
    parent_id: Optional[str] = Field(default=None, max_length=200)
    target_label: str = Field(default="", max_length=1000)


class PublicInboxBody(BaseModel):
    text: str = Field(max_length=131072)
    password: str = Field(default="", max_length=1000)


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

    # ── 网盘浏览 ──

    @router.get("/drives")
    async def list_drives():
        return {"drives": drives_115()}

    @router.get("/drives/{drive_id}/browse")
    async def browse(drive_id: int, parent_id: str = Query("0", max_length=200),
                     files: bool = False):
        async def run():
            if not any(d["id"] == drive_id for d in drives_115()):
                raise UserError("网盘不存在或不是 115 网盘", 404)
            drive = await ctx.get_drive(drive_id)
            try:
                entries = await drive.list_files(parent_id)
            except Exception as exc:  # noqa: BLE001
                if is_auth_error(exc):
                    raise UserError("115 登录已失效，请先在 DriveCat 重新登录", 401) from None
                raise UserError(f"读取目录失败：{exc}", 502) from None
            items = [
                {"id": str(f.id), "name": f.name, "is_dir": bool(f.is_dir), "size": f.size or 0}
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

    @router.post("/receive/quick")
    async def quick_receive(body: QuickReceiveBody):
        """一键接收（仪表盘快捷卡片用）：自动从文案中抽取分享链接与提取码，存到指定或默认目录。"""
        async def run():
            from rapid_inbox import extract_share_payload

            extracted = extract_share_payload(body.text, explicit_password=body.password)
            if extracted is None:
                raise UserError("未识别到有效的分享链接或 115:// 分享码", 400)
            link_text, pwd = extracted
            if body.drive_id:
                drive_id = int(body.drive_id)
                parent_id = str(body.parent_id or "0")
                label = body.target_label or "/"
            else:
                drive_id, parent_id, label = plugin.inbox._default_target()
            return await plugin.receiver.create_task(
                text=link_text, password=pwd, drive_id=drive_id,
                parent_id=parent_id, target_label=label,
            )
        return await _guard(run)

    # ── 个人外部渠道接收配置（TG Bot 私聊 + 入站 Webhook） ──

    @router.get("/inbox")
    async def get_inbox():
        return plugin.inbox.public_config()

    @router.put("/inbox")
    async def put_inbox(body: Dict[str, Any]):
        return await _guard(lambda: plugin.inbox.configure(body))

    @router.post("/inbox/webhook-token")
    async def rotate_inbox_token():
        return await _guard(lambda: _async_val(plugin.inbox.rotate_webhook_token()))

    @router.post("/inbox/test")
    async def test_inbox():
        return await _guard(lambda: plugin.inbox.send_test())

    @router.get("/receive/tasks")
    async def list_tasks():
        return {"tasks": plugin.receiver.list_tasks()}

    @router.get("/receive/tasks/{task_id}")
    async def get_task(task_id: str):
        async def run():
            task = plugin.receiver.get_task(task_id)
            return plugin.receiver.public_task(task, include_items=True)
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
            plugin.receiver.delete(task_id)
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


async def _async_val(value: Any) -> Any:
    return value


def _extract_bearer_or_header(request: Request) -> str:
    header = request.headers.get("X-Inbox-Token")
    if header:
        return header.strip()
    auth = request.headers.get("Authorization") or ""
    if auth.lower().startswith("bearer "):
        return auth[7:].strip()
    return ""


def build_public_inbox_router(plugin: Any) -> APIRouter:
    """免登录外部入站 Webhook 路由器（挂在 /api/plugins/{plugin_id}/rapid-inbox，public=True）。"""
    router = APIRouter()

    @router.post("/receive")
    async def receive_via_webhook(request: Request, body: PublicInboxBody):
        client_ip = request.client.host if request.client and request.client.host else "unknown"
        token = _extract_bearer_or_header(request)
        try:
            return await plugin.inbox.handle_webhook(
                client_ip=client_ip, token=token, text=body.text, password=body.password,
            )
        except UserError as exc:
            headers = {}
            retry = exc.extra.get("retry_after")
            if retry:
                headers["Retry-After"] = str(retry)
            return JSONResponse(status_code=exc.status, content={"detail": exc.message, **exc.extra},
                                headers=headers)

    return router
