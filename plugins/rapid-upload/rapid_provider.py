"""分享方 A 的 WebSocket 应答连接（PROTOCOL.md §5）。

- 每个有活跃分享的 Relay 一条出站连接；没有活跃分享时不保持连接。
- 连上后立即 register 全部活跃分享；断线按 1s → 2s → 5s → 10s → 30s（±20% 抖动，之后保持 30s）重连。
- register_ack.rejected：只有 reason == not_found_or_expired 才回调标记分享失效；too_many_shares 和
  未知 reason 只记警告、保留本地分享（§5.2）。challenge → 回调处理后回 challenge_result。
- 心跳：aiohttp heartbeat（WebSocket Ping/Pong）；Relay 的 Ping 由 aiohttp 自动回 Pong。
"""

import asyncio
import json
import random
import time
from typing import Any, Awaitable, Callable, Dict, Iterable, List, Optional, Set, Tuple

import aiohttp

BACKOFF_STEPS = (1, 2, 5, 10, 30)
BACKOFF_JITTER = 0.2
STABLE_SECONDS = 10           # 连接维持超过这个时长才把退避重置回 1s
HEARTBEAT_SECONDS = 30
MAX_FRAME_BYTES = 64 * 1024
REGISTER_CHUNK = 200          # 单帧最多 500 个分享、64 KiB（§5）；register / unregister 都按此分批
MAX_SHARES_PER_CONNECTION = 1000
REJECT_EXPIRED = "not_found_or_expired"   # 唯一会让本地分享标记失效的 register_ack 拒绝原因

ShareCreds = Tuple[str, str]  # (share_id, owner_secret)


def ws_url(relay_url: str) -> str:
    base = relay_url.rstrip("/")
    if base.startswith("https://"):
        return "wss://" + base[len("https://"):] + "/v1/ws"
    if base.startswith("http://"):
        return "ws://" + base[len("http://"):] + "/v1/ws"
    raise ValueError(f"不支持的 Relay 地址: {relay_url}")


def backoff_delay(attempt: int, rng: Callable[[float, float], float] = random.uniform) -> float:
    base = BACKOFF_STEPS[min(attempt, len(BACKOFF_STEPS) - 1)]
    return base * rng(1 - BACKOFF_JITTER, 1 + BACKOFF_JITTER)


class RelayConnection:
    """到单个 Relay 的应答连接（自动重连）。"""

    def __init__(
        self,
        relay_url: str,
        session_factory: Callable[[], aiohttp.ClientSession],
        shares_provider: Callable[[], List[ShareCreds]],
        on_challenge: Callable[[Dict[str, Any]], Awaitable[Dict[str, Any]]],
        on_rejected: Callable[[str, str], None],
        logger: Any,
    ):
        self.relay_url = relay_url
        self._session_factory = session_factory
        self._shares_provider = shares_provider
        self._on_challenge = on_challenge
        self._on_rejected = on_rejected
        self._log = logger
        self._ws: Optional[aiohttp.ClientWebSocketResponse] = None
        self._task: Optional[asyncio.Task] = None
        self._handlers: Set[asyncio.Task] = set()
        self._send_lock = asyncio.Lock()
        self._stopping = False
        self.connected = False
        self.accepted: Set[str] = set()
        self.last_error = ""
        self.connected_since: Optional[float] = None
        self.reconnects = 0

    def start(self) -> None:
        if self._task is None or self._task.done():
            self._stopping = False
            self._task = asyncio.create_task(self._run(), name=f"rapid-provider:{self.relay_url}")

    async def stop(self) -> None:
        # 先同步取消重连循环与应答任务，再做任何 await：调用方（例如被取消的 reconcile）
        # 在 await 处被取消时，连接也已经确定会停下，不会在插件卸载后继续运行。
        # 被取消的 _run 退出 `async with ws_connect` 时 aiohttp 仍会发送关闭帧。
        self._stopping = True
        task, self._task = self._task, None
        if task is not None:
            task.cancel()
        handlers = list(self._handlers)
        for handler in handlers:
            handler.cancel()
        ws = self._ws
        try:
            if ws is not None and not ws.closed:
                try:
                    await ws.close()
                except Exception:  # noqa: BLE001 - 关闭阶段的错误无意义
                    pass
        finally:
            waits = ([task] if task is not None else []) + handlers
            if waits:
                await asyncio.gather(*waits, return_exceptions=True)
            self.connected = False
            self.accepted.clear()

    async def _run(self) -> None:
        attempt = 0
        while not self._stopping:
            started = time.monotonic()
            try:
                await self._connect_once()
                self.last_error = "连接被 Relay 关闭"
            except asyncio.CancelledError:
                raise
            except Exception as exc:  # noqa: BLE001 - 任何错误都走重连
                self.last_error = f"{type(exc).__name__}: {exc}"[:300]
            finally:
                self.connected = False
                self.connected_since = None
                self.accepted.clear()
                self._ws = None
            if self._stopping:
                return
            if time.monotonic() - started >= STABLE_SECONDS:
                attempt = 0
            delay = backoff_delay(attempt)
            attempt += 1
            self.reconnects += 1
            self._log.info(f"[RapidUpload] Relay 连接断开（{self.last_error}），{delay:.1f}s 后重连")
            await asyncio.sleep(delay)

    async def _connect_once(self) -> None:
        session = self._session_factory()
        async with session.ws_connect(
            ws_url(self.relay_url), heartbeat=HEARTBEAT_SECONDS, max_msg_size=MAX_FRAME_BYTES,
            autoping=True,
        ) as ws:
            self._ws = ws
            self.connected = True
            self.connected_since = time.time()
            self.last_error = ""
            self._log.info(f"[RapidUpload] 已连接 Relay {self.relay_url}")
            await self.register(self._shares_provider())
            async for msg in ws:
                if msg.type == aiohttp.WSMsgType.TEXT:
                    self._dispatch(msg.data)
                elif msg.type in (aiohttp.WSMsgType.CLOSE, aiohttp.WSMsgType.CLOSED,
                                  aiohttp.WSMsgType.CLOSING, aiohttp.WSMsgType.ERROR):
                    break

    def _dispatch(self, raw: str) -> None:
        try:
            msg = json.loads(raw)
        except ValueError:
            return
        if not isinstance(msg, dict):
            return
        kind = msg.get("type")
        if kind == "register_ack":
            accepted = msg.get("accepted")
            rejected = msg.get("rejected")
            for share_id in accepted if isinstance(accepted, list) else []:
                if isinstance(share_id, str):
                    self.accepted.add(share_id)
            held: Dict[str, int] = {}
            for entry in rejected if isinstance(rejected, list) else []:
                if not isinstance(entry, dict) or not isinstance(entry.get("share_id"), str):
                    continue
                share_id = entry["share_id"]
                reason = entry.get("reason")
                self.accepted.discard(share_id)
                if reason != REJECT_EXPIRED:
                    # too_many_shares / 未知原因：本连接暂时无法应答，不得标记失效（§5.2）
                    label = str(reason)[:40] if isinstance(reason, str) and reason else "unknown"
                    held[label] = held.get(label, 0) + 1
                    continue
                try:
                    self._on_rejected(share_id, reason)
                except Exception as exc:  # noqa: BLE001
                    self._log.warning(f"[RapidUpload] 处理 register_ack 失败: {exc}")
            if held:
                detail = "、".join(f"{label} × {count}" for label, count in sorted(held.items()))
                self._log.warning(
                    f"[RapidUpload] Relay {self.relay_url} 暂时没有认领 {sum(held.values())} 个分享（{detail}），"
                    f"分享保留，重连后会再次认领"
                )
        elif kind == "challenge":
            req_id = msg.get("req_id")
            if not isinstance(req_id, str) or not req_id:
                return
            handler = asyncio.create_task(self._answer(req_id, msg))
            self._handlers.add(handler)
            handler.add_done_callback(self._handlers.discard)

    async def _answer(self, req_id: str, msg: Dict[str, Any]) -> None:
        try:
            result = await self._on_challenge(msg)
        except asyncio.CancelledError:
            raise
        except Exception as exc:  # noqa: BLE001 - 应答器自身异常也要回包
            self._log.warning(f"[RapidUpload] 处理 challenge 异常: {type(exc).__name__}")
            result = {"ok": False, "code": "error", "message": "provider internal error"}
        await self.send({"type": "challenge_result", "req_id": req_id, **result})

    async def send(self, payload: Dict[str, Any]) -> bool:
        ws = self._ws
        if ws is None or ws.closed:
            return False
        try:
            async with self._send_lock:
                await ws.send_str(json.dumps(payload, ensure_ascii=False, separators=(",", ":")))
            return True
        except (ConnectionError, RuntimeError, aiohttp.ClientError):
            return False

    async def register(self, shares: Iterable[ShareCreds]) -> None:
        shares = list(shares)
        if len(shares) > MAX_SHARES_PER_CONNECTION:
            self._log.warning(
                f"[RapidUpload] 同一 Relay 的活跃分享超过 {MAX_SHARES_PER_CONNECTION} 个，只认领前 "
                f"{MAX_SHARES_PER_CONNECTION} 个"
            )
            shares = shares[:MAX_SHARES_PER_CONNECTION]
        for i in range(0, len(shares), REGISTER_CHUNK):
            chunk = shares[i:i + REGISTER_CHUNK]
            await self.send({
                "type": "register",
                "shares": [{"share_id": sid, "owner_secret": secret} for sid, secret in chunk],
            })

    async def unregister(self, share_ids: Iterable[str]) -> None:
        ids = list(share_ids)
        for share_id in ids:
            self.accepted.discard(share_id)
        for i in range(0, len(ids), REGISTER_CHUNK):
            await self.send({"type": "unregister", "share_ids": ids[i:i + REGISTER_CHUNK]})

    def status(self) -> Dict[str, Any]:
        return {
            "relay_url": self.relay_url,
            "connected": self.connected,
            "connected_since": self.connected_since,
            "accepted": len(self.accepted),
            "last_error": self.last_error,
            "reconnects": self.reconnects,
        }


class ProviderHub:
    """按 Relay 管理应答连接：有活跃分享才连，没有就断开。"""

    def __init__(
        self,
        session_factory: Callable[[], aiohttp.ClientSession],
        active_shares: Callable[[], Dict[str, List[ShareCreds]]],
        on_challenge: Callable[[Dict[str, Any]], Awaitable[Dict[str, Any]]],
        on_rejected: Callable[[str, str], None],
        logger: Any,
    ):
        self._session_factory = session_factory
        self._active_shares = active_shares
        self._on_challenge = on_challenge
        self._on_rejected = on_rejected
        self._log = logger
        self.connections: Dict[str, RelayConnection] = {}
        self._lock = asyncio.Lock()
        self.closed = False

    async def reconcile(self) -> None:
        async with self._lock:
            # close() 之后（插件卸载中 / 已卸载）任何迟到的 reconcile 都不能再建连接，
            # 否则 RelayConnection 会在插件卸载后继续运行
            if self.closed:
                return
            wanted = self._active_shares()
            for relay in wanted:
                if relay not in self.connections:
                    conn = RelayConnection(
                        relay, self._session_factory,
                        lambda relay=relay: self._active_shares().get(relay, []),
                        self._on_challenge, self._on_rejected, self._log,
                    )
                    self.connections[relay] = conn
                    conn.start()
            for relay in list(self.connections):
                if relay not in wanted:
                    conn = self.connections.pop(relay)
                    await conn.stop()
                    self._log.info(f"[RapidUpload] 没有活跃分享，断开 Relay {relay}")

    async def register(self, relay: str, shares: List[ShareCreds]) -> None:
        conn = None if self.closed else self.connections.get(relay)
        if conn is not None and conn.connected:
            await conn.register(shares)

    async def unregister(self, relay: str, share_ids: List[str]) -> None:
        conn = self.connections.get(relay)
        if conn is not None and conn.connected:
            await conn.unregister(share_ids)

    def is_online(self, relay: str, share_id: str) -> bool:
        conn = self.connections.get(relay)
        return bool(conn and conn.connected and share_id in conn.accepted)

    def status(self) -> List[Dict[str, Any]]:
        return [conn.status() for conn in self.connections.values()]

    async def close(self) -> None:
        self.closed = True
        async with self._lock:
            conns = list(self.connections.values())
            self.connections.clear()
        await asyncio.gather(*(conn.stop() for conn in conns), return_exceptions=True)
