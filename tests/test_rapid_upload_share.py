"""分享方 A：创建分享（递归 / 平铺顶层 / 跳过规则 / 上限 / 加密上传 / 本地映射），暂停、恢复、撤销与 WS 生命周期。"""

import json
import os
import tempfile
import unittest
from unittest import mock

from rapid_upload_fakes import OLD_PERMISSION_MAP, Harness, wait_for

import rapid_codec
import rapid_common
import rapid_crypto as rc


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
        self.assertEqual(sorted(manifest["empty_dirs"]), ["Show/Deep/Er/Leaf", "Show/Extras", "Show/OnlySkipped"])
        self.assertEqual(manifest["title"], "Show 等 2 项")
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

    async def test_limits_and_validation(self):
        big = self.h.drive_a.add_dir("0", "big")
        for i in range(5001):
            self.h.drive_a.add_file(big, f"f{i:05d}", i.to_bytes(4, "big"), in_cloud=False)
        resp = await self.create(self.selection(big), expect=400)
        self.assertIn("5000", resp["detail"])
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
        self.assertEqual(max(len(p.split("/")) for p in self.decrypt(share)["empty_dirs"]), 32)
        # 名称超过 255 个字符 / 整个路径超过 1024 个字符
        long_file = a.add_file("0", "L" * 256 + ".mkv", b"4" * 10)
        resp = await self.create(self.selection(long_file), expect=400)
        self.assertIn("255", resp["detail"])
        self.assertIn("LLLL", resp["detail"])
        wide = a.add_dir("0", "W" * 250)
        parent = wide
        for i in range(4):
            parent = a.add_dir(parent, f"{i}" + "w" * 249)
        resp = await self.create(self.selection(wide), expect=400)
        self.assertIn("1024", resp["detail"])
        self.assertEqual(len(self.h.relay.shares), 1)              # 只有合法的那一个建到了 Relay

    async def test_too_many_empty_dirs(self):
        root = self.h.drive_a.add_dir("0", "empties")
        for i in range(4):
            self.h.drive_a.add_dir(root, f"e{i}")
        self.h.drive_a.add_file(root, "f.bin", b"5" * 10)
        with mock.patch.object(rapid_common, "MAX_EMPTY_DIRS", 3):
            resp = await self.create(self.selection(root), expect=400)
            self.assertIn("空目录数", resp["detail"])
            self.assertIn("3", resp["detail"])
        share = await self.create(self.selection(root))
        self.assertEqual(len(self.decrypt(share)["empty_dirs"]), 4)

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


if __name__ == "__main__":
    unittest.main()
