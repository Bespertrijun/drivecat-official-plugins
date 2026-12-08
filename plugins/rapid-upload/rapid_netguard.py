"""Relay 地址安全（PROTOCOL.md §1.1，防 SSRF）。

接收方是服务端程序，链接里的 Relay 地址由不可信的链接提供者决定：

1. 与设置里配置的 Relay（scheme + host + port）相同的直接使用；
2. 否则必须是 https，且主机名解析出的**所有** IP 都是公网地址；
3. 预览中展示将要连接的 Relay 主机名（由调用方负责）。

除了请求前检查，不可信 Relay 的请求还走 `GuardedResolver`：连接时再校验一次解析结果，
防止 DNS 重绑定（检查时解析到公网、连接时解析到内网）。请求一律不跟随重定向。
"""

import asyncio
import ipaddress
import socket
from typing import List, Optional, Tuple
from urllib.parse import urlsplit

import aiohttp
from aiohttp.abc import AbstractResolver


class RelayAddressError(ValueError):
    """Relay 地址不被允许。"""


_DEFAULT_PORTS = {"http": 80, "https": 443}


def origin_key(url: str) -> Optional[Tuple[str, str, int]]:
    """(scheme, host 小写, port)；不是 http(s) 绝对地址返回 None。"""
    try:
        parts = urlsplit((url or "").strip())
        scheme = parts.scheme.lower()
        if scheme not in _DEFAULT_PORTS or not parts.hostname:
            return None
        port = parts.port or _DEFAULT_PORTS[scheme]
    except ValueError:
        return None
    return scheme, parts.hostname.lower(), port


def normalize_relay_url(url: str) -> str:
    """规范为 origin（scheme://host[:port]，无路径）；不合法抛 RelayAddressError。"""
    text = (url or "").strip().rstrip("/")
    try:
        parts = urlsplit(text)
        port = parts.port
    except ValueError:
        raise RelayAddressError("Relay 地址格式不对") from None
    if parts.scheme.lower() not in _DEFAULT_PORTS or not parts.hostname:
        raise RelayAddressError("Relay 地址必须以 http:// 或 https:// 开头")
    if parts.path or parts.query or parts.fragment or parts.username or parts.password:
        raise RelayAddressError("Relay 地址只能是 scheme://主机[:端口]，不能带路径、参数或账号")
    host = parts.hostname.lower()
    if ":" in host:
        host = f"[{host}]"
    netloc = host if port is None else f"{host}:{port}"
    return f"{parts.scheme.lower()}://{netloc}"


def same_origin(a: str, b: str) -> bool:
    ka, kb = origin_key(a), origin_key(b)
    return ka is not None and ka == kb


def is_public_ip(ip: "ipaddress._BaseAddress") -> bool:
    """是否公网单播地址（拒绝回环 / 私网 / 链路本地 / 站点本地 / 组播 / 保留 / 未指定，含 IPv4 映射与内嵌）。"""
    if isinstance(ip, ipaddress.IPv6Address):
        # fec0::/10（已废弃的站点本地地址）仍可能在内网里路由，Python 的 is_global 却把它当公网
        if ip.is_site_local:
            return False
        for embedded in (ip.ipv4_mapped, ip.sixtofour, (ip.teredo or (None, None))[1]):
            if embedded is not None and not is_public_ip(embedded):
                return False
        if ip in ipaddress.ip_network("64:ff9b::/96"):
            return is_public_ip(ipaddress.IPv4Address(int(ip) & 0xFFFFFFFF))
    if (ip.is_private or ip.is_loopback or ip.is_link_local or ip.is_multicast
            or ip.is_reserved or ip.is_unspecified):
        return False
    return bool(ip.is_global)


async def resolve_host(host: str, port: int) -> List[str]:
    loop = asyncio.get_running_loop()
    infos = await loop.getaddrinfo(host, port, type=socket.SOCK_STREAM)
    return [info[4][0] for info in infos]


def _parse_ip(text: str) -> Optional["ipaddress._BaseAddress"]:
    try:
        return ipaddress.ip_address(text.split("%", 1)[0])
    except ValueError:
        return None


async def check_relay_url(url: str, configured: str = "", *, resolver=resolve_host) -> Tuple[str, bool]:
    """校验链接给出的 Relay 地址，返回 (规范化 origin, 是否为设置中配置的可信 Relay)。"""
    origin = normalize_relay_url(url)
    if configured and same_origin(origin, configured):
        return origin, True
    scheme, host, port = origin_key(origin)
    if scheme != "https":
        raise RelayAddressError(
            f"链接中的 Relay（{host}）不是 https；如需使用局域网自建 Relay，请先在设置中配置它"
        )
    literal = _parse_ip(host)
    if literal is not None:
        addresses = [str(literal)]
    else:
        try:
            addresses = await resolver(host, port)
        except OSError as exc:
            raise RelayAddressError(f"无法解析 Relay 主机名 {host}：{exc}") from None
    if not addresses:
        raise RelayAddressError(f"无法解析 Relay 主机名 {host}")
    for address in addresses:
        ip = _parse_ip(address)
        if ip is None or not is_public_ip(ip):
            raise RelayAddressError(
                f"Relay 主机 {host} 解析到非公网地址，已拒绝；如需使用局域网自建 Relay，请先在设置中配置它"
            )
    return origin, False


class GuardedResolver(AbstractResolver):
    """连接时再校验一次：任何一个解析结果不是公网地址就拒绝连接（防 DNS 重绑定）。"""

    def __init__(self, inner: Optional[AbstractResolver] = None):
        self._inner = inner or aiohttp.ThreadedResolver()

    async def resolve(self, host, port=0, family=socket.AF_INET):
        results = await self._inner.resolve(host, port, family)
        for entry in results:
            ip = _parse_ip(str(entry.get("host", "")))
            if ip is None or not is_public_ip(ip):
                raise OSError(f"Relay 主机 {host} 解析到非公网地址，已拒绝连接")
        return results

    async def close(self) -> None:
        await self._inner.close()
