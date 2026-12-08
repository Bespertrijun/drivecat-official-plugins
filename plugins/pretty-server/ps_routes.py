"""FastAPI routes under /pretty-server. Write bodies are plain dicts validated by hand (R12)."""

import asyncio
import functools
from typing import Any

import ps_config
import ps_cron
from fastapi import APIRouter, Body, HTTPException
from ps_client import MediaError
from ps_config import ConfigError
from ps_manager import NotFound
from ps_text import normalize_phrases, sort_values

# Any + manual checks: a typed `dict` body makes FastAPI echo a rejected body back in its 422 (R12).
JSON_BODY = Body(None)


def _errors(handler):
    @functools.wraps(handler)
    async def wrapper(*args, **kwargs):
        try:
            return await handler(*args, **kwargs)
        except NotFound as exc:
            raise HTTPException(404, str(exc)) from None
        except ConfigError as exc:
            raise HTTPException(422, str(exc)) from None
        except MediaError as exc:
            raise HTTPException(502, str(exc)) from None
    return wrapper


def _body(body):
    if not isinstance(body, dict):
        raise HTTPException(422, "请求格式错误")
    return body


def build_router(runtime, dependencies=None):
    """dependencies: router-wide FastAPI dependencies (main.py passes the host's login check)."""
    router = APIRouter(dependencies=list(dependencies or []))

    @router.get("/overview")
    @_errors
    async def overview():
        return await runtime.overview()

    # ── env ──

    @router.get("/env")
    @_errors
    async def get_env():
        return {"env": ps_config.public_env(runtime.config.env), "timezone": ps_cron.zone_name()}

    @router.put("/env")
    @_errors
    async def put_env(body: Any = JSON_BODY):
        env = await runtime.update_env(_body(body))
        return {"ok": True, "env": ps_config.public_env(env)}

    @router.post("/env/pinyin-preview")
    @_errors
    async def pinyin_preview(body: Any = JSON_BODY):
        body = _body(body)
        title = str(body.get("title") or "")[:200]
        phrases = body.get("custom_phrases")
        try:
            phrases = runtime.config.env.custom_phrases if phrases is None else normalize_phrases(phrases)
        except ValueError as exc:
            raise ConfigError(str(exc)) from None
        tmdbid = str(body.get("tmdbid") or "").strip()[:20] or None
        values = await asyncio.to_thread(sort_values, title, phrases, tmdbid)  # first call loads pypinyin
        if values is None:
            return {"ok": False, "message": "标题为空或无可转换字符"}
        initials, sort_name, search = values
        return {"ok": True, "initials": initials, "sort_name": sort_name, "search_title": search}

    @router.post("/cron/preview")
    @_errors
    async def cron_preview(body: Any = JSON_BODY):
        try:
            fires = ps_cron.next_fire(_body(body).get("crontab"), count=3)
        except ValueError as exc:
            return {"ok": False, "message": str(exc), "timezone": ps_cron.zone_name()}
        return {"ok": True, "next": [f.isoformat() for f in fires], "timezone": ps_cron.zone_name()}

    # ── servers ──

    @router.get("/servers")
    @_errors
    async def list_servers():
        return {"servers": await runtime.servers_view(), "timezone": ps_cron.zone_name(),
                "task_labels": {**ps_config.TASK_LABELS, "synctask": "观看同步", "refresh": "实时刷新"},
                "task_support": ps_config.TASK_SUPPORT}

    @router.post("/servers")
    @_errors
    async def create_server(body: Any = JSON_BODY):
        server = await runtime.add_server(_body(body))
        return {"ok": True, "server": ps_config.public_server(server)}

    @router.put("/servers/{server_id}")
    @_errors
    async def update_server(server_id: str, body: Any = JSON_BODY):
        server = await runtime.update_server(server_id, _body(body))
        return {"ok": True, "server": ps_config.public_server(server)}

    @router.delete("/servers/{server_id}")
    @_errors
    async def delete_server(server_id: str):
        await runtime.delete_server(server_id)
        return {"ok": True}

    @router.post("/servers/test")
    @_errors
    async def test_server(body: Any = JSON_BODY):
        return await runtime.test(_body(body))

    @router.get("/servers/{server_id}/libraries")
    @_errors
    async def libraries(server_id: str):
        return {"libraries": await runtime.libraries(server_id)}

    @router.put("/servers/{server_id}/tasks")
    @_errors
    async def update_tasks(server_id: str, body: Any = JSON_BODY):
        server = await runtime.update_tasks(server_id, _body(body))
        return {"ok": True, "server": ps_config.public_server(server)}

    @router.post("/servers/{server_id}/tasks/{task_type}/run")
    @_errors
    async def run_task(server_id: str, task_type: str, body: Any = JSON_BODY):
        library_id = (body if isinstance(body, dict) else {}).get("library_id") or None
        started = runtime.run_task(server_id, task_type, str(library_id) if library_id else None)
        return {"ok": True, "started": started}

    @router.post("/servers/{server_id}/tasks/{task_type}/cancel")
    @_errors
    async def cancel_task(server_id: str, task_type: str, body: Any = JSON_BODY):
        library_id = (body if isinstance(body, dict) else {}).get("library_id") or None
        cancelled = await runtime.cancel_task(server_id, task_type, str(library_id) if library_id else None)
        return {"ok": True, "cancelled": cancelled}

    # ── sync tasks ──

    @router.get("/sync-tasks")
    @_errors
    async def list_sync():
        return await runtime.sync_view()

    @router.post("/sync-tasks")
    @_errors
    async def create_sync(body: Any = JSON_BODY):
        task = await runtime.add_sync(_body(body))
        return {"ok": True, "task": task.model_dump()}

    @router.put("/sync-tasks/{task_id}")
    @_errors
    async def update_sync(task_id: str, body: Any = JSON_BODY):
        task = await runtime.update_sync(task_id, _body(body))
        return {"ok": True, "task": task.model_dump()}

    @router.delete("/sync-tasks/{task_id}")
    @_errors
    async def delete_sync(task_id: str):
        await runtime.delete_sync(task_id)
        return {"ok": True}

    @router.post("/sync-tasks/{task_id}/run")
    @_errors
    async def run_sync(task_id: str, body: Any = JSON_BODY):
        full = (body if isinstance(body, dict) else {}).get("full") is True
        return {"ok": True, "started": runtime.run_sync(task_id, full)}

    @router.post("/sync-tasks/{task_id}/cancel")
    @_errors
    async def cancel_sync(task_id: str):
        return {"ok": True, "cancelled": await runtime.cancel_sync(task_id)}

    # ── 实时刷新 ──

    @router.get("/refresh")
    @_errors
    async def refresh_view():
        return await runtime.refresh_view()

    @router.post("/refresh/rules")
    @_errors
    async def create_rule(body: Any = JSON_BODY):
        rule, warning = await runtime.add_refresh_rule(_body(body))
        return {"ok": True, "rule": rule.model_dump(), "warning": warning}

    @router.put("/refresh/rules/{rule_id}")
    @_errors
    async def update_rule(rule_id: str, body: Any = JSON_BODY):
        rule, warning = await runtime.update_refresh_rule(rule_id, _body(body))
        return {"ok": True, "rule": rule.model_dump(), "warning": warning}

    @router.delete("/refresh/rules/{rule_id}")
    @_errors
    async def delete_rule(rule_id: str):
        await runtime.delete_refresh_rule(rule_id)
        return {"ok": True}

    @router.get("/refresh/locations")
    @_errors
    async def refresh_locations(server_id: str = ""):
        locations = await runtime.refresh_locations(server_id)
        return {"readable": locations is not None, "libraries": locations or []}

    @router.post("/refresh/test")
    @_errors
    async def test_refresh(body: Any = JSON_BODY):
        return await runtime.test_refresh(_body(body))

    @router.post("/refresh/windows/{window_id}/retry")
    @_errors
    async def retry_window(window_id: int):
        await runtime.retry_window(window_id)
        return {"ok": True}

    @router.delete("/refresh/windows/{window_id}")
    @_errors
    async def cancel_window(window_id: int):
        await runtime.cancel_window(window_id)
        return {"ok": True}

    # ── logs ──

    def _page(limit, offset):
        return max(1, min(int(limit), 200)), max(0, int(offset))

    @router.get("/runs")
    @_errors
    async def runs(owner_id: str = "", task_type: str = "", limit: int = 50, offset: int = 0):
        limit, offset = _page(limit, offset)
        return await runtime.runs(owner_id or None, task_type or None, limit, offset)

    @router.get("/logs")
    @_errors
    async def logs(owner_id: str = "", task_type: str = "", level: str = "", limit: int = 50, offset: int = 0):
        limit, offset = _page(limit, offset)
        return await runtime.logs(owner_id or None, task_type or None, level or None, limit, offset)

    @router.post("/logs/clear")
    @_errors
    async def clear_logs():
        await runtime.clear_logs()
        return {"ok": True}

    # ── import ──

    @router.post("/import/preview")
    @_errors
    async def import_preview(body: Any = JSON_BODY):
        return await runtime.import_preview(_body(body).get("yaml"))

    @router.post("/import/apply")
    @_errors
    async def import_apply(body: Any = JSON_BODY):
        body = _body(body)
        summary = await runtime.import_apply(body.get("preview_id"), body)
        return {"ok": True, **summary}

    return router
