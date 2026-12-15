"""群组跨组件端到端：A、B 两个真实插件实例 + 真实 Go Relay 进程（drivecat-115-relay）+ 假 115 云。

默认跳过。先编译 Relay，再用环境变量指向二进制：

    cd drivecat-115-relay && go build -o /tmp/dc115-relay ./cmd/relay
    RAPID_UPLOAD_RELAY_BIN=/tmp/dc115-relay python -m pytest tests/test_rapid_upload_group_relay_e2e.py

验证插件与真实 Relay 对 GROUPS_PROTOCOL.md 的理解一致：建群 / 邀请 / 入群 / 审批 / 踢人（§9.1–§9.4）、
发帖与更新（§9.5，AAD 绑定 author / revision）、群 challenge 经 WS 下推到保种方再回包（§9.6、§10）、
坏保种者举报与隔离（M3）、group_register 攒批保种（M1）、建群口令。
"""

import asyncio
import os
import tempfile
import time
import unittest
from pathlib import Path
from typing import Dict

from rapid_upload_fakes import Harness, sha1_hex
from test_rapid_upload_relay_e2e import RELAY_BIN, RealRelay


@unittest.skipUnless(RELAY_BIN and os.access(RELAY_BIN, os.X_OK),
                     "set RAPID_UPLOAD_RELAY_BIN to a built drivecat-115-relay binary")
class GroupE2EBase(unittest.IsolatedAsyncioTestCase):
    relay_env: Dict[str, str] = {"ALLOW_OPEN_GROUP_CREATE": "true"}

    async def asyncSetUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.h = Harness(self.temp.name)
        self.h.relay = RealRelay(Path(self.temp.name), dict(self.relay_env))
        a = self.h.drive_a
        self.blobs = {
            "random": os.urandom(400_000),
            "whole": os.urandom(150_000),
            "two_rounds": os.urandom(500_000),
            "tail": os.urandom(70_000),
            "ghost": os.urandom(20_000),
            "new": os.urandom(90_000),
        }
        self.show = a.add_dir("0", "Show")
        self.s1 = a.add_dir(self.show, "Season 1")
        self.files = {
            "random": a.add_file(self.s1, "E01.mkv", self.blobs["random"]),
            "whole": a.add_file(self.s1, "E02.mkv", self.blobs["whole"]),
            "two_rounds": a.add_file(self.s1, "E03.mkv", self.blobs["two_rounds"]),
            "tail": a.add_file(self.s1, "E04.mkv", self.blobs["tail"]),
            "ghost": a.add_file(self.s1, "ghost.bin", self.blobs["ghost"], in_cloud=False),
        }
        a.add_dir(self.show, "Extras")
        self.addAsyncCleanup(self._close)
        await self.h.start()
        self.inbox = self.h.drive_b.add_dir("0", "Inbox")

    async def _close(self):
        await self.h.close()
        print(f"\n--- relay log (tail) ---\n{self.h.relay.log()}")   # pytest 只在失败时显示

    # ── 工具 ──

    async def a(self, method, path, body=None, expect=200):
        return await self.h.call("a", method, path, body, expect)

    async def b(self, method, path, body=None, expect=200):
        return await self.h.call("b", method, path, body, expect)

    async def poll(self, fn, what, timeout=15.0):
        end = time.monotonic() + timeout
        last = None
        while time.monotonic() < end:
            last = await fn()
            if last:
                return last
            await asyncio.sleep(0.1)
        raise AssertionError(f"{what} not reached (last={last!r})")

    def policy(self, key, ranges):
        self.h.drive_b.policies[self.files[key].content_hash] = ranges

    def default_policies(self):
        self.policy("random", [(5000, 70_000)])
        self.policy("whole", [(0, 150_000 - 1)])                 # 整文件区间：B 本地直接应答
        self.policy("two_rounds", [(1000, 9999), (400_000, 499_999)])
        self.policy("tail", [(70_000 - 100, 70_000 - 1)])

    async def wait_online(self, side, gid):
        async def check():
            g = await self.h.call(side, "GET", f"/groups/{gid}")
            return g if g["online"] else None
        return await self.poll(check, f"{side} online in {gid}")

    async def wait_seeders(self, side, gid, pid, n):
        async def check():
            d = await self.h.call(side, "GET", f"/groups/{gid}/posts/{pid}")
            return d if d["online_seeders"] >= n else None
        return await self.poll(check, f"{n} seeders for {pid}")

    async def create_group(self, **extra):
        g = await self.a("POST", "/groups", {"name": "动漫互助群", "nickname": "群主", **extra})
        self.assertTrue(g["backup_required"])
        self.assertNotIn("member_secret", g)
        await self.wait_online("a", g["group_id"])
        return g["group_id"]

    async def invite(self, gid):
        inv = await self.a("POST", f"/groups/{gid}/invites", {"max_uses": 0})
        self.assertTrue(inv["link"].startswith(f"{self.h.relay.url}/g/{gid}#"), inv["link"])
        return inv["link"]

    async def join(self, gid, link=None):
        return await self.b("POST", "/groups/join", {"text": link or await self.invite(gid), "nickname": "小明"})

    async def publish(self, gid):
        post = await self.a("POST", f"/groups/{gid}/posts", {
            "drive_id": 1, "parent_id": "0", "items": [{"id": self.show}], "title": "Show S01",
            "description": "BDRip 1080p", "tags": [" 动画 ", "2024"], "is_series": True})
        self.assertEqual((post["revision"], post["card"]["tags"]), (1, ["动画", "2024"]))
        return post["post_id"]

    async def setup_pair(self):
        gid = await self.create_group()
        joined = await self.join(gid)
        self.assertEqual(joined["status"], "active")
        await self.wait_online("b", gid)
        pid = await self.publish(gid)
        await self.wait_seeders("b", gid, pid, 1)
        return gid, pid

    async def save(self, gid, pid, **extra):
        task = await self.b("POST", f"/groups/{gid}/posts/{pid}/save", {
            "drive_id": 2, "parent_id": self.inbox, "target_label": "/Inbox", **extra})
        self.assertEqual((task["kind"], task["group_id"], task["post_id"]), ("group", gid, pid))
        return await self.h.wait_task(task["id"], timeout=40)

    @staticmethod
    def statuses(task):
        return {i["path"]: i["status"] for i in task["items"]}

    async def item_ids(self, gid, pid):
        detail = await self.b("GET", f"/groups/{gid}/posts/{pid}")
        return {i["path"]: i["id"] for i in detail["items"]}


class GroupFlowTests(GroupE2EBase):
    async def test_join_publish_save_and_auto_seed(self):
        self.default_policies()
        gid, pid = await self.setup_pair()

        posts = await self.b("GET", f"/groups/{gid}/posts")
        self.assertEqual([p["post_id"] for p in posts["posts"]], [pid])
        self.assertEqual(posts["posts"][0]["card"]["title"], "Show S01")
        detail = await self.b("GET", f"/groups/{gid}/posts/{pid}")
        self.assertEqual((detail["file_count"], detail["empty_dirs"]), (5, ["Show/Extras"]))
        self.assertEqual(sorted(i["id"] for i in detail["items"]), ["1", "2", "3", "4", "5"])

        task = await self.save(gid, pid)
        self.assertEqual(task["status"], "done", task)
        st = self.statuses(task)
        self.assertEqual(st.pop("Show/Season 1/ghost.bin"), "unavailable")
        self.assertEqual(set(st.values()), {"success"}, task)
        tree = self.h.drive_b.tree(self.inbox)
        for key, name in (("random", "E01"), ("whole", "E02"), ("two_rounds", "E03"), ("tail", "E04")):
            self.assertEqual(tree[f"Show/Season 1/{name}.mkv"], sha1_hex(self.blobs[key]), name)
        self.assertIsNone(tree["Show/Extras"])

        # 只有部分区间经过 真实 Relay → WS → A 插件（7 步校验）→ hash_range
        hashed = sorted((s, e) for _, s, e in self.h.drive_a.hash_calls)
        self.assertEqual(hashed, sorted([(5000, 70_000), (1000, 9999), (400_000, 499_999), (69_900, 69_999)]))

        # 已存台账 + 自动保种：B 成为第二个保种者（持有 4 / 5，区间编码注册）
        saved = self.h.plugins["b"].groups.gstore.load_saved()[f"{gid}:{pid}"]
        self.assertEqual((saved["saved_revision"], saved["total_items"], len(saved["saved_sha1s"])), (1, 5, 4))
        await self.wait_seeders("a", gid, pid, 2)

    async def test_approval_and_kick(self):
        gid = await self.create_group(require_approval=True)
        joined = await self.join(gid)
        self.assertEqual(joined["status"], "pending")
        await self.b("GET", f"/groups/{gid}/posts", expect=403)
        members = (await self.a("GET", f"/groups/{gid}/members"))["members"]
        pending = [m for m in members if m["status"] == "pending"]
        self.assertEqual([m["nickname"] for m in pending], ["小明"])
        mid = pending[0]["member_id"]
        await self.a("POST", f"/groups/{gid}/members/{mid}/approve", expect=204)
        refreshed = await self.b("POST", f"/groups/{gid}/refresh")
        self.assertEqual(refreshed["status"], "active")
        self.assertNotIn("key_warning", refreshed)
        self.assertEqual(refreshed["profile"]["name"], "动漫互助群")
        await self.wait_online("b", gid)

        await self.a("POST", f"/groups/{gid}/members/{mid}/kick", {}, expect=204)

        async def kicked():
            g = await self.b("GET", f"/groups/{gid}")
            return g if g["status"] == "kicked" else None
        await self.poll(kicked, "B marked kicked by group_revoked")
        await self.b("GET", f"/groups/{gid}/posts", expect=403)

    async def test_republish_keeps_item_ids_and_receiver_sees_new_revision(self):
        self.default_policies()
        gid, pid = await self.setup_pair()
        before = await self.item_ids(gid, pid)

        new = self.h.drive_a.add_file(self.s1, "E05.mkv", self.blobs["new"])
        self.h.drive_b.policies[new.content_hash] = []
        updated = await self.a("PUT", f"/groups/{gid}/posts/{pid}/files", {"change_summary": "新增 E05"})
        self.assertEqual((updated["revision"], updated["added"], updated["removed"]), (2, 1, 0))

        after = await self.item_ids(gid, pid)
        self.assertEqual({p: i for p, i in after.items() if p in before}, before)     # §5.4：旧 ID 不变
        self.assertEqual(after["Show/Season 1/E05.mkv"], "6")
        posts = (await self.b("GET", f"/groups/{gid}/posts"))["posts"]
        self.assertEqual((posts[0]["revision"], posts[0]["card"]["change_summary"]), (2, "新增 E05"))
        await self.wait_seeders("b", gid, pid, 1)                                      # A 按 r2 重新注册

        task = await self.save(gid, pid, selected_item_ids=["6"])
        self.assertEqual(self.statuses(task), {"Show/Season 1/E05.mkv": "success"}, task)
        self.assertEqual(task["revision"], 2)

        await self.a("DELETE", f"/groups/{gid}/posts/{pid}", expect=204)

        async def gone():
            listed = await self.b("GET", f"/groups/{gid}/posts")
            return listed if listed["posts"] == [] else None
        await self.poll(gone, "post deleted on B")


class BadSeederTests(GroupE2EBase):
    async def test_wrong_answer_is_reported_and_seeder_isolated(self):
        self.policy("random", [(5000, 70_000)])
        gid, pid = await self.setup_pair()
        eid = (await self.item_ids(gid, pid))["Show/Season 1/E01.mkv"]

        seed = self.h.plugins["a"].groups.seed
        honest = seed.answer

        async def lying(msg):
            res = await honest(msg)
            return {**res, "sha1": "0" * 40} if res.get("ok") else res
        seed.answer = lying

        # 让假 115 的失败提示与宿主一致（「115 秒传失败(status=…」，插件据此判定是保种者的错）
        original = self.h.drive_b.rapid_upload

        async def host_like(name, size, sha1, parent_id="0", *, sign_key="", sign_value=""):
            res = await original(name, size, sha1, parent_id, sign_key=sign_key, sign_value=sign_value)
            if res.status == "failed" and sign_key and not res.message.startswith("115 秒传失败(status="):
                res.message = f"115 秒传失败(status=0): {res.message or '二次校验失败'}"
            return res
        self.h.drive_b.rapid_upload = host_like

        task = await self.save(gid, pid, selected_item_ids=[eid])
        self.assertEqual(self.statuses(task), {"Show/Season 1/E01.mkv": "share_offline"}, task)
        self.assertEqual(len(self.h.drive_a.hash_calls), 1)       # 带 avoid 重试时不会再问 A

        # challenge-feedback 已送达：A 在该帖上被隔离，不带 avoid 的新任务也找不到保种者
        again = await self.save(gid, pid, selected_item_ids=[eid])
        self.assertEqual(self.statuses(again), {"Show/Season 1/E01.mkv": "share_offline"}, again)
        self.assertEqual(len(self.h.drive_a.hash_calls), 1)


class CreateTokenTests(GroupE2EBase):
    relay_env = {"GROUP_CREATE_TOKEN": "s3cret-create-token"}

    async def test_create_requires_token_and_remembers_it(self):
        bad = await self.a("POST", "/groups", {"name": "x", "nickname": "y"}, expect=403)
        self.assertIn("建群口令错误", bad["detail"])
        first = await self.a("POST", "/groups", {"name": "x", "nickname": "y",
                                                  "create_token": "s3cret-create-token"})
        await self.wait_online("a", first["group_id"])
        second = await self.a("POST", "/groups", {"name": "x2", "nickname": "y"})   # 插件记住了口令
        self.assertNotEqual(first["group_id"], second["group_id"])


class BotBindSaveTests(GroupE2EBase):
    """/bind + /save 闭环（§5.5–§5.7）：A 是群主（Bot 跑在 A），B 是成员。

    不连 Telegram：直接把指令送进 A 的 BotManager 指令入口（与 TG / OneBot 入站走同一条路径）；
    绑定码登记 / 拉取 / 核销、加密指令下推到 B、B 的加密回执全部经过真实 Relay。"""

    async def bot(self, gid, name, args, *, ext="tg:777", private=False):
        from rapid_group_bots import _Ctx

        replies = []

        async def send(text, buttons=None):
            replies.append(text)
        await self.h.plugins["a"].groups.bots._command(_Ctx(ext, private, [gid], send), name, args)
        self.assertEqual(len(replies), 1, replies)
        return replies[0]

    async def test_bind_then_remote_save_over_real_relay(self):
        self.default_policies()
        gid, pid = await self.setup_pair()
        b_mid = (await self.b("GET", f"/groups/{gid}"))["member_id"]
        await self.b("PUT", f"/groups/{gid}/local-settings", {
            "remote_save_enabled": True, "default_drive_id": 2, "default_parent_id": self.inbox,
            "default_target_label": "/Inbox"})
        seq = (await self.b("GET", f"/groups/{gid}/posts"))["posts"][0]["seq"]

        # 未绑定：提示去插件生成绑定码
        self.assertIn("还没有绑定", await self.bot(gid, "save", str(seq)))

        # B 生成绑定码（明文只在这次响应里）；群里发 /bind 只提示私聊
        code = (await self.b("POST", f"/groups/{gid}/bind-code"))["code"]
        self.assertEqual(len(code), 8)
        bound = await self.bot(gid, "bind", code, private=True)
        self.assertIn("已绑定", bound)
        a_groups = self.h.plugins["a"].groups
        self.assertEqual(a_groups.gstore.load_bindings(gid), {"tg:777": b_mid})
        # 一次性：已核销，同一个码再用失败
        self.assertIn("不对或已过期", await self.bot(gid, "bind", code, ext="tg:888", private=True))

        # /save：A 加密指令 → Relay → B 的插件解密校验 → 入队 → 加密回执 → A 解密回复
        reply = await self.bot(gid, "save", str(seq))
        self.assertIn("已加入秒存队列", reply)
        tid = self.h.plugins["b"].groups.ledger._remote[f"{gid}:{pid}"]
        task = await self.h.wait_task(tid, timeout=40)
        self.assertEqual(task["target"]["parent_id"], self.inbox)
        mkv = {p: s for p, s in self.statuses(task).items() if p.endswith(".mkv")}
        self.assertEqual(len(mkv), 4, task)
        self.assertEqual(set(mkv.values()), {"success"}, task)

        # B 关掉远程秒存开关：回执 disabled
        await self.b("PUT", f"/groups/{gid}/local-settings", {"remote_save_enabled": False})
        self.assertIn("关闭了远程秒存", await self.bot(gid, "save", str(seq)))

class LongLivedInviteE2ETests(GroupE2EBase):
    """P2-09：ttl_seconds=0 的长期邀请，真实 Relay 返回 expire_at: null。插件创建时必须正常交付邀请链接，
    邀请列表含长期邀请时整页可解析，且该链接可用于入群。"""

    @staticmethod
    def _invites(data):
        return data["invites"] if isinstance(data, dict) else data

    async def test_long_lived_invite_create_list_and_join(self):
        gid = await self.create_group()
        timed = await self.a("POST", f"/groups/{gid}/invites", {"max_uses": 3, "ttl_seconds": 3600})
        self.assertIsInstance(timed.get("expire_at"), int)
        inv = await self.a("POST", f"/groups/{gid}/invites", {"max_uses": 0, "ttl_seconds": 0})
        self.assertTrue(inv["link"].startswith(f"{self.h.relay.url}/g/{gid}#"), inv["link"])
        self.assertIsNone(inv.get("expire_at"))
        self.assertNotIn("invite_code", inv)

        listed = {i["invite_id"]: i for i in self._invites(await self.a("GET", f"/groups/{gid}/invites"))}
        self.assertIn(inv["invite_id"], listed)
        self.assertIn(timed["invite_id"], listed)
        self.assertIsNone(listed[inv["invite_id"]].get("expire_at"))
        self.assertEqual(listed[timed["invite_id"]]["expire_at"], timed["expire_at"])

        joined = await self.join(gid, inv["link"])
        self.assertEqual(joined["status"], "active")
        await self.wait_online("b", gid)
        listed = {i["invite_id"]: i for i in self._invites(await self.a("GET", f"/groups/{gid}/invites"))}
        self.assertIsNone(listed[inv["invite_id"]].get("expire_at"))


if __name__ == "__main__":
    unittest.main()
