"""路由：/admin（DriveCat 登录，插件页面用）与 /v1（public，自管 Bearer 密钥，给 MCP 客户端 / Paseo 用）。

两个路由器挂在同一插件前缀下、子前缀分开；外部密钥不能访问 /admin（那里只认 DriveCat 登录），
DriveCat 登录令牌也不能访问 /v1（那里只认本插件的密钥）。
"""

import json
import sys
from typing import Any, Dict, List, Optional, Union
from urllib.parse import urlsplit

from fastapi import APIRouter, Depends, Query, Request
from fastapi.responses import JSONResponse, Response
from pydantic import BaseModel, Field

from mcpbridge_common import HTTP_STATUS, ToolError
from mcpbridge_events import EVENT_DEFAULTS, EVENT_LABELS, events_for_key
from mcpbridge_keys import TIERS
from mcpbridge_mcp import McpHandler, tool_list_for
from mcpbridge_tools import ArgsError

BRIDGE_API_VERSION = 1
MAX_WAITERS_PER_KEY = 4
MAX_BODY_BYTES = 1_000_000


def auth_dependencies() -> List[Any]:
    """管理路由的登录校验（插件页面里 SDK 自动带上只能访问本插件的 token）。

    新版宿主 register_router 已统一加同样的校验，这里再挂一次保证旧宿主上也不会免登录。
    DevRT / 单元测试桩没有鉴权层时不加；真实宿主里导入失败直接报错，绝不悄悄放开。
    """
    try:
        from app.auth.deps import get_current_user
    except ImportError:
        base = sys.modules.get("app.plugin.base")
        if base is not None and getattr(base, "__name__", "") != "app.plugin.base":
            return []
        raise
    return [Depends(get_current_user)]


def _err(status: int, code: str, message: str, headers: Optional[Dict[str, str]] = None) -> JSONResponse:
    return JSONResponse(status_code=status, content={"error": {"code": code, "message": message}}, headers=headers)


def _client_ip(request: Request) -> str:
    return request.client.host if request.client else "?"


# ── 请求体 ──


class TiersBody(BaseModel):
    read: Optional[bool] = None
    organize: Optional[bool] = None
    control: Optional[bool] = None
    delete: Optional[bool] = None
    plugin_read: Optional[bool] = None
    plugin_control: Optional[bool] = None


class CreateKeyBody(BaseModel):
    name: str = Field("", max_length=40)
    tiers: TiersBody = TiersBody(read=True)
    events: bool = True


class UpdateKeyBody(BaseModel):
    name: Optional[str] = Field(None, max_length=40)
    tiers: Optional[TiersBody] = None
    events: Optional[bool] = None
    enabled: Optional[bool] = None


class SettingsBody(BaseModel):
    events: Dict[str, bool] = {}


def _tiers_dict(body: Optional[TiersBody]) -> Optional[Dict[str, bool]]:
    if body is None:
        return None
    return {k: v for k, v in body.model_dump().items() if v is not None}


# ── /v1（public） ──


def build_public_router(bridge: Any) -> APIRouter:
    router = APIRouter()
    mcp = McpHandler(bridge.registry, bridge.version)

    async def authenticate(request: Request) -> Union[Dict[str, Any], Response]:
        origin = request.headers.get("origin")
        if origin:
            host = request.headers.get("host", "")
            if urlsplit(origin).netloc.lower() != host.lower():
                return _err(403, "forbidden_origin", "不接受来自浏览器其他站点的请求（Origin 与 Host 不一致）")
        if bridge.keys is None:
            return _err(503, "not_ready", "插件未就绪")
        header = request.headers.get("authorization", "")
        scheme, _, token = header.partition(" ")
        key = bridge.keys.verify(token.strip()) if scheme.lower() == "bearer" else None
        if key is None:
            await bridge.throttle.failed(_client_ip(request))
            return _err(401, "unauthorized", "缺少或无效的密钥（Authorization: Bearer dcb_...），或密钥已停用",
                        headers={"WWW-Authenticate": 'Bearer realm="DriveCat MCP Bridge"'})
        bridge.keys.touch(key)
        return key

    async def read_json(request: Request) -> Union[Any, Response]:
        body = await request.body()
        if len(body) > MAX_BODY_BYTES:
            return _err(413, "too_large", "请求体过大")
        if not body:
            return {}
        try:
            return json.loads(body)
        except ValueError:
            return _err(400, "invalid_json", "请求体不是合法的 JSON")

    @router.get("/ping")
    async def ping(request: Request):
        key = await authenticate(request)
        if isinstance(key, Response):
            return key
        return {
            "ok": True,
            "plugin_version": bridge.version,
            "api_version": BRIDGE_API_VERSION,
            "host_api_version": bridge.host_api_version,
            "key": bridge.keys.public_view(key),
            "missing_capabilities": bridge.missing_capabilities(),
            "events_available": bridge.events_available,
        }

    @router.post("/mcp")
    async def mcp_post(request: Request):
        key = await authenticate(request)
        if isinstance(key, Response):
            return key
        problem = mcp.check_protocol_header(request.headers.get("mcp-protocol-version"))
        if problem:
            return _err(400, "unsupported_protocol_version", problem)
        body = await request.body()
        if len(body) > MAX_BODY_BYTES:
            return _err(413, "too_large", "请求体过大")
        try:
            payload = json.loads(body) if body else None
        except ValueError:
            payload = None
        if payload is None:
            return JSONResponse(status_code=400, content={
                "jsonrpc": "2.0", "id": None, "error": {"code": -32700, "message": "Parse error"}})
        status, content = await mcp.handle(key, payload)
        if content is None:
            return Response(status_code=202)
        return JSONResponse(status_code=status, content=content)

    @router.get("/mcp")
    @router.delete("/mcp")
    async def mcp_other():
        # 无状态服务器：不提供服务端推送流，也没有会话可删
        return Response(status_code=405, headers={"Allow": "POST"})

    @router.get("/tools")
    async def tools_list(request: Request):
        key = await authenticate(request)
        if isinstance(key, Response):
            return key
        return {"tools": tool_list_for(bridge.registry, key)}

    @router.post("/tools/{name}")
    async def tools_call(name: str, request: Request):
        key = await authenticate(request)
        if isinstance(key, Response):
            return key
        args = await read_json(request)
        if isinstance(args, Response):
            return args
        try:
            result = await bridge.registry.call(key, name, args)
        except ArgsError as exc:
            code = "unknown_tool" if exc.unknown_tool else "invalid_params"
            return JSONResponse(status_code=404 if exc.unknown_tool else 400,
                                content={"ok": False, "error": {"code": code, "message": exc.message}})
        except ToolError as exc:
            return JSONResponse(status_code=HTTP_STATUS.get(exc.code, 502),
                                content={"ok": False, "error": {"code": exc.code, "message": exc.message}})
        return {"ok": True, "result": result}

    @router.get("/events")
    async def events(request: Request, after: Optional[int] = Query(None, ge=0),
                     wait: float = Query(25, ge=0, le=25), limit: int = Query(100, ge=1, le=200)):
        key = await authenticate(request)
        if isinstance(key, Response):
            return key
        if not key.get("events", True):
            return _err(403, "events_disabled", "这把密钥没有开启「事件推送」")
        if bridge.hub is None:
            return _err(501, "host_too_old", "当前 DriveCat 版本不支持事件总线，请升级 DriveCat")
        waiting = bridge.waiters.get(key["id"], 0)
        if waiting >= MAX_WAITERS_PER_KEY:
            return _err(429, "too_many_waiters", f"同一把密钥最多同时挂起 {MAX_WAITERS_PER_KEY} 个事件请求")
        bridge.waiters[key["id"]] = waiting + 1
        try:
            page = await bridge.hub.poll(after, wait, limit)
            page["events"] = events_for_key(key, page["events"])
            return page
        finally:
            left = bridge.waiters.get(key["id"], 1) - 1
            if left > 0:
                bridge.waiters[key["id"]] = left
            else:
                bridge.waiters.pop(key["id"], None)

    return router


# ── /admin（DriveCat 登录） ──


def build_admin_router(bridge: Any) -> APIRouter:
    router = APIRouter(dependencies=auth_dependencies())

    def state() -> Dict[str, Any]:
        unsupported = bridge.unsupported_events()
        return {
            "plugin_id": bridge.plugin_id,
            "plugin_version": bridge.version,
            "bridge_path": f"/api/plugins/{bridge.plugin_id}/v1",
            "public_routes": bridge.public_enabled,
            "public_error": bridge.public_error,
            "host_api_version": bridge.host_api_version,
            "missing_capabilities": bridge.missing_capabilities(),
            "events_available": bridge.events_available,
            "events_error": bridge.events_error,
            "keys": bridge.keys.list(),
            "tiers": list(TIERS),
            "settings": bridge.settings,
            "event_options": [{"name": n, "label": EVENT_LABELS[n], "default": d, "supported": n not in unsupported}
                              for n, d in EVENT_DEFAULTS.items()],
            "subscribed": bridge.hub.subscribed if bridge.hub else [],
            "tools": bridge.registry.catalog(),
        }

    @router.get("/state")
    async def get_state():
        return state()

    @router.post("/keys")
    async def create_key(body: CreateKeyBody):
        try:
            record, secret = bridge.keys.create(body.name, _tiers_dict(body.tiers), body.events)
        except ValueError as exc:
            return JSONResponse(status_code=400, content={"detail": str(exc)})
        bridge.log_info(f"新建密钥「{record['name']}」({record['prefix']}…) 权限 {record['tiers']}")
        return {"key": record, "secret": secret}

    @router.put("/keys/{key_id}")
    async def update_key(key_id: str, body: UpdateKeyBody):
        try:
            record = bridge.keys.update(key_id, name=body.name, tiers=_tiers_dict(body.tiers),
                                        events=body.events, enabled=body.enabled)
        except LookupError:
            return JSONResponse(status_code=404, content={"detail": "密钥不存在"})
        bridge.log_info(f"修改密钥「{record['name']}」({record['prefix']}…)：权限 {record['tiers']}，"
                        f"事件 {record['events']}，启用 {record['enabled']}")
        return {"key": record}

    @router.delete("/keys/{key_id}")
    async def delete_key(key_id: str):
        record = bridge.keys.get(key_id)
        try:
            bridge.keys.delete(key_id)
        except LookupError:
            return JSONResponse(status_code=404, content={"detail": "密钥不存在"})
        bridge.log_info(f"删除密钥「{record['name']}」({record['prefix']}…)")
        return {"ok": True}

    @router.put("/settings")
    async def save_settings(body: SettingsBody):
        problems = bridge.update_event_settings(body.events)
        result = state()
        result["problems"] = problems
        return result

    @router.get("/events")
    async def recent_events(limit: int = Query(50, ge=1, le=200)):
        if bridge.store is None or not bridge.store.is_open:
            return {"events": []}
        import asyncio

        return {"events": await asyncio.to_thread(bridge.store.latest, limit)}

    @router.get("/audit")
    async def audit(limit: int = Query(100, ge=1, le=500)):
        return {"entries": list(bridge.audit_log)[-limit:][::-1]}

    for route in router.routes:  # 密钥管理只给用户自己在页面上用，不让其他插件调用
        route.openapi_extra = {"plugin_api": False}
    return router
