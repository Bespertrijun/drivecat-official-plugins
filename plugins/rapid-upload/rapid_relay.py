"""Relay HTTP 客户端（PROTOCOL.md §4）。

- 设置里配置的 Relay 走普通会话；链接里给出的其他 Relay 走带 GuardedResolver 的会话（防 SSRF）。
- 所有请求不跟随重定向，响应体限长（读到 EOF，累计超过上限即中止；不能只 read(n) 一次——
  aiohttp 的 StreamReader.read(n) 有数据就返回，多段到达的响应会被截断）。
- 错误统一抛 RelayError(status, code, message)；网络错误 status=0, code="network"。
- 不记录 auth_token / owner_secret / mac 等敏感头与字段。
"""

import asyncio
import json
from typing import Any, Dict, Optional, Tuple
from urllib.parse import quote

import aiohttp

from rapid_netguard import GuardedResolver, check_relay_url, same_origin

USER_AGENT = "DriveCat-RapidUpload/1"
MAX_RESPONSE_BYTES = 4 * 1024 * 1024
READ_CHUNK_BYTES = 64 * 1024
DEFAULT_TIMEOUT = 20
CHALLENGE_TIMEOUT = 40   # Relay 最多等 A 28 秒


class RelayError(Exception):
    def __init__(self, status: int, code: str, message: str = ""):
        super().__init__(f"{status} {code} {message}".strip())
        self.status = status
        self.code = code
        self.message = message


RELAY_ERROR_TEXT = {
    "share_not_found": "分享不存在、已撤销或已过期",
    "invalid_auth_token": "提取码错误或链接不完整",
    "too_many_attempts": "提取码尝试次数过多，请一小时后再试",
    "rate_limited": "请求过于频繁，被 Relay 限流，请稍后再试",
    "share_offline": "分享方当前不在线",
    "provider_busy": "分享方繁忙",
    "share_limit_exceeded": "分享方的校验配额已用尽，请稍后再试",
    "challenge_rejected": "分享方拒绝了校验请求（可能是两端时钟相差超过 5 分钟）",
    "item_not_found": "分享方找不到该文件",
    "invalid_range": "校验区间不被分享方接受",
    "provider_error": "分享方处理校验时出错",
    "challenge_timeout": "等待分享方应答超时",
    "invalid_request": "请求格式不对",
    "too_large": "清单过大",
    "network": "无法连接 Relay",
    "bad_response": "Relay 响应格式不对",
}


def describe_relay_error(err: RelayError) -> str:
    text = RELAY_ERROR_TEXT.get(err.code) or f"Relay 返回错误 {err.status} {err.code}"
    if err.code in ("network", "bad_response") and err.message:
        return f"{text}：{err.message}"
    return text


class _TooLarge(Exception):
    pass


async def read_body_limited(resp: aiohttp.ClientResponse, limit: int) -> bytes:
    """读完整个响应体（直到 EOF），累计超过 limit 字节立即中止（抛 _TooLarge）。"""
    length = resp.content_length
    if length is not None and length > limit:
        raise _TooLarge()
    buf = bytearray()
    async for chunk in resp.content.iter_chunked(READ_CHUNK_BYTES):
        buf += chunk
        if len(buf) > limit:
            raise _TooLarge()
    return bytes(buf)


class RedirectBlocked(aiohttp.ClientError):
    """Relay 返回了 3xx 重定向：一律拒绝跟随（P0-05 B）。

    aiohttp 3.14 的 ws_connect 没有 allow_redirects / max_redirects 参数，握手内部调用 request() 时用默认的
    allow_redirects=True（最多 10 跳），握手成功后插件会立即发送分享 / 群凭证，所以必须在跟随之前中止。
    """


async def _refuse_redirect(session: aiohttp.ClientSession, ctx: Any,
                           params: aiohttp.TraceRequestRedirectParams) -> None:
    # on_request_redirect 在追加 history、真正跟随之前触发；这里抛异常即中止整个请求。
    # 只记状态码，不记 Location（可能带敏感参数）。
    raise RedirectBlocked(f"Relay 返回重定向 {params.response.status}，已拒绝跟随")


def no_redirect_trace() -> aiohttp.TraceConfig:
    """会话级防护：任何请求（含 WS 握手）一旦要跟随重定向就抛 RedirectBlocked。
    普通 HTTP 请求本来就传 allow_redirects=False，不会触发该回调，行为不变。"""
    trace = aiohttp.TraceConfig()
    trace.on_request_redirect.append(_refuse_redirect)
    trace.freeze()
    return trace


class RelaySessions:
    """两个 aiohttp 会话：可信（设置中的 Relay）与受限（链接给出的其他 Relay）。
    两个会话都挂 no_redirect_trace()：WS 握手也绝不跟随重定向。"""

    def __init__(self):
        self._trusted: Optional[aiohttp.ClientSession] = None
        self._guarded: Optional[aiohttp.ClientSession] = None

    def get(self, trusted: bool) -> aiohttp.ClientSession:
        if trusted:
            if self._trusted is None or self._trusted.closed:
                self._trusted = aiohttp.ClientSession(
                    headers={"User-Agent": USER_AGENT}, trust_env=False,
                    trace_configs=[no_redirect_trace()],
                )
            return self._trusted
        if self._guarded is None or self._guarded.closed:
            connector = aiohttp.TCPConnector(resolver=GuardedResolver(), use_dns_cache=False)
            self._guarded = aiohttp.ClientSession(
                connector=connector, headers={"User-Agent": USER_AGENT}, trust_env=False,
                trace_configs=[no_redirect_trace()],
            )
        return self._guarded

    async def close(self) -> None:
        for session in (self._trusted, self._guarded):
            if session is not None and not session.closed:
                await session.close()
        self._trusted = self._guarded = None


async def session_for(sessions: "RelaySessions", relay: str, configured: str) -> aiohttp.ClientSession:
    """按当前设置实时选择会话：与设置中的 Relay 同源 → 可信会话；否则校验 https + 全部解析为公网地址
    （不通过抛 RelayAddressError）后用受限会话（GuardedResolver 在连接时再校验一次，防 DNS 重绑定）。"""
    if configured and same_origin(relay, configured):
        return sessions.get(True)
    await check_relay_url(relay, configured)
    return sessions.get(False)


class RelayClient:
    def __init__(self, session: aiohttp.ClientSession, base_url: str):
        self._session = session
        self.base_url = base_url.rstrip("/")

    async def _request(self, method: str, path: str, *, body: Optional[Dict[str, Any]] = None,
                       headers: Optional[Dict[str, str]] = None,
                       timeout: float = DEFAULT_TIMEOUT) -> Tuple[int, Any]:
        url = self.base_url + path
        hdrs = {"Accept": "application/json"}
        if headers:
            hdrs.update(headers)
        try:
            async with self._session.request(
                method, url, json=body, headers=hdrs, allow_redirects=False,
                timeout=aiohttp.ClientTimeout(total=timeout),
            ) as resp:
                status = resp.status
                raw = await read_body_limited(resp, MAX_RESPONSE_BYTES)
        except _TooLarge:
            # 退出 async with 时连接被直接关闭，不会把剩余数据读完
            raise RelayError(status, "bad_response", "响应过大") from None
        except (aiohttp.ClientError, asyncio.TimeoutError, OSError) as exc:
            raise RelayError(0, "network", str(exc) or type(exc).__name__) from None
        data: Any = None
        if raw:
            try:
                data = json.loads(raw.decode("utf-8"))
            except (UnicodeDecodeError, ValueError):
                data = None
        if status >= 300:
            code = data.get("error") if isinstance(data, dict) else None
            message = data.get("message", "") if isinstance(data, dict) else ""
            raise RelayError(status, str(code or f"http_{status}"), str(message or ""))
        return status, data

    @staticmethod
    def _require_dict(data: Any) -> Dict[str, Any]:
        if not isinstance(data, dict):
            raise RelayError(200, "bad_response", "不是 JSON 对象")
        return data

    async def create_share(self, encrypted_manifest: str, auth_token: str, ttl_seconds: int,
                           has_pwd: bool) -> Dict[str, Any]:
        _, data = await self._request("POST", "/v1/shares", body={
            "encrypted_manifest": encrypted_manifest,
            "auth_token": auth_token,
            "ttl_seconds": ttl_seconds,
            "has_pwd": has_pwd,
        }, timeout=60)
        data = self._require_dict(data)
        share_id = data.get("share_id")
        owner_secret = data.get("owner_secret")
        if not isinstance(share_id, str) or not isinstance(owner_secret, str) or not owner_secret:
            raise RelayError(201, "bad_response", "缺少 share_id / owner_secret")
        return data

    async def delete_share(self, share_id: str, owner_secret: str) -> None:
        await self._request("DELETE", f"/v1/shares/{quote(share_id, safe='')}",
                            headers={"X-Owner-Secret": owner_secret})

    async def health(self) -> bool:
        _, data = await self._request("GET", "/healthz", timeout=10)
        return isinstance(data, dict) and data.get("status") == "ok"

    async def meta(self, share_id: str) -> Dict[str, Any]:
        _, data = await self._request("GET", f"/v1/shares/{share_id}/meta")
        return self._require_dict(data)

    async def fetch_manifest(self, share_id: str, auth_token: str) -> Dict[str, Any]:
        _, data = await self._request("GET", f"/v1/shares/{share_id}",
                                      headers={"X-Auth-Token": auth_token}, timeout=60)
        data = self._require_dict(data)
        if not isinstance(data.get("encrypted_manifest"), str):
            raise RelayError(200, "bad_response", "缺少 encrypted_manifest")
        return data

    async def challenge(self, share_id: str, auth_token: str, item_id: str, start: int, end: int,
                        ts: int, mac: str) -> str:
        _, data = await self._request(
            "POST", f"/v1/shares/{share_id}/challenge",
            body={"item_id": item_id, "start": start, "end": end, "ts": ts, "mac": mac},
            headers={"X-Auth-Token": auth_token}, timeout=CHALLENGE_TIMEOUT,
        )
        data = self._require_dict(data)
        sha1 = data.get("sha1")
        if not isinstance(sha1, str) or len(sha1) != 40:
            raise RelayError(200, "bad_response", "sha1 格式不对")
        try:
            int(sha1, 16)
        except ValueError:
            raise RelayError(200, "bad_response", "sha1 格式不对") from None
        return sha1.lower()
