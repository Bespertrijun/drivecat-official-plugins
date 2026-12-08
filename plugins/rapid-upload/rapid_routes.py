"""插件 REST API（挂在 /api/plugins/{plugin_id}/rapid 下）。

宿主不会替插件路由做鉴权，路由器统一挂 `Depends(get_current_user)`（iframe 的插件受限 token
只能访问本插件自己的路由）。DevRT 没有鉴权层时降级为不鉴权；真实宿主里导入失败则拒绝加载。
"""

import sys
from typing import Any, Callable, Dict, List, Optional

from fastapi import APIRouter, Depends, Query
from fastapi.responses import JSONResponse, Response
from pydantic import BaseModel, Field

from rapid_common import HostTooOld, UserError, host_method, is_auth_error, scan_selection
from rapid_codec import code_path_error, format_code
from rapid_netguard import RelayAddressError, normalize_relay_url
from rapid_relay import RelayClient, RelayError, describe_relay_error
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

    @router.get("/settings")
    async def get_settings():
        return {"settings": dict(plugin.settings), "defaults": DEFAULT_SETTINGS}

    @router.put("/settings")
    async def put_settings(body: Dict[str, Any]):
        async def run():
            updated = dict(plugin.settings)
            for key, value in body.items():
                if key not in DEFAULT_SETTINGS:
                    continue
                try:
                    value = coerce_setting(key, value)
                    if key == "relay_url" and value:
                        value = normalize_relay_url(value)
                except (ValueError, RelayAddressError) as exc:
                    raise UserError(str(exc)) from None
                updated[key] = value
            plugin.update_settings(updated)
            return {"settings": dict(plugin.settings)}
        return await _guard(run)

    @router.post("/settings/test-relay")
    async def test_relay(body: RelayTestBody):
        async def run():
            try:
                relay = normalize_relay_url(body.relay_url)
            except RelayAddressError as exc:
                raise UserError(str(exc)) from None
            client = RelayClient(plugin.sessions.get(True), relay)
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

    return router
