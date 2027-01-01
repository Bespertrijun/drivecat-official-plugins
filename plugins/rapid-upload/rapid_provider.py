"""分享方 A / 群保种方的 WebSocket 应答连接（PROTOCOL.md §5、GROUPS_PROTOCOL.md §10）。

- 每个有活跃分享**或**活跃群组的 Relay 一条出站连接；两者都没有时不保持连接。
- 建连时按当前设置实时选择会话（session_for）：与设置中的 Relay 同源用可信会话，否则必须通过
  https + 公网校验后用带 GuardedResolver 的受限会话；trust 状态不持久化，设置变化后 reset() 重建连接。
- 连上后立即 register 全部活跃分享、group_auth 全部活跃群；断线按 1s → 2s → 5s → 10s → 30s（±20% 抖动，
  之后保持 30s）重连。
- register_ack.rejected：只有 reason == not_found_or_expired 才回调标记分享失效；too_many_shares 和
  未知 reason 只记警告、保留本地分享（§5.2）。challenge → 回调处理后回 challenge_result。
- 群帧：group_auth（每帧 ≤ 50 群）/ group_register / group_unregister（按 JSON 字节数 < 60 KiB 分块），
  客户端自带令牌桶，不会触发 Relay 的群帧限流；group_challenge / group_cmd 交给群组委托处理后回包，
  group_auth_ack / group_register_ack / group_event / group_resync / group_revoked 转给委托。
- 心跳：aiohttp heartbeat（WebSocket Ping/Pong）；Relay 的 Ping 由 aiohttp 自动回 Pong。
"""

import asyncio
import inspect
import json
import random
import time
from typing import Any, Awaitable, Callable, Dict, Iterable, List, Optional, Set, Tuple
from urllib.parse import urlsplit

import aiohttp

BACKOFF_STEPS = (1, 2, 5, 10, 30)
BACKOFF_JITTER = 0.2
STABLE_SECONDS = 10           # 连接维持超过这个时长才把退避重置回 1s
HEARTBEAT_SECONDS = 30
MAX_FRAME_BYTES = 64 * 1024
REGISTER_CHUNK = 200          # 单帧最多 500 个分享、64 KiB（§5）；register / unregister 都按此分批
MAX_SHARES_PER_CONNECTION = 1000
REJECT_EXPIRED = "not_found_or_expired"   # 唯一会让本地分享标记失效的 register_ack 拒绝原因

GROUP_AUTH_CHUNK = 50                     # GROUPS_PROTOCOL.md §10.1：每帧最多 50 个群
GROUP_FRAME_BYTES = 60 * 1024             # 群帧按 JSON 字节数 < 60 KiB 分块
GROUP_POSTS_PER_FRAME = 2000
GROUP_FRAME_BURST = 10                    # Relay 侧为突发 20、每秒 2；客户端只用一半，留足余量
GROUP_FRAME_PER_SEC = 1.0

ShareCreds = Tuple[str, str]  # (share_id, owner_secret)


def ws_url(relay_url: str) -> str:
    base = relay_url.rstrip("/")
    if base.startswith("https://"):
        return "wss://" + base[len("https://"):] + "/v1/ws"
    if base.startswith("http://"):
        return "ws://" + base[len("http://"):] + "/v1/ws"
    raise ValueError(f"不支持的 Relay 地址: {relay_url}")


_WS_SCHEME = {"wss": "wss", "https": "wss", "ws": "ws", "http": "ws"}
_WS_DEFAULT_PORT = {"wss": 443, "ws": 80}


def _ws_origin(url: Any) -> Optional[Tuple[str, str, int]]:
    """(协议, 小写主机, 端口)；https/http 分别视同 wss/ws。解析失败返回 None。"""
    try:
        parts = urlsplit(str(url))
        scheme = _WS_SCHEME.get((parts.scheme or "").lower())
        host = (parts.hostname or "").lower()
        port = parts.port
    except (ValueError, TypeError):
        return None
    if scheme is None or not host:
        return None
    return scheme, host, port if port is not None else _WS_DEFAULT_PORT[scheme]


def handshake_problem(ws: Any, target: str) -> str:
    """P0-05 B 第二层：WS 握手完成后、发送任何凭证前的核对。返回空串表示通过，否则返回原因（不含地址）。

    - 握手响应的 history 必须为空（没有经过任何 3xx 跳转）；
    - 最终 URL 的协议 / 主机 / 端口必须与初始校验的 target 一致。
    取不到握手响应（测试替身）时跳过；真实 aiohttp 连接总有 _response，且会话级 no_redirect_trace 照常生效。
    """
    resp = getattr(ws, "_response", None)
    if resp is None:
        return ""
    if tuple(getattr(resp, "history", None) or ()):
        return "握手经过了重定向"
    final = getattr(resp, "url", None)
    if final is None:
        return ""
    expected, actual = _ws_origin(target), _ws_origin(final)
    if expected is None or actual is None or expected != actual:
        return "最终连接地址与配置的 Relay 不一致"
    return ""


def backoff_delay(attempt: int, rng: Callable[[float, float], float] = random.uniform) -> float:
    base = BACKOFF_STEPS[min(attempt, len(BACKOFF_STEPS) - 1)]
    return base * rng(1 - BACKOFF_JITTER, 1 + BACKOFF_JITTER)


def _dumps(payload: Dict[str, Any]) -> str:
    return json.dumps(payload, ensure_ascii=False, separators=(",", ":"))


def _utf8_len(payload: Dict[str, Any]) -> int:
    return len(_dumps(payload).encode("utf-8"))


def chunk_group_register(entries: List[Tuple[str, List[Dict[str, Any]]]],
                         max_bytes: int = GROUP_FRAME_BYTES) -> List[Dict[str, Any]]:
    """把 [(group_id, [post 声明…])] 切成若干 group_register 帧：每帧 UTF-8 JSON ≤ max_bytes、≤ 50 群、≤ 2000 帖。
    单帖自身序列化已超过 max_bytes 时跳过该帖，绝不发送会触发 Relay 64 KiB 断连的超限帧。"""
    base_bytes = _utf8_len({"type": "group_register", "groups": []})
    frames: List[Dict[str, Any]] = []
    groups: List[Dict[str, Any]] = []
    size = base_bytes
    posts_in_frame = 0

    def flush() -> None:
        nonlocal groups, size, posts_in_frame
        if groups:
            frames.append({"type": "group_register", "groups": groups})
        groups, size, posts_in_frame = [], base_bytes, 0

    for group_id, posts in entries:
        current: Optional[Dict[str, Any]] = None
        empty_group_bytes = _utf8_len({"group_id": group_id, "posts": []})
        for post in posts:
            post_bytes = _utf8_len(post)
            # 单帖独占一帧也超过 max_bytes：丢弃该超长帖，避免整条 WS 连接被 Relay 断开
            if base_bytes + empty_group_bytes + post_bytes > max_bytes:
                continue
            post_delta = post_bytes + (1 if current and current["posts"] else 0)
            group_delta = (empty_group_bytes + (1 if groups else 0)) if current is None else 0
            if groups and (size + post_delta + group_delta > max_bytes or posts_in_frame >= GROUP_POSTS_PER_FRAME
                           or (current is None and len(groups) >= GROUP_AUTH_CHUNK)):
                flush()
                current = None
                post_delta = post_bytes
                group_delta = empty_group_bytes
            if current is None:
                current = {"group_id": group_id, "posts": []}
                groups.append(current)
                size += group_delta
            current["posts"].append(post)
            size += post_delta
            posts_in_frame += 1
    flush()
    return frames


class _FrameBucket:
    """客户端令牌桶：群控制帧不超过 Relay 的独立限流桶（超了会被 1008 断开）。"""

    def __init__(self, rate: float = GROUP_FRAME_PER_SEC, burst: int = GROUP_FRAME_BURST):
        self.rate = rate
        self.burst = float(burst)
        self.tokens = float(burst)
        self.stamp = time.monotonic()

    async def take(self) -> None:
        while True:
            now = time.monotonic()
            self.tokens = min(self.burst, self.tokens + (now - self.stamp) * self.rate)
            self.stamp = now
            if self.tokens >= 1:
                self.tokens -= 1
                return
            await asyncio.sleep((1 - self.tokens) / self.rate)


class RelayConnection:
    """到单个 Relay 的应答连接（自动重连）。groups 为群组委托（rapid_groups.GroupService），可为 None。"""

    def __init__(
        self,
        relay_url: str,
        session_factory: Callable[[], Any],
        shares_provider: Callable[[], List[ShareCreds]],
        on_challenge: Callable[[Dict[str, Any]], Awaitable[Dict[str, Any]]],
        on_rejected: Callable[[str, str, str], None],   # 2.5：(relay_url, share_id, reason)
        logger: Any,
        groups: Any = None,
    ):
        self.relay_url = relay_url
        self._session_factory = session_factory
        self._shares_provider = shares_provider
        self._on_challenge = on_challenge
        self._on_rejected = on_rejected
        self._groups = groups
        self._log = logger
        self._ws: Optional[aiohttp.ClientWebSocketResponse] = None
        self._task: Optional[asyncio.Task] = None
        self._handlers: Set[asyncio.Task] = set()
        self._send_lock = asyncio.Lock()
        # 2.5 ⑩：group_register 的待确认检查 / 预登记 / 入队 / 多帧发送与积压补发全部在此锁内串行
        self._group_reg_lock = asyncio.Lock()
        self._bucket = _FrameBucket()
        self._stopping = False
        self.connected = False
        self.accepted: Set[str] = set()
        self.group_accepted: Dict[str, Dict[str, Any]] = {}   # group_id → group_auth_ack 条目
        # 2.5：本连接已发送、等待 Relay 确认的注册：只有在集合内的 ID 才接受 register_ack / group_register_ack，
        # 且单次消费；断线 / 注销 / 群停用 / 身份变化时清理
        self._pending_shares: Set[str] = set()
        self._pending_group_auth: Set[str] = set()                   # 已发 group_auth、等待 group_auth_ack 的群
        self._pending_group_posts: Dict[Tuple[str, str], int] = {}   # (gid, pid) → 发送时的 revision
        # 2.5 ⑩：整批预占但尚未发出的 (gid, pid) → revision；只用于判重 / 积压，绝不消费 ACK
        self._reserved_group_posts: Dict[Tuple[str, str], int] = {}
        # 2.5 ⑩：同一 (gid, pid) 同时只允许一条在途 group_register；在途期间到来的最新声明暂存于此，
        # 收到该 (gid, pid) 的 ACK 后再补发，避免旧 ACK 被错误归属到新 revision
        self._queued_group_posts: Dict[Tuple[str, str], Dict[str, Any]] = {}
        # P1-R5：记录因 WS 发送失败或取消而未能发出的 (gid, pid)，供 SeedManager 回填 _to_register 重试
        self._last_unsent_posts: Set[Tuple[str, str]] = set()
        self._last_sent_frames: int = 0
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
            self.group_accepted.clear()
            # 2.5：连接停止后，本连接登记的待确认注册全部作废，迟到回执不得再被消费
            self._pending_shares.clear()
            self._pending_group_auth.clear()
            self._pending_group_posts.clear()
            self._reserved_group_posts.clear()         # 2.5 ⑩：整批预占同步作废
            self._queued_group_posts.clear()          # 2.5 ⑩：积压的待补发注册声明同步作废
            self._last_unsent_posts.clear()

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
                self.group_accepted.clear()
                # 2.5：断线即作废本次连接登记的待确认注册，重连后的迟到回执不得被消费
                self._pending_shares.clear()
                self._pending_group_auth.clear()
                self._pending_group_posts.clear()
                self._reserved_group_posts.clear()         # 2.5 ⑩：整批预占同步作废
                self._queued_group_posts.clear()      # 2.5 ⑩：断线即作废积压的待补发注册声明
                self._last_unsent_posts.clear()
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
        if inspect.isawaitable(session):
            session = await session      # 按当前设置选择可信 / 受限会话（可能抛 RelayAddressError）
        target = ws_url(self.relay_url)
        async with session.ws_connect(
            target, heartbeat=HEARTBEAT_SECONDS, max_msg_size=MAX_FRAME_BYTES,
            autoping=True,
        ) as ws:
            # P0-05 B 第二层：会话级 no_redirect_trace 已在跟随 3xx 前中止；这里在发送任何分享 / 群凭证前
            # 再核对握手没有经过跳转、最终 URL 的协议 / 主机 / 端口与初始校验的 Relay 完全一致。
            problem = handshake_problem(ws, target)
            if problem:
                await ws.close()
                raise aiohttp.ClientError(f"WS 握手校验失败：{problem}")
            self._ws = ws
            self.connected = True
            self.connected_since = time.time()
            self.last_error = ""
            self._log.info(f"[RapidUpload] 已连接 Relay {self.relay_url}")
            await self.register(self._shares_provider())
            await self.group_auth()
            async for msg in ws:
                if msg.type == aiohttp.WSMsgType.TEXT:
                    self._dispatch(msg.data)
                elif msg.type in (aiohttp.WSMsgType.CLOSE, aiohttp.WSMsgType.CLOSED,
                                  aiohttp.WSMsgType.CLOSING, aiohttp.WSMsgType.ERROR):
                    break

    def _spawn(self, coro: Awaitable[Any]) -> None:
        handler = asyncio.create_task(coro)
        self._handlers.add(handler)
        handler.add_done_callback(self._handlers.discard)

    def _group_callback(self, name: str, *args: Any) -> None:
        method = getattr(self._groups, name, None) if self._groups is not None else None
        if method is None:
            return
        try:
            method(*args)
        except Exception as exc:  # noqa: BLE001 - 委托出错不能拖垮连接
            self._log.warning(f"[RapidUpload] 处理 {name} 失败: {type(exc).__name__}: {exc}")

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
            # 2.5：只处理本连接已发送且仍待确认的 share_id，单次消费；未发送过 / 已消费 / 迟到的回执一律忽略
            for share_id in accepted if isinstance(accepted, list) else []:
                if isinstance(share_id, str) and share_id in self._pending_shares:
                    self._pending_shares.discard(share_id)
                    self.accepted.add(share_id)
            held: Dict[str, int] = {}
            for entry in rejected if isinstance(rejected, list) else []:
                if not isinstance(entry, dict) or not isinstance(entry.get("share_id"), str):
                    continue
                share_id = entry["share_id"]
                if share_id not in self._pending_shares:
                    continue
                self._pending_shares.discard(share_id)
                reason = entry.get("reason")
                self.accepted.discard(share_id)
                if reason != REJECT_EXPIRED:
                    # too_many_shares / 未知原因：本连接暂时无法应答，不得标记失效（§5.2）
                    label = str(reason)[:40] if isinstance(reason, str) and reason else "unknown"
                    held[label] = held.get(label, 0) + 1
                    continue
                try:
                    # 2.5：带上本连接所属 Relay，ShareService 核对 share["relay_url"] 一致才标记 expired
                    self._on_rejected(self.relay_url, share_id, reason)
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
            self._spawn(self._answer(req_id, msg))
        elif kind == "group_challenge":
            req_id = msg.get("req_id")
            if not isinstance(req_id, str) or not req_id or self._groups is None:
                return
            self._spawn(self._answer_group(req_id, msg))
        elif kind == "group_cmd":
            req_id = msg.get("req_id")
            if not isinstance(req_id, str) or not req_id or self._groups is None:
                return
            self._spawn(self._answer_cmd(req_id, msg))
        elif kind == "group_auth_ack":
            # 2.5：只处理本连接已发 group_auth 且仍待确认的群，单次消费；伪造 / 迟到 / 重复的回执一律忽略
            accepted_ok: List[Dict[str, Any]] = []
            rejected_ok: List[Dict[str, Any]] = []
            for entry in msg.get("accepted") if isinstance(msg.get("accepted"), list) else []:
                if (isinstance(entry, dict) and isinstance(entry.get("group_id"), str)
                        and entry["group_id"] in self._pending_group_auth):
                    self._pending_group_auth.discard(entry["group_id"])
                    self.group_accepted[entry["group_id"]] = entry
                    accepted_ok.append(entry)
            for entry in msg.get("rejected") if isinstance(msg.get("rejected"), list) else []:
                if (isinstance(entry, dict) and isinstance(entry.get("group_id"), str)
                        and entry["group_id"] in self._pending_group_auth):
                    self._pending_group_auth.discard(entry["group_id"])
                    self.group_accepted.pop(entry["group_id"], None)
                    rejected_ok.append(entry)
            if accepted_ok or rejected_ok:
                self._group_callback("on_group_auth_ack", self,
                                     dict(msg, accepted=accepted_ok, rejected=rejected_ok))
        elif kind == "group_register_ack":
            # 2.5：只处理本连接已发 group_register 且仍待确认的 (gid, pid)，单次消费；ack 不带 revision（§10.2），
            # 由连接附上发送时登记的 revision 供下游核对。伪造 / 迟到 / 重复 / 非本连接的回执一律忽略。
            reg_accepted: List[Dict[str, Any]] = []
            reg_rejected: List[Dict[str, Any]] = []
            resend: List[Tuple[str, str]] = []           # 2.5 ⑩：ACK 消费后需补发积压最新声明的 (gid, pid)
            for src, out in ((msg.get("accepted"), reg_accepted), (msg.get("rejected"), reg_rejected)):
                for entry in src if isinstance(src, list) else []:
                    if not (isinstance(entry, dict) and isinstance(entry.get("group_id"), str)
                            and isinstance(entry.get("post_id"), str)):
                        continue
                    key = (entry["group_id"], entry["post_id"])
                    if key not in self._pending_group_posts:
                        continue
                    revision = self._pending_group_posts.pop(key)
                    out.append(dict(entry, revision=revision))   # 归属于真正在途的那条 revision
                    if key in self._queued_group_posts and key not in resend:
                        resend.append(key)
            if reg_accepted or reg_rejected:
                self._group_callback("on_group_register_ack", self,
                                     dict(msg, accepted=reg_accepted, rejected=reg_rejected))
            if resend:
                # 2.5 ⑩：在途条目已回执。积压声明继续留在 _queued_group_posts 中，不提前取出；由补发任务在
                # _group_reg_lock 内重新核对（未再在途、仍积压、连接在线、群仍已认证）后才取出发送
                self._spawn(self._flush_queued_group_posts(resend))
        elif kind == "group_event":
            self._group_callback("on_group_event", self, msg)
        elif kind == "group_resync":
            if isinstance(msg.get("group_id"), str):
                self._group_callback("on_group_resync", self, msg["group_id"])
        elif kind == "group_revoked":
            gid = msg.get("group_id")
            if isinstance(gid, str):
                self.group_accepted.pop(gid, None)
                self._group_callback("on_group_revoked", self, gid, str(msg.get("reason") or ""))

    async def _answer(self, req_id: str, msg: Dict[str, Any]) -> None:
        try:
            result = await self._on_challenge(msg)
        except asyncio.CancelledError:
            raise
        except Exception as exc:  # noqa: BLE001 - 应答器自身异常也要回包
            self._log.warning(f"[RapidUpload] 处理 challenge 异常: {type(exc).__name__}")
            result = {"ok": False, "code": "error", "message": "provider internal error"}
        await self.send({"type": "challenge_result", "req_id": req_id, **result})

    async def _answer_group(self, req_id: str, msg: Dict[str, Any]) -> None:
        try:
            result = await self._groups.on_group_challenge(self, msg)
        except asyncio.CancelledError:
            raise
        except Exception as exc:  # noqa: BLE001 - 应答器自身异常也要回包
            self._log.warning(f"[RapidUpload] 处理群 challenge 异常: {type(exc).__name__}")
            result = {"ok": False, "code": "error", "message": "provider internal error"}
        await self.send({"type": "challenge_result", "req_id": req_id, **result})

    async def _answer_cmd(self, req_id: str, msg: Dict[str, Any]) -> None:
        try:
            reply = await self._groups.on_group_cmd(self, msg)
        except asyncio.CancelledError:
            raise
        except Exception as exc:  # noqa: BLE001 - 不回包：Relay 超时后告诉群主「无响应」
            self._log.warning(f"[RapidUpload] 处理远程指令异常: {type(exc).__name__}")
            return
        if isinstance(reply, str) and reply:
            await self.send({"type": "group_cmd_result", "req_id": req_id, "encrypted_reply": reply})

    async def send(self, payload: Dict[str, Any],
                   prepare: Optional[Callable[[], Optional[Dict[str, Any]]]] = None) -> bool:
        """prepare（2.5 ⑩）：持有发送锁并确认 ws 未关闭 / 未更换之后、紧贴 ws.send_str 前同步调用，返回最终要发的帧；
        返回 None 表示本帧已无可发内容，直接跳过（视为成功）。prepare 与 send_str 之间零 await。"""
        ws = self._ws
        if ws is None or ws.closed:
            return False
        try:
            async with self._send_lock:
                if prepare is not None:
                    if ws.closed or self._ws is not ws:
                        return False                   # 等锁期间连接已断开 / 已更换：不转入待确认
                    payload = prepare()
                    if payload is None:
                        return True
                await ws.send_str(_dumps(payload))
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
            ids = [sid for sid, _secret in chunk]
            self._pending_shares.update(ids)              # 2.5：登记本连接待确认的普通分享（先登记，防止回执早到）
            sent = await self.send({
                "type": "register",
                "shares": [{"share_id": sid, "owner_secret": secret} for sid, secret in chunk],
            })
            if not sent:
                self._pending_shares.difference_update(ids)   # 没发出去：不接受针对这些 ID 的回执

    async def unregister(self, share_ids: Iterable[str]) -> None:
        ids = list(share_ids)
        for share_id in ids:
            self.accepted.discard(share_id)
            self._pending_shares.discard(share_id)   # 2.5：取消注册时同步作废待确认记录
        for i in range(0, len(ids), REGISTER_CHUNK):
            await self.send({"type": "unregister", "share_ids": ids[i:i + REGISTER_CHUNK]})

    # ── 群帧（GROUPS_PROTOCOL.md §10.1） ──

    async def _group_send(self, payload: Dict[str, Any],
                          prepare: Optional[Callable[[], Optional[Dict[str, Any]]]] = None) -> bool:
        await self._bucket.take()
        return await self.send(payload, prepare=prepare)

    async def group_auth(self, group_ids: Optional[Iterable[str]] = None) -> None:
        """对本 Relay 上的活跃群发 group_auth（group_ids 为 None 时发全部）。"""
        if self._groups is None:
            return
        creds = list(self._groups.group_credentials(self.relay_url))
        if group_ids is not None:
            wanted = set(group_ids)
            creds = [c for c in creds if c[0] in wanted]
        for i in range(0, len(creds), GROUP_AUTH_CHUNK):
            chunk = creds[i:i + GROUP_AUTH_CHUNK]
            ids = [gid for gid, _secret in chunk]
            self._pending_group_auth.update(ids)              # 2.5：先登记本连接待确认的群认证（防止回执早到）
            sent = await self._group_send({
                "type": "group_auth",
                "groups": [{"group_id": gid, "member_secret": secret} for gid, secret in chunk],
            })
            if not sent:
                self._pending_group_auth.difference_update(ids)   # 没发出去：不接受针对这些群的回执

    async def group_register(self, entries: List[Tuple[str, List[Dict[str, Any]]]]) -> int:
        """发 group_register；entries 为 [(group_id, [{post_id, revision, items}…])]。
        返回已处理完的帧数（已发出或发送前已被取消跳过；发送失败中止时不含未发帧）；实际发出的 WS 帧数记于 _last_sent_frames。

        2.5 ⑩：「待确认检查 → 预登记 → 入队 → 多帧发送」整体在 _group_reg_lock 内串行，并发调用不会在
        某一帧 await 期间插入并覆盖本批其他帧的待确认登记。"""
        async with self._group_reg_lock:
            return await self._group_register_locked(entries)

    async def _group_register_locked(self, entries: List[Tuple[str, List[Dict[str, Any]]]]) -> int:
        """group_register 的实体；调用方必须已持有 _group_reg_lock。"""
        # 同一 (gid, pid) 同时只允许一条在途注册。已在途（或本批内重复出现）的条目不发送、不覆盖
        # _pending_group_posts，只把最新声明暂存进 _queued_group_posts，待该条 ACK 到达后再补发；
        # 直接取得发送资格的条目同步淘汰该 (gid, pid) 的旧积压声明（已被这条更新的声明取代，绝不再重发）
        ready: List[Tuple[str, List[Dict[str, Any]]]] = []
        seen: Set[Tuple[str, str]] = set()
        for gid, posts in entries:
            out: List[Dict[str, Any]] = []
            for post in posts or []:
                pid = post.get("post_id") if isinstance(post, dict) else None
                if isinstance(gid, str) and isinstance(pid, str):
                    key = (gid, pid)
                    if key in self._pending_group_posts or key in self._reserved_group_posts or key in seen:
                        self._queued_group_posts[key] = post      # 只保留最新声明
                        continue
                    seen.add(key)
                    self._queued_group_posts.pop(key, None)        # 直接发送：淘汰旧积压声明
                out.append(post)
            if out:
                ready.append((gid, out))
        frames = chunk_group_register(ready)
        # 2.5 ⑩：第一次 await 之前只把整批各帧预占进 _reserved_group_posts（供本批与后续调用判重、积压），
        # 绝不提前写入 _pending_group_posts——尚未发出的帧不接受任何 ACK，迟到 / 伪造的回执无从提前消费
        batch: List[Dict[Tuple[str, str], int]] = []
        for frame in frames:
            keys = {(group["group_id"], post["post_id"]): post["revision"]
                    for group in frame["groups"] for post in group["posts"]}
            self._reserved_group_posts.update(keys)
            batch.append(keys)
        done = 0                                       # 已处理完（已发出或整帧被取消）的帧数
        sent_frames = 0                                # P1-4：实际通过 WS 发出的帧数（不含整帧已取消跳过的帧）
        self._last_sent_frames = 0
        current: Dict[Tuple[str, str], int] = {}       # 当前帧已转入待确认、但尚未确认发出的条目
        try:
            for index, frame in enumerate(frames):
                keys = batch[index]
                current = {}
                if not any(self._reserved_group_posts.get(k) == r for k, r in keys.items()):
                    done = index + 1                   # 本帧条目已全部被取消：不取令牌、不发送
                    continue
                prepared_payload = [False]

                def prepare(frame: Dict[str, Any] = frame, keys: Dict[Tuple[str, str], int] = keys,
                            current: Dict[Tuple[str, str], int] = current,
                            prepared_payload: List[bool] = prepared_payload) -> Optional[Dict[str, Any]]:
                    # 2.5 ⑩：由 send() 在取得令牌、持有发送锁并确认 ws 未关闭之后、紧贴 ws.send_str 前同步调用
                    # （转入待确认与实际发送之间零 await）。等待令牌桶 / 发送锁期间本帧仍只是预占，不接受 ACK；
                    # 这里再次剔除期间被 group_unregister / clear_group_pending 取消的条目，剔除后为空则跳过不发
                    for key, revision in keys.items():
                        if self._reserved_group_posts.get(key) == revision:
                            del self._reserved_group_posts[key]
                            current[key] = revision
                    if not current:
                        return None
                    prepared_payload[0] = True
                    self._pending_group_posts.update(current)
                    if len(current) == len(keys):
                        return frame
                    groups = [dict(group, posts=[post for post in group["posts"]
                                                 if (group["group_id"], post["post_id"]) in current])
                              for group in frame["groups"]]
                    return dict(frame, groups=[group for group in groups if group["posts"]])

                if not await self._group_send(frame, prepare=prepare):
                    break                              # 连接不可用 / send_str 失败：由 finally 撤回本帧与剩余帧
                if prepared_payload[0]:
                    sent_frames += 1
                current = {}
                done = index + 1
        finally:
            # 发送失败 / 被取消：只撤回当前失败帧的待确认登记，以及本批剩余未发帧的预占（仅撤回仍是本批 revision
            # 的条目），不接受针对它们的回执；积压的补发声明一并作废，并记录未发出的 (gid, pid) 供保种队列重试
            for key, revision in current.items():
                if self._pending_group_posts.get(key) == revision:
                    del self._pending_group_posts[key]
                    self._queued_group_posts.pop(key, None)
                    self._last_unsent_posts.add(key)
            for keys in batch[done:]:
                for key, revision in keys.items():
                    if self._reserved_group_posts.get(key) == revision:
                        del self._reserved_group_posts[key]
                        self._queued_group_posts.pop(key, None)
                        self._last_unsent_posts.add(key)
            self._last_sent_frames = sent_frames
        return done

    async def _flush_queued_group_posts(self, keys: Optional[List[Tuple[str, str]]] = None) -> None:
        """2.5 ⑩ / P1-4：某 (gid, pid) 的在途注册已回执后，补发期间积压的最新声明（keys 为 None 时检查全部积压）。

        全程持有 _group_reg_lock，并在锁内重新核对：只有该 (gid, pid) 不在 _pending_group_posts、仍在
        _queued_group_posts 中、连接仍在线且群仍在 group_accepted 时才取出并发送；若补发前已有更新的直接
        注册取得发送资格，旧积压声明已被其淘汰，这里不会再重发。补发失败或取消时自动回填到保种队列重试。"""
        async with self._group_reg_lock:
            by_gid: Dict[str, List[Dict[str, Any]]] = {}
            for key in list(self._queued_group_posts if keys is None else keys):
                if (key in self._pending_group_posts or key in self._reserved_group_posts
                        or key not in self._queued_group_posts):
                    continue                               # 又有新的在途注册（保留积压）或已被淘汰
                if not self.connected or key[0] not in self.group_accepted:
                    self._queued_group_posts.pop(key, None)   # 连接 / 群认证已失效：丢弃
                    continue
                by_gid.setdefault(key[0], []).append(self._queued_group_posts.pop(key))
            if by_gid:
                try:
                    await self._group_register_locked(list(by_gid.items()))
                finally:
                    if self._last_unsent_posts and self._groups is not None:
                        seed = getattr(self._groups, "seed", None)
                        mark = getattr(seed, "mark_register", None) if seed is not None else None
                        if callable(mark):
                            for gid, pid in list(self._last_unsent_posts):
                                mark(gid, pid)
                            self._last_unsent_posts.clear()

    def clear_group_pending(self, group_id: str) -> None:
        """2.5：身份变化 / 隔离时立即清除该群在本连接上的认证与待确认注册，即使当前未连上也生效。"""
        self.group_accepted.pop(group_id, None)
        self._pending_group_auth.discard(group_id)
        for key in [k for k in self._pending_group_posts if k[0] == group_id]:
            self._pending_group_posts.pop(key, None)
        for key in [k for k in self._reserved_group_posts if k[0] == group_id]:
            self._reserved_group_posts.pop(key, None)     # 2.5 ⑩：整批预占但未发出的条目同步取消
        for key in [k for k in self._queued_group_posts if k[0] == group_id]:
            self._queued_group_posts.pop(key, None)       # 2.5 ⑩：积压的待补发声明同步作废

    async def group_unregister(self, group_id: str, post_ids: Optional[List[str]] = None) -> bool:
        """post_ids 为 None：释放整个群并取消该群的认证；否则只释放这些帖子。返回是否全部发送成功。"""
        if post_ids is None:
            self.clear_group_pending(group_id)
            return await self._group_send({"type": "group_unregister", "groups": [{"group_id": group_id}]})
        ids = list(post_ids)
        for pid in ids:
            self._pending_group_posts.pop((group_id, pid), None)   # 2.5：只作废这些帖子的待确认注册
            self._reserved_group_posts.pop((group_id, pid), None)  # 2.5 ⑩：预占未发的同步取消
            self._queued_group_posts.pop((group_id, pid), None)    # 2.5 ⑩：积压的待补发声明同步作废
        ok = True
        for i in range(0, len(ids), REGISTER_CHUNK * 5):
            if not await self._group_send({"type": "group_unregister",
                                           "groups": [{"group_id": group_id, "post_ids": ids[i:i + REGISTER_CHUNK * 5]}]}):
                ok = False
        return ok

    def status(self) -> Dict[str, Any]:
        return {
            "relay_url": self.relay_url,
            "connected": self.connected,
            "connected_since": self.connected_since,
            "accepted": len(self.accepted),
            "groups": len(self.group_accepted),
            "last_error": self.last_error,
            "reconnects": self.reconnects,
        }


class ProviderHub:
    """按 Relay 管理应答连接：有活跃分享或活跃群组才连，都没有就断开。"""

    def __init__(
        self,
        session_factory: Callable[[], Any],
        active_shares: Callable[[], Dict[str, List[ShareCreds]]],
        on_challenge: Callable[[Dict[str, Any]], Awaitable[Dict[str, Any]]],
        on_rejected: Callable[[str, str, str], None],   # 2.5：(relay_url, share_id, reason)
        logger: Any,
        *,
        session_for: Optional[Callable[[str], Awaitable[Any]]] = None,
    ):
        self._session_factory = session_factory
        self._session_for = session_for
        self._active_shares = active_shares
        self._on_challenge = on_challenge
        self._on_rejected = on_rejected
        self._log = logger
        self._groups: Any = None
        self.connections: Dict[str, RelayConnection] = {}
        self._lock = asyncio.Lock()
        self.closed = False

    def attach_groups(self, groups: Any) -> None:
        """挂上群组委托：reconcile 会同时考虑群组所在的 Relay，新连接会处理群帧。"""
        self._groups = groups
        for conn in self.connections.values():
            conn._groups = groups

    def _factory_for(self, relay: str) -> Callable[[], Any]:
        if self._session_for is not None:
            return lambda: self._session_for(relay)
        return self._session_factory

    def _wanted(self) -> Set[str]:
        wanted = set(self._active_shares())
        if self._groups is not None:
            try:
                wanted |= set(self._groups.group_relays())
            except Exception as exc:  # noqa: BLE001
                self._log.warning(f"[RapidUpload] 读取群组 Relay 失败: {exc}")
        return wanted

    async def reconcile(self) -> None:
        async with self._lock:
            # close() 之后（插件卸载中 / 已卸载）任何迟到的 reconcile 都不能再建连接，
            # 否则 RelayConnection 会在插件卸载后继续运行
            if self.closed:
                return
            wanted = self._wanted()
            for relay in wanted:
                if relay not in self.connections:
                    conn = RelayConnection(
                        relay, self._factory_for(relay),
                        lambda relay=relay: self._active_shares().get(relay, []),
                        self._on_challenge, self._on_rejected, self._log, self._groups,
                    )
                    self.connections[relay] = conn
                    conn.start()
            for relay in list(self.connections):
                if relay not in wanted:
                    conn = self.connections.pop(relay)
                    await conn.stop()
                    self._log.info(f"[RapidUpload] 没有活跃分享或群组，断开 Relay {relay}")

    async def reset(self) -> None:
        """设置里的 Relay 地址变了：断开全部连接，按新的可信判定重新建连。"""
        async with self._lock:
            conns = list(self.connections.values())
            self.connections.clear()
        await asyncio.gather(*(conn.stop() for conn in conns), return_exceptions=True)
        await self.reconcile()

    async def register(self, relay: str, shares: List[ShareCreds]) -> None:
        conn = None if self.closed else self.connections.get(relay)
        if conn is not None and conn.connected:
            await conn.register(shares)

    async def unregister(self, relay: str, share_ids: List[str]) -> None:
        conn = self.connections.get(relay)
        if conn is not None and conn.connected:
            await conn.unregister(share_ids)

    def connection(self, relay: str) -> Optional[RelayConnection]:
        conn = None if self.closed else self.connections.get(relay)
        return conn if conn is not None and conn.connected else None

    async def group_auth(self, relay: str, group_ids: List[str]) -> None:
        conn = self.connection(relay)
        if conn is not None:
            await conn.group_auth(group_ids)

    async def group_register(self, relay: str, entries: List[Tuple[str, List[Dict[str, Any]]]]) -> int:
        conn = self.connection(relay)
        if conn is None:
            return 0
        entries = [(gid, posts) for gid, posts in entries if gid in conn.group_accepted]
        return await conn.group_register(entries)

    def pop_unsent_group_posts(self, relay: str) -> Set[Tuple[str, str]]:
        """P1-R5：取出并清空指定 Relay 上因发送失败/取消而未发出的保种声明键集合。"""
        conn = self.connections.get(relay)
        if conn is None or not conn._last_unsent_posts:
            return set()
        unsent = set(conn._last_unsent_posts)
        conn._last_unsent_posts.clear()
        return unsent

    def clear_group_pending(self, relay: str, group_id: str) -> None:
        """2.5：清掉指定 Relay 连接上该群的待确认登记（不论当前是否 connected）。"""
        conn = self.connections.get(relay)
        if conn is not None:
            conn.clear_group_pending(group_id)

    async def group_unregister(self, relay: str, group_id: str, post_ids: Optional[List[str]] = None) -> bool:
        conn = self.connections.get(relay)
        if conn is not None:
            if post_ids is None:
                conn.clear_group_pending(group_id)
            if conn.connected:
                return await conn.group_unregister(group_id, post_ids)
        return True

    def group_online(self, relay: str, group_id: str) -> bool:
        conn = self.connection(relay)
        return bool(conn and group_id in conn.group_accepted)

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
