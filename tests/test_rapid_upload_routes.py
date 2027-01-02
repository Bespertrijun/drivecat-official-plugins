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

from rapid_upload_fakes import (
    MANIFEST, NEW_PERMISSION_MAP, OLD_PERMISSION_MAP, ROOT,
    Cloud, FakeContext, FakeDrive115, load_plugin_module,
)
from devrt import stubs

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
        hooks = {h["entry"]: h for h in MANIFEST["ui"]["hooks"]}
        self.assertEqual(hooks["ui/share.html"]["match"], {"drive_type": "115", "multi": True})
        self.assertEqual(hooks["ui/share.html"]["label"], "创建 115 秒传分享")
        self.assertEqual(hooks["ui/import.html"]["match"], {"drive_type": "115", "is_dir": True})
        self.assertEqual(hooks["ui/import.html"]["label"], "115 秒传导入到此目录")
        for entry in ("ui/index.html", "ui/share.html", "ui/import.html"):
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
                     "/drives/{drive_id}/search", "/recent-targets",
                     "/shares", "/shares/{share_id}/pause", "/shares/{share_id}/resume", "/shares/{share_id}",
                     "/receive/preview", "/receive/tasks", "/receive/tasks/{task_id}",
                     "/receive/tasks/{task_id}/retry", "/receive/tasks/{task_id}/cancel", "/codes/export"):
            self.assertIn(path, paths)
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=self.ctx.app), base_url="http://h") as c:
            for method, path in [("GET", "/status"), ("GET", "/shares"), ("GET", "/settings"),
                                 ("GET", "/recent-targets"), ("DELETE", "/recent-targets?drive_id=1&parent_id=0"),
                                 ("GET", "/drives/1/search?q=a"),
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
                         {"receiver_interval_ms": True}):
                resp = await c.put(base, json=body, headers=headers)
                self.assertEqual(resp.status_code, 400, body)
            settings = (await c.get(base, headers=headers)).json()["settings"]
            self.assertEqual(set(settings), {"relay_url", "provider_max_pending", "min_range_bytes",
                                             "item_ranges_per_hour", "receiver_concurrency",
                                             "receiver_interval_ms", "group_create_token",
                                             "group_create_token_set"})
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


class DirPickerBackendTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.cloud = Cloud()
        self.drive1 = FakeDrive115(self.cloud, "D1")
        self.drive2 = FakeDrive115(self.cloud, "D2")
        self.movies_id = self.drive1.add_dir("0", "Movies", modified_at=1733500100)
        self.dune_id = self.drive1.add_dir(self.movies_id, "Dune Collection", modified_at=1733500500)
        self.drive1.add_file(self.dune_id, "Dune.2021.mkv", b"dune-movie-bytes", modified_at=1733500900)
        self.drive1.add_dir("0", "Anime")
        self.drive2.add_dir("0", "Backup")
        self.ctx = FakeContext("dp-test", Path(self.temp.name), {1: self.drive1, 2: self.drive2})
        self.ctx.capabilities = stubs.HOST_CAPABILITIES
        self.plugin = load_plugin_module().RapidUploadPlugin()
        await self.plugin.on_load(self.ctx)
        self.addAsyncCleanup(self.plugin.on_unload)

    async def test_recent_targets_record_dedup_cap_delete_and_backfill(self):
        import httpx

        base = "/api/plugins/dp-test/rapid"
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=self.ctx.app), base_url="http://h") as c:
            # 初始为空
            r0 = await c.get(f"{base}/recent-targets")
            self.assertEqual(r0.status_code, 200)
            self.assertEqual(r0.json()["targets"], [])

            # 从历史手动任务自动回填，跳过 auto_follow 任务与不存在的网盘
            self.plugin.receiver.tasks = {
                "t_old": {
                    "id": "t_old", "created_at": 100, "auto_follow": False,
                    "target": {"drive_id": 1, "drive_name": "115-1", "parent_id": self.movies_id, "label": "/Movies"},
                },
                "t_new": {
                    "id": "t_new", "created_at": 200, "auto_follow": False,
                    "target": {"drive_id": 2, "drive_name": "115-2", "parent_id": "0", "label": "/"},
                },
                "t_auto": {
                    "id": "t_auto", "created_at": 300, "auto_follow": True,
                    "target": {"drive_id": 1, "drive_name": "115-1", "parent_id": self.dune_id, "label": "/Movies/Dune Collection"},
                },
                "t_gone": {
                    "id": "t_gone", "created_at": 400, "auto_follow": False,
                    "target": {"drive_id": 99, "drive_name": "gone", "parent_id": "0", "label": "/"},
                },
            }
            r1 = await c.get(f"{base}/recent-targets")
            targets = r1.json()["targets"]
            self.assertEqual([(t["drive_id"], t["parent_id"], t["label"]) for t in targets],
                             [(2, "0", "/"), (1, self.movies_id, "/Movies")])

            # 未落盘前直接删除一条回填记录：保留另一条，且再次 GET 不会把已删记录复活
            rd1 = await c.delete(f"{base}/recent-targets", params={"drive_id": 2, "parent_id": "0"})
            self.assertEqual([(t["drive_id"], t["parent_id"]) for t in rd1.json()["targets"]], [(1, self.movies_id)])
            rd2 = await c.delete(f"{base}/recent-targets", params={"drive_id": 1, "parent_id": self.movies_id})
            self.assertEqual(rd2.json()["targets"], [])
            self.assertEqual((await c.get(f"{base}/recent-targets")).json()["targets"], [])

            # 超过 10 条截断 + 同目录重复置顶
            for i in range(12):
                self.plugin.receiver._remember_target(
                    {"drive_id": 1, "drive_name": "115-1", "parent_id": f"dir_{i}", "label": f"/Dir{i}"},
                    used_at=1000 + i,
                )
            self.plugin.receiver._remember_target(
                {"drive_id": 1, "drive_name": "115-1", "parent_id": "dir_5", "label": "/Dir5"},
                used_at=2000,
            )
            r2 = await c.get(f"{base}/recent-targets")
            t2 = r2.json()["targets"]
            self.assertEqual(len(t2), 10)
            self.assertEqual(t2[0]["parent_id"], "dir_5")

            # 删除单条记录
            r3 = await c.delete(f"{base}/recent-targets", params={"drive_id": 1, "parent_id": "dir_5"})
            self.assertEqual(r3.status_code, 200)
            self.assertNotIn("dir_5", [t["parent_id"] for t in r3.json()["targets"]])

            # 真实手动创建旧分享码接收任务 → 自动记入最近秒存目录并置顶
            self.plugin.receiver.tasks.clear()
            digest = self.cloud.add(b"sample-rapid-data")
            self.drive1.policies[digest] = []
            code = f"115://sample.bin|{len(b'sample-rapid-data')}|{digest}"
            rt = await c.post(f"{base}/receive/tasks", json={
                "text": code, "drive_id": 1, "parent_id": self.dune_id, "target_label": "/Movies/Dune Collection",
            })
            self.assertEqual(rt.status_code, 200, rt.text)
            r4 = await c.get(f"{base}/recent-targets")
            self.assertEqual(r4.json()["targets"][0]["parent_id"], self.dune_id)
            self.assertEqual(r4.json()["targets"][0]["label"], "/Movies/Dune Collection")

    async def test_browse_ancestors_and_search_drive_and_errors(self):
        import httpx

        base = "/api/plugins/dp-test/rapid"
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=self.ctx.app), base_url="http://h") as c:
            # 能力上报
            rd = await c.get(f"{base}/drives")
            self.assertEqual(rd.status_code, 200)
            self.assertIs(rd.json()["can_search"], True)

            # browse 子目录：默认不请求 ancestors；传 include_ancestors=true 时返回完整 ancestors 链与 modified_at
            rb_plain = await c.get(f"{base}/drives/1/browse", params={"parent_id": self.dune_id, "files": "true"})
            self.assertEqual(rb_plain.status_code, 200)
            self.assertIs(rb_plain.json()["paged"], True)
            self.assertIsNone(rb_plain.json()["next_page_token"])
            self.assertNotIn("ancestors", rb_plain.json())
            self.assertEqual(rb_plain.json()["items"][0]["modified_at"], 1733500900)

            rb = await c.get(
                f"{base}/drives/1/browse",
                params={"parent_id": self.dune_id, "files": "true", "include_ancestors": "true"},
            )
            self.assertEqual(rb.status_code, 200)
            self.assertEqual(rb.json()["ancestors"], [
                {"id": self.movies_id, "name": "Movies"},
                {"id": self.dune_id, "name": "Dune Collection"},
            ])

            # 分页 + 服务端 order_by / order_dir + fc_mix=0 目录短路截断 next_page_token
            big_id = self.drive1.add_dir("0", "BigFolder")
            self.drive1.add_dir(big_id, "SubA", modified_at=1733500100)
            self.drive1.add_dir(big_id, "SubB", modified_at=1733500300)
            self.drive1.add_dir(big_id, "SubC", modified_at=1733500200)
            self.drive1.add_file(big_id, "tiny.mkv", b"123", modified_at=1733500400)
            self.drive1.add_file(big_id, "huge.mkv", b"0123456789", modified_at=1733500050)
            # files=true, limit=2, order_by=modified_at desc -> 第 1 页 2 个目录（SubB, SubC），有 next_page_token
            rp1 = await c.get(f"{base}/drives/1/browse", params={
                "parent_id": big_id, "files": "true", "limit": "2",
                "order_by": "modified_at", "order_dir": "desc",
            })
            self.assertEqual(rp1.status_code, 200)
            self.assertEqual([i["name"] for i in rp1.json()["items"]], ["SubB", "SubC"])
            self.assertEqual(rp1.json()["next_page_token"], "2")
            # 第 2 页 -> SubA + tiny.mkv（文件按 modified_at desc 排在 huge.mkv 前）
            rp2 = await c.get(f"{base}/drives/1/browse", params={
                "parent_id": big_id, "files": "true", "limit": "2",
                "page_token": rp1.json()["next_page_token"],
                "order_by": "modified_at", "order_dir": "desc",
            })
            self.assertEqual([i["name"] for i in rp2.json()["items"]], ["SubA", "tiny.mkv"])
            self.assertEqual(rp2.json()["next_page_token"], "4")
            # files=false, limit=4 -> 第 1 页含 3 个目录 + 1 个文件，因 fc_mix=0 已遇文件，立刻清空 next_page_token
            rp_dirs = await c.get(f"{base}/drives/1/browse", params={
                "parent_id": big_id, "files": "false", "limit": "4",
                "order_by": "name", "order_dir": "desc",
            })
            self.assertEqual([i["name"] for i in rp_dirs.json()["items"]], ["SubC", "SubB", "SubA"])
            self.assertIsNone(rp_dirs.json()["next_page_token"])
            # 按大小倒序（files=true）
            rp_size = await c.get(f"{base}/drives/1/browse", params={
                "parent_id": big_id, "files": "true", "limit": "10",
                "order_by": "size", "order_dir": "desc",
            })
            self.assertEqual([i["name"] for i in rp_size.json()["items"] if not i["is_dir"]], ["huge.mkv", "tiny.mkv"])

            # 全盘搜索：默认只返回目录；files=true 返回目录 + 文件（目录在前）且带 modified_at
            rs_dir = await c.get(f"{base}/drives/1/search", params={"q": "dune"})
            self.assertEqual(rs_dir.status_code, 200)
            self.assertEqual(len(rs_dir.json()["items"]), 1)
            self.assertEqual(rs_dir.json()["items"][0]["id"], self.dune_id)
            self.assertEqual(rs_dir.json()["items"][0]["parent_id"], self.movies_id)
            self.assertEqual(rs_dir.json()["items"][0]["location"], "Movies")
            self.assertEqual(rs_dir.json()["items"][0]["modified_at"], 1733500500)

            rs_all = await c.get(f"{base}/drives/1/search", params={"q": "dune", "files": "true"})
            self.assertEqual(rs_all.status_code, 200)
            self.assertEqual([i["name"] for i in rs_all.json()["items"]], ["Dune Collection", "Dune.2021.mkv"])
            self.assertEqual(rs_all.json()["items"][1]["location"], "Dune Collection")
            self.assertEqual(rs_all.json()["items"][1]["modified_at"], 1733500900)

            # 空白关键词 400 / 未知网盘 404 / 凭证失效 401 / 限流 429
            self.assertEqual((await c.get(f"{base}/drives/1/search", params={"q": "   "})).status_code, 400)
            self.assertEqual((await c.get(f"{base}/drives/999/search", params={"q": "dune"})).status_code, 404)
            self.drive1.auth_expired = True
            self.assertEqual((await c.get(f"{base}/drives/1/search", params={"q": "dune"})).status_code, 401)
            self.drive1.auth_expired = False
            self.drive1.rate_limited = True
            self.assertEqual((await c.get(f"{base}/drives/1/search", params={"q": "dune"})).status_code, 429)
            self.drive1.rate_limited = False

    async def test_old_host_fallback_for_browse_and_search(self):
        import httpx

        old_temp = tempfile.TemporaryDirectory()
        self.addCleanup(old_temp.cleanup)
        old_ctx = FakeContext("dp-old", Path(old_temp.name), {1: self.drive1}, permission_map=OLD_PERMISSION_MAP)
        old_plugin = load_plugin_module().RapidUploadPlugin()
        await old_plugin.on_load(old_ctx)
        self.addAsyncCleanup(old_plugin.on_unload)

        base = "/api/plugins/dp-old/rapid"
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=old_ctx.app), base_url="http://h") as c:
            rd = await c.get(f"{base}/drives")
            self.assertEqual(rd.status_code, 200)
            self.assertIs(rd.json()["can_search"], False)

            # browse 降级回 list_files，不因 PermissionError 崩溃，不含 ancestors，仍支持 order_by/order_dir
            rb = await c.get(f"{base}/drives/1/browse", params={
                "parent_id": "0", "order_by": "name", "order_dir": "desc",
            })
            self.assertEqual(rb.status_code, 200)
            self.assertIs(rb.json()["paged"], False)
            self.assertIsNone(rb.json()["next_page_token"])
            self.assertEqual([i["name"] for i in rb.json()["items"]], ["Movies", "Anime"])
            self.assertNotIn("ancestors", rb.json())

            # search 返回 501 提示升级
            rs = await c.get(f"{base}/drives/1/search", params={"q": "dune"})
            self.assertEqual(rs.status_code, 501)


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
