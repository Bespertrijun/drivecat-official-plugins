"""分享方 A：创建分享（递归 / 平铺顶层 / 跳过规则 / 上限 / 加密上传 / 本地映射），暂停、恢复、撤销与 WS 生命周期。"""

import json
import os
import tempfile
import unittest
from unittest import mock

from rapid_upload_fakes import OLD_PERMISSION_MAP, DriveListLimitError, DriveRateLimitError, Harness, wait_for

import rapid_codec
import rapid_common
import rapid_crypto as rc

# 不含 list_files_flat* 的旧宿主权限表（用于回归递归模式空目录语义）
RECURSIVE_ONLY_PERMISSION_MAP = {
    "drive.list": ["list_files", "resolve_path", "get_quota", "get_ancestors"],
    "drive.rename": ["rename"],
    "drive.upload": ["upload_file", "mkdir", "ensure_dir", "rapid_upload"],
    "drive.download": ["download_file", "hash_range"],
    "drive.delete": ["delete"],
}


class ShareCreationTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.h = Harness(self.temp.name)
        a = self.h.drive_a
        self.show = a.add_dir("0", "Show")
        season = a.add_dir(self.show, "Season 1")
        self.e01 = a.add_file(season, "E01.mkv", os.urandom(300_000))
        self.e02 = a.add_file(season, "E02.mkv", os.urandom(100_000))
        a.add_file(season, "nohash.mkv", b"x" * 10, with_hash=False)
        a.add_file(season, "nopick.mkv", b"y" * 10, with_pickcode=False)
        a.add_dir(self.show, "Extras")
        only = a.add_dir(self.show, "OnlySkipped")
        a.add_file(only, "nohash2.mkv", b"z", with_hash=False)
        deep = a.add_dir(a.add_dir(self.show, "Deep"), "Er")
        a.add_dir(deep, "Leaf")
        self.movie = a.add_file("0", "movie.mkv", os.urandom(50_000))
        a.add_file("0", "other.txt", b"not selected")
        await self.h.start()
        self.addAsyncCleanup(self.h.close)

    def selection(self, *infos):
        return [{"id": i if isinstance(i, str) else i.id, "name": "", "is_dir": False} for i in infos]

    async def create(self, items, expect=200, **extra):
        body = {"drive_id": 1, "parent_id": "0", "items": items, **extra}
        return await self.h.call("a", "POST", "/shares", body, expect=expect)

    def decrypt(self, share):
        parsed = rc.parse_link(share["link"])
        keys = rc.derive_keys(rc.b64u_decode(parsed["key_b64u"]), share["password"])
        stored = self.h.relay.shares[share["share_id"]]
        self.assertEqual(stored["auth_token"], keys["auth_token"])
        return rc.validate_manifest(rc.decrypt_manifest(keys["enc_key"], stored["enc"]))

    async def test_recursive_flat_top_level_and_skip_rules(self):
        share = await self.create(self.selection(self.show, self.movie), password=" pw ",
                                  ttl_seconds=3600, max_challenges=10)
        self.assertEqual(share["password"], "pw")
        self.assertTrue(self.h.relay.shares[share["share_id"]]["has_pwd"])
        self.assertTrue(share["link"].startswith(self.h.relay.url + "/s/"))
        self.assertEqual(rc.parse_link(share["compact_code"])["relay"], self.h.relay.url)
        self.assertEqual(share["title"], "Show 等 2 项")
        self.assertEqual(share["file_count"], 3)
        self.assertEqual(share["total_size"], 450_000)
        self.assertEqual(sorted((s["path"], s["reason"]) for s in share["skipped"]), [
            ("Show/OnlySkipped/nohash2.mkv", "缺少 SHA1"),
            ("Show/Season 1/nohash.mkv", "缺少 SHA1"),
            ("Show/Season 1/nopick.mkv", "缺少 pickcode"),
        ])
        manifest = self.decrypt(share)
        self.assertEqual({i["path"]: i["sha1"] for i in manifest["items"]}, {
            "Show/Season 1/E01.mkv": self.e01.content_hash,
            "Show/Season 1/E02.mkv": self.e02.content_hash,
            "movie.mkv": self.movie.content_hash,
        })
        # 新宿主平铺扫描忽略纯空子目录，减少 90%+ 请求；旧宿主递归模式仍完整保留空目录
        self.assertEqual(manifest["empty_dirs"], [])
        self.assertEqual(manifest["title"], "Show 等 2 项")
        # 验证旧宿主递归模式下仍保留深层空目录
        self.h.contexts["a"]._permission_map = RECURSIVE_ONLY_PERMISSION_MAP
        rec_share = await self.create(self.selection(self.show, self.movie))
        self.assertEqual(
            sorted(self.decrypt(rec_share)["empty_dirs"]),
            ["Show/Deep/Er/Leaf", "Show/Extras", "Show/OnlySkipped"],
        )
        self.h.contexts["a"]._permission_map = None
        await self.h.call("a", "DELETE", f"/shares/{rec_share['share_id']}")
        # 私密映射：item_id → drive_id / pickcode / size / sha1；索引里有 owner_secret 等
        store = self.h.plugins["a"].store
        mapping = store.read(f"shares/{share['share_id']}.json", {})["items"]
        by_path = {v["path"]: v for v in mapping.values()}
        self.assertEqual(by_path["movie.mkv"]["pickcode"], self.movie.download_id)
        self.assertEqual(by_path["movie.mkv"]["drive_id"], 1)
        rec = store.read("shares_index.json", {})[share["share_id"]]
        for key in ("owner_secret", "key_b64u", "mac_key", "expire_at", "paused", "used_challenges"):
            self.assertIn(key, rec)
        self.assertEqual(rec["max_challenges"], 10)
        # 公开接口不泄露 owner_secret / mac_key
        listed = (await self.h.call("a", "GET", "/shares"))["shares"][0]
        self.assertNotIn("owner_secret", listed)
        self.assertNotIn("mac_key", listed)
        # 自动连上 Relay 并认领
        await wait_for(lambda: self.h.relay.online(share["share_id"]))
        listed = (await self.h.call("a", "GET", "/shares"))["shares"][0]
        self.assertTrue(listed["online"])

    async def test_single_file_title_and_frontend_hashes_ignored(self):
        items = [{"id": self.movie.id, "name": "伪造名", "is_dir": False}]
        share = await self.create(items)
        self.assertEqual(share["title"], "movie.mkv")
        self.assertIsNotNone(share["expire_at"])          # 默认 7 天
        forever = await self.create(items, ttl_seconds=0, title="长期")
        self.assertIsNone(forever["expire_at"])
        self.assertEqual(forever["title"], "长期")
        manifest = self.decrypt(share)
        self.assertEqual(manifest["items"][0]["path"], "movie.mkv")

    async def test_search_style_per_item_parent_id_across_directories(self):
        """搜索结果场景：顶层 parent_id 停留在根目录 '0'，选中项各自携带真实子目录 parent_id。"""
        items = [
            {"id": self.e01.id, "name": self.e01.name, "is_dir": False, "parent_id": self.e01.parent_id},
            {"id": self.movie.id, "name": self.movie.name, "is_dir": False, "parent_id": "0"},
        ]
        share = await self.create(items)
        self.assertEqual(share["file_count"], 2)
        self.assertEqual(share["skipped_count"], 0)
        paths = sorted(i["path"] for i in self.decrypt(share)["items"])
        self.assertEqual(paths, ["E01.mkv", "movie.mkv"])

        # 若子目录文件被错误标成 parent_id="0"（修复前 115 搜索的缺陷），复核会明确跳过并拒绝
        bad = await self.create(
            [{"id": self.e01.id, "name": self.e01.name, "is_dir": False, "parent_id": "0"}],
            expect=400,
        )
        self.assertIn("没有可分享的文件", bad["detail"])
        self.assertEqual(bad["skipped"][0]["path"], "E01.mkv")
        self.assertIn("找不到", bad["skipped"][0]["reason"])

    async def test_duplicates_and_conflicts(self):
        a = self.h.drive_a
        d = a.add_dir("0", "dups")
        a.add_file(d, "same.mkv", b"1" * 5000)
        a.add_file(d, "same.mkv", b"2" * 5000)
        clash_dir = a.add_dir("0", "clash")
        a.add_file(clash_dir, "in.bin", b"3" * 10)
        clash_file = a.add_file("0", "clash", b"4" * 10)
        bad = a.add_file(d, "bad\\name", b"5" * 10)
        self.assertTrue(bad)
        share = await self.create(self.selection(d, clash_file, clash_dir, "missing-id"))
        reasons = {s["path"]: s["reason"] for s in share["skipped"]}
        self.assertIn("同名冲突", reasons["dups/same.mkv"])
        self.assertIn("冲突", reasons["clash"])
        self.assertIn("找不到", reasons["missing-id"])
        self.assertIn("名称不支持", reasons["dups/bad\\name"])
        paths = [i["path"] for i in self.decrypt(share)["items"]]
        self.assertEqual(sorted(paths), ["clash/in.bin", "dups/same.mkv"])

    async def test_over_5000_files_allowed(self):
        big = self.h.drive_a.add_dir("0", "big_ok")
        for i in range(5005):
            self.h.drive_a.add_file(big, f"f{i:05d}", i.to_bytes(4, "big"), in_cloud=False)
        share_big = await self.create(self.selection(big))
        self.assertEqual(len(self.decrypt(share_big)["items"]), 5005)

    async def test_limits_and_validation(self):
        big = self.h.drive_a.add_dir("0", "big")
        for i in range(25):
            self.h.drive_a.add_file(big, f"f{i:05d}", i.to_bytes(4, "big"), in_cloud=False)
        with mock.patch.object(rc, "MAX_ITEMS", 20):
            resp = await self.create(self.selection(big), expect=400)
            self.assertIn("20", resp["detail"])
        empty = self.h.drive_a.add_dir("0", "empty")
        resp = await self.create(self.selection(empty), expect=400)
        self.assertIn("没有可分享的文件", resp["detail"])
        resp = await self.create(self.selection(self.movie), ttl_seconds=10, expect=400)
        self.assertIn("有效期", resp["detail"])
        resp = await self.create(self.selection(self.movie), max_challenges=-1, expect=400)
        self.assertIn("上限", resp["detail"])
        await self.create([], expect=422)
        self.h.set_settings("a", relay_url="")
        resp = await self.create(self.selection(self.movie), expect=400)
        self.assertIn("Relay", resp["detail"])
        self.assertEqual(self.h.relay.shares, {})

    def chain(self, depth, name="d"):
        """在根目录下建 depth 层目录 name0/name1/…，返回 (最上层 ID, 最深层 ID)。"""
        top = parent = self.h.drive_a.add_dir("0", f"{name}0")
        for i in range(1, depth):
            parent = self.h.drive_a.add_dir(parent, f"{name}{i}")
        return top, parent

    async def test_over_limit_paths_fail_with_named_path(self):
        a = self.h.drive_a
        # 33 层：第 33 层的文件让清单无效 → 明确报错并指出路径，而不是生成接收方会拒绝的清单
        top, leaf = self.chain(32, "deep")
        a.add_file(leaf, "f.bin", b"1" * 10)
        resp = await self.create(self.selection(top), expect=400)
        self.assertIn("32 层", resp["detail"])
        self.assertIn("deep0/deep1/", resp["detail"])
        self.assertIn("f.bin", resp["path"])
        # 恰好 32 层可以分享；同样深度下只有会被跳过的文件（缺 SHA1）不报错
        ok_root = a.add_dir("0", "ok")
        parent = ok_root
        for i in range(30):
            parent = a.add_dir(parent, f"o{i}")
        a.add_file(parent, "f.bin", b"2" * 10)                     # 32 段
        a.add_file(a.add_dir(parent, "deeper"), "x", b"3", with_hash=False)   # 33 段但会被跳过
        share = await self.create(self.selection(ok_root))
        self.assertEqual(share["file_count"], 1)
        self.assertEqual(self.decrypt(share)["empty_dirs"], [])
        # 名称超过 255 个字符 / 整个路径超过 1024 个字符（含文件时平铺模式同样拦截）
        long_file = a.add_file("0", "L" * 256 + ".mkv", b"4" * 10)
        resp = await self.create(self.selection(long_file), expect=400)
        self.assertIn("255", resp["detail"])
        self.assertIn("LLLL", resp["detail"])
        wide = a.add_dir("0", "W" * 250)
        parent = wide
        for i in range(4):
            parent = a.add_dir(parent, f"{i}" + "w" * 249)
        a.add_file(parent, "too_long.bin", b"5" * 10)
        resp = await self.create(self.selection(wide), expect=400)
        self.assertIn("1024", resp["detail"])
        # 旧宿主递归模式：无文件的超深/超长空目录同样会被检查并保留合法 32 层空目录
        self.h.contexts["a"]._permission_map = RECURSIVE_ONLY_PERMISSION_MAP
        rec_ok = await self.create(self.selection(ok_root))
        self.assertEqual(max(len(p.split("/")) for p in self.decrypt(rec_ok)["empty_dirs"]), 32)
        wide_empty = a.add_dir("0", "E" * 250)
        ep = wide_empty
        for i in range(4):
            ep = a.add_dir(ep, f"{i}" + "e" * 249)
        resp_e = await self.create(self.selection(wide_empty), expect=400)
        self.assertIn("1024", resp_e["detail"])
        self.h.contexts["a"]._permission_map = None
        await self.h.call("a", "DELETE", f"/shares/{rec_ok['share_id']}")
        self.assertEqual(len(self.h.relay.shares), 1)              # 只有合法的那一个建到了 Relay

    async def test_too_many_empty_dirs(self):
        root = self.h.drive_a.add_dir("0", "empties")
        for i in range(4):
            self.h.drive_a.add_dir(root, f"e{i}")
        self.h.drive_a.add_file(root, "f.bin", b"5" * 10)
        # 新宿主平铺模式忽略纯空子目录
        flat_share = await self.create(self.selection(root))
        self.assertEqual(self.decrypt(flat_share)["empty_dirs"], [])
        await self.h.call("a", "DELETE", f"/shares/{flat_share['share_id']}")
        # 旧宿主递归模式仍受 MAX_EMPTY_DIRS 上限约束并保留空目录
        self.h.contexts["a"]._permission_map = RECURSIVE_ONLY_PERMISSION_MAP
        with mock.patch.object(rapid_common, "MAX_EMPTY_DIRS", 3):
            resp = await self.create(self.selection(root), expect=400)
            self.assertIn("空目录数", resp["detail"])
            self.assertIn("3", resp["detail"])
        share = await self.create(self.selection(root))
        self.assertEqual(len(self.decrypt(share)["empty_dirs"]), 4)
        self.h.contexts["a"]._permission_map = None

    async def test_export_skips_names_that_cannot_be_code_lines(self):
        a = self.h.drive_a
        d = a.add_dir("0", "codes")
        a.add_file(d, "ok.mkv", b"6" * 10)
        a.add_file(d, "a|b.mkv", b"7" * 10)
        a.add_file(d, "line\nbreak.mkv", b"8" * 10)
        a.add_file(d, "sep\u2028x.mkv", b"9" * 10)
        deep_top, deep_leaf = self.chain(33, "x")
        a.add_file(deep_leaf, "deep.bin", b"0" * 10)
        exported = await self.h.call("a", "POST", "/codes/export", {
            "drive_id": 1, "parent_id": "0", "items": [{"id": d}, {"id": deep_top}]})
        self.assertEqual(exported["count"], 1)
        self.assertEqual(exported["total_size"], 10)
        reasons = {s["path"]: s["reason"] for s in exported["skipped"]}
        self.assertIn("|", reasons["codes/a|b.mkv"])
        self.assertIn("换行", reasons["codes/line\nbreak.mkv"])
        self.assertIn("换行", reasons["codes/sep\u2028x.mkv"])
        self.assertTrue(any("32 层" in r for r in reasons.values()))     # 导出时超限只跳过，不整体失败
        entries, errors = rapid_codec.parse_codes(exported["text"])
        self.assertEqual((len(entries), errors), (1, []))

    async def test_local_save_failure_discards_remote_share(self):
        store = self.h.plugins["a"].store
        real_write = store.write

        def failing(target):
            def write(rel, data):
                if rel.startswith(target):
                    raise OSError(28, "No space left on device")
                return real_write(rel, data)
            return write

        for target in ("shares/", "shares_index.json"):
            with mock.patch.object(store, "write", failing(target)):
                resp = await self.create(self.selection(self.movie), expect=500)
            self.assertIn("本地失败", resp["detail"], target)
            self.assertNotIn("撤销 Relay 上刚创建的分享也失败", resp["detail"])
            self.assertEqual(self.h.relay.shares, {}, target)         # Relay 上没有孤儿分享
            self.assertEqual(self.h.plugins["a"].shares.shares, {})
            self.assertEqual(list((store.root / "shares").glob("*.json")), [])
        deletes = [r for r in self.h.relay.requests if r[0] == "DELETE"]
        self.assertEqual([r[2] for r in deletes], [204, 204])

    async def test_bad_share_id_from_relay_is_discarded(self):
        self.h.relay.next_share_id = "bad/id!"
        resp = await self.create(self.selection(self.movie), expect=502)
        self.assertIn("格式不对", resp["detail"])
        self.assertEqual(self.h.relay.shares, {})                    # 用 URL 编码后的 ID 撤销成功
        self.assertEqual(self.h.plugins["a"].shares.shares, {})

    async def test_corrupt_index_is_quarantined_not_overwritten(self):
        sid = (await self.create(self.selection(self.movie)))["share_id"]
        await self.h.unload("a")
        index = self.h.contexts["a"].get_fs().root
        path = os.path.join(index, "shares_index.json")
        original = open(path, "rb").read()
        with open(path, "wb") as fh:
            fh.write(original[: len(original) // 2])                # 半截 JSON
        with self.assertLogs("test.rapid.plugin-a", "WARNING") as logs:
            await self.h.load("a", {1: self.h.drive_a})
        self.assertTrue(any("corrupt" in line for line in logs.output))
        corrupt = [n for n in os.listdir(index) if n.startswith("shares_index.json.corrupt-")]
        self.assertEqual(len(corrupt), 1)
        self.assertEqual(open(os.path.join(index, corrupt[0]), "rb").read(), original[: len(original) // 2])
        # 新建分享不会覆盖损坏文件的留档
        await self.create(self.selection(self.movie))
        self.assertTrue(os.path.exists(os.path.join(index, corrupt[0])))
        self.assertNotIn(sid, self.h.plugins["a"].shares.shares)

    async def test_malformed_records_are_skipped_on_load(self):
        good = (await self.create(self.selection(self.movie)))["share_id"]
        await self.h.unload("a")
        index = self.h.contexts["a"].get_fs().root
        path = os.path.join(index, "shares_index.json")
        data = json.load(open(path, encoding="utf-8"))
        broken = dict(data[good], share_id="brokenShare1")
        del broken["owner_secret"]
        data["brokenShare1"] = broken
        data["notAnObject1"] = "x"
        data["../escape"] = dict(data[good], share_id="../escape")
        json.dump(data, open(path, "w", encoding="utf-8"))
        with self.assertLogs("test.rapid.plugin-a", "WARNING") as logs:
            plugin = await self.h.load("a", {1: self.h.drive_a})    # 以前这里 KeyError，插件加载失败
        self.assertIn("brokenShare1", "\n".join(logs.output))
        self.assertEqual(set(plugin.shares.shares), {good})
        await wait_for(lambda: self.h.relay.online(good))
        backups = [n for n in os.listdir(index) if n.startswith("shares_index.json.corrupt-")]
        self.assertEqual(len(backups), 1)                            # 原文件（含被跳过的记录）留档
        self.assertIn("brokenShare1", json.load(open(os.path.join(index, backups[0]), encoding="utf-8")))

    async def test_old_host_and_non_115_drive(self):
        self.h.contexts["a"]._permission_map = OLD_PERMISSION_MAP
        resp = await self.create(self.selection(self.movie), expect=400)
        self.assertIn("宿主版本过旧", resp["detail"])
        self.h.contexts["a"]._permission_map = None
        self.h.contexts["a"]._types[1] = "google"
        resp = await self.create(self.selection(self.movie), expect=400)
        self.assertIn("115", resp["detail"])

    async def test_settings_test_relay(self):
        ok = await self.h.call("a", "POST", "/settings/test-relay", {"relay_url": self.h.relay.url + "/"})
        self.assertEqual(ok["relay_url"], self.h.relay.url)
        bad = await self.h.call("a", "POST", "/settings/test-relay", {"relay_url": "relay.example.com"}, expect=400)
        self.assertIn("http", bad["detail"])
        # P0-05 C：非当前配置、且未通过 check_relay_url 的地址（http / 局域网）须用户显式授权才测试
        refused = await self.h.call("a", "POST", "/settings/test-relay", {"relay_url": "http://127.0.0.1:9"},
                                    expect=400)
        self.assertTrue(refused.get("can_allow_private"))
        self.assertIn("局域网", refused["detail"])
        down = await self.h.call("a", "POST", "/settings/test-relay",
                                 {"relay_url": "http://127.0.0.1:9", "allow_private": True}, expect=502)
        self.assertIn("连接失败", down["detail"])

    async def test_relay_error_is_reported(self):
        await self.h.relay.stop()
        resp = await self.create(self.selection(self.movie), expect=502)
        self.assertIn("Relay", resp["detail"])
        await self.h.relay.start()  # 让清理阶段的 stop() 有东西可停

    async def test_pause_resume_revoke_and_connection_lifecycle(self):
        share = await self.create(self.selection(self.movie))
        sid = share["share_id"]
        hub = self.h.plugins["a"].shares.hub
        await wait_for(lambda: self.h.relay.online(sid))
        paused = await self.h.call("a", "POST", f"/shares/{sid}/pause")
        self.assertEqual(paused["state"], "paused")
        await wait_for(lambda: not self.h.relay.online(sid))
        self.assertIn([sid], self.h.relay.unregisters)
        await wait_for(lambda: not hub.connections)  # 没有活跃分享就断开
        resumed = await self.h.call("a", "POST", f"/shares/{sid}/resume")
        self.assertEqual(resumed["state"], "active")
        await wait_for(lambda: self.h.relay.online(sid))
        await self.h.call("a", "DELETE", f"/shares/{sid}")
        self.assertNotIn(sid, self.h.relay.shares)
        self.assertEqual((await self.h.call("a", "GET", "/shares"))["shares"], [])
        self.assertFalse(self.h.plugins["a"].store.read(f"shares/{sid}.json", None))
        await wait_for(lambda: not hub.connections)
        await self.h.call("a", "DELETE", f"/shares/{sid}", expect=404)

    async def test_revoke_when_relay_unreachable_needs_force(self):
        share = await self.create(self.selection(self.movie))
        sid = share["share_id"]
        # 配置中的 Relay 连不上：502 + can_force（保留原有覆盖）
        await self.h.relay.stop()
        try:
            resp = await self.h.call("a", "DELETE", f"/shares/{sid}", expect=502)
            self.assertTrue(resp["can_force"])
        finally:
            await self.h.relay.start()
        # P0-05 C：分享所在 Relay 已不是配置的 Relay、且未通过 check_relay_url（http / 局域网）：
        # 不发送 owner_secret，直接 400 + can_force，只允许用户确认后强制删除本地记录
        self.h.plugins["a"].shares.shares[sid]["relay_url"] = "http://127.0.0.1:9"
        resp = await self.h.call("a", "DELETE", f"/shares/{sid}", expect=400)
        self.assertTrue(resp["can_force"])
        self.assertIn("强制删除", resp["detail"])
        await self.h.call("a", "DELETE", f"/shares/{sid}?force=true")
        self.assertEqual((await self.h.call("a", "GET", "/shares"))["shares"], [])

    async def test_reconnect_reregisters_and_rejected_marks_expired(self):
        s1 = (await self.create(self.selection(self.movie)))["share_id"]
        s2 = (await self.create(self.selection(self.show)))["share_id"]
        await wait_for(lambda: self.h.relay.online(s1) and self.h.relay.online(s2))
        before = len(self.h.relay.registers)
        await self.h.relay.kick()
        await wait_for(lambda: self.h.relay.online(s1) and self.h.relay.online(s2))
        self.assertGreater(len(self.h.relay.registers), before)
        self.assertEqual({s["share_id"] for s in self.h.relay.registers[-1]["shares"]}, {s1, s2})
        # Relay 侧分享消失（过期清理）→ 重连 register 被拒 → 本地标记失效
        self.h.relay.shares.pop(s1)
        await self.h.relay.kick()
        shares = self.h.plugins["a"].shares
        await wait_for(lambda: shares.shares[s1]["status"] == "expired")
        await wait_for(lambda: self.h.relay.online(s2))
        states = {s["share_id"]: s["state"] for s in (await self.h.call("a", "GET", "/shares"))["shares"]}
        self.assertEqual(states, {s1: "expired", s2: "active"})
        await self.h.call("a", "POST", f"/shares/{s1}/resume", expect=400)

    async def test_shares_survive_reload(self):
        sid = (await self.create(self.selection(self.movie)))["share_id"]
        await wait_for(lambda: self.h.relay.online(sid))
        await self.h.unload("a")
        await wait_for(lambda: not self.h.relay.online(sid))
        await self.h.load("a", {1: self.h.drive_a})
        await wait_for(lambda: self.h.relay.online(sid))

    async def test_part_c_flat_adaptive_request_reduction_wide_mid_and_sparse_trees(self):
        """1.2 自适应平铺路径还原：浅宽 100 目录=2 请求、中层 5×4 剧集=7 请求、50 空目录+深路径=2 请求。"""
        a = self.h.drive_a
        counts = {"flat": 0, "detail": 0, "list": 0, "anc": 0}
        orig_flat = a.list_files_flat_detail
        orig_detail = a.list_files_detail
        orig_list = a.list_files
        orig_anc = a.get_ancestors

        async def wrap_flat(*args, **kwargs):
            counts["flat"] += 1
            return await orig_flat(*args, **kwargs)

        async def wrap_detail(*args, **kwargs):
            counts["detail"] += 1
            return await orig_detail(*args, **kwargs)

        async def wrap_list(*args, **kwargs):
            counts["list"] += 1
            return await orig_list(*args, **kwargs)

        async def wrap_anc(*args, **kwargs):
            counts["anc"] += 1
            return await orig_anc(*args, **kwargs)

        a.list_files_flat_detail = wrap_flat
        a.list_files_detail = wrap_detail
        a.list_files = wrap_list
        a.get_ancestors = wrap_anc

        # 1) 浅宽电影库：100 个子目录各 1 个文件 → 仅 1 次 flat_detail + 1 次 detail(root) = 2 次请求
        wide_root = a.add_dir("0", "Movies100")
        for i in range(100):
            sub = a.add_dir(wide_root, f"M{i:03d}")
            a.add_file(sub, f"m{i:03d}.mkv", i.to_bytes(4, "big"), in_cloud=False)
        s1 = await self.create([{"id": wide_root, "name": "Movies100", "is_dir": True}])
        self.assertEqual(s1["file_count"], 100)
        self.assertEqual(counts, {"flat": 1, "detail": 1, "list": 0, "anc": 0})

        # 2) 中层剧集：5 部剧 × 4 季（20 叶子目录）→ 1 flat + 1 detail(root) + 5 detail(show) = 7 请求
        for k in counts:
            counts[k] = 0
        tv_root = a.add_dir("0", "TVRoot")
        for i in range(5):
            sh = a.add_dir(tv_root, f"Show{i}")
            for j in range(4):
                sn = a.add_dir(sh, f"S{j:02d}")
                a.add_file(sn, "ep.mkv", bytes([i, j, 1, 2]), in_cloud=False)
        s2 = await self.create([{"id": tv_root, "name": "TVRoot", "is_dir": True}])
        self.assertEqual(s2["file_count"], 20)
        self.assertEqual(counts, {"flat": 1, "detail": 6, "list": 0, "anc": 0})

        # 3) 稀疏深树：50 个空兄弟目录 + 1 条 5 层深路径 → 直接切 get_ancestors，1 flat + 1 anc = 2 请求
        for k in counts:
            counts[k] = 0
        sparse_root = a.add_dir("0", "SparseRoot")
        for i in range(50):
            a.add_dir(sparse_root, f"Empty{i}")
        cur = sparse_root
        for lv in range(5):
            cur = a.add_dir(cur, f"L{lv}")
        a.add_file(cur, "deep.mkv", b"deep-payload", in_cloud=False)
        s3 = await self.create([{"id": sparse_root, "name": "SparseRoot", "is_dir": True}])
        self.assertEqual(s3["file_count"], 1)
        self.assertEqual(self.decrypt(s3)["items"][0]["path"], "SparseRoot/L0/L1/L2/L3/L4/deep.mkv")
        self.assertEqual(counts, {"flat": 1, "detail": 0, "list": 0, "anc": 1})

    async def test_part_c_root_id_zero_rejected_and_rate_limit_propagates_429(self):
        """P0-2 / 用户决策 1 + P1-5：禁止选中根目录 id='0' 走平铺快捷通道；DriveRateLimitError 透传 HTTP 429。"""
        resp = await self.create([{"id": "0", "name": "根目录", "is_dir": True}], expect=400)
        self.assertIn("没有可分享的文件", resp["detail"])
        self.assertIn("根目录", resp["skipped"][0]["reason"])

        self.h.drive_a.rate_limited = True
        try:
            r_share = await self.create([{"id": self.show, "name": "Show", "is_dir": True}], expect=429)
            self.assertIn("频率限制", r_share["detail"])
            r_export = await self.h.call("a", "POST", "/codes/export", {
                "drive_id": 1, "parent_id": "0", "items": [{"id": self.show, "is_dir": True}],
            }, expect=429)
            self.assertIn("频率限制", r_export["detail"])
            r_browse = await self.h.call("a", "GET", "/drives/1/browse?parent_id=0", expect=429)
            self.assertIn("频率限制", r_browse["detail"])
        finally:
            self.h.drive_a.rate_limited = False

    async def test_part_c_flat_dir_dir_collision_parent_child_and_over_cap_fallback_cleanly(self):
        """P0-3 / P1-2：同名目录冲突、父子重复选、平铺超宽容上限均丢弃半截状态干净回退独立递归。"""
        a = self.h.drive_a
        # 1) 同名目录冲突（同一父目录下两个同名子目录）
        dup_root = a.add_dir("0", "DupDirs")
        d1 = a.add_dir(dup_root, "SameSub")
        d2 = a.add_dir(dup_root, "SameSub")
        a.add_file(d1, "a.mkv", b"dir1-a", in_cloud=False)
        a.add_file(d2, "b.mkv", b"dir2-b", in_cloud=False)
        s_dup = await self.create([{"id": dup_root, "name": "DupDirs", "is_dir": True}])
        self.assertEqual(
            {i["path"] for i in self.decrypt(s_dup)["items"]},
            {"DupDirs/SameSub/a.mkv", "DupDirs/SameSub/b.mkv"},
        )

        # 2) 父子目录同时选中 → 回退递归，绝不泄露或重复错乱
        parent_d = a.add_dir("0", "ParentD")
        child_d = a.add_dir(parent_d, "ChildD")
        a.add_file(child_d, "c.mkv", b"child-c", in_cloud=False)
        s_pc = await self.create([
            {"id": parent_d, "name": "ParentD", "is_dir": True},
            {"id": child_d, "name": "ChildD", "is_dir": True, "parent_id": parent_d},
        ])
        self.assertEqual(
            {i["path"] for i in self.decrypt(s_pc)["items"]},
            {"ParentD/ChildD/c.mkv", "ChildD/c.mkv"},
        )

        # 3) 命中 DriveListLimitError 超宽容上限 → 干净回退递归精确统计有效文件
        orig_flat = a.list_files_flat_detail

        async def over_cap(folder_id="0", *, max_items=None):
            raise DriveListLimitError("over cap")

        a.list_files_flat_detail = over_cap
        try:
            s_fb = await self.create([{"id": self.show, "name": "Show", "is_dir": True}])
            self.assertEqual(s_fb["file_count"], 2)
        finally:
            a.list_files_flat_detail = orig_flat

    async def test_astra_p0_2_recursive_and_flat_fallback_mid_walk_root_fallback_blocked_for_share_and_export(self):
        """Astra P0-2：旧宿主递归、中间宿主平铺同名冲突/超限回退期间子目录失效回落根盘时，
        普通分享与 /codes/export 均必须拦截，绝不泄露根目录私人文件；缺 get_ancestors 的远古宿主显式报错。"""
        from rapid_upload_fakes import FakeFile

        a = self.h.drive_a
        secret = a.add_file("0", "PrivateRootSecret.mkv", b"top-secret-root-file", in_cloud=False)

        async def _assert_blocked_both(items, target_sub_id, perm_map, *, force_flat_limit=False):
            orig_list = a.list_files
            orig_flat = a.list_files_flat
            orig_perm = self.h.contexts["a"]._permission_map
            saved_node = a.nodes[target_sub_id]

            async def _spoofed_list(parent_id="0"):
                if str(parent_id) == str(target_sub_id):
                    # 模拟进入递归子目录瞬间目录被删，115 回落返回根盘私人文件并伪装 parent_id=target_sub_id
                    a.nodes.pop(target_sub_id, None)
                    return [FakeFile(
                        id=secret.id, name=secret.name, size=secret.size, is_dir=False,
                        parent_id=str(target_sub_id), content_hash=secret.content_hash,
                        download_id=secret.download_id,
                    )]
                return await orig_list(parent_id)

            async def _over_cap_flat(folder_id="0", *, max_items=None):
                raise DriveListLimitError("flat over cap")

            self.h.contexts["a"]._permission_map = perm_map
            a.list_files = _spoofed_list
            if force_flat_limit:
                a.list_files_flat = _over_cap_flat
            try:
                # 每次调用前恢复子目录节点，验证 share 与 /codes/export 都被独立拦截
                a.nodes[target_sub_id] = saved_node
                r_share = await self.create(items, expect=502)
                self.assertNotIn("PrivateRootSecret.mkv", json.dumps(r_share, ensure_ascii=False))

                a.nodes[target_sub_id] = saved_node
                r_export = await self.h.call("a", "POST", "/codes/export", {
                    "drive_id": 1, "parent_id": "0", "items": items,
                }, expect=502)
                self.assertNotIn("PrivateRootSecret.mkv", json.dumps(r_export, ensure_ascii=False))
            finally:
                a.nodes[target_sub_id] = saved_node
                a.list_files = orig_list
                a.list_files_flat = orig_flat
                self.h.contexts["a"]._permission_map = orig_perm

        # 1) 旧宿主（无 list_files_flat*、无 list_files_detail，仅 list_files + get_ancestors）
        old_root = a.add_dir("0", "OldHostRoot")
        old_sub = a.add_dir(old_root, "S01")
        a.add_file(old_sub, "ok.mkv", b"old-ok", in_cloud=False)
        await _assert_blocked_both(
            [{"id": old_root, "name": "OldHostRoot", "is_dir": True}],
            old_sub,
            RECURSIVE_ONLY_PERMISSION_MAP,
        )

        # 中间宿主（有 list_files_flat + get_ancestors，无 list_files_detail*）
        intermediate_perm = {
            **RECURSIVE_ONLY_PERMISSION_MAP,
            "drive.list": ["list_files", "list_files_flat", "resolve_path", "get_quota", "get_ancestors"],
        }

        # 2) 中间宿主平铺同名目录冲突回退递归期间子目录失效
        col_root = a.add_dir("0", "ColRoot")
        col_s1 = a.add_dir(col_root, "Dup")
        col_s2 = a.add_dir(col_root, "Dup")
        a.add_file(col_s1, "c1.mkv", b"col-1", in_cloud=False)
        a.add_file(col_s2, "c2.mkv", b"col-2", in_cloud=False)
        await _assert_blocked_both(
            [{"id": col_root, "name": "ColRoot", "is_dir": True}],
            col_s2,
            intermediate_perm,
        )

        # 3) 中间宿主平铺超宽容上限回退递归期间子目录失效
        cap_root = a.add_dir("0", "CapRoot")
        cap_sub = a.add_dir(cap_root, "CapSub")
        a.add_file(cap_sub, "cap.mkv", b"cap-file", in_cloud=False)
        await _assert_blocked_both(
            [{"id": cap_root, "name": "CapRoot", "is_dir": True}],
            cap_sub,
            intermediate_perm,
            force_flat_limit=True,
        )

        # 4) 缺少 get_ancestors 且缺少 list_files_detail 的旧宿主 → 显式拒绝目录扫描（400 HostTooOld）
        no_anc_perm = {
            **RECURSIVE_ONLY_PERMISSION_MAP,
            "drive.list": ["list_files", "resolve_path", "get_quota"],
        }
        orig_perm = self.h.contexts["a"]._permission_map
        self.h.contexts["a"]._permission_map = no_anc_perm
        try:
            r_old = await self.create([{"id": old_root, "name": "OldHostRoot", "is_dir": True}], expect=400)
            self.assertIn("get_ancestors", r_old["detail"])
            r_old_exp = await self.h.call("a", "POST", "/codes/export", {
                "drive_id": 1, "parent_id": "0",
                "items": [{"id": old_root, "name": "OldHostRoot", "is_dir": True}],
            }, expect=400)
            self.assertIn("get_ancestors", r_old_exp["detail"])
        finally:
            self.h.contexts["a"]._permission_map = orig_perm

    async def test_astra_p2_3_and_p1_5_and_p2_4_flat_frontier_cycle_invalid_subdir_and_explicit_empty_root(self):
        """Astra P1-5 / P2-3 / P2-4：
        (1) 平铺下非法单级子目录名 Bad\\Sub 必须按名称不支持跳过，绝不规范化为 Bad/Sub 发布；
        (2) frontier 自引用 / 祖先回环报 502 有界终止，同 CID 多路径安全回退递归；
        (3) 显式选中的空根目录与有效文件混选时，平铺模式保留该显式空根（深层空子目录仍忽略）。"""
        from devrt.stubs import ListDetailResult
        from rapid_upload_fakes import FakeFile

        a = self.h.drive_a

        # 1) P1-5：合法根下含反斜杠子目录 Bad\Sub → 跳过而非变成 Bad/Sub
        p15_root = a.add_dir("0", "ValidRoot")
        good_sub = a.add_dir(p15_root, "GoodSub")
        bad_sub = a.add_dir(p15_root, "Bad\\Sub")
        a.add_file(good_sub, "ok.mkv", b"good-sub-ok", in_cloud=False)
        a.add_file(bad_sub, "bad.mkv", b"bad-sub-skip", in_cloud=False)
        s_p15 = await self.create([{"id": p15_root, "name": "ValidRoot", "is_dir": True}])
        m_p15 = self.decrypt(s_p15)
        self.assertEqual([i["path"] for i in m_p15["items"]], ["ValidRoot/GoodSub/ok.mkv"])
        self.assertTrue(any("Bad\\Sub" in s["path"] and "名称不支持" in s["reason"] for s in s_p15["skipped"]))

        # 2a) P2-3：frontier 发现自引用子目录（child.id == root_id）→ 报 502 有界终止
        cyc_root = a.add_dir("0", "CycleRoot")
        cyc_sub = a.add_dir(cyc_root, "RealSub")
        a.add_file(cyc_sub, "f.mkv", b"cycle-f", in_cloud=False)
        # 再加一个兄弟目录确保 len(frontier) < len(unresolved) 触发 frontier 展开
        cyc_sub2 = a.add_dir(cyc_root, "RealSub2")
        a.add_file(cyc_sub2, "f2.mkv", b"cycle-f2", in_cloud=False)
        orig_detail = a.list_files_detail

        async def _self_ref_detail(parent_id="0"):
            res = await orig_detail(parent_id)
            if str(parent_id) == str(cyc_root):
                return ListDetailResult(
                    files=list(res.files) + [FakeFile(id=cyc_root, name="LoopSelf", is_dir=True, parent_id=cyc_root)],
                    ancestors=res.ancestors,
                )
            return res

        a.list_files_detail = _self_ref_detail
        try:
            r_self = await self.create([{"id": cyc_root, "name": "CycleRoot", "is_dir": True}], expect=502)
            self.assertIn("回环", r_self["detail"])
        finally:
            a.list_files_detail = orig_detail

        # 2b) P2-3：祖先链存在重复 CID 回环 → get_ancestors 分支报 502 有界终止
        sp_root = a.add_dir("0", "LoopAncRoot")
        sp_sub = a.add_dir(sp_root, "DeepSub")
        a.add_file(sp_sub, "leaf.mkv", b"anc-loop", in_cloud=False)
        orig_anc = a.get_ancestors

        async def _cyclic_anc(folder_id):
            if str(folder_id) == str(sp_sub):
                return [
                    {"id": sp_root, "name": "LoopAncRoot"},
                    {"id": sp_sub, "name": "DeepSub"},
                    {"id": sp_root, "name": "LoopAncRoot"},
                    {"id": sp_sub, "name": "DeepSub"},
                ]
            return await orig_anc(folder_id)

        a.get_ancestors = _cyclic_anc
        try:
            await self.create([{"id": sp_root, "name": "LoopAncRoot", "is_dir": True}], expect=502)
        finally:
            a.get_ancestors = orig_anc

        # 2c) P2-3：frontier 发现同 CID 对应不同路径 → 干净回退递归，不产生错误缓存
        dup_cid_root = a.add_dir("0", "DupCidRoot")
        dc_s1 = a.add_dir(dup_cid_root, "S1")
        dc_s2 = a.add_dir(dup_cid_root, "S2")
        a.add_file(dc_s1, "x1.mkv", b"dc-1", in_cloud=False)
        a.add_file(dc_s2, "x2.mkv", b"dc-2", in_cloud=False)
        seen_once = [False]

        async def _dup_cid_detail(parent_id="0"):
            res = await orig_detail(parent_id)
            if str(parent_id) == str(dup_cid_root) and not seen_once[0]:
                seen_once[0] = True
                return ListDetailResult(
                    files=list(res.files) + [FakeFile(id=dc_s1, name="AliasS1", is_dir=True, parent_id=dup_cid_root)],
                    ancestors=res.ancestors,
                )
            return res

        a.list_files_detail = _dup_cid_detail
        try:
            s_dc = await self.create([{"id": dup_cid_root, "name": "DupCidRoot", "is_dir": True}])
            self.assertEqual(
                {i["path"] for i in self.decrypt(s_dc)["items"]},
                {"DupCidRoot/S1/x1.mkv", "DupCidRoot/S2/x2.mkv"},
            )
        finally:
            a.list_files_detail = orig_detail

        # 3) P2-4：显式空根目录 + 有效文件混选 → 保留显式空根，同时仍忽略非空根内的深层空子目录
        empty_root = a.add_dir("0", "ExplicitEmpty")
        s_emp = await self.create([
            {"id": empty_root, "name": "ExplicitEmpty", "is_dir": True},
            {"id": self.show, "name": "Show", "is_dir": True},
            {"id": self.movie.id, "name": "movie.mkv", "is_dir": False},
        ])
        m_emp = self.decrypt(s_emp)
        self.assertEqual(m_emp["empty_dirs"], ["ExplicitEmpty"])

    async def test_astra_r2_p1_1_intermediate_host_single_file_and_frontier_root_fallback_blocked(self):
        """Astra P1-R2-1：中间宿主（有 list_files_flat + get_ancestors，无 list_files_detail*）普通分享与导出：
        (1) 选中非根单文件，原父目录失效回落根盘且同文件已移至根盘 → 必须 502 拦截，绝不分享或导出；
        (2) 平铺 frontier 展开期间子目录失效回落根盘 → 必须 502 拦截，绝不泄露根盘私人文件。"""
        from rapid_upload_fakes import FakeFile

        a = self.h.drive_a
        intermediate_perm = {
            **RECURSIVE_ONLY_PERMISSION_MAP,
            "drive.list": ["list_files", "list_files_flat", "resolve_path", "get_quota", "get_ancestors"],
        }
        orig_perm = self.h.contexts["a"]._permission_map
        orig_list = a.list_files

        # 1) 单文件场景：非根父目录 P 失效，选中文件 F 已移至根盘 "0"，list_files(P) 伪装回落返回根盘 F
        p_dir = a.add_dir("0", "NonRootParent")
        solo = a.add_file(p_dir, "MovedSolo.mkv", b"moved-solo-secret", in_cloud=False)
        saved_p = a.nodes[p_dir]
        self.h.contexts["a"]._permission_map = intermediate_perm

        async def _spoofed_parent_list(parent_id="0"):
            if str(parent_id) == str(p_dir):
                # 前置校验通过后、list_files 返回前删除 P 并将 F 移至根盘，返回伪装 parent_id=p_dir 的根盘列表
                a.nodes.pop(p_dir, None)
                solo.parent_id = "0"
                return [FakeFile(
                    id=solo.id, name=solo.name, size=solo.size, is_dir=False,
                    parent_id=str(p_dir), content_hash=solo.content_hash,
                    download_id=solo.download_id,
                )]
            return await orig_list(parent_id)

        a.list_files = _spoofed_parent_list
        try:
            # 分享拦截
            a.nodes[p_dir] = saved_p
            solo.parent_id = p_dir
            r_sh = await self.create(
                [{"id": solo.id, "name": solo.name, "is_dir": False, "parent_id": p_dir}],
                parent_id=p_dir,
                expect=502,
            )
            self.assertNotIn("MovedSolo.mkv", json.dumps(r_sh, ensure_ascii=False))

            # 导出拦截
            a.nodes[p_dir] = saved_p
            solo.parent_id = p_dir
            r_ex = await self.h.call("a", "POST", "/codes/export", {
                "drive_id": 1, "parent_id": p_dir,
                "items": [{"id": solo.id, "name": solo.name, "is_dir": False, "parent_id": p_dir}],
            }, expect=502)
            self.assertNotIn("MovedSolo.mkv", json.dumps(r_ex, ensure_ascii=False))
        finally:
            a.nodes[p_dir] = saved_p
            solo.parent_id = p_dir
            a.list_files = orig_list

        # 2) 中间宿主自适应 frontier 展开子目录期间目录失效回落根盘 → 分享与导出均 502 拦截
        secret = a.add_file("0", "FrontierRootSecret.mkv", b"frontier-secret", in_cloud=False)
        fr_root = a.add_dir("0", "FrontierRoot")
        fr_s1 = a.add_dir(fr_root, "S1")
        fr_s2 = a.add_dir(fr_root, "S2")
        # S1 下放 3 个叶子目录，确保展开 fr_root 后 len(frontier)=2 < len(unresolved)=3，真正展开 S1
        for k in range(3):
            dk = a.add_dir(fr_s1, f"D{k}")
            a.add_file(dk, f"x{k}.mkv", f"fr-{k}".encode(), in_cloud=False)
        a.add_file(fr_s2, "x_s2.mkv", b"fr-s2", in_cloud=False)
        saved_s1 = a.nodes[fr_s1]

        async def _spoofed_frontier_list(parent_id="0"):
            if str(parent_id) == str(fr_s1):
                a.nodes.pop(fr_s1, None)
                return [FakeFile(
                    id=secret.id, name=secret.name, size=secret.size, is_dir=False,
                    parent_id=str(fr_s1), content_hash=secret.content_hash,
                    download_id=secret.download_id,
                )]
            return await orig_list(parent_id)

        a.list_files = _spoofed_frontier_list
        try:
            a.nodes[fr_s1] = saved_s1
            r_fr_sh = await self.create([{"id": fr_root, "name": "FrontierRoot", "is_dir": True}], expect=502)
            self.assertNotIn("FrontierRootSecret.mkv", json.dumps(r_fr_sh, ensure_ascii=False))

            a.nodes[fr_s1] = saved_s1
            r_fr_ex = await self.h.call("a", "POST", "/codes/export", {
                "drive_id": 1, "parent_id": "0",
                "items": [{"id": fr_root, "name": "FrontierRoot", "is_dir": True}],
            }, expect=502)
            self.assertNotIn("FrontierRootSecret.mkv", json.dumps(r_fr_ex, ensure_ascii=False))
        finally:
            a.nodes[fr_s1] = saved_s1
            a.list_files = orig_list
            self.h.contexts["a"]._permission_map = orig_perm


if __name__ == "__main__":
    unittest.main()
