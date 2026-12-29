"""端到端：A（分享）与 B（接收）都跑真实插件代码，经假 Relay（HTTP + WS）与假 115 云完成秒传。

覆盖：预览 / 提取码 / 目录树还原（含空目录）/ 状态 2、1、7（整文件、preid、随机区间、多轮）/
同名同 SHA1 跳过 / share_offline 与重试 / 429、504 退避重来 / auth_expired 暂停与继续 /
重启标记中断 / 取消 / 旧分享码导入导出 / 旧宿主检测 / SSRF。
"""

import asyncio
import os
import tempfile
import unittest

from rapid_upload_fakes import (
    OLD_PERMISSION_MAP,
    DriveAuthError,
    FakeDrive115,
    FakeFile,
    Harness,
    OldHostDrive,
    sha1_hex,
    wait_for,
)


class E2EBase(unittest.IsolatedAsyncioTestCase):
    b_kwargs: dict = {}

    async def asyncSetUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.h = Harness(self.temp.name)
        a = self.h.drive_a
        self.blobs = {
            "random": os.urandom(400_000),
            "whole": os.urandom(150_000),
            "direct": os.urandom(80_000),
            "two_rounds": os.urandom(500_000),
            "preid_range": os.urandom(300_000),
            "tail": os.urandom(70_000),
            "ghost": os.urandom(20_000),
        }
        self.show = a.add_dir("0", "Show")
        s1 = a.add_dir(self.show, "Season 1")
        self.files = {
            "random": a.add_file(s1, "E01.mkv", self.blobs["random"]),
            "whole": a.add_file(s1, "E02.mkv", self.blobs["whole"]),
            "two_rounds": a.add_file(s1, "E03.mkv", self.blobs["two_rounds"]),
            "preid_range": a.add_file(s1, "E04.mkv", self.blobs["preid_range"]),
            "tail": a.add_file(s1, "E05.mkv", self.blobs["tail"]),
            "ghost": a.add_file(s1, "ghost.bin", self.blobs["ghost"], in_cloud=False),
        }
        a.add_dir(self.show, "Extras")
        self.files["direct"] = a.add_file("0", "movie.mkv", self.blobs["direct"])
        await self.h.start(**self.b_kwargs)
        self.addAsyncCleanup(self.h.close)
        self.inbox = self.h.drive_b.add_dir("0", "Inbox")

    def policy(self, key, ranges):
        self.h.drive_b.policies[self.files[key].content_hash] = ranges

    def default_policies(self):
        self.policy("random", [(5000, 70_000)])
        self.policy("whole", [(0, 150_000 - 1)])
        self.policy("direct", [])
        self.policy("two_rounds", [(1000, 9999), (400_000, 499_999)])
        self.policy("preid_range", [(0, 131071)])
        self.policy("tail", [(70_000 - 100, 70_000 - 1)])

    async def share(self, password=""):
        items = [{"id": self.show}, {"id": self.files["direct"].id}]
        share = await self.h.call("a", "POST", "/shares", {
            "drive_id": 1, "parent_id": "0", "items": items, "password": password,
        })
        await wait_for(lambda: self.h.relay.online(share["share_id"]))
        return share

    async def receive(self, text, password="", expect=200, **extra):
        body = {"text": text, "password": password, "drive_id": 2, "parent_id": self.inbox,
                "target_label": "/Inbox", **extra}
        task = await self.h.call("b", "POST", "/receive/tasks", body, expect=expect)
        if expect != 200:
            return task
        return await self.h.wait_task(task["id"])

    def statuses(self, task):
        return {i["path"]: i["status"] for i in task["items"]}


class ReceiveFlowTests(E2EBase):
    async def test_full_flow_with_password(self):
        self.default_policies()
        share = await self.share(password="pw12")
        link = share["link"]

        need = await self.h.call("b", "POST", "/receive/preview", {"text": link})
        self.assertTrue(need["need_password"])
        self.assertEqual(need["relay_host"], self.h.relay.url.split("//")[1])
        self.assertNotIn("auth_token", need)
        wrong = await self.h.call("b", "POST", "/receive/preview", {"text": link, "password": "nope"},
                                  expect=400)
        self.assertIn("提取码错误", wrong["detail"])
        preview = await self.h.call("b", "POST", "/receive/preview", {"text": link, "password": " pw12 "})
        self.assertEqual(preview["file_count"], 7)
        # 新宿主平铺扫描忽略深层纯空子目录（旧宿主递归模式由下方独立用例覆盖空目录还原）
        self.assertEqual(preview["empty_dirs"], [])
        self.assertEqual(preview["relay_host"], self.h.relay.url.split("//")[1])
        self.assertTrue(preview["online"])
        self.assertNotIn("auth_token", preview)
        self.assertNotIn("mac_key", preview)

        task = await self.receive(link, password="pw12")
        self.assertEqual(task["status"], "done", task)
        st = self.statuses(task)
        self.assertEqual(st.pop("Show/Season 1/ghost.bin"), "unavailable")
        self.assertEqual(set(st.values()), {"success"}, task)
        self.assertEqual(task["counts"]["success"], 6)
        self.assertEqual(task["counts"]["unavailable"], 1)

        tree = self.h.drive_b.tree(self.inbox)
        self.assertEqual(tree["Show/Season 1/E01.mkv"], sha1_hex(self.blobs["random"]))
        self.assertEqual(tree["movie.mkv"], sha1_hex(self.blobs["direct"]))
        self.assertNotIn("Show/Season 1/ghost.bin", tree)

        # 只有随机区间走了 Relay；整文件 / 直秒不打扰 A
        hashed = sorted((s, e) for _, s, e in self.h.drive_a.hash_calls)
        self.assertEqual(hashed, sorted([(5000, 70_000), (1000, 9999), (400_000, 499_999), (0, 131071),
                                         (69_900, 69_999)]))
        self.assertEqual(len(self.h.relay.forwarded), 5)
        listed = (await self.h.call("a", "GET", "/shares"))["shares"][0]
        self.assertEqual(listed["used_challenges"], 5)

        # 再收一次：同名同 SHA1 全部跳过，不调 115 秒传
        calls = len(self.h.drive_b.calls)
        again = await self.receive(link, password="pw12")
        st = self.statuses(again)
        self.assertEqual(st.pop("Show/Season 1/ghost.bin"), "unavailable")
        self.assertEqual(set(st.values()), {"skipped"})
        self.assertEqual(len(self.h.drive_b.calls) - calls, 1)  # 只有 ghost.bin 真的问了 115

    async def test_old_host_recursive_share_preserves_and_restores_empty_dirs(self):
        """旧宿主缺少 list_files_flat* 回退递归模式时，分享端保留空目录且接收端完整建出。"""
        self.default_policies()
        self.h.contexts["a"]._permission_map = {
            "drive.list": ["list_files", "resolve_path", "get_quota", "get_ancestors"],
            "drive.download": ["download_file", "hash_range"],
        }
        share = await self.share()
        preview = await self.h.call("b", "POST", "/receive/preview", {"text": share["link"]})
        self.assertEqual(preview["empty_dirs"], ["Show/Extras"])
        task = await self.receive(share["link"])
        self.assertEqual(task["status"], "done", task)
        self.assertIsNone(self.h.drive_b.tree(self.inbox)["Show/Extras"])

    async def test_selection_compact_code_and_listing(self):
        self.default_policies()
        share = await self.share()
        preview = await self.h.call("b", "POST", "/receive/preview", {"text": share["compact_code"]})
        ids = [i["id"] for i in preview["items"] if i["path"].startswith("Show/Season 1/E0")][:2]
        task = await self.receive(share["compact_code"], selected_item_ids=ids)
        self.assertEqual(task["total"], 2)
        self.assertEqual(set(self.statuses(task).values()), {"success"})
        self.assertEqual(task["empty_dirs"], [])
        tasks = (await self.h.call("b", "GET", "/receive/tasks"))["tasks"]
        self.assertEqual(tasks[0]["id"], task["id"])
        self.assertNotIn("source", tasks[0])
        await self.h.call("b", "DELETE", f"/receive/tasks/{task['id']}", expect=204)
        await self.h.call("b", "GET", f"/receive/tasks/{task['id']}", expect=404)

    async def test_share_offline_then_retry(self):
        self.default_policies()
        share = await self.share()
        sid = share["share_id"]
        await self.h.call("a", "POST", f"/shares/{sid}/pause")
        await wait_for(lambda: not self.h.relay.online(sid))
        task = await self.receive(share["link"])
        st = self.statuses(task)
        self.assertEqual(st["Show/Season 1/E01.mkv"], "share_offline")
        self.assertEqual(st["Show/Season 1/E02.mkv"], "success")   # 整文件快路径不需要 A
        self.assertEqual(st["movie.mkv"], "success")
        self.assertEqual(task["counts"]["share_offline"], 4)
        await self.h.call("a", "POST", f"/shares/{sid}/resume")
        await wait_for(lambda: self.h.relay.online(sid))
        await self.h.call("b", "POST", f"/receive/tasks/{task['id']}/retry")
        task = await self.h.wait_task(task["id"])
        st = self.statuses(task)
        self.assertEqual(st.pop("Show/Season 1/ghost.bin"), "unavailable")
        self.assertEqual(set(st.values()), {"success"})

    async def test_busy_and_timeout_restart_with_new_sign_key(self):
        self.default_policies()
        share = await self.share()
        preview = await self.h.call("b", "POST", "/receive/preview", {"text": share["link"]})
        e01 = next(i["id"] for i in preview["items"] if i["path"].endswith("E01.mkv"))
        self.h.relay.overrides = [(429, "provider_busy"), (504, "challenge_timeout")]
        task = await self.receive(share["link"], selected_item_ids=[e01])
        self.assertEqual(self.statuses(task), {"Show/Season 1/E01.mkv": "success"})
        first_calls = [c for c in self.h.drive_b.calls if c[0] == "E01.mkv" and not c[4]]
        self.assertEqual(len(first_calls), 3)  # 初次 + 两次从头重来
        self.h.relay.overrides = [(429, "provider_busy")] * 3
        self.h.drive_b.nodes = {k: v for k, v in self.h.drive_b.nodes.items() if v.name != "E01.mkv"}
        task = await self.receive(share["link"], selected_item_ids=[e01])
        item = task["items"][0]
        self.assertEqual(item["status"], "failed")
        self.assertIn("繁忙", item["message"])

    async def test_relay_errors_are_failed(self):
        self.default_policies()
        share = await self.share()
        preview = await self.h.call("b", "POST", "/receive/preview", {"text": share["link"]})
        e01 = next(i["id"] for i in preview["items"] if i["path"].endswith("E01.mkv"))
        self.h.relay.overrides = [(403, "challenge_rejected")]
        task = await self.receive(share["link"], selected_item_ids=[e01])
        self.assertEqual(task["items"][0]["status"], "failed")
        self.assertIn("时钟", task["items"][0]["message"])

    async def test_too_many_rounds_fails(self):
        self.policy("random", [(5000, 70_000), (6000, 70_000), (7000, 70_000)])
        share = await self.share()
        preview = await self.h.call("b", "POST", "/receive/preview", {"text": share["link"]})
        e01 = next(i["id"] for i in preview["items"] if i["path"].endswith("E01.mkv"))
        task = await self.receive(share["link"], selected_item_ids=[e01])
        self.assertEqual(task["items"][0]["status"], "failed")
        self.assertIn("3 轮", task["items"][0]["message"])

    async def test_auth_expired_pauses_task_then_continue(self):
        self.default_policies()
        share = await self.share()
        self.h.drive_b.rapid_errors = [DriveAuthError("cookie expired")]
        task = await self.receive(share["link"])
        self.assertEqual(task["status"], "auth_expired")
        self.assertIn("登录已失效", task["message"])
        self.assertEqual(task["counts"]["auth_expired"], 1)
        self.assertEqual(task["counts"]["pending"], 6)
        await self.h.call("b", "POST", f"/receive/tasks/{task['id']}/retry")
        task = await self.h.wait_task(task["id"])
        self.assertEqual(task["status"], "done")
        self.assertEqual(task["counts"]["success"], 6)

    async def test_network_error_retries(self):
        self.default_policies()
        share = await self.share()
        self.h.drive_b.rapid_errors = [ConnectionResetError("reset"), TimeoutError("slow")]
        task = await self.receive(share["link"])
        self.assertEqual(task["counts"]["success"], 6)

    async def test_cancel_and_restart_marks_interrupted(self):
        self.default_policies()
        share = await self.share()
        self.h.drive_a.hash_delay = 0.5
        task = await self.h.call("b", "POST", "/receive/tasks", {
            "text": share["link"], "drive_id": 2, "parent_id": self.inbox})
        await wait_for(lambda: self.h.drive_a.hash_calls)
        await self.h.call("b", "POST", f"/receive/tasks/{task['id']}/cancel")
        done = await self.h.wait_task(task["id"])
        self.assertEqual(done["status"], "cancelled")
        self.assertGreater(done["counts"]["pending"], 0)

        # 再跑起来后卸载插件 → 重新加载时标记为 interrupted，继续后完成
        await self.h.call("b", "POST", f"/receive/tasks/{task['id']}/retry")
        await wait_for(lambda: len(self.h.drive_a.hash_calls) >= 2)
        await self.h.unload("b")
        await self.h.load("b", {2: self.h.drive_b})
        self.h.set_settings("b", relay_url=self.h.relay.url, receiver_interval_ms=0)
        loaded = await self.h.call("b", "GET", f"/receive/tasks/{task['id']}")
        self.assertEqual(loaded["status"], "interrupted")
        self.h.drive_a.hash_delay = 0
        await self.h.call("b", "POST", f"/receive/tasks/{task['id']}/retry")
        final = await self.h.wait_task(task["id"])
        self.assertEqual(final["status"], "done")
        self.assertEqual(final["counts"]["success"], 6)


class LegacyCodeTests(E2EBase):
    async def test_export_then_import_without_relay(self):
        exported = await self.h.call("a", "POST", "/codes/export", {
            "drive_id": 1, "parent_id": "0",
            "items": [{"id": self.show}, {"id": self.files["direct"].id}],
        })
        self.assertEqual(exported["count"], 7)
        self.assertIn(f"115://movie.mkv|80000|{sha1_hex(self.blobs['direct']).upper()}", exported["text"])
        lines = exported["text"].splitlines()
        preid = sha1_hex(self.blobs["preid_range"][:131072])
        lines = [ln + "|" + preid.upper() if "E04.mkv" in ln else ln for ln in lines]
        text = "\n".join(lines + ["garbage line"])
        self.default_policies()

        preview = await self.h.call("b", "POST", "/receive/preview", {"text": text})
        self.assertEqual(preview["kind"], "legacy")
        self.assertEqual(preview["file_count"], 7)
        self.assertEqual(preview["error_count"], 1)

        relay_requests = len(self.h.relay.requests)
        task = await self.receive(text)
        st = self.statuses(task)
        self.assertEqual(st["movie.mkv"], "success")                    # 直秒
        self.assertEqual(st["Show/Season 1/E02.mkv"], "success")        # 整文件区间
        self.assertEqual(st["Show/Season 1/E04.mkv"], "success")        # preid 0-131071
        self.assertEqual(st["Show/Season 1/E01.mkv"], "failed")         # 随机区间没有应答方
        self.assertEqual(st["Show/Season 1/ghost.bin"], "unavailable")
        self.assertIn("旧分享码", next(i["message"] for i in task["items"] if i["path"].endswith("E01.mkv")))
        self.assertEqual(len(self.h.relay.requests), relay_requests)    # 完全不碰 Relay
        self.assertEqual(self.h.drive_a.hash_calls, [])


class OldHostTests(unittest.IsolatedAsyncioTestCase):
    async def run_with(self, drive, permission_map=None):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        h = Harness(temp.name)
        await h.start(b_drive=drive, b_permission_map=permission_map)
        self.addAsyncCleanup(h.close)
        data = os.urandom(10_000)
        h.cloud.add(data)
        text = f"115://a.bin|{len(data)}|{sha1_hex(data)}"
        task = await h.call("b", "POST", "/receive/tasks", {"text": text, "drive_id": 2, "parent_id": "0"})
        return await h.wait_task(task["id"])

    async def test_old_permission_map(self):
        task = await self.run_with(FakeDrive115(None, "B"), OLD_PERMISSION_MAP)
        self.assertEqual(task["status"], "failed")
        self.assertIn("宿主版本过旧", task["message"])

    async def test_old_rapid_upload_signature(self):
        drive = OldHostDrive(None, "B")
        drive.ensure_dir = FakeDrive115.ensure_dir.__get__(drive)
        task = await self.run_with(drive)
        self.assertEqual(task["status"], "failed")
        self.assertIn("宿主版本过旧", task["message"])

    async def test_result_without_status(self):
        class NoStatus(FakeDrive115):
            async def rapid_upload(self, name, size, sha1, parent_id="0", **kw):
                return FakeFile("1", name, size, False, parent_id, sha1, "pc")
        task = await self.run_with(NoStatus(None, "B"))
        self.assertEqual(task["status"], "failed")
        self.assertIn("宿主版本过旧", task["message"])


class SsrfTests(E2EBase):
    b_kwargs = {"relay_for_b": False}

    async def test_untrusted_relays_rejected(self):
        key = "AAECAwQFBgcICQoLDA0ODw"
        for link, pattern in [
            (f"https://127.0.0.1:8443/s/aB3k9Xm2Qp7Z#k={key}", "非公网"),
            (f"https://[::ffff:10.0.0.1]/s/aB3k9Xm2Qp7Z#k={key}", "非公网"),
            (f"https://localhost/s/aB3k9Xm2Qp7Z#k={key}", "非公网"),
            (f"http://example.com/s/aB3k9Xm2Qp7Z#k={key}", "https"),
            (f"dc115://aB3k9Xm2Qp7Z?r=http%3A%2F%2F192.168.1.5%3A8080#{key}", "https"),
            (f"dc115://aB3k9Xm2Qp7Z#{key}", "默认 Relay"),
            (self.h.relay.url + f"/s/aB3k9Xm2Qp7Z#k={key}", "https"),
        ]:
            resp = await self.h.call("b", "POST", "/receive/preview", {"text": link}, expect=400)
            self.assertIn(pattern, resp["detail"], link)
        self.assertEqual(self.h.relay.requests, [])

    async def test_configured_relay_is_trusted(self):
        share = await self.share()
        self.h.set_settings("b", relay_url=self.h.relay.url)
        preview = await self.h.call("b", "POST", "/receive/preview", {"text": share["link"]})
        self.assertEqual(preview["file_count"], 7)


if __name__ == "__main__":
    unittest.main()
