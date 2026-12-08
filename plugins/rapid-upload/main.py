"""
官方 115 秒传插件入口：dc115-v1 在线秒传分享（分享方 A + 接收方 B）+ 旧 115:// 分享码。

- 分享方 A：从 115 选中文件 / 目录建分享，清单端侧加密后存到 Relay；有活跃分享时与 Relay
  保持出站 WebSocket，应答 115 随机区间校验（宿主 drive.hash_range）。
- 接收方 B：解析链接 → 解密预览 → 后台任务逐文件秒传到自己的 115（宿主 drive.rapid_upload）。
- 旧分享码：导入走同一个接收引擎（无 Relay，只能整文件 / preid 快路径应答），导出为 115:// 文本。

协议见 drivecat-115-relay/PROTOCOL.md。API 见 rapid_routes.py。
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
from rapid_receive import ReceiveService  # noqa: E402
from rapid_relay import RelaySessions  # noqa: E402
from rapid_routes import build_router  # noqa: E402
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

        context.register_router(build_router(self), prefix="/rapid", tags=["115 秒传"])
        await self.receiver.start()
        await self.shares.start()
        logger.info("[RapidUploadPlugin] Loaded")

    async def on_unload(self) -> None:
        # 每一步关闭都必须执行：前一步抛异常（例如保存任务失败）也不能让 WebSocket 连接、
        # 后台任务或 HTTP 会话泄漏到插件卸载之后。AsyncExitStack 逆序执行、逐个兜底，
        # 最后把异常（带上下文链）抛给宿主记录。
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
            if self.receiver is not None:
                stack.push_async_callback(self.receiver.close)
