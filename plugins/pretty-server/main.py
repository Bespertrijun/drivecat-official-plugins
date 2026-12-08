"""PrettyServer 媒体服务助手: plugin lifecycle, routes and the module-level scheduler tick."""

import contextlib
import functools
import json
import logging
import sys
from pathlib import Path

from app.plugin.base import PluginInterface, PluginMeta
from fastapi import Depends

_plugin_dir = Path(__file__).resolve().parent
if str(_plugin_dir) not in sys.path:
    sys.path.insert(0, str(_plugin_dir))
# Vendored pure-Python libraries go to the END of sys.path so host packages always win.
_vendor_dir = str(_plugin_dir / "_vendor")
if _vendor_dir not in sys.path:
    sys.path.append(_vendor_dir)
# Market hot-reload re-executes this file; drop stale sibling modules (same pattern as notify/onestrm).
for _name, _module in list(sys.modules.items()):
    _file = getattr(_module, "__file__", None)
    if _name.startswith("ps_") and _file and Path(_file).resolve().parent == _plugin_dir:
        sys.modules.pop(_name, None)

import ps_refresh
from ps_manager import Runtime
from ps_routes import build_router
from ps_scheduler import Scheduler

_active_runtime = None
TICK_SECONDS = 30
DRIVE_HOOKS = ("after_upload", "after_transfer")


def hook_log(ctx):
    """Logger inside the hook sandbox. Newer hosts hand ctx.logger: its lines are carried back to the main process
    and land in the DriveCat log as this plugin's. Older hosts have none; stdlib logging there only reaches the
    host's console."""
    return getattr(ctx, "logger", None) or logging.getLogger(__name__)


def on_drive_event(directory, ctx):
    """Pickleable hook run in the host's hook sandbox: record the finished file for 实时刷新. Quick, never
    raises (repeated hook failures disable the plugin), returns nothing (the event is not modified)."""
    try:
        ps_refresh.capture(directory, ctx.hook_name, ctx.data)
    except Exception as exc:  # noqa: BLE001 - the upload / transfer already succeeded; this file just is not refreshed
        with contextlib.suppress(Exception):  # nor may logging fail the hook
            data = ctx.data if isinstance(ctx.data, dict) else {}
            name = str(data.get("filename") or data.get("remote_path") or "文件")[:200]
            hook_log(ctx).warning(f"[PrettyServer] 实时刷新：记录「{name}」失败（{type(exc).__name__}: "
                                  f"{str(exc)[:200]}），这个文件不会触发刷新")


async def scheduled_tick():
    """Pickleable module-level job: only dispatches due tasks, never awaits them, never raises."""
    runtime = _active_runtime
    if runtime is None or runtime.scheduler is None:
        return
    try:
        await runtime.scheduler.tick()
    except Exception as exc:  # noqa: BLE001 - a failing tick must not be recorded as a host job failure
        runtime.log("error", f"调度检查异常：{type(exc).__name__}")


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


class PrettyServerPlugin(PluginInterface):
    def __init__(self):
        manifest = json.loads((_plugin_dir / "manifest.json").read_text(encoding="utf-8"))
        manifest.setdefault("version", "0.0.0")  # Release packaging injects the tag version.
        self._meta = PluginMeta(**manifest)
        self.runtime = None

    def get_meta(self):
        return self._meta

    async def on_load(self, context):
        global _active_runtime
        runtime = Runtime(context.get_fs().root, context.logger, drives=getattr(context, "list_drives", None))
        await runtime.start()
        Scheduler(runtime)
        self.runtime = runtime
        _active_runtime = runtime
        hooks = getattr(context, "hooks", None)
        if hooks is not None:  # unregistered by the host on unload
            handler = functools.partial(on_drive_event, runtime.directory)
            for name in DRIVE_HOOKS:
                hooks.register(name, handler, plugin_id=context.plugin_id)
            runtime.hooks_ready = True
        context.register_router(build_router(runtime, _auth_dependencies()), prefix="/pretty-server",
                                tags=["PrettyServer 媒体服务助手"])
        context.register_job("tick", scheduled_tick, trigger_type="interval", trigger_args={"seconds": TICK_SECONDS},
                             name="PrettyServer 任务调度")

    async def on_unload(self):
        global _active_runtime
        if _active_runtime is self.runtime:
            _active_runtime = None
        if self.runtime is not None:
            await self.runtime.close()
        self.runtime = None
