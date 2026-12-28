"""群主侧 Bot 的网络层：Telegram Bot API（单 Token 共享长轮询）、OneBot v11（单端点共享正向 WS + HTTP 兜底）、Webhook。

只管收发，不懂群组业务：指令解析 / 权限 / /bind / /save 在 rapid_group_bots.BotManager。

- Telegram：一个 (api_base, token) 只跑一个 getUpdates 协程，所有绑定该 Token 的群共享；update 原样交给 handler。
  · tg_offset 由 offset_load / offset_save 回调持久化，每批处理完落盘；
  · 启动时先用 timeout=0 抽干积压：积压里的 callback_query 无法判断时间，一律丢弃；
    任何时候 message.date 早于 now-120s 的都丢弃（M5：防旧指令 / 旧审批被重放）；
  · 409 Conflict（同 Token 另有轮询或设置了 webhook）/ 401 / 404 → 停止轮询并经 on_alert 告警，不自动重试。
- OneBot v11：一个 ws_url 一条正向 WebSocket，断线指数退避重连；发送优先走 WS，WS 不在线且配置了 http_url
  时走 HTTP（也支持只配 http_url 的单向播报）。发送一律 auto_escape，片名里的 CQ 码不会被执行。
- 自有 aiohttp 会话（trust_env=True 以便走系统代理访问 TG；不用 Relay 的受限会话——OneBot 常在 127.0.0.1）。
- 日志 / 告警里的 Token 一律打码。
"""

import asyncio
import itertools
import json
import time
from typing import Any, Awaitable, Callable, Dict, List, Optional, Set

import aiohttp

TG_API = "https://api.telegram.org"
TG_POLL_TIMEOUT = 25           # getUpdates 长轮询（设计要求 ≤ 30s）
TG_BATCH = 100
STALE_SECONDS = 120            # M5
BACKOFF_MIN, BACKOFF_MAX = 1.0, 60.0
SEND_TIMEOUT = 15
MAX_RETRY_AFTER = 10           # 429 时最多等这么久再重试一次
MAX_TEXT = 4000                # TG 单条上限 4096，留余量
MAX_HANDLERS = 8               # 同时处理的入站消息数（/save 要等远端回执，不能堵住轮询）
USER_AGENT = "DriveCat-RapidUpload-Bot/1"

TgHandler = Callable[["TelegramPoller", Dict[str, Any]], Awaitable[None]]
ObHandler = Callable[["OneBotLink", Dict[str, Any]], Awaitable[None]]
Alert = Callable[[str], None]


class BotApiError(Exception):
    def __init__(self, status: int, message: str, retry_after: Optional[float] = None):
        super().__init__(message)
        self.status = status
        self.message = message
        self.retry_after = retry_after


def clip(text: Any, limit: int = MAX_TEXT) -> str:
    text = str(text or "").replace("\x00", "")
    return text if len(text) <= limit else text[: limit - 1] + "…"


def redact(text: Any, *secrets: str) -> str:
    out = str(text)
    for s in secrets:
        if s:
            out = out.replace(s, "***")
    return out


class _Runner:
    """一个后台协程 + 若干入站处理任务的生命周期（start 幂等、stop 等待收尾）。"""

    def __init__(self, net: "BotNet"):
        self.net = net
        self.log = net.log
        self._task: Optional[asyncio.Task] = None
        self._handlers: Set[asyncio.Task] = set()
        self._sem = asyncio.Semaphore(MAX_HANDLERS)
        self.error = ""               # 最近一次错误（展示给群主）
        self.stopped = False          # 因不可恢复错误停下（409 / Token 无效）；restart() 才会再跑

    @property
    def running(self) -> bool:
        return self._task is not None and not self._task.done()

    def _loop(self) -> Optional[Awaitable[None]]:
        raise NotImplementedError

    def start(self) -> None:
        if self.running or self.stopped or self.net.closing:
            return
        coro = self._loop()
        if coro is not None:
            self._task = asyncio.get_running_loop().create_task(coro)

    def restart(self) -> None:
        self.stopped = False
        self.error = ""
        self.start()

    MAX_QUEUED = 64                # 2.15：排队 + 执行中的入站消息上限（背压：超出即丢弃并告警）
    HANDLER_TIMEOUT = 60           # 2.15：单条入站消息最长处理时间（秒），防止卡住并发名额

    def _dispatch(self, coro: Awaitable[None]) -> Optional[asyncio.Task]:
        """有界派发：返回处理任务；队列已满时丢弃这条消息（关闭协程、记告警）并返回 None。"""
        if len(self._handlers) >= self.MAX_QUEUED:
            close = getattr(coro, "close", None)
            if close is not None:
                close()
            self.log.warning(f"[RapidUpload] Bot 待处理消息超过 {self.MAX_QUEUED} 条，已丢弃新消息")
            return None

        async def run() -> bool:
            """2.15 ⑮：只有处理函数在 HANDLER_TIMEOUT 内正常、无异常地完成才返回 True（可确认）；
            任何 TimeoutError（处理函数内部超时或外层 HANDLER_TIMEOUT 放弃）与任何未捕获异常一律返回 False——
            未完成，调用方不得加入 _done_ids、不得推进 tg_offset，下次重拉重新执行。"""
            async with self._sem:
                try:
                    await asyncio.wait_for(coro, self.HANDLER_TIMEOUT)
                except asyncio.CancelledError:
                    raise
                except asyncio.TimeoutError:
                    self.log.warning("[RapidUpload] Bot 处理消息超时（TimeoutError），未完成，不确认，稍后重试")
                    return False
                except Exception as exc:  # noqa: BLE001 - 单条消息出错不能影响收发
                    self.log.warning(f"[RapidUpload] Bot 处理消息失败（未完成，不确认，稍后重试）: "
                                     f"{type(exc).__name__}: {self._redact(exc)}")
                    return False
                return True
        task = asyncio.get_running_loop().create_task(run())
        self._handlers.add(task)
        task.add_done_callback(self._handlers.discard)
        return task

    def _redact(self, text: Any) -> str:
        return str(text)

    async def stop(self) -> None:
        tasks = [t for t in (self._task, *self._handlers) if t is not None and not t.done()]
        for t in tasks:
            t.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
        self._task = None
        self._handlers.clear()


class TelegramPoller(_Runner):
    def __init__(self, net: "BotNet", token: str, api_base: str, *, handler: TgHandler,
                 offset_load: Callable[[], int], offset_save: Callable[[int], None], on_alert: Alert):
        super().__init__(net)
        self.token = token
        self.api_base = (api_base or TG_API).rstrip("/")
        self.handlers: Dict[str, TgHandler] = {"default": handler}
        self.alerts: Dict[str, Alert] = {"default": on_alert}
        self.offset_load = offset_load
        self.offset_save = offset_save
        self._done_ids: set = set()  # 2.15 ⑦：已处理完但暂未确认（前面有未完成条目）的 update_id，重拉时跳过防重放
        self.me: Dict[str, Any] = {}  # getMe（username 用于识别 @Bot 和 /cmd@BotName）

    @property
    def handler(self) -> TgHandler:
        return self.handlers.get("default") or next(iter(self.handlers.values()))

    @handler.setter
    def handler(self, value: TgHandler) -> None:
        self.handlers["default"] = value

    @property
    def on_alert(self) -> Alert:
        return self.alerts.get("default") or next(iter(self.alerts.values()))

    @on_alert.setter
    def on_alert(self, value: Alert) -> None:
        self.alerts["default"] = value

    async def _handle_update(self, update: Dict[str, Any]) -> None:
        for fn in list(self.handlers.values()):
            await fn(self, update)

    def __repr__(self) -> str:
        return f"TelegramPoller({self.api_base}, token=***)"

    def _redact(self, text: Any) -> str:
        return redact(text, self.token)

    async def call(self, method: str, payload: Optional[Dict[str, Any]] = None,
                   timeout: float = SEND_TIMEOUT) -> Any:
        url = f"{self.api_base}/bot{self.token}/{method}"
        try:
            # 2.17：显式禁止重定向（Token 在路径里，绝不能被 3xx 带到别的地址）；3xx 按失败处理
            async with self.net.session().post(url, json=payload or {}, allow_redirects=False,
                                               timeout=aiohttp.ClientTimeout(total=timeout)) as resp:
                status = resp.status
                try:
                    data = await resp.json(content_type=None)
                except (ValueError, aiohttp.ContentTypeError):
                    data = None
        except asyncio.TimeoutError:
            raise BotApiError(0, "连接 Telegram 超时") from None
        except aiohttp.ClientError as exc:
            raise BotApiError(0, f"连接 Telegram 失败：{self._redact(exc)}") from None
        if isinstance(data, dict) and data.get("ok") is True:
            return data.get("result")
        if isinstance(data, dict):
            params = data.get("parameters") if isinstance(data.get("parameters"), dict) else {}
            retry = params.get("retry_after")
            code = data.get("error_code")
            raise BotApiError(code if isinstance(code, int) else status,
                              self._redact(data.get("description") or f"HTTP {status}"),
                              float(retry) if isinstance(retry, (int, float)) else None)
        raise BotApiError(status, f"Telegram 返回 HTTP {status}")

    async def _call_retry(self, method: str, payload: Dict[str, Any]) -> Any:
        try:
            return await self.call(method, payload)
        except BotApiError as exc:
            if exc.status != 429 or exc.retry_after is None or exc.retry_after > MAX_RETRY_AFTER:
                raise
            await asyncio.sleep(max(exc.retry_after, 0))
            return await self.call(method, payload)

    async def send_message(self, chat_id: Any, text: str, *, buttons: Optional[List[List[Dict[str, str]]]] = None,
                           reply_to: Optional[int] = None) -> Any:
        """纯文本发送（不用 parse_mode：片名 / 标签原样显示，无需转义也不会注入格式）。"""
        payload: Dict[str, Any] = {"chat_id": chat_id, "text": clip(text), "disable_web_page_preview": True}
        if buttons:
            payload["reply_markup"] = {"inline_keyboard": buttons}
        if isinstance(reply_to, int):
            payload["reply_to_message_id"] = reply_to
            payload["allow_sending_without_reply"] = True
        return await self._call_retry("sendMessage", payload)

    async def answer_callback(self, callback_id: str, text: str = "", *, alert: bool = False) -> None:
        try:
            await self.call("answerCallbackQuery",
                            {"callback_query_id": callback_id, "text": clip(text, 190), "show_alert": alert})
        except BotApiError as exc:              # 回调过期（>15 分钟）等：不影响主流程
            self.log.info(f"[RapidUpload] TG 回调应答失败: {exc.message}")

    @staticmethod
    def _fresh(update: Dict[str, Any], now: float, draining: bool) -> bool:
        msg = update.get("message")
        if isinstance(msg, dict):
            date = msg.get("date")
            return isinstance(date, int) and date >= now - STALE_SECONDS
        if isinstance(update.get("callback_query"), dict):
            return not draining                 # 回调没有自己的时间戳：积压里的一律丢弃
        return False

    def _halt(self, message: str) -> None:
        self.stopped = True
        self.error = message
        self.log.warning(f"[RapidUpload] TG Bot 已停止轮询：{message}")
        for cb in list(self.alerts.values()):
            try:
                cb(message)
            except Exception as exc:  # noqa: BLE001
                self.log.warning(f"[RapidUpload] 写入 Bot 告警失败: {type(exc).__name__}: {exc}")

    async def _wait_capacity(self) -> int:
        """2.15：返回当前可派发名额；队列已满时先等至少一条处理任务结束再拉取（绝不拉回放不进队列的 update）。"""
        while True:
            avail = self.MAX_QUEUED - len(self._handlers)
            if avail > 0:
                return avail
            pending = [t for t in self._handlers if not t.done()]
            if pending:
                await asyncio.wait(pending, return_when=asyncio.FIRST_COMPLETED)
            await asyncio.sleep(0)                  # 让 done_callback 把已结束的任务移出 _handlers

    def _settle_timeout(self, count: int) -> float:
        """2.15：等待一批处理任务收尾的上限（秒）。信号量限并发 MAX_HANDLERS：最坏需要 ceil(count / MAX_HANDLERS) 轮，
        每轮单条任务自身最多 HANDLER_TIMEOUT 秒；另留 5 秒余量。测试可覆盖此方法缩短等待。"""
        rounds = -(-max(count, 1) // MAX_HANDLERS)
        return self.HANDLER_TIMEOUT * rounds + 5

    async def _settle(self, tasks: List[asyncio.Task]) -> None:
        """2.15：等本批派发的任务全部结束；超过上限仍未结束（含排队等信号量）的一律取消并等其收尾——
        未完成的 update 不确认，下次从它开始重拉重新执行，绝不在未完成时越过它确认。"""
        if not tasks:
            return
        _, pending = await asyncio.wait(tasks, timeout=self._settle_timeout(len(tasks)))
        for task in pending:
            task.cancel()
        if pending:
            await asyncio.gather(*pending, return_exceptions=True)

    @staticmethod
    def _update_id(update: Dict[str, Any]) -> Optional[int]:
        uid = update.get("update_id")
        return uid if isinstance(uid, int) and not isinstance(uid, bool) else None

    @staticmethod
    def _completed(task: asyncio.Task) -> bool:
        """2.15 ⑮：只有明确成功完成（run() 返回 True）才算完成；超时 / 异常（run() 返回 False）、被取消、
        未结束都不算。exception() 检查只为保证读取 result() 本身绝不抛出。"""
        return task.done() and not task.cancelled() and task.exception() is None and task.result() is True

    async def _poll(self) -> None:
        offset = self.offset_load()
        offset = offset if isinstance(offset, int) and not isinstance(offset, bool) and offset > 0 else 0
        backoff = BACKOFF_MIN
        draining = True
        while True:
            if not self.me:
                try:
                    me = await self.call("getMe")
                    self.me = me if isinstance(me, dict) else {}
                except BotApiError as exc:
                    if exc.status in (401, 404):
                        return self._halt("Bot Token 无效（Telegram 返回 401/404），请检查后重新启用")
            # 2.15：按剩余队列容量动态限流，拉回来的每条 update 都一定放得进队列
            limit = min(TG_BATCH, await self._wait_capacity())
            wait = 0 if draining else TG_POLL_TIMEOUT
            payload: Dict[str, Any] = {"timeout": wait, "limit": limit,
                                       "allowed_updates": ["message", "callback_query"]}
            if offset:
                payload["offset"] = offset
            try:
                updates = await self.call("getUpdates", payload, timeout=wait + 10)
            except BotApiError as exc:
                if exc.status == 409:
                    return self._halt("同一个 Bot Token 正在别处轮询或设置了 Webhook（409 Conflict），"
                                      "请停掉另一处后在群设置里重新启用 Bot")
                if exc.status in (401, 404):
                    return self._halt("Bot Token 无效（Telegram 返回 401/404），请检查后重新启用")
                self.error = exc.message
                await asyncio.sleep(exc.retry_after if exc.retry_after else backoff)
                backoff = min(backoff * 2, BACKOFF_MAX)
                continue
            backoff = BACKOFF_MIN
            self.error = ""
            updates = [u for u in updates if isinstance(u, dict)] if isinstance(updates, list) else []
            now = self.net.clock()
            # 每条 update 的处理状态：True = 无需处理（过期 / 非指令，视为已完成）；Task = 处理任务；None = 未派发
            states: List[Any] = []
            blocked = False
            for update in updates:
                if blocked:
                    states.append(None)             # 前面已有未派发条目：后续不派发，下次重拉时按序执行
                elif self._update_id(update) in self._done_ids:
                    states.append(True)             # 2.15 ⑦：上一轮已处理完、只是尚未确认：跳过，绝不重放
                elif not self._fresh(update, now, draining):
                    states.append(True)
                else:
                    task = self._dispatch(self._handle_update(update))
                    blocked = task is None
                    states.append(task)
            await self._settle([s for s in states if isinstance(s, asyncio.Task)])
            # 2.15 ⑦：记下本批真正处理完的 update_id；若因前面有未完成条目暂不确认，下次重拉时跳过、绝不重放
            for update, state in zip(updates, states):
                uid = self._update_id(update)
                if uid is not None and isinstance(state, asyncio.Task) and self._completed(state):
                    self._done_ids.add(uid)
            # 2.15：只确认从批首起连续已完成的前缀（遇到未派发 / 被取消 / 未完成的条目即止步）
            acked, complete = offset, True
            for update, state in zip(updates, states):
                if state is None or (isinstance(state, asyncio.Task) and not self._completed(state)):
                    complete = False
                    break
                uid = update.get("update_id")
                if isinstance(uid, int) and not isinstance(uid, bool) and uid + 1 > acked:
                    acked = uid + 1
            if acked != offset:
                offset = acked
                try:
                    self.offset_save(offset)        # 只落盘已处理完的前缀：重启后不重放、也不丢未处理的指令
                except Exception as exc:  # noqa: BLE001
                    self.log.warning(f"[RapidUpload] 保存 tg_offset 失败: {type(exc).__name__}: {exc}")
            self._done_ids = {i for i in self._done_ids if i >= offset}  # 2.15 ⑦：已确认的不必再记
            if draining and complete and len(updates) < limit:
                draining = False

    def _loop(self) -> Optional[Awaitable[None]]:
        return self._poll()


class OneBotLink(_Runner):
    def __init__(self, net: "BotNet", *, ws_url: str = "", http_url: str = "", access_token: str = "",
                 handler: Optional[ObHandler] = None, on_alert: Optional[Alert] = None):
        super().__init__(net)
        self.ws_url = ws_url.strip()
        self.http_url = http_url.strip().rstrip("/")
        self.access_token = access_token
        self.handler = handler
        self.on_alert = on_alert
        self.self_id: Optional[int] = None
        self._ws: Optional[aiohttp.ClientWebSocketResponse] = None
        self._pending: Dict[str, asyncio.Future] = {}
        self._seq = itertools.count(1)

    def __repr__(self) -> str:
        return f"OneBotLink(ws={self.ws_url or '-'}, http={self.http_url or '-'})"

    def same(self, ws_url: str, http_url: str, access_token: str) -> bool:
        return (self.ws_url, self.http_url, self.access_token) == (
            ws_url.strip(), http_url.strip().rstrip("/"), access_token)

    def _redact(self, text: Any) -> str:
        return redact(text, self.access_token)

    @property
    def online(self) -> bool:
        return self._ws is not None and not self._ws.closed

    def _headers(self) -> Dict[str, str]:
        return {"Authorization": f"Bearer {self.access_token}"} if self.access_token else {}

    def _loop(self) -> Optional[Awaitable[None]]:
        return self._connect_forever() if self.ws_url else None   # 只配 HTTP：单向播报，不收消息

    async def _connect_forever(self) -> None:
        backoff = BACKOFF_MIN
        while True:
            try:
                async with self.net.session().ws_connect(self.ws_url, headers=self._headers(),
                                                         heartbeat=30, max_msg_size=4 * 1024 * 1024) as ws:
                    self._ws = ws
                    self.error = ""
                    backoff = BACKOFF_MIN
                    async for msg in ws:
                        if msg.type == aiohttp.WSMsgType.TEXT:
                            self._on_text(msg.data)
                        elif msg.type in (aiohttp.WSMsgType.CLOSED, aiohttp.WSMsgType.ERROR):
                            break
                    self.error = "OneBot 连接已断开，正在重连"
            except aiohttp.WSServerHandshakeError as exc:
                if exc.status in (401, 403):
                    self.stopped = True
                    self.error = "OneBot access_token 不对（握手返回 401/403），请检查后重新启用"
                    if self.on_alert:
                        self.on_alert(self.error)
                    return
                self.error = f"OneBot 握手失败（HTTP {exc.status}）"
            except (aiohttp.ClientError, asyncio.TimeoutError, OSError) as exc:
                self.error = f"连接 OneBot 失败：{self._redact(exc) or type(exc).__name__}"
            finally:
                self._ws = None
                for fut in self._pending.values():
                    if not fut.done():
                        fut.set_exception(BotApiError(0, "OneBot 连接断开"))
                self._pending.clear()
            await asyncio.sleep(backoff)
            backoff = min(backoff * 2, BACKOFF_MAX)

    def _on_text(self, raw: str) -> None:
        try:
            data = json.loads(raw)
        except ValueError:
            return
        if not isinstance(data, dict):
            return
        echo = data.get("echo")
        if isinstance(echo, str) and echo in self._pending:
            fut = self._pending.pop(echo)
            if not fut.done():
                fut.set_result(data)
            return
        if isinstance(data.get("self_id"), int):
            self.self_id = data["self_id"]
        if data.get("post_type") != "message" or self.handler is None:
            return
        ts = data.get("time")
        if not isinstance(ts, int) or ts < self.net.clock() - STALE_SECONDS:
            return                                  # M5：重连后补推的旧消息不执行
        # 处理方可能经同一条 WS 发消息并等回包：必须另起任务，不能在读循环里 await
        self._dispatch(self.handler(self, data))

    @staticmethod
    def _result(data: Any) -> Any:
        if not isinstance(data, dict):
            raise BotApiError(0, "OneBot 返回格式不对")
        if data.get("status") in ("ok", "async") or data.get("retcode") in (0, 1):
            return data.get("data")
        retcode = data.get("retcode")
        raise BotApiError(retcode if isinstance(retcode, int) else 0,
                          str(data.get("wording") or data.get("message") or f"OneBot retcode={retcode}"))

    async def call(self, action: str, params: Dict[str, Any]) -> Any:
        ws = self._ws
        if ws is not None and not ws.closed:
            echo = f"dc115-{next(self._seq)}"
            fut = asyncio.get_running_loop().create_future()
            self._pending[echo] = fut
            try:
                await ws.send_str(json.dumps({"action": action, "params": params, "echo": echo},
                                             ensure_ascii=False))
                return self._result(await asyncio.wait_for(fut, SEND_TIMEOUT))
            except asyncio.TimeoutError:
                raise BotApiError(0, "OneBot 响应超时") from None
            finally:
                self._pending.pop(echo, None)
        if not self.http_url:
            raise BotApiError(0, self.error or "OneBot 未连接")
        try:
            # 2.17：显式禁止重定向（Authorization 头里有 access_token）；3xx 一律按失败处理
            async with self.net.session().post(f"{self.http_url}/{action}", json=params, headers=self._headers(),
                                               allow_redirects=False,
                                               timeout=aiohttp.ClientTimeout(total=SEND_TIMEOUT)) as resp:
                if resp.status >= 300:
                    raise BotApiError(resp.status, f"OneBot HTTP 返回 {resp.status}")
                return self._result(await resp.json(content_type=None))
        except asyncio.TimeoutError:
            raise BotApiError(0, "OneBot HTTP 超时") from None
        except (aiohttp.ClientError, ValueError) as exc:
            raise BotApiError(0, f"OneBot HTTP 失败：{self._redact(exc)}") from None

    async def send_group(self, group_id: int, text: str) -> Any:
        return await self.call("send_group_msg", {"group_id": group_id, "message": clip(text), "auto_escape": True})

    async def send_private(self, user_id: int, text: str) -> Any:
        return await self.call("send_private_msg", {"user_id": user_id, "message": clip(text), "auto_escape": True})


class BotNet:
    """所有 Bot 连接的注册表：同一 Token / 同一 OneBot 端点全插件只有一份。"""

    def __init__(self, log: Any, clock: Callable[[], float] = time.time):
        self.log = log
        self.clock = clock
        self.closing = False
        self.telegram: Dict[str, TelegramPoller] = {}
        self.onebot: Dict[str, OneBotLink] = {}
        self._session: Optional[aiohttp.ClientSession] = None

    def session(self) -> aiohttp.ClientSession:
        """Bot 自有会话（trust_env=True 以便走系统代理访问 TG；OneBot 常在 127.0.0.1，不用 Relay 受限会话）。

        2.17：挂 no_redirect_trace()——HTTP 请求与 OneBot WS 握手在跟随任何 3xx 之前即中止，
        Token / access_token 绝不会被带到重定向后的地址（aiohttp 的 ws_connect 没有 allow_redirects 参数）。"""
        if self._session is None or self._session.closed:
            from rapid_relay import no_redirect_trace     # 与 Relay 连接共用同一套拒绝重定向实现
            self._session = aiohttp.ClientSession(headers={"User-Agent": USER_AGENT}, trust_env=True,
                                                  trace_configs=[no_redirect_trace()])
        return self._session

    @staticmethod
    def tg_key(token: str, api_base: str = "") -> str:
        """2.15：轮询器只按 Token 去重（同一 Token 只能有一个 getUpdates，否则 Telegram 返回 409）。
        api_base 参数仅为兼容旧调用保留，不参与键。"""
        return f"tg|{token}"

    @staticmethod
    def _base(api_base: str) -> str:
        return (api_base or TG_API).rstrip("/")

    def tg_conflict(self, token: str, api_base: str, *, ignore_owner: Optional[str] = None) -> bool:
        """同一 Token 已有其他订阅者在不同的 API 地址上轮询 → 冲突（调用方应拒绝配置）。"""
        poller = self.telegram.get(self.tg_key(token))
        if poller is None or poller.api_base == self._base(api_base):
            return False
        if ignore_owner is not None:
            return any(owner != ignore_owner for owner in poller.handlers)
        return True

    def tg(self, token: str, api_base: str, **kw: Any) -> TelegramPoller:
        key = self.tg_key(token)
        poller = self.telegram.get(key)
        if poller is not None and poller.api_base != self._base(api_base):
            raise BotApiError(409, "同一个 Bot Token 已在别处用不同的 TG API 地址运行，请统一 API 地址")
        if poller is None:
            poller = self.telegram[key] = TelegramPoller(self, token, api_base, **kw)
        return poller

    def tg_subscribe(self, owner: str, token: str, api_base: str, *, handler: TgHandler,
                     offset_load: Callable[[], int], offset_save: Callable[[int], None],
                     on_alert: Alert) -> TelegramPoller:
        """按订阅者标识共享同一 Token 的 TelegramPoller，群 Bot 与个人渠道共用 Token 不触发 409。"""
        key = self.tg_key(token)
        poller = self.telegram.get(key)
        if poller is not None and poller.api_base != self._base(api_base):
            raise BotApiError(409, "同一个 Bot Token 已在别处用不同的 TG API 地址运行，请统一 API 地址")
        if poller is None:
            poller = self.telegram[key] = TelegramPoller(
                self, token, api_base, handler=handler,
                offset_load=offset_load, offset_save=offset_save, on_alert=on_alert,
            )
            poller.handlers.pop("default", None)
            poller.alerts.pop("default", None)
        poller.handlers[owner] = handler
        poller.alerts[owner] = on_alert
        return poller

    async def tg_unsubscribe(self, owner: str, key: str) -> None:
        poller = self.telegram.get(key)
        if poller is None:
            return
        poller.handlers.pop(owner, None)
        poller.alerts.pop(owner, None)
        if not poller.handlers:
            await self.release_tg(key)

    async def ob(self, *, ws_url: str = "", http_url: str = "", access_token: str = "", **kw: Any) -> OneBotLink:
        key = (ws_url or http_url).strip()
        link = self.onebot.get(key)
        if link is not None and not link.same(ws_url, http_url, access_token):
            await self.release_ob(key)              # 端点参数变了：换一条连接
            link = None
        if link is None:
            link = self.onebot[key] = OneBotLink(self, ws_url=ws_url, http_url=http_url,
                                                 access_token=access_token, **kw)
        return link

    async def release_tg(self, key: str) -> None:
        poller = self.telegram.pop(key, None)
        if poller is not None:
            await poller.stop()

    async def release_ob(self, key: str) -> None:
        link = self.onebot.pop(key, None)
        if link is not None:
            await link.stop()

    async def post_webhook(self, url: str, payload: Dict[str, Any], headers: Optional[Dict[str, str]] = None) -> None:
        try:
            # 2.17：显式禁止重定向（Webhook URL 的 query 里可能带 token）；3xx 一律按失败处理
            async with self.session().post(url, json=payload, headers=headers or {}, allow_redirects=False,
                                           timeout=aiohttp.ClientTimeout(total=SEND_TIMEOUT)) as resp:
                if resp.status >= 300:
                    raise BotApiError(resp.status, f"Webhook 返回 HTTP {resp.status}")
        except asyncio.TimeoutError:
            raise BotApiError(0, "Webhook 超时") from None
        except aiohttp.ClientError as exc:
            raise BotApiError(0, f"Webhook 失败：{type(exc).__name__}") from None

    async def close(self) -> None:
        """on_unload：先取消全部轮询 / 连接 / 处理任务并等它们收尾，最后再关 aiohttp 会话。"""
        self.closing = True
        runners: List[_Runner] = [*self.telegram.values(), *self.onebot.values()]
        self.telegram.clear()
        self.onebot.clear()
        await asyncio.gather(*(r.stop() for r in runners), return_exceptions=True)
        if self._session is not None and not self._session.closed:
            await self._session.close()
        self._session = None
