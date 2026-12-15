"""P0-05 B：WS 握手禁止跟随重定向（rapid_relay.no_redirect_trace + rapid_provider.handshake_problem）。

用 127.0.0.1 上的真实 aiohttp 测试服务器验证：aiohttp 3.14 的 ws_connect 默认会跟随 302（对照组），
插件的两个会话（可信 / 受限）都会在跟随之前抛 RedirectBlocked，跳转目标绝不会被连接。
"""

import sys
import types
import unittest
from pathlib import Path

import aiohttp
from aiohttp import web
from aiohttp.test_utils import TestServer
from yarl import URL

PLUGIN_DIR = Path(__file__).resolve().parents[1] / "plugins" / "rapid-upload"
if str(PLUGIN_DIR) not in sys.path:
    sys.path.insert(0, str(PLUGIN_DIR))

import rapid_relay  # noqa: E402
from rapid_provider import handshake_problem, ws_url  # noqa: E402
from rapid_relay import RedirectBlocked, RelayClient, RelayError, RelaySessions, no_redirect_trace  # noqa: E402


class RedirectServerTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.landed = 0

        async def redirect(request):
            raise web.HTTPFound("/elsewhere")

        async def elsewhere(request):
            self.landed += 1
            ws = web.WebSocketResponse()
            await ws.prepare(request)
            await ws.close()
            return ws

        app = web.Application()
        app.router.add_get("/v1/ws", redirect)
        app.router.add_get("/v1/shares/x/meta", redirect)
        app.router.add_get("/elsewhere", elsewhere)
        self.server = TestServer(app, host="127.0.0.1")
        await self.server.start_server()
        self.addAsyncCleanup(self.server.close)
        self.base = str(self.server.make_url("")).rstrip("/")

    async def test_plain_aiohttp_follows_ws_redirect(self):
        """对照组：不加防护时 aiohttp 的 ws_connect 会跟随 302，证明会话级拦截是必需的。"""
        async with aiohttp.ClientSession() as session:
            async with session.ws_connect(self.base + "/v1/ws"):
                pass
        self.assertEqual(self.landed, 1)

    async def test_trace_blocks_ws_redirect(self):
        async with aiohttp.ClientSession(trace_configs=[no_redirect_trace()]) as session:
            with self.assertRaises(RedirectBlocked):
                async with session.ws_connect(self.base + "/v1/ws"):
                    pass
        self.assertEqual(self.landed, 0)

    async def test_relay_sessions_block_ws_redirect(self):
        sessions = RelaySessions()
        self.addAsyncCleanup(sessions.close)
        # 受限会话的 GuardedResolver 会拒绝回环地址；这里只验证可信会话，受限会话检查是否挂了同一 trace
        with self.assertRaises(RedirectBlocked):
            async with sessions.get(True).ws_connect(self.base + "/v1/ws"):
                pass
        self.assertEqual(self.landed, 0)
        for trusted in (True, False):
            traces = sessions.get(trusted).trace_configs
            self.assertTrue(any(rapid_relay._refuse_redirect in t.on_request_redirect for t in traces),
                            f"trusted={trusted} 会话没有挂 no_redirect_trace")

    async def test_http_requests_still_not_followed(self):
        sessions = RelaySessions()
        self.addAsyncCleanup(sessions.close)
        client = RelayClient(sessions.get(True), self.base)
        with self.assertRaises(RelayError) as cm:
            await client.meta("x")
        self.assertEqual(cm.exception.status, 302)
        self.assertEqual(self.landed, 0)


class HandshakeProblemTests(unittest.TestCase):
    TARGET = ws_url("https://relay.example.com")

    @staticmethod
    def ws(url, history=()):
        return types.SimpleNamespace(_response=types.SimpleNamespace(url=URL(url), history=history))

    def test_accepts_same_origin(self):
        for url in ("wss://relay.example.com/v1/ws", "https://RELAY.example.com:443/v1/ws"):
            with self.subTest(url=url):
                self.assertEqual(handshake_problem(self.ws(url), self.TARGET), "")

    def test_rejects_redirect_and_origin_change(self):
        cases = [(self.ws("wss://relay.example.com/v1/ws", (object(),)), "重定向"),
                 (self.ws("wss://evil.example.com/v1/ws"), "不一致"),
                 (self.ws("wss://relay.example.com:8443/v1/ws"), "不一致"),
                 (self.ws("ws://relay.example.com/v1/ws"), "不一致")]
        for ws, word in cases:
            with self.subTest(url=str(ws._response.url)):
                problem = handshake_problem(ws, self.TARGET)
                self.assertIn(word, problem)
                self.assertNotIn("example.com", problem)          # 原因里不带地址

    def test_stub_without_response_skips(self):
        self.assertEqual(handshake_problem(types.SimpleNamespace(), self.TARGET), "")


if __name__ == "__main__":
    unittest.main()
