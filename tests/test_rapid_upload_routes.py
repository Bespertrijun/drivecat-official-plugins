"""路由鉴权依赖、manifest 声明、SSRF 守卫单元测试；以及（可选）对真实 DriveCat 宿主跑 host check。"""

import asyncio
import ipaddress
import os
import subprocess
import sys
import tempfile
import types
import unittest
from pathlib import Path

from rapid_upload_fakes import MANIFEST, ROOT, FakeContext, FakeDrive115, Cloud, load_plugin_module

import rapid_netguard as ng
import rapid_routes

BACKEND = Path(os.environ.get("DRIVECAT_BACKEND", ROOT.parent / "DriveCat/backend"))
BACKEND_PY = Path(os.environ.get("DRIVECAT_PYTHON", BACKEND / ".venv/bin/python"))


class ManifestTests(unittest.TestCase):
    def test_manifest_declares_permissions_and_hooks(self):
        self.assertEqual(MANIFEST["name"], "115 秒传")
        self.assertNotIn("version", MANIFEST)
        self.assertEqual(MANIFEST["permissions"], ["drive.config.list", "drive.list", "drive.upload",
                                                   "drive.download", "fs.read", "fs.write"])
        self.assertEqual(MANIFEST["ui"]["entry"], "ui/index.html")
        hooks = {h.get("entry") or h["position"]: h for h in MANIFEST["ui"]["hooks"]}
        self.assertEqual(hooks["ui/share.html"]["match"], {"drive_type": "115", "multi": True})
        self.assertEqual(hooks["ui/share.html"]["label"], "创建 115 秒传分享")
        self.assertEqual(hooks["ui/import.html"]["match"], {"drive_type": "115", "is_dir": True})
        self.assertEqual(hooks["ui/import.html"]["label"], "115 秒传导入到此目录")
        self.assertEqual(hooks["dashboard.widget"]["label"], "115 秒传快速接收")
        self.assertEqual(hooks["dashboard.widget"]["match"], {"card": "quick_receive"})
        for entry in ("ui/index.html", "ui/share.html", "ui/import.html", "ui/widget.js"):
            self.assertTrue((ROOT / "plugins/rapid-upload" / entry).is_file(), entry)


class RouteAuthTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        from fastapi import HTTPException, Request

        async def get_current_user(request: Request):
            if request.headers.get("Authorization") != "Bearer good":
                raise HTTPException(status_code=401, detail="Could not validate credentials")
            return "admin"

        self.get_current_user = get_current_user
        fake = types.ModuleType("app.auth.deps")
        fake.get_current_user = get_current_user
        self.saved = {k: sys.modules.get(k) for k in ("app.auth", "app.auth.deps")}
        sys.modules["app.auth"] = types.ModuleType("app.auth")
        sys.modules["app.auth.deps"] = fake
        self.addCleanup(self.restore)
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.ctx = FakeContext("auth-test", Path(self.temp.name), {1: FakeDrive115(Cloud(), "A")})
        self.plugin = load_plugin_module().RapidUploadPlugin()
        await self.plugin.on_load(self.ctx)
        self.addAsyncCleanup(self.plugin.on_unload)

    def restore(self):
        for key, value in self.saved.items():
            if value is None:
                sys.modules.pop(key, None)
            else:
                sys.modules[key] = value

    async def test_router_has_current_user_dependency(self):
        import httpx

        router = self.ctx.registered[0]
        self.assertEqual([d.dependency for d in router.dependencies], [self.get_current_user])
        self.assertEqual(self.ctx.routers, ["/rapid"])
        paths = {r.path for r in router.routes}
        for path in ("/status", "/settings", "/settings/test-relay", "/drives", "/drives/{drive_id}/browse",
                     "/shares", "/shares/{share_id}/pause", "/shares/{share_id}/resume", "/shares/{share_id}",
                     "/receive/preview", "/receive/tasks", "/receive/quick", "/receive/tasks/{task_id}",
                     "/receive/tasks/{task_id}/retry", "/receive/tasks/{task_id}/cancel", "/codes/export",
                     "/inbox", "/inbox/webhook-token", "/inbox/test"):
            self.assertIn(path, paths)
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=self.ctx.app), base_url="http://h") as c:
            for method, path in [("GET", "/status"), ("GET", "/shares"), ("GET", "/settings"),
                                 ("POST", "/receive/preview"), ("GET", "/receive/tasks"),
                                 ("PUT", "/settings"), ("DELETE", "/shares/abc")]:
                resp = await c.request(method, f"/api/plugins/auth-test/rapid{path}", json={})
                self.assertEqual(resp.status_code, 401, (method, path))
            resp = await c.get("/api/plugins/auth-test/rapid/status", headers={"Authorization": "Bearer good"})
            self.assertEqual(resp.status_code, 200)

    async def test_settings_validation(self):
        import httpx

        headers = {"Authorization": "Bearer good"}
        base = "/api/plugins/auth-test/rapid/settings"
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=self.ctx.app), base_url="http://h") as c:
            resp = await c.put(base, json={"relay_url": "https://relay.example.com/", "min_range_bytes": 8192},
                               headers=headers)
            self.assertEqual(resp.status_code, 200)
            self.assertEqual(resp.json()["settings"]["relay_url"], "https://relay.example.com")
            self.assertEqual(self.plugin.store.read("settings.json", {})["min_range_bytes"], 8192)
            for body in ({"relay_url": "ftp://x"}, {"relay_url": "https://x/path"},
                         {"receiver_concurrency": 0}, {"provider_max_pending": "20"},
                         {"receiver_interval_ms": True}, {"default_tab": "invalid"},
                         {"default_receive_drive_id": -1}, {"default_receive_drive_id": True}):
                resp = await c.put(base, json=body, headers=headers)
                self.assertEqual(resp.status_code, 400, body)
            resp = await c.put(base, json={
                "default_tab": "receive",
                "default_receive_drive_id": 1,
                "default_receive_parent_id": "42",
                "default_receive_target_label": "/最近接收",
            }, headers=headers)
            self.assertEqual(resp.status_code, 200)
            settings = (await c.get(base, headers=headers)).json()["settings"]
            self.assertEqual(set(settings), {"relay_url", "provider_max_pending", "min_range_bytes",
                                             "item_ranges_per_hour", "receiver_concurrency",
                                             "receiver_interval_ms", "group_create_token",
                                             "group_create_token_set", "default_tab",
                                             "default_receive_drive_id", "default_receive_parent_id",
                                             "default_receive_target_label"})
            self.assertEqual(settings["default_tab"], "receive")
            self.assertEqual(settings["default_receive_drive_id"], 1)
            self.assertEqual(settings["default_receive_parent_id"], "42")
            self.assertEqual(settings["default_receive_target_label"], "/最近接收")
            # 建群口令只回显「是否已设置」，绝不回显明文
            self.assertEqual(settings["group_create_token"], "")
            self.assertIs(settings["group_create_token_set"], False)
            self.assertNotIn("provider_downurl_rps", settings)


class AuthFailClosedTests(unittest.TestCase):
    def test_devrt_stub_degrades_but_real_host_fails_closed(self):
        self.assertEqual(rapid_routes.auth_dependencies(), [])  # DevRT 桩：没有鉴权层
        real = types.ModuleType("app.plugin.base")
        saved = sys.modules["app.plugin.base"]
        sys.modules["app.plugin.base"] = real
        try:
            with self.assertRaises(ImportError):
                rapid_routes.auth_dependencies()
        finally:
            sys.modules["app.plugin.base"] = saved


class SsrfGuardTests(unittest.IsolatedAsyncioTestCase):
    def test_is_public_ip(self):
        public = ["8.8.8.8", "1.1.1.1", "2606:4700:4700::1111"]
        private = ["127.0.0.1", "10.1.2.3", "172.16.0.1", "192.168.1.1", "169.254.169.254", "0.0.0.0",
                   "224.0.0.1", "240.0.0.1", "100.64.0.1", "::1", "fe80::1", "fc00::1", "::",
                   "::ffff:127.0.0.1", "::ffff:192.168.0.1", "2002:c0a8:0101::1", "64:ff9b::a00:1",
                   "ff02::1",
                   # fec0::/10 已废弃的站点本地地址：Python 的 is_global 认为它是公网
                   "fec0::1", "fed0::1:2", "feff:ffff::1"]
        for ip in public:
            self.assertTrue(ng.is_public_ip(ipaddress.ip_address(ip)), ip)
        for ip in private:
            self.assertFalse(ng.is_public_ip(ipaddress.ip_address(ip)), ip)

    async def test_check_relay_url(self):
        async def public(host, port):
            return ["93.184.216.34", "2606:2800:220:1:248:1893:25c8:1946"]

        async def mixed(host, port):
            return ["93.184.216.34", "10.0.0.5"]

        async def boom(host, port):
            raise OSError("no such host")

        self.assertEqual(await ng.check_relay_url("https://Relay.Example.com/", "", resolver=public),
                         ("https://relay.example.com", False))
        with self.assertRaisesRegex(ng.RelayAddressError, "非公网"):
            await ng.check_relay_url("https://evil.example.com", "", resolver=mixed)

        async def site_local(host, port):
            return ["93.184.216.34", "fec0::5"]

        for url, resolver in (("https://[fec0::1]", boom), ("https://sl.example.com", site_local)):
            with self.assertRaisesRegex(ng.RelayAddressError, "非公网"):
                await ng.check_relay_url(url, "", resolver=resolver)
        with self.assertRaisesRegex(ng.RelayAddressError, "无法解析"):
            await ng.check_relay_url("https://nx.example.com", "", resolver=boom)
        with self.assertRaisesRegex(ng.RelayAddressError, "https"):
            await ng.check_relay_url("http://relay.example.com", "", resolver=public)
        with self.assertRaises(ng.RelayAddressError):
            await ng.check_relay_url("https://relay.example.com/x", "", resolver=public)
        # 与设置中配置的 Relay 相同（scheme + host + port）→ 直接信任，即使是内网 http
        self.assertEqual(await ng.check_relay_url("http://192.168.1.5:8080", "http://192.168.1.5:8080/",
                                                  resolver=boom), ("http://192.168.1.5:8080", True))
        self.assertEqual(await ng.check_relay_url("https://r.example.com:443", "https://r.example.com",
                                                  resolver=boom), ("https://r.example.com:443", True))
        with self.assertRaises(ng.RelayAddressError):
            await ng.check_relay_url("http://192.168.1.5:8081", "http://192.168.1.5:8080", resolver=public)

    async def test_guarded_resolver_rejects_private_at_connect_time(self):
        resolver = ng.GuardedResolver()
        try:
            with self.assertRaises(OSError):
                await resolver.resolve("localhost", 443)
        finally:
            await resolver.close()

        class Rebind:
            async def resolve(self, host, port=0, family=0):
                return [{"hostname": host, "host": "127.0.0.1", "port": port, "family": 2, "proto": 0,
                         "flags": 0}]

            async def close(self):
                pass

        with self.assertRaisesRegex(OSError, "非公网"):
            await ng.GuardedResolver(Rebind()).resolve("public.example.com", 443)

    async def test_guarded_session_refuses_loopback(self):
        from aiohttp import web

        import rapid_relay

        app = web.Application()
        async def health(request):
            return web.json_response({"status": "ok"})

        app.router.add_get("/healthz", health)
        runner = web.AppRunner(app)
        await runner.setup()
        site = web.TCPSite(runner, "127.0.0.1", 0)
        await site.start()
        port = site._server.sockets[0].getsockname()[1]
        sessions = rapid_relay.RelaySessions()
        try:
            guarded = rapid_relay.RelayClient(sessions.get(False), f"http://localhost:{port}")
            with self.assertRaises(rapid_relay.RelayError) as cm:
                await guarded._request("GET", "/healthz")
            self.assertEqual(cm.exception.code, "network")
            trusted = rapid_relay.RelayClient(sessions.get(True), f"http://localhost:{port}")
            self.assertEqual((await trusted._request("GET", "/healthz"))[1], {"status": "ok"})
        finally:
            await sessions.close()
            await runner.cleanup()


@unittest.skipUnless(BACKEND_PY.is_file() and (BACKEND / "app/plugin/base.py").is_file(),
                     "需要 DriveCat 后端源码与其 Python 环境")
class RealHostCheck(unittest.TestCase):
    def test_against_real_host_modules(self):
        script = Path(__file__).with_name("rapid_upload_host_check.py")
        env = dict(os.environ, DRIVECAT_BACKEND=str(BACKEND), PYTHONPATH=str(BACKEND))
        proc = subprocess.run([str(BACKEND_PY), str(script)], env=env, cwd=str(ROOT),
                              capture_output=True, text=True, timeout=300)
        self.assertEqual(proc.returncode, 0, proc.stdout[-4000:] + proc.stderr[-4000:])


if __name__ == "__main__":
    asyncio.run(asyncio.sleep(0))
    unittest.main()
