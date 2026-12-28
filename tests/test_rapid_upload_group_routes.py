"""群组 REST 收尾路由单元测试：保种（/group-seeds、认领 / 暂停 / 删除）、连载同步（状态 / 立即同步 / 自动同步开关）、
群告警（读取 / 清空），以及 GET /groups 的 series_sync_supported。

不连 Relay：直接往 plugin.groups.groups 放一条群记录，用真实的 SeedManager / SyncManager / 缓存对象。
"""

import base64
import os
import sys
import tempfile
import types
import unittest
from pathlib import Path

from rapid_upload_fakes import FakeContext, FakeDrive115, Cloud, load_plugin_module

import rapid_group_crypto as gc

PLUGIN_ID = "grp-route-test"
HEADERS = {"Authorization": "[REDACTED_TOKEN]"}
BASE = f"/api/plugins/{PLUGIN_ID}/rapid"


class GroupRouteTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        from fastapi import HTTPException, Request

        async def get_current_user(request: Request):
            if request.headers.get("Authorization") != HEADERS["Authorization"]:
                raise HTTPException(status_code=401, detail="Could not validate credentials")
            return "admin"

        fake = types.ModuleType("app.auth.deps")
        fake.get_current_user = get_current_user
        self.saved = {k: sys.modules.get(k) for k in ("app.auth", "app.auth.deps")}
        sys.modules["app.auth"] = types.ModuleType("app.auth")
        sys.modules["app.auth.deps"] = fake
        self.addCleanup(self.restore)
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.ctx = FakeContext(PLUGIN_ID, Path(self.temp.name), {1: FakeDrive115(Cloud(), "A")})
        self.plugin = load_plugin_module().RapidUploadPlugin()
        await self.plugin.on_load(self.ctx)
        self.addAsyncCleanup(self.plugin.on_unload)

        self.svc = self.plugin.groups
        self.gid = gc.new_ident()
        self.pid = gc.new_ident()
        # 只放在内存里（不写 groups_index.json），不触发 Relay 连接
        self.svc.groups[self.gid] = {
            "relay": "https://relay.invalid",
            "member_id": gc.new_ident(),
            "role": "owner",
            "nickname": "我",
            "status": "active",
            "key_b64u": base64.urlsafe_b64encode(os.urandom(32)).rstrip(b"=").decode(),
            "joined_at": 1733500000,
        }

    def restore(self):
        for key, value in self.saved.items():
            if value is None:
                sys.modules.pop(key, None)
            else:
                sys.modules[key] = value

    def client(self):
        import httpx
        return httpx.AsyncClient(transport=httpx.ASGITransport(app=self.ctx.app), base_url="http://h")

    def post_url(self, suffix: str, gid: str = "", pid: str = "") -> str:
        return f"{BASE}/groups/{gid or self.gid}/posts/{pid or self.pid}{suffix}"

    def save_series(self, **extra):
        local = {"v": 1, "next_item_id": 1, "ids": {}, "drive_id": 1, "parent_id": "0", "selection": [],
                 "is_series": True, "auto_sync": True, "last_scan_at": 1733500000, "source_missing": False}
        local.update(extra)
        self.svc.gstore.save_post_file(self.gid, "series", self.pid, local)

    # ── 注册 / 鉴权 ──

    async def test_new_routes_registered_and_require_auth(self):
        router = self.ctx.registered[0]
        paths = {r.path for r in router.routes}
        for path in ("/group-seeds", "/groups/{gid}/posts/{pid}/seed/claim", "/groups/{gid}/posts/{pid}/seed/paused",
                     "/groups/{gid}/posts/{pid}/seed", "/groups/{gid}/posts/{pid}/sync",
                     "/groups/{gid}/posts/{pid}/auto-sync", "/groups/{gid}/alerts"):
            self.assertIn(path, paths)
        async with self.client() as c:
            for method, url in [("GET", f"{BASE}/group-seeds"), ("GET", f"{BASE}/groups/{self.gid}/alerts"),
                                ("DELETE", self.post_url("/seed")), ("POST", self.post_url("/sync"))]:
                resp = await c.request(method, url)
                self.assertEqual(resp.status_code, 401, (method, url))

    async def test_list_groups_reports_series_sync_support(self):
        async with self.client() as c:
            resp = await c.get(f"{BASE}/groups", headers=HEADERS)
        self.assertEqual(resp.status_code, 200)
        data = resp.json()
        self.assertIs(data["series_sync_supported"], bool(self.svc.sync.supported))
        self.assertEqual([g["group_id"] for g in data["groups"]], [self.gid])

    # ── 保种 ──

    async def test_seed_summary_pause_and_remove(self):
        self.svc.seed.upsert(self.gid, self.pid, 2, 5, {})
        async with self.client() as c:
            resp = await c.get(f"{BASE}/group-seeds", headers=HEADERS)
            self.assertEqual(resp.status_code, 200)
            seeds = resp.json()["seeds"]
            self.assertEqual(len(seeds), 1)
            self.assertEqual(seeds[0]["group_id"], self.gid)
            self.assertEqual(seeds[0]["post_id"], self.pid)
            self.assertEqual(seeds[0]["revision"], 2)
            self.assertEqual(seeds[0]["item_count"], 5)
            self.assertIs(seeds[0]["paused"], False)

            resp = await c.put(self.post_url("/seed/paused"), params={"paused": "true"}, headers=HEADERS)
            self.assertEqual(resp.status_code, 200)
            self.assertIs(resp.json()["paused"], True)
            self.assertIs(self.svc.seed.get(self.gid, self.pid)["paused"], True)

            resp = await c.put(self.post_url("/seed/paused"), params={"paused": "false"}, headers=HEADERS)
            self.assertIs(resp.json()["paused"], False)

            # 缺少 paused 参数 → 422
            resp = await c.put(self.post_url("/seed/paused"), headers=HEADERS)
            self.assertEqual(resp.status_code, 422)

            resp = await c.delete(self.post_url("/seed"), headers=HEADERS)
            self.assertEqual(resp.status_code, 204)
            self.assertIsNone(self.svc.seed.get(self.gid, self.pid))
            resp = await c.get(f"{BASE}/group-seeds", headers=HEADERS)
            self.assertEqual(resp.json()["seeds"], [])

    async def test_seed_not_found_cases(self):
        other = gc.new_ident()
        async with self.client() as c:
            # 本机没有保种这个资源
            resp = await c.put(self.post_url("/seed/paused", pid=other), params={"paused": "true"}, headers=HEADERS)
            self.assertEqual(resp.status_code, 404)
            # 群不存在
            unknown = gc.new_ident()
            resp = await c.delete(self.post_url("/seed", gid=unknown), headers=HEADERS)
            self.assertEqual(resp.status_code, 404)
            resp = await c.post(self.post_url("/seed/claim", gid=unknown), json={"drive_id": 1}, headers=HEADERS)
            self.assertEqual(resp.status_code, 404)
            # 认领请求体：drive_id 必填
            resp = await c.post(self.post_url("/seed/claim"), json={"folder_id": "0"}, headers=HEADERS)
            self.assertEqual(resp.status_code, 422)
            # 删除不存在的保种：幂等
            resp = await c.delete(self.post_url("/seed", pid=other), headers=HEADERS)
            self.assertEqual(resp.status_code, 204)

    # ── 连载同步 ──

    async def test_sync_requires_local_publish_record(self):
        async with self.client() as c:
            resp = await c.get(self.post_url("/sync"), headers=HEADERS)
            self.assertEqual(resp.status_code, 200)
            status = resp.json()
            self.assertIs(status["supported"], bool(self.svc.sync.supported))
            self.assertIs(status["is_series"], False)
            resp = await c.post(self.post_url("/sync"), headers=HEADERS)
            self.assertEqual(resp.status_code, 404)
            resp = await c.put(self.post_url("/auto-sync"), params={"enabled": "false"}, headers=HEADERS)
            self.assertEqual(resp.status_code, 404)
            resp = await c.get(self.post_url("/sync", gid=gc.new_ident()), headers=HEADERS)
            self.assertEqual(resp.status_code, 404)

    async def test_auto_sync_toggle(self):
        self.save_series(sync_error="上次扫描失败")
        async with self.client() as c:
            resp = await c.get(self.post_url("/sync"), headers=HEADERS)
            status = resp.json()
            self.assertIs(status["is_series"], True)
            self.assertIs(status["auto_sync"], True)
            self.assertEqual(status["sync_error"], "上次扫描失败")

            resp = await c.put(self.post_url("/auto-sync"), params={"enabled": "false"}, headers=HEADERS)
            self.assertEqual(resp.status_code, 200)
            self.assertIs(resp.json()["auto_sync"], False)
            local = self.svc.gstore.load_post_file(self.gid, "series", self.pid)
            self.assertIs(local["auto_sync"], False)

            if not self.svc.sync.supported:
                # 旧宿主没有事件总线：开启自动同步 → 409，本地记录不变
                resp = await c.put(self.post_url("/auto-sync"), params={"enabled": "true"}, headers=HEADERS)
                self.assertEqual(resp.status_code, 409)
                local = self.svc.gstore.load_post_file(self.gid, "series", self.pid)
                self.assertIs(local["auto_sync"], False)

    # ── 群告警 ──

    async def test_alerts_newest_first_and_clear(self):
        cache = self.svc.cache(self.gid)
        cache["alerts"].extend([
            {"type": "series_sync", "post_id": self.pid, "message": "旧告警", "at": 100},
            "损坏的条目",
            {"type": "series_sync", "post_id": self.pid, "message": "新告警", "at": 200},
        ])
        self.svc._save_cache(self.gid)
        async with self.client() as c:
            resp = await c.get(f"{BASE}/groups/{self.gid}/alerts", headers=HEADERS)
            self.assertEqual(resp.status_code, 200)
            self.assertEqual([a["message"] for a in resp.json()["alerts"]], ["新告警", "旧告警"])

            resp = await c.delete(f"{BASE}/groups/{self.gid}/alerts", headers=HEADERS)
            self.assertEqual(resp.status_code, 204)
            resp = await c.get(f"{BASE}/groups/{self.gid}/alerts", headers=HEADERS)
            self.assertEqual(resp.json()["alerts"], [])
            # 清空已写盘
            self.assertEqual(self.svc.gstore.load_cache(self.gid)["alerts"], [])

            resp = await c.get(f"{BASE}/groups/{gc.new_ident()}/alerts", headers=HEADERS)
            self.assertEqual(resp.status_code, 404)

    # ── 凭证加密备份导出 / 导入 ──

    async def test_backup_export_and_import_roundtrip(self):
        gid2 = gc.new_ident()
        mid2 = gc.new_ident()
        self.svc.groups = {
            gid2: {
                "group_id": gid2,
                "relay": "https://relay.example.com",
                "member_id": mid2,
                "member_secret": base64.urlsafe_b64encode(os.urandom(32)).rstrip(b"=").decode(),
                "key_b64u": base64.urlsafe_b64encode(os.urandom(16)).rstrip(b"=").decode(),
                "role": "owner",
                "nickname": "群主",
                "status": "active",
                "joined_at": 1733500000,
            }
        }
        reconciled = []

        async def fake_reconcile():
            reconciled.append("reconcile")

        async def fake_auth(relay, gids):
            reconciled.append((relay, list(gids)))

        self.svc.hub.reconcile = fake_reconcile
        self.svc.hub.group_auth = fake_auth

        async with self.client() as c:
            # 口令过短 → 400
            bad = await c.post(f"{BASE}/groups/backup/export", json={"passphrase": "short"}, headers=HEADERS)
            self.assertEqual(bad.status_code, 400)

            exp = await c.post(f"{BASE}/groups/backup/export", json={"passphrase": "backup-pass-2026"}, headers=HEADERS)
            self.assertEqual(exp.status_code, 200)
            blob = exp.json()
            self.assertEqual(blob["format"], "dc115g-backup-v1")
            self.assertEqual(blob["count"], 1)

            # 同群已存在默认跳过
            imp_skip = await c.post(f"{BASE}/groups/backup/import",
                                    json={"backup": blob, "passphrase": "backup-pass-2026"}, headers=HEADERS)
            self.assertEqual(imp_skip.status_code, 200)
            skip = imp_skip.json()
            self.assertEqual((skip["imported"], skip["skipped"], skip["group_ids"]), (0, 1, []))
            self.assertEqual((skip["identity_reset"], skip["verified"], skip["results"]), ([], 0, []))

            # 2.6：恢复的凭证先标 verifying，经 Relay 核验（me → get_group，群资料可解密）后才激活
            rec2 = self.svc.groups[gid2]
            keys2 = gc.derive_group_keys_b64u(rec2["key_b64u"])
            sealed = gc.seal("profile", keys2.meta, gc.aad_profile(gid2, 1),
                             {"v": 1, "name": "恢复测试群", "description": "", "announcement": ""})

            class FakeRelay:
                async def me(self, gid):
                    return {"status": "active", "role": "owner"}

                async def get_group(self, gid):
                    return {"profile_version": 1, "encrypted_profile": sealed, "owner_member_id": mid2}

            async def fake_client(relay, secret=""):
                return FakeRelay()
            self.svc.manage._client = fake_client

            # 错误口令 → 400
            wrong = await c.post(f"{BASE}/groups/backup/import",
                                 json={"backup": blob, "passphrase": "wrong-pass-2026"}, headers=HEADERS)
            self.assertEqual(wrong.status_code, 400)

            # 清空后导入恢复
            self.svc.groups.clear()
            imp = await c.post(f"{BASE}/groups/backup/import",
                               json={"backup": blob, "passphrase": "backup-pass-2026"}, headers=HEADERS)
            self.assertEqual(imp.status_code, 200)
            out = imp.json()
            self.assertEqual((out["imported"], out["skipped"], out["group_ids"]), (1, 0, [gid2]))
            self.assertEqual((out["identity_reset"], out["verified"]), ([], 1))
            self.assertEqual(out["results"], [{"group_id": gid2, "status": "active"}])
            self.assertIn(gid2, self.svc.groups)
            self.assertEqual(self.svc.groups[gid2]["status"], "active")      # 核验通过后才激活
            self.assertEqual(self.svc.groups[gid2]["role"], "owner")
            self.assertNotIn("verify_error", self.svc.groups[gid2])
            self.assertEqual(self.svc.cache(gid2)["profile"]["name"], "恢复测试群")
            self.assertIn("reconcile", reconciled)
            self.assertIn(("https://relay.example.com", [gid2]), reconciled)

class FromShareCoordinateTests(GroupRouteTests):
    """2.14 ①：from-share 复用普通分享发布时把本机映射里的 file_id / parent_id 一并传给发布流程（保种自愈），
    旧映射缺坐标时照常发布；分享密码 / owner_secret / mac_key 绝不进入发布参数。"""

    async def test_from_share_passes_file_coordinates(self):
        from unittest import mock
        sid = "Sh4reAbc1234"
        shares = self.plugin.shares
        shares.shares[sid] = {"share_id": sid, "drive_id": 1, "title": "旧分享", "password": "pw12",
                              "owner_secret": "os", "mac_key": "00"}
        mapping = {"1": {"drive_id": 1, "pickcode": "pc1", "size": 10, "sha1": "a" * 40, "path": "S/E01.mkv",
                         "file_id": "f1", "parent_id": "d1"},
                   "2": {"drive_id": 1, "pickcode": "pc2", "size": 20, "sha1": "b" * 40, "path": "S/E02.mkv"}}
        publish = mock.AsyncMock(return_value={"post_id": self.pid})
        with mock.patch.object(shares, "_load_items", lambda _sid: mapping), \
                mock.patch.object(self.svc.publisher, "publish_files", publish):
            async with self.client() as c:
                resp = await c.post(f"{BASE}/groups/{self.gid}/posts/from-share", headers=HEADERS,
                                    json={"share_id": sid, "title": "T", "description": "", "tags": [],
                                          "is_series": False})
        self.assertEqual(resp.status_code, 200, resp.text)
        publish.assert_awaited_once()
        files = {f["pickcode"]: f for f in publish.await_args.kwargs["files"]}
        self.assertEqual((files["pc1"]["file_id"], files["pc1"]["parent_id"]), ("f1", "d1"))
        self.assertIn(files["pc2"].get("parent_id"), (None, ""))             # 旧记录：兼容缺坐标
        dumped = repr(publish.await_args)
        for secret in ("pw12", "owner_secret", "mac_key"):
            self.assertNotIn(secret, dumped)

class AuthorNameIndexTests(GroupRouteTests):
    """2.19：作者发布 / 更新成功后 _after_write() 用本次提交的 revision 建立文件名索引，
    未打开帖子详情（不调 load_manifest）也能按文件名搜索；更新后旧文件名不再命中；索引不含 sha1。"""

    CARD = {"v": 1, "title": "连载合集", "description": "简介", "tags": ["动画"]}

    def write(self, rev, *paths):
        manifest = {"items": [{"id": str(i + 1), "path": path, "size": 10, "sha1": f"{i:040x}"}
                              for i, path in enumerate(paths)], "empty_dirs": []}
        self.svc.publisher._after_write(self.gid, self.pid, rev=rev, author=self.svc.groups[self.gid]["member_id"],
                                        card=dict(self.CARD), manifest=manifest,
                                        data={"seq": rev, "change_ver": rev})

    async def search(self, c, q):
        resp = await c.get(f"{BASE}/groups/{self.gid}/posts", params={"sync": "false", "q": q}, headers=HEADERS)
        self.assertEqual(resp.status_code, 200, resp.text)
        return resp.json()["posts"]

    async def test_author_can_search_file_names_right_after_publish_and_update(self):
        from unittest import mock
        never = mock.AsyncMock(side_effect=AssertionError("搜索不应依赖打开帖子详情"))
        with mock.patch.object(self.svc, "load_manifest", never):
            self.write(1, "Show/S01E01.Pilot.mkv", "Show/S01E02.Rain.mkv")
            async with self.client() as c:
                hits = await self.search(c, "PILOT")
                self.assertEqual([h["post_id"] for h in hits], [self.pid])
                self.assertEqual(hits[0]["matched_files"], ["Show/S01E01.Pilot.mkv"])
                self.assertEqual(await self.search(c, "nothing-like-this"), [])

                self.write(2, "Show/S01E02.Rain.mkv", "Show/S01E03.Storm.mkv")
                self.assertEqual(await self.search(c, "pilot"), [])           # 旧版本文件名不再命中
                hits = await self.search(c, "storm")
                self.assertEqual(hits[0]["matched_files"], ["Show/S01E03.Storm.mkv"])
                self.assertEqual(hits[0]["revision"], 2)
        never.assert_not_called()
        index = self.svc.cache(self.gid)["file_names"][self.pid]
        self.assertEqual(index["revision"], 2)
        self.assertNotIn("0" * 40, repr(index))                            # 索引不含 sha1

class LocalSettingsDefaultDirTests(GroupRouteTests):
    """群本机设置默认秒存目录：返回当前默认目录与网盘名称/可用状态，保存、落盘重读、保留、清除与非法网盘拦截。"""

    async def test_default_dir_roundtrip_preserve_clear_and_unavailable(self):
        from unittest import mock

        self.svc.groups[self.gid].update(
            group_id=self.gid,
            member_secret="test-secret",
            key_b64u=base64.urlsafe_b64encode(gc.new_group_key()).rstrip(b"=").decode(),
        )
        self.ctx._drives[2] = FakeDrive115(Cloud(), "B")
        self.ctx._drives[3] = FakeDrive115(Cloud(), "Other")
        self.ctx._types[3] = "alist"

        async with self.client() as c:
            # 初始未设置
            g0 = (await c.get(f"{BASE}/groups/{self.gid}", headers=HEADERS)).json()
            self.assertIsNone(g0["default_drive_id"])
            self.assertEqual(g0["default_drive_name"], "")
            self.assertIs(g0["default_drive_available"], False)
            self.assertEqual(g0["default_parent_id"], "0")
            self.assertEqual(g0["default_target_label"], "")

            # 设置默认目录（含 19 位长字符串目录 ID）：返回网盘名、可用状态与目录标签，落盘重读后一致
            long_pid = "1234567890123456789"
            resp = await c.put(f"{BASE}/groups/{self.gid}/local-settings", headers=HEADERS, json={
                "remote_save_enabled": True, "auto_seed": False,
                "default_drive_id": 1, "default_parent_id": long_pid, "default_target_label": "/影视/电影",
            })
            self.assertEqual(resp.status_code, 200, resp.text)
            g1 = resp.json()
            self.assertEqual(g1["default_drive_id"], 1)
            self.assertEqual(g1["default_drive_name"], "115-1")
            self.assertIs(g1["default_drive_available"], True)
            self.assertEqual(g1["default_parent_id"], long_pid)
            self.assertEqual(g1["default_target_label"], "/影视/电影")
            self.assertIs(g1["remote_save_enabled"], True)
            self.assertIs(g1["auto_seed"], False)

            # 从磁盘重读群索引：默认目录与 19 位目录 ID 保持完整
            self.svc.groups = self.svc.gstore.load_index()
            listed = (await c.get(f"{BASE}/groups", headers=HEADERS)).json()["groups"][0]
            self.assertEqual(listed["default_drive_id"], 1)
            self.assertEqual(listed["default_drive_name"], "115-1")
            self.assertEqual(listed["default_parent_id"], long_pid)
            self.assertEqual(listed["default_target_label"], "/影视/电影")

            # POST /posts/{pid}/save 空请求体：实际使用已保存的默认网盘与目录
            create_task = mock.AsyncMock(return_value={"id": "t-def", "total": 1})
            with mock.patch.object(self.plugin.receiver, "create_group_task", create_task):
                saved_post = await c.post(self.post_url("/save"), headers=HEADERS, json={})
            self.assertEqual(saved_post.status_code, 200, saved_post.text)
            self.assertEqual(create_task.await_args.kwargs["drive_id"], 1)
            self.assertEqual(create_task.await_args.kwargs["parent_id"], long_pid)
            self.assertEqual(create_task.await_args.kwargs["target_label"], "/影视/电影")

            # 同网盘修改 parent_id 和 label
            same_drive = await c.put(f"{BASE}/groups/{self.gid}/local-settings", headers=HEADERS,
                                     json={"default_parent_id": "88", "default_target_label": "/Movies"})
            self.assertEqual(same_drive.status_code, 200, same_drive.text)
            self.assertEqual(same_drive.json()["default_drive_id"], 1)
            self.assertEqual(same_drive.json()["default_parent_id"], "88")
            self.assertEqual(same_drive.json()["default_target_label"], "/Movies")

            # 只改开关时保留默认目录
            resp = await c.put(f"{BASE}/groups/{self.gid}/local-settings", headers=HEADERS,
                               json={"remote_save_enabled": False})
            self.assertEqual(resp.status_code, 200, resp.text)
            g2 = resp.json()
            self.assertIs(g2["remote_save_enabled"], False)
            self.assertEqual(g2["default_drive_id"], 1)
            self.assertEqual(g2["default_parent_id"], "88")
            self.assertEqual(g2["default_target_label"], "/Movies")

            # 切换网盘且未传 parent_id 时重置到新网盘根目录
            switched = await c.put(f"{BASE}/groups/{self.gid}/local-settings", headers=HEADERS,
                                   json={"default_drive_id": 2})
            self.assertEqual(switched.status_code, 200, switched.text)
            self.assertEqual(switched.json()["default_drive_id"], 2)
            self.assertEqual(switched.json()["default_drive_name"], "115-2")
            self.assertEqual(switched.json()["default_parent_id"], "0")
            self.assertEqual(switched.json()["default_target_label"], "")

            # 非法/不存在/非 115 / 停用网盘、超长字段均拒绝且不破坏现有设置
            bad = await c.put(f"{BASE}/groups/{self.gid}/local-settings", headers=HEADERS,
                              json={"remote_save_enabled": True, "default_drive_id": 999, "default_parent_id": "1"})
            self.assertEqual(bad.status_code, 404, bad.text)
            self.assertIs(self.svc.groups[self.gid]["remote_save_enabled"], False)
            self.assertEqual(self.svc.groups[self.gid]["default_drive_id"], 2)

            bad_id = await c.put(f"{BASE}/groups/{self.gid}/local-settings", headers=HEADERS,
                                 json={"default_drive_id": 0})
            self.assertEqual(bad_id.status_code, 400, bad_id.text)
            self.assertEqual(self.svc.groups[self.gid]["default_drive_id"], 2)

            non_115 = await c.put(f"{BASE}/groups/{self.gid}/local-settings", headers=HEADERS,
                                  json={"remote_save_enabled": True, "default_drive_id": 3})
            self.assertEqual(non_115.status_code, 400, non_115.text)
            self.assertIs(self.svc.groups[self.gid]["remote_save_enabled"], False)
            self.assertEqual(self.svc.groups[self.gid]["default_drive_id"], 2)

            too_long = await c.put(f"{BASE}/groups/{self.gid}/local-settings", headers=HEADERS,
                                   json={"remote_save_enabled": True, "default_target_label": "a" * 1001})
            self.assertEqual(too_long.status_code, 422, too_long.text)
            self.assertIs(self.svc.groups[self.gid]["remote_save_enabled"], False)

            # 停用网盘：写入拒绝；已保存网盘停用后 GET 报告 default_drive_available=False（保留网盘名）
            orig_list = self.ctx.list_drives
            with mock.patch.object(
                self.ctx, "list_drives",
                lambda: [{**d, "is_active": d["id"] != 2} for d in orig_list()],
            ):
                inactive_write = await c.put(f"{BASE}/groups/{self.gid}/local-settings", headers=HEADERS,
                                             json={"default_drive_id": 2})
                self.assertEqual(inactive_write.status_code, 400, inactive_write.text)
                g_inactive = (await c.get(f"{BASE}/groups/{self.gid}", headers=HEADERS)).json()
                self.assertEqual(g_inactive["default_drive_id"], 2)
                self.assertEqual(g_inactive["default_drive_name"], "115-2")
                self.assertIs(g_inactive["default_drive_available"], False)

            # P1-03：宿主缺少 list_drives 或调用抛异常时 fail-closed 拒绝写入新默认网盘，且不改原设置
            with mock.patch.object(self.ctx, "list_drives", None):
                no_cap = await c.put(f"{BASE}/groups/{self.gid}/local-settings", headers=HEADERS,
                                     json={"remote_save_enabled": True, "default_drive_id": 1})
                self.assertEqual(no_cap.status_code, 501, no_cap.text)
                self.assertIs(self.svc.groups[self.gid]["remote_save_enabled"], False)
                self.assertEqual(self.svc.groups[self.gid]["default_drive_id"], 2)

            with mock.patch.object(self.ctx, "list_drives", side_effect=RuntimeError("db down")):
                broken = await c.put(f"{BASE}/groups/{self.gid}/local-settings", headers=HEADERS,
                                     json={"remote_save_enabled": True, "default_drive_id": 1})
                self.assertEqual(broken.status_code, 502, broken.text)
                self.assertNotIn("db down", broken.text)
                self.assertIs(self.svc.groups[self.gid]["remote_save_enabled"], False)
                self.assertEqual(self.svc.groups[self.gid]["default_drive_id"], 2)

            # 网盘被移除后：GET 报告 default_drive_available=False，且仍可切换开关或清除默认目录
            self.ctx._drives.clear()
            g_gone = (await c.get(f"{BASE}/groups/{self.gid}", headers=HEADERS)).json()
            self.assertEqual(g_gone["default_drive_id"], 2)
            self.assertEqual(g_gone["default_drive_name"], "")
            self.assertIs(g_gone["default_drive_available"], False)

            toggle = await c.put(f"{BASE}/groups/{self.gid}/local-settings", headers=HEADERS,
                                 json={"auto_seed": True})
            self.assertEqual(toggle.status_code, 200, toggle.text)
            self.assertIs(toggle.json()["auto_seed"], True)

            # 清除默认目录：同步重置 parent_id 与 target_label
            cleared = await c.put(f"{BASE}/groups/{self.gid}/local-settings", headers=HEADERS,
                                  json={"default_drive_id": None})
            self.assertEqual(cleared.status_code, 200, cleared.text)
            g3 = cleared.json()
            self.assertIsNone(g3["default_drive_id"])
            self.assertEqual(g3["default_drive_name"], "")
            self.assertIs(g3["default_drive_available"], False)
            self.assertEqual(g3["default_parent_id"], "0")
            self.assertEqual(g3["default_target_label"], "")


class BackupImportByteLimitTests(GroupRouteTests):
    """P2-02：导入接口按 UTF-8 字节数限制备份大小，多字节内容超过 2 MiB 直接 422。"""

    async def test_multibyte_backup_over_limit_is_422(self):
        from rapid_group_store import MAX_BACKUP_CHARS
        big = "中" * (MAX_BACKUP_CHARS // 3 + 1000)
        async with self.client() as c:
            for backup in (big, {"format": "dc115g-backup-v1", "pad": big}):
                with self.subTest(kind=type(backup).__name__):
                    resp = await c.post(f"{BASE}/groups/backup/import", headers=HEADERS,
                                        json={"backup": backup, "passphrase": "backup-pass-2026"})
                    self.assertEqual(resp.status_code, 422, resp.text[:300])


if __name__ == "__main__":
    unittest.main()
