"""
官方 115 秒传插件入口：dc115-v1 在线秒传分享（分享方 A + 接收方 B）+ 旧 115:// 分享码 + 群组（dc115-group-v1）。

- 分享方 A：从 115 选中文件 / 目录建分享，清单端侧加密后存到 Relay；有活跃分享时与 Relay
  保持出站 WebSocket，应答 115 随机区间校验（宿主 drive.hash_range）。
- 接收方 B：解析链接 → 解密预览 → 后台任务逐文件秒传到自己的 115（宿主 drive.rapid_upload）。
- 旧分享码：导入走同一个接收引擎（无 Relay，只能整文件 / preid 快路径应答），导出为 115:// 文本。
- 群组：GroupService 与 ShareService 共用同一个 ProviderHub（同一条 WebSocket 承载分享帧与群帧）；
  从群组秒存走同一个接收引擎（群来源，区间校验走群 challenge，坏保种者按 §9.6 举报并换人）。

协议见 drivecat-115-relay/PROTOCOL.md 与 GROUPS_PROTOCOL.md。API 见 rapid_routes.py。
"""

import contextlib
import json
import logging
import sys
from pathlib import Path
from typing import Any, Dict, Optional

# 让插件的其他模块可以被导入（框架用 spec_from_file_location 加载，无包身份）
_plugin_dir = str(Path(__file__).resolve().parent)
if _plugin_dir not in sys.path:
    sys.path.insert(0, _plugin_dir)

from app.plugin.base import PluginContext, PluginInterface, PluginMeta  # noqa: E402
from rapid_group_bot_net import BotNet  # noqa: E402
from rapid_group_bots import BotManager  # noqa: E402
from rapid_group_notify import FollowNotifier  # noqa: E402
from rapid_groups import GroupService  # noqa: E402
from rapid_inbox import InboxManager  # noqa: E402
from rapid_receive import ReceiveService  # noqa: E402
from rapid_relay import RelaySessions  # noqa: E402
from rapid_routes import build_public_inbox_router, build_router  # noqa: E402
from rapid_share import ShareService  # noqa: E402
from rapid_store import JsonStore  # noqa: E402


class RapidUploadPlugin(PluginInterface):
    """官方 115 秒传插件。"""

    def __init__(self):
        self.context: Optional[PluginContext] = None
        self.settings: Dict[str, Any] = {}
        self.store: Optional[JsonStore] = None
        self.sessions: Optional[RelaySessions] = None
        self.shares: Optional[ShareService] = None
        self.receiver: Optional[ReceiveService] = None
        self.groups: Optional[GroupService] = None
        self.bot_net: Optional[BotNet] = None
        self.inbox: Optional[InboxManager] = None
        self.public_inbox_enabled: bool = False
        self.public_inbox_error: str = ""
        # manifest.json 是元数据唯一来源；version 由发布流程按 git tag 注入
        manifest_path = Path(__file__).parent / "manifest.json"
        with open(manifest_path, "r", encoding="utf-8") as f:
            data = json.load(f)
        data.setdefault("version", "0.0.0")
        self._meta = PluginMeta(**data)

    def get_meta(self) -> PluginMeta:
        return self._meta

    def update_settings(self, settings: Dict[str, Any]) -> None:
        self.store.save_settings(settings)
        self.settings.clear()
        self.settings.update(settings)

    async def on_load(self, context: PluginContext) -> None:
        self.context = context
        logger = context.logger or logging.getLogger("rapid-upload")
        self.store = JsonStore(context.get_fs(), logger)
        self.settings = self.store.load_settings()
        self.sessions = RelaySessions()
        self.shares = ShareService(context, self.store, self.sessions, lambda: self.settings, logger)
        self.receiver = ReceiveService(context, self.store, self.sessions, lambda: self.settings, logger)
        # 群组与分享共用同一个 ProviderHub：一个 Relay 只保持一条出站 WebSocket
        self.groups = GroupService(context, self.store, self.sessions, lambda: self.settings, logger,
                                   self.shares.hub)
        self.receiver.groups = self.groups
        self.groups.receiver = self.receiver

        context.register_router(build_router(self), prefix="/rapid", tags=["115 秒传"])
        caps = getattr(context, "capabilities", None) or frozenset()
        self.public_inbox_enabled = False
        self.public_inbox_error = ""
        if "public_router" in caps:
            try:
                context.register_router(
                    build_public_inbox_router(self), prefix="/rapid-inbox",
                    tags=["115 秒传（外部接收）"], public=True,
                )
                self.public_inbox_enabled = True
            except TypeError as exc:
                self.public_inbox_error = f"当前 DriveCat 版本不支持免登录 Webhook 接口，请升级 DriveCat（{exc}）"
        else:
            self.public_inbox_error = "当前 DriveCat 版本不支持免登录 Webhook 接口，请升级 DriveCat"

        await self.receiver.start()
        await self.shares.start()
        # 最后启动：start() 里 attach_groups + reconcile，让 hub 同时按活跃分享与活跃群组建连
        await self.groups.start()
        # 群 Bot 与个人渠道接收共用插件级同一个 BotNet：同一 TG Token 只跑一条 getUpdates，绝不 409
        self.bot_net = BotNet(logger, self.groups.clock)
        self.groups.bots = BotManager(self.groups, net=self.bot_net, shared_net=True)
        await self.groups.bots.start()
        self.inbox = InboxManager(self, net=self.bot_net, shared_net=True, clock=self.groups.clock)
        await self.inbox.start()
        # 个人「单资源自动追更完成」通知：宿主不给插件推送接口，由插件自己经 TG / Webhook 发
        # （独立 BotNet、只发不轮询，与群 Bot 共用 Token 也不会 409）
        self.groups.notifier = FollowNotifier(self.groups)
        self.groups.notifier.start()
        logger.info("[RapidUploadPlugin] Loaded")

    async def on_unload(self) -> None:
        # 每一步关闭都必须执行：前一步抛异常（例如保存任务失败）也不能让 WebSocket 连接、
        # 后台任务或 HTTP 会话泄漏到插件卸载之后。AsyncExitStack 逆序执行、逐个兜底，
        # 最后把异常（带上下文链）抛给宿主记录。
        # 关闭顺序（与注册顺序相反）：接收任务 → 群组（停攒批注册、保种映射落盘）→ 分享与 hub → HTTP 会话。
        # 服务对象保留引用：宿主在 on_unload 返回后才摘路由，期间到达的请求仍能得到正常响应；
        # 各 close() 都是幂等的，关闭后的 ProviderHub 不会再建连接。
        logger = (self.context.logger if self.context else None) or logging.getLogger("rapid-upload")

        def finished() -> None:
            logger.info("[RapidUploadPlugin] Unloaded")
            self.context = None

        async with contextlib.AsyncExitStack() as stack:
            stack.callback(finished)
            if self.sessions is not None:
                stack.push_async_callback(self.sessions.close)
            if self.shares is not None:
                stack.push_async_callback(self.shares.close)
            if self.groups is not None:
                stack.push_async_callback(self.groups.close)
            if self.receiver is not None:
                stack.push_async_callback(self.receiver.close)
            # 先关共享 BotNet 的底层会话（逆序执行，所以最先压栈 = 在 BotManager / InboxManager 取消任务之后关闭）
            if self.bot_net is not None:
                stack.push_async_callback(self.bot_net.close)
            # 最后压栈 = 最先执行：先停 Bot 与个人接收（取消轮询 / 进行中任务），之后才关共享 BotNet 与接收服务
            bots = getattr(self.groups, "bots", None) if self.groups is not None else None
            if bots is not None:
                stack.push_async_callback(bots.close)
            if self.inbox is not None:
                stack.push_async_callback(self.inbox.close)
            # 追更通知最后压栈 = 最先执行：先取消进行中的发送并关掉它自己的 aiohttp 会话，
            # 避免卸载过程中任务结束回调再用已关闭的会话发通知
            notifier = getattr(self.groups, "notifier", None) if self.groups is not None else None
            if notifier is not None:
                stack.push_async_callback(notifier.close)
