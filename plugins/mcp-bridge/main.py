"""
官方 MCP 桥接插件入口：把 DriveCat 的查询与控制能力以 MCP（Streamable HTTP）和 REST 暴露给 AI Agent，
并把 DriveCat 事件（错误、同步完成等）存成可长轮询的事件流，供 Paseo 等外部程序唤醒常驻 Agent。

路由（挂在 /api/plugins/{plugin_id} 下）：
  /admin/*  DriveCat 登录（插件页面用）：密钥管理、事件开关、最近事件、调用记录
  /v1/*     public，自管 Bearer 密钥：/mcp、/tools、/tools/{name}、/events、/ping

对外协议见 PROTOCOL.md；工具见 mcpbridge_tools.py。按 context.capabilities 探测宿主能力，
缺失的能力对应的工具自动隐藏，页面上提示升级。
"""

import asyncio
import json
import logging
import sys
from collections import deque
from pathlib import Path
from typing import Any, Dict, List, Optional

_plugin_dir = str(Path(__file__).resolve().parent)
if _plugin_dir not in sys.path:
    sys.path.insert(0, _plugin_dir)

from app.plugin.base import PluginContext, PluginInterface, PluginMeta  # noqa: E402
from mcpbridge_common import clip, dumps, redact  # noqa: E402
from mcpbridge_events import EVENT_DEFAULTS, AiActions, EventHub, EventStore  # noqa: E402
from mcpbridge_keys import AuthThrottle, KeyStore  # noqa: E402
from mcpbridge_routes import build_admin_router, build_public_router  # noqa: E402
from mcpbridge_tools import ConfirmBook, ToolRegistry, audit_arguments  # noqa: E402

CONFIG_FILE = "config.json"
EVENTS_DB = "events.db"

# 插件完整可用需要的宿主能力
WANTED_CAPABILITIES = (
    "public_router", "events", "context_revocation",
    "drive.list_files_page", "drive.search_files", "drive.get_ancestors", "drive.move",
    "drives.health", "drives.daily_quota", "balance_rules.list", "logs.query",
    "tasks.progress", "tasks.activity", "tasks.cancel", "tasks.retry",
    "transfer.create", "sync.rules", "watcher.rules", "scheduler.jobs",
    "plugins.read", "plugins.call", "plugins.manage", "events.plugin_emit",
)


class McpBridgePlugin(PluginInterface):
    """官方 MCP 桥接插件。"""

    def __init__(self):
        self.context: Optional[PluginContext] = None
        self.logger: Any = logging.getLogger("mcp-bridge")
        self.plugin_id = ""
        self.keys: Optional[KeyStore] = None
        self.throttle = AuthThrottle()
        self.store: Optional[EventStore] = None
        self.hub: Optional[EventHub] = None
        self.ai = AiActions()
        self.confirms = ConfirmBook()
        self.registry = ToolRegistry(self)
        self.settings: Dict[str, Any] = {"events": dict(EVENT_DEFAULTS)}
        self.waiters: Dict[str, int] = {}
        self.audit_log: deque = deque(maxlen=300)
        self.public_enabled = False
        self.public_error: Optional[str] = None
        self.events_available = False
        self.events_error: Optional[str] = None
        self._closing_tasks: set = set()
        self._fs = None
        manifest_path = Path(__file__).parent / "manifest.json"
        with open(manifest_path, "r", encoding="utf-8") as f:
            data = json.load(f)
        data.setdefault("version", "0.0.0")
        self._meta = PluginMeta(**data)

    def get_meta(self) -> PluginMeta:
        return self._meta

    # ── 供路由 / 工具使用 ──

    @property
    def version(self) -> str:
        return self._meta.version

    @property
    def host_api_version(self) -> int:
        return int(getattr(self.context, "api_version", 1) or 1) if self.context else 0

    def missing_capabilities(self) -> List[str]:
        caps = getattr(self.context, "capabilities", None) or frozenset()
        return [c for c in WANTED_CAPABILITIES if c not in caps]

    def unsupported_events(self) -> List[str]:
        """当前宿主没有的事件：不订阅，页面上显示为不支持。"""
        return ["plugin_event"] if "events.plugin_emit" in self.missing_capabilities() else []

    def log_info(self, message: str) -> None:
        self.logger.info(f"[MCP桥接] {message}")

    def audit(self, key: Dict[str, Any], tool: str, arguments: Any, *, ok: bool, error: Optional[str] = None,
              note: Optional[str] = None, ms: int = 0) -> None:
        """每次工具调用记一条：插件日志（宿主日志页可查）+ 内存里最近 300 条（插件页面展示）。"""
        arguments = audit_arguments(tool, arguments)
        args_text = clip(dumps(redact(arguments if arguments is not None else {})), 300)
        entry = {
            "ts": _now_iso(), "key_name": key.get("name"), "key_prefix": key.get("prefix"), "tool": tool,
            "args": args_text, "ok": ok, "error": clip(error, 300) if error else None, "note": note, "ms": ms,
        }
        self.audit_log.append(entry)
        outcome = "成功" if ok else f"失败：{entry['error']}"
        if note == "needs_confirmation":
            outcome = "已生成确认单（未执行）"
        elif note:
            outcome += f"（{note}）"
        line = f"[MCP桥接] 密钥「{entry['key_name']}」({entry['key_prefix']}…) 调用 {tool} {args_text} → {outcome}"
        try:
            (self.logger.info if ok else self.logger.warning)(line)
        except Exception:
            pass

    def update_event_settings(self, toggles: Dict[str, bool]) -> List[str]:
        events = dict(self.settings.get("events") or EVENT_DEFAULTS)
        for name, value in (toggles or {}).items():
            if name in EVENT_DEFAULTS:
                events[name] = bool(value)
        self.settings["events"] = events
        self._save_settings()
        problems = self.hub.apply(events) if self.hub and self.events_available else []
        self.log_info(f"事件开关已更新：{events}")
        return problems

    # ── 配置 ──

    def _load_settings(self) -> None:
        try:
            if self._fs.exists(CONFIG_FILE):
                data = json.loads(self._fs.read_text(CONFIG_FILE))
                if isinstance(data, dict):
                    events = dict(EVENT_DEFAULTS)
                    for name, value in (data.get("events") or {}).items():
                        if name in EVENT_DEFAULTS:
                            events[name] = bool(value)
                    self.settings = {**data, "events": events}
        except Exception as exc:
            self.logger.warning(f"[MCP桥接] 读取配置失败，使用默认值：{exc}")

    def _save_settings(self) -> None:
        self._fs.write_text(CONFIG_FILE, json.dumps(self.settings, ensure_ascii=False, indent=1))

    # ── 生命周期 ──

    def _detach_events(self) -> Optional[EventStore]:
        """立即摘除事件组件并唤醒等待者（纯内存、不阻塞事件循环），返回需在工作线程关闭的 EventStore。"""
        hub, store = self.hub, self.store
        self.store, self.hub = None, None
        self.events_available = False
        if hub is not None:
            hub.close_now()
        if store is not None:
            store.request_close()
        return store

    async def _close_store_bg(self, store: Optional[EventStore]) -> None:
        """在工作线程关闭 SQLite，避免等待 EventStore 锁时阻塞主事件循环；被取消时保留后台关闭并继续传播取消。"""
        if store is None:
            return
        task = asyncio.create_task(asyncio.to_thread(store.close))
        self._closing_tasks.add(task)
        task.add_done_callback(self._closing_tasks.discard)
        await asyncio.shield(task)

    async def on_load(self, context: PluginContext) -> None:
        self.context = context
        self.logger = context.logger or self.logger
        self.plugin_id = context.plugin_id
        # 复用实例重复启用时重置上次加载的能力状态，避免本次初始化失败后残留过期标记
        self.public_enabled = False
        self.public_error = None
        self.events_available = False
        self.events_error = None
        self.store = None
        self.hub = None
        caps = getattr(context, "capabilities", None) or frozenset()
        self._fs = context.get_fs()
        self.keys = KeyStore(self._fs, self.logger)
        self._load_settings()

        try:
            # 事件：宿主主进程事件总线 → SQLite 环形表
            if "events" in caps and getattr(context, "events", None) is not None:
                try:
                    self.store = EventStore(Path(self._fs.root) / EVENTS_DB)
                    await asyncio.to_thread(self.store.open)
                    self.hub = EventHub(self.store, self.ai, self.logger)
                    await asyncio.to_thread(self.hub.restore_wakes)
                    problems = self.hub.attach(context.events, self.settings["events"], self.unsupported_events())
                    self.events_available = True
                    if problems:
                        self.events_error = "；".join(problems)
                        self.logger.warning(f"[MCP桥接] 部分事件订阅失败：{self.events_error}")
                except Exception as exc:
                    self.events_error = str(exc)
                    self.logger.warning(f"[MCP桥接] 事件功能不可用：{exc}")
                    await self._close_store_bg(self._detach_events())
            else:
                self.events_error = "当前 DriveCat 版本不支持事件总线，请升级 DriveCat"

            self._register_routes(context, caps)
        except BaseException:
            # on_load 失败 / 被取消时宿主不会调 on_unload（它只撤订阅、路由、定时任务）：已打开的事件库在工作线程关
            store = self._detach_events()
            self.public_enabled = False
            await self._close_store_bg(store)
            raise
        missing = self.missing_capabilities()
        if missing:
            self.logger.warning(f"[MCP桥接] 宿主缺少能力，相关工具已隐藏：{', '.join(missing)}")
        self.logger.info(f"[MCP桥接] 已加载：{len(self.keys.list())} 把密钥，事件订阅 "
                         f"{self.hub.subscribed if self.hub else '不可用'}")

    def _register_routes(self, context: PluginContext, caps) -> None:
        context.register_router(build_admin_router(self), prefix="/admin", tags=["MCP 桥接"])
        if "public_router" in caps:
            try:
                context.register_router(build_public_router(self), prefix="/v1", tags=["MCP 桥接（外部）"],
                                        public=True)
                self.public_enabled = True
            except TypeError as exc:  # 旧宿主没有 public 参数
                self.public_error = f"当前 DriveCat 版本不支持免登录的外部接口，请升级 DriveCat（{exc}）"
        else:
            self.public_error = "当前 DriveCat 版本不支持免登录的外部接口，请升级 DriveCat"
        if self.public_error:
            self.logger.warning(f"[MCP桥接] {self.public_error}")

    async def on_unload(self) -> None:
        # 先唤醒挂起的长轮询（它们会立刻返回），再关库。宿主在 on_unload 之后才摘路由、吊销 context。
        if self.hub is not None:
            await self.hub.close()
        if self.keys is not None:
            self.keys.flush()
        self.confirms = ConfirmBook()  # 停用后未确认的高风险操作一律作废
        if self.store is not None:
            await asyncio.sleep(0)  # 让刚被唤醒的请求先读完
            await asyncio.to_thread(self.store.close)
        self.store, self.hub = None, None
        self.events_available = False
        self.public_enabled = False
        self.logger.info("[MCP桥接] 已卸载")
        self.context = None


def _now_iso() -> str:
    from datetime import datetime, timezone

    return datetime.now(timezone.utc).isoformat(timespec="seconds")
