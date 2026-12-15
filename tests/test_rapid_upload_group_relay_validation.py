"""群组 Relay 客户端（rapid_group_relay）对不可信 Relay 响应的校验与协议对齐回归测试。

- P0-01：计数 / 版本 / 时间戳严格非负整数（拒绝 bool / 字符串 / 浮点 / 负数 / 越界），只保留协议字段。
- P0-04：绑定码核销回传 digest，只有 204 才算成功。
- 2.18：成员 / 绑定码游标分页拉全，游标无进展或超页数报错。
- 2.2：帖子快照 ?cursor= 翻页。
- 2.3 / 2.4：WS 拒绝原因映射与 ack 分帧解析。

不连网络：用替身覆盖 RelayClient._request，按顺序返回预置的 (status, data)。
"""

import sys
import unittest
from pathlib import Path

PLUGIN_DIR = Path(__file__).resolve().parents[1] / "plugins" / "rapid-upload"
if str(PLUGIN_DIR) not in sys.path:
    sys.path.insert(0, str(PLUGIN_DIR))

import rapid_group_relay as gr  # noqa: E402
from rapid_relay import RelayError  # noqa: E402

GID = "GroupAbc0001"
PID = "PostAlpha001"
DIGEST = "ab" * 32
BAD_INTS = [True, False, "3", "<img src=x onerror=alert(1)>", -1, 1.0, 2 ** 60, None, [], {}]


class StubClient(gr.GroupRelayClient):
    def __init__(self, responses):
        super().__init__(None, "https://relay.example", "stub-credential")
        self.responses = list(responses)
        self.calls = []

    async def _request(self, method, path, *, body=None, headers=None, timeout=20):
        self.calls.append((method, path))
        if not self.responses:
            raise AssertionError("unexpected request " + path)
        resp = self.responses.pop(0)
        if isinstance(resp, Exception):
            raise resp
        return resp


def post(**over):
    p = {"post_id": PID, "seq": 1, "author_member_id": "Author000001", "revision": 2, "change_ver": 5,
         "encrypted_card": "Y2FyZA==", "manifest_size": 10, "invalid_reports": 0, "my_report": False,
         "created_at": 100, "updated_at": 100}
    p.update(over)
    return p


def page(**over):
    d = {"posts_ver": 5, "reset": False, "has_more": False, "next_since_ver": 5,
         "posts": [post()], "deleted_post_ids": [], "online": {PID: 2}}
    d.update(over)
    return d


def member(mid, created=100, **over):
    m = {"member_id": mid, "role": "member", "status": "active", "client_type": "plugin",
         "encrypted_profile": "cA==", "created_at": created, "online": False}
    m.update(over)
    return m


class StrictIntTests(unittest.TestCase):
    def test_uint_accepts_only_plain_non_negative_ints(self):
        self.assertEqual(gr.uint(0, "x"), 0)
        self.assertEqual(gr.uint(7, "x"), 7)
        for bad in BAD_INTS:
            with self.subTest(bad=bad), self.assertRaises(RelayError) as cm:
                gr.uint(bad, "x")
            self.assertEqual(cm.exception.code, "bad_response")

    def test_uint_respects_maximum(self):
        self.assertEqual(gr.uint(10_000, "max_uses", gr.MAX_USES_LIMIT), 10_000)
        with self.assertRaises(RelayError):
            gr.uint(10_001, "max_uses", gr.MAX_USES_LIMIT)

    def test_ident_rejects_markup_and_oversize(self):
        self.assertEqual(gr.ident(GID, "gid"), GID)
        for bad in ['a"b', "a<b", "a>b", "a'b", "a b", "a&b", "", "x" * 129, 5, None]:
            with self.subTest(bad=bad), self.assertRaises(RelayError):
                gr.ident(bad, "gid")


class NormalizeTests(unittest.TestCase):
    def test_post_counters_must_be_strict_ints(self):
        for key in ("invalid_reports", "seq", "revision", "change_ver", "manifest_size", "created_at", "updated_at"):
            for bad in BAD_INTS:
                if bad is None and key not in ("revision",):
                    continue    # None 视为字段缺失时由 _fields 判定；revision 缺失必报错
                with self.subTest(key=key, bad=bad), self.assertRaises(RelayError):
                    gr.normalize_post(post(**{key: bad}))

    def test_post_drops_unknown_fields(self):
        out = gr.normalize_post(post(evil="<script>", invalid_reports=3))
        self.assertNotIn("evil", out)
        self.assertEqual(out["invalid_reports"], 3)

    def test_posts_page_online_and_deleted_ids(self):
        out = gr.normalize_posts_page(page(deleted_post_ids=["PostGone0001"]))
        self.assertEqual(out["online"], {PID: 2})
        self.assertEqual(out["deleted_post_ids"], ["PostGone0001"])
        for bad in ({PID: True}, {PID: "2"}, {PID: -1}, {"<b>": 1}, [1]):
            with self.subTest(online=bad), self.assertRaises(RelayError):
                gr.normalize_posts_page(page(online=bad))
        with self.assertRaises(RelayError):
            gr.normalize_posts_page(page(deleted_post_ids=["<img>"]))
        with self.assertRaises(RelayError):
            gr.normalize_posts_page(page(posts_ver="5"))

    def test_posts_page_cursor(self):
        out = gr.normalize_posts_page(page(full=True, has_more=True, snapshot_ver=5, next_cursor="v1.5.3"))
        self.assertEqual(out["next_cursor"], "v1.5.3")
        self.assertTrue(out["full"])
        with self.assertRaises(RelayError):
            gr.normalize_posts_page(page(next_cursor="v1 5<3>"))

    def test_invite_counters(self):
        ok = gr.normalize_invite({"invite_id": "Invite000001", "max_uses": 5, "used_count": 2,
                                  "expire_at": 0, "revoked": False, "created_at": 1})
        self.assertEqual((ok["max_uses"], ok["used_count"]), (5, 2))
        for key in ("max_uses", "used_count"):
            for bad in (True, "<script>alert(1)</script>", -3, 2 ** 60):
                with self.subTest(key=key, bad=bad), self.assertRaises(RelayError):
                    gr.normalize_invite({"invite_id": "Invite000001", key: bad})

    def test_group_info_does_not_default_policy(self):
        out = gr.normalize_group_info({"encrypted_profile": "cA==", "profile_version": 3, "member_count": 4})
        self.assertNotIn("require_approval", out)
        self.assertNotIn("allow_member_invite", out)
        with self.assertRaises(RelayError):
            gr.normalize_group_info({"encrypted_profile": "cA==", "profile_version": 3, "require_approval": "yes"})
        with self.assertRaises(RelayError):
            gr.normalize_group_info({"encrypted_profile": "cA==", "profile_version": True})
        for key in ("pending_count", "member_count", "posts_ver", "last_event_id", "max_posts"):
            with self.subTest(key=key), self.assertRaises(RelayError):
                gr.normalize_group_info({"encrypted_profile": "cA==", "profile_version": 1, key: -1})

    def test_member_enums_and_online(self):
        self.assertFalse(gr.normalize_member(member("Member000001", online=None))["online"])
        for over in ({"online": 1}, {"role": "admin"}, {"status": "<b>"}, {"client_type": "bot"},
                     {"created_at": "1"}):
            with self.subTest(over=over), self.assertRaises(RelayError):
                gr.normalize_member(member("Member000001", **over))

    def test_bind_code_digest(self):
        ok = {"member_id": "Member000001", "encrypted_bind": "Yg==", "digest": DIGEST,
              "expire_at": 1, "created_at": 1}
        self.assertEqual(gr.normalize_bind_code(ok)["digest"], DIGEST)
        for bad in (DIGEST.upper(), DIGEST[:-1], None, 5, "g" * 64):
            with self.subTest(digest=bad), self.assertRaises(RelayError):
                gr.normalize_bind_code(dict(ok, digest=bad))

    def test_event_meta_whitelist(self):
        out = gr.normalize_event({"event_id": 9, "event_type": "post_created", "ref_id": PID,
                                  "meta": {"seq": 3, "title": "secret title", "reason": "evicted"},
                                  "created_at": 1})
        self.assertEqual(out["meta"], {"seq": 3, "reason": "evicted"})
        out = gr.normalize_event({"event_id": 10, "event_type": "posts_bulk_deleted", "meta": '{"count": 4}'})
        self.assertEqual(out["meta"], {"count": 4})
        for bad in ({"event_id": True, "event_type": "x"}, {"event_id": 1, "event_type": "<b>"},
                    {"event_id": 1, "event_type": "x", "meta": {"count": -1}}):
            with self.subTest(bad=bad), self.assertRaises(RelayError):
                gr.normalize_event(bad)


class WsTests(unittest.TestCase):
    def test_reject_reason_mapping(self):
        self.assertEqual(gr.ws_reject_reason("kicked"), ("kicked", True))
        self.assertEqual(gr.ws_reject_reason("left"), ("left", True))
        self.assertEqual(gr.ws_reject_reason("rejected"), ("rejected", True))
        self.assertEqual(gr.ws_reject_reason("dissolved"), ("dissolved", True))
        self.assertEqual(gr.ws_reject_reason("not_found"), ("not_found", True))
        self.assertEqual(gr.ws_reject_reason("pending"), ("pending", False))
        self.assertEqual(gr.ws_reject_reason("not_plugin"), (None, True))
        self.assertEqual(gr.ws_reject_reason("too_many_groups"), (None, False))
        for unknown in ("member_kicked", "whatever", None, 3):
            self.assertEqual(gr.ws_reject_reason(unknown), (None, False))

    def test_auth_ack_frame(self):
        acc, rej, more = gr.parse_ack_frame({
            "type": "group_auth_ack", "more": True,
            "accepted": [{"group_id": GID, "member_id": "Member000001", "role": "owner", "posts_ver": 3,
                          "profile_version": 2, "last_event_id": 7},
                         {"group_id": GID, "posts_ver": True},          # 坏条目丢弃
                         "junk"],
            "rejected": [{"group_id": "GroupXyz0002", "reason": "kicked"},
                         {"group_id": "GroupXyz0003", "reason": "<b>"},
                         {"reason": "left"}],
        }, with_post=False)
        self.assertTrue(more)
        self.assertEqual([a["group_id"] for a in acc], [GID])
        self.assertEqual(acc[0]["posts_ver"], 3)
        self.assertEqual([(r["group_id"], r["reason"]) for r in rej],
                         [("GroupXyz0002", "kicked"), ("GroupXyz0003", "unknown")])

    def test_register_ack_last_frame(self):
        acc, rej, more = gr.parse_ack_frame({
            "accepted": [{"group_id": GID, "post_id": PID}, {"group_id": GID}],
            "rejected": [{"group_id": GID, "post_id": "PostOld00001", "reason": "stale_revision"}],
        }, with_post=True)
        self.assertFalse(more)
        self.assertEqual(acc, [{"group_id": GID, "post_id": PID}])
        self.assertEqual(rej[0]["reason"], "stale_revision")
        self.assertEqual(gr.parse_ack_frame("x", with_post=True), ([], [], False))

    def test_new_error_texts(self):
        self.assertIn("member_inactive", gr.GROUP_ERROR_TEXT)
        self.assertIn("bind_code_not_found", gr.GROUP_ERROR_TEXT)
        self.assertIn("绑定码", gr.describe_group_error(RelayError(404, "bind_code_not_found")))


class ClientTests(unittest.IsolatedAsyncioTestCase):
    async def test_members_paginate_until_done(self):
        c = StubClient([
            (200, {"members": [member("Member000001", 100)], "has_more": True,
                   "next_cursor": {"after_created_at": 100, "after_member_id": "Member000001"}}),
            (200, {"members": [member("Member000002", 101)], "has_more": False}),
        ])
        out = await c.list_members(GID)
        self.assertEqual([m["member_id"] for m in out], ["Member000001", "Member000002"])
        self.assertNotIn("after_created_at", c.calls[0][1])
        self.assertIn("after_created_at=100&after_member_id=Member000001", c.calls[1][1])

    async def test_members_stuck_cursor_fails(self):
        cur = {"after_created_at": 100, "after_member_id": "Member000001"}
        c = StubClient([
            (200, {"members": [member("Member000001")], "has_more": True, "next_cursor": cur}),
            (200, {"members": [member("Member000001")], "has_more": True, "next_cursor": cur}),
        ])
        with self.assertRaises(RelayError) as cm:
            await c.list_members(GID)
        self.assertEqual(cm.exception.code, "bad_response")

    async def test_members_more_without_cursor_or_items_fails(self):
        for resp in ({"members": [member("Member000001")], "has_more": True},
                     {"members": [], "has_more": True,
                      "next_cursor": {"after_created_at": 1, "after_member_id": "Member000001"}},
                     {"members": [member("Member000001")], "has_more": "yes"}):
            with self.subTest(resp=resp), self.assertRaises(RelayError):
                await StubClient([(200, resp)]).list_members(GID)

    async def test_members_page_limit(self):
        pages = []
        for i in range(gr.MAX_MEMBER_PAGES + 1):
            mid = f"Member{i:06d}"
            pages.append((200, {"members": [member(mid, i)], "has_more": True,
                                "next_cursor": {"after_created_at": i, "after_member_id": mid}}))
        c = StubClient(pages)
        with self.assertRaises(RelayError):
            await c.list_members(GID)
        self.assertEqual(len(c.calls), gr.MAX_MEMBER_PAGES)

    async def test_bind_codes_paginate(self):
        b1 = {"member_id": "Member000001", "encrypted_bind": "Yg==", "digest": DIGEST, "created_at": 1}
        b2 = dict(b1, member_id="Member000002", created_at=2)
        c = StubClient([
            (200, {"bind_codes": [b1], "has_more": True,
                   "next_cursor": {"after_created_at": 1, "after_member_id": "Member000001"}}),
            (200, {"bind_codes": [b2], "has_more": False}),
        ])
        out = await c.list_bind_codes(GID)
        self.assertEqual([b["member_id"] for b in out], ["Member000001", "Member000002"])
        self.assertTrue(all(b["digest"] == DIGEST for b in out))

    async def test_delete_bind_code_requires_204(self):
        c = StubClient([(204, None)])
        await c.delete_bind_code(GID, "Member000001", DIGEST)
        self.assertEqual(c.calls, [("DELETE", f"/v1/groups/{GID}/bind-codes/Member000001?digest={DIGEST}")])

        with self.assertRaises(RelayError):
            await StubClient([(200, {})]).delete_bind_code(GID, "Member000001", DIGEST)
        with self.assertRaises(RelayError) as cm:
            await StubClient([RelayError(404, "bind_code_not_found")]).delete_bind_code(GID, "Member000001", DIGEST)
        self.assertEqual(cm.exception.code, "bind_code_not_found")
        with self.assertRaises(RelayError) as cm:
            await StubClient([RelayError(0, "network", "reset")]).delete_bind_code(GID, "Member000001", DIGEST)
        self.assertEqual(cm.exception.code, "network")

    async def test_delete_bind_code_bad_digest_sends_nothing(self):
        for bad in (None, "", DIGEST.upper(), DIGEST + "&x=1"):
            c = StubClient([])
            with self.subTest(digest=bad), self.assertRaises(RelayError) as cm:
                await c.delete_bind_code(GID, "Member000001", bad)
            self.assertEqual(cm.exception.code, "invalid_request")
            self.assertEqual(c.calls, [])

    async def test_list_posts_cursor_query(self):
        c = StubClient([(200, page()), (200, page())])
        await c.list_posts(GID, 0, 200, cursor="v1.118.64")
        await c.list_posts(GID, 12, 200)
        self.assertEqual(c.calls[0][1], f"/v1/groups/{GID}/posts?cursor=v1.118.64&limit=200")
        self.assertEqual(c.calls[1][1], f"/v1/groups/{GID}/posts?since_ver=12&limit=200")
        with self.assertRaises(RelayError):
            await StubClient([]).list_posts(GID, 0, cursor="v1.1.1&evil=1")
        with self.assertRaises(RelayError):
            await StubClient([]).list_posts(GID, -1)

    async def test_list_posts_rejects_malicious_counter(self):
        c = StubClient([(200, page(posts=[post(invalid_reports="<img src=x onerror=alert(1)>")]))])
        with self.assertRaises(RelayError):
            await c.list_posts(GID, 0)

    async def test_list_invites_rejects_malicious_counter(self):
        c = StubClient([(200, {"invites": [{"invite_id": "Invite000001", "used_count": "<b>1</b>"}]})])
        with self.assertRaises(RelayError):
            await c.list_invites(GID)

    async def test_events_normalized(self):
        c = StubClient([(200, {"events": [{"event_id": 3, "event_type": "profile_updated"}], "last_event_id": 3})])
        out = await c.list_events(GID, 0)
        self.assertEqual(out["last_event_id"], 3)
        self.assertFalse(out["has_more"])
        self.assertEqual(out["events"][0]["ref_id"], "")

class LongLivedInviteTests(unittest.IsolatedAsyncioTestCase):
    """P2-09：ttl_seconds=0 的长期邀请，真实 Relay 返回 expire_at: null；创建与列表解析都必须接受，
    其他非法 expire_at 仍拒绝。"""

    def client(self, payload):
        from unittest import mock
        c = gr.GroupRelayClient.__new__(gr.GroupRelayClient)
        c._path = lambda gid, *parts: "/groups/" + "/".join((gid, *parts))
        c._obj = mock.AsyncMock(return_value=payload)
        return c

    async def test_create_long_lived_invite_with_null_expire_at(self):
        c = self.client({"invite_id": "Invite000001", "invite_code": "code-123", "max_uses": 0,
                         "expire_at": None, "created_at": 1})
        out = await c.create_invite("Gr0up1Abc2De", 0, 0)
        self.assertEqual(out["invite_code"], "code-123")
        self.assertEqual(out["invite_id"], "Invite000001")
        self.assertIsNone(out.get("expire_at"))
        c._obj.assert_awaited_once()
        self.assertEqual(c._obj.await_args.args[2], {"max_uses": 0, "ttl_seconds": 0})

    async def test_invite_list_with_long_lived_entry_parses(self):
        c = self.client({"invites": [
            {"invite_id": "Invite000001", "max_uses": 0, "used_count": 0, "expire_at": None,
             "revoked": False, "created_at": 1},
            {"invite_id": "Invite000002", "max_uses": 5, "used_count": 1, "expire_at": 99,
             "revoked": False, "created_at": 1}]})
        out = await c.list_invites("Gr0up1Abc2De")
        self.assertEqual([i["invite_id"] for i in out], ["Invite000001", "Invite000002"])
        self.assertIsNone(out[0].get("expire_at"))
        self.assertEqual(out[1]["expire_at"], 99)

    async def test_bad_expire_at_still_rejected(self):
        for bad in ("1", -1, True, 2 ** 60):
            with self.subTest(bad=bad):
                with self.assertRaises(RelayError):
                    gr.normalize_invite({"invite_id": "Invite000001", "expire_at": bad})
                c = self.client({"invite_id": "Invite000001", "invite_code": "code", "expire_at": bad})
                with self.assertRaises(RelayError):
                    await c.create_invite("Gr0up1Abc2De", 0, 0)


class BackupByteLimitTests(unittest.TestCase):
    """P2-02：备份 2 MiB 上限按 UTF-8 字节数计算（多字节字符不能绕过），字符串与 JSON 对象一致。"""

    def test_multibyte_backup_over_byte_limit_is_rejected(self):
        import rapid_group_store as gs
        chars = gs.MAX_BACKUP_CHARS // 3 + 1000          # 字符数 < 2 MiB，UTF-8 字节数 > 2 MiB
        self.assertLess(chars, gs.MAX_BACKUP_CHARS)
        big = "中" * chars
        for data in (big, {"format": gs.BACKUP_FORMAT, "kdf": "scrypt", "pad": big},
                     {"format": gs.BACKUP_FORMAT, "kdf": "scrypt", "ciphertext": big}):
            with self.subTest(kind=type(data).__name__), self.assertRaises(ValueError) as cm:
                gs.import_backup(data, "backup-pass-2026")
            self.assertIn("过大", str(cm.exception))

    def test_just_under_byte_limit_is_not_called_too_large(self):
        import rapid_group_store as gs
        near = "中" * (gs.MAX_BACKUP_CHARS // 3 - 10)     # 字节数略低于上限
        with self.assertRaises(ValueError) as cm:
            gs.import_backup(near, "backup-pass-2026")
        self.assertNotIn("过大", str(cm.exception))


if __name__ == "__main__":
    unittest.main()
