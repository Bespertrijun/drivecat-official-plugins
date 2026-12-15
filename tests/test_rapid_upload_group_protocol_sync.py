"""群组同步协议对齐回归测试（rapid_groups.GroupService）。

- 2.2：帖子全量快照跟随 next_cursor；连续两页 reset / 游标无进展 / 水位无进展 / 超页数时报同步未完成，
  不推进水位（快照中途失败水位归零），缓存写 sync_incomplete；旧 Relay 按 next_since_ver 增量翻页。
- 2.3：WS 认证拒绝原因映射（永久 / 临时 / not_plugin）；_after_auth 按 posts_ver / profile_version 按需拉取。
- 2.4：group_auth_ack 分帧（more: true）逐帧独立处理。

用真实 GroupService / JsonStore（临时目录）；Relay 客户端换成按顺序返回预置页的替身。
"""

import asyncio
import logging
import tempfile
import types
import unittest
from pathlib import Path
from unittest import mock

from rapid_upload_fakes import FakeContext

import rapid_groups
from rapid_provider import RelayConnection
from rapid_common import UserError
from rapid_store import JsonStore

RELAY = "https://r.example.com"
GID, GID2 = "Gr0up1Abc2De", "Gr0up2Xyz3Fg"
LOG = "rapid-group-protocol-sync-test"


class Hub:
    def __init__(self):
        self.unregistered = []
        self.authed = []

    async def group_auth(self, relay, gids):
        self.authed.append((relay, list(gids)))

    def attach_groups(self, groups):
        pass

    async def reconcile(self):
        pass

    async def group_unregister(self, relay, gid):
        self.unregistered.append((relay, gid))

    def group_online(self, relay, gid):
        return False


class PagedClient:
    """list_posts 替身：按顺序返回预置页，记录 (since_ver, cursor)。"""

    def __init__(self, pages):
        self.pages = list(pages)
        self.calls = []

    async def list_posts(self, gid, since_ver, limit=200, cursor=None):
        self.calls.append((since_ver, cursor))
        if not self.pages:
            raise AssertionError("unexpected list_posts call")
        return self.pages.pop(0)


def page(*pids, posts_ver=5, nxt=5, more=False, cursor=None, reset=False, full=False):
    d = {"posts_ver": posts_ver, "next_since_ver": nxt, "has_more": more, "reset": reset, "full": full,
         "posts": [{"post_id": p, "revision": 1, "author_member_id": "Auth0r1Abc2D"} for p in pids],
         "deleted_post_ids": [], "online": {}}
    if cursor:
        d["next_cursor"] = cursor
    return d


class Base(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.ctx = FakeContext("plugin-x", Path(self._tmp.name), {})
        store = JsonStore(self.ctx.get_fs(), logging.getLogger(LOG))
        self.hub = Hub()
        self.svc = rapid_groups.GroupService(self.ctx, store, None, lambda: {}, logging.getLogger(LOG), self.hub)
        await self.svc.start()
        self.addAsyncCleanup(self.svc.close)
        for gid in (GID, GID2):
            self.svc.groups[gid] = {"group_id": gid, "status": "active", "relay": RELAY,
                                    "member_id": "Memb3r1Abc2D", "role": "member", "member_secret": "stub"}
        self.conn = types.SimpleNamespace(relay_url=RELAY)

    async def drain(self):
        while self.svc._tasks:
            await asyncio.gather(*list(self.svc._tasks), return_exceptions=True)


class ActiveCacheInvalidationTests(Base):
    """P0-03：撤权相关入口由 GroupService 自动作废 Bot 的 active 成员缓存（测试不手工调用 forget_active）。"""

    async def asyncSetUp(self):
        await super().asyncSetUp()
        self.forgot = []
        self.svc.bots = types.SimpleNamespace(forget_active=lambda gid=None: self.forgot.append(gid))
        self.svc.sync_posts = mock.AsyncMock(return_value=[])
        self.svc._schedule_refresh = mock.Mock()

    def event(self, kind, conn=None):
        self.svc.on_group_event(conn or self.conn, {"type": "group_event", "group_id": GID,
                                                    "event": {"event_id": 50, "event_type": kind}})

    async def test_membership_events_forget_cache(self):
        for kind in ("member_kicked", "member_left", "member_rejected", "owner_transferred"):
            with self.subTest(kind=kind):
                self.forgot.clear()
                self.event(kind)
                self.assertEqual(self.forgot, [GID])

    async def test_unrelated_or_foreign_events_keep_cache(self):
        self.event("post_created")
        self.event("member_kicked", conn=types.SimpleNamespace(relay_url="https://evil.example.com"))
        self.svc.on_group_resync(types.SimpleNamespace(relay_url="https://evil.example.com"), GID)
        self.assertEqual(self.forgot, [])

    async def test_resync_forgets_cache(self):
        self.svc.on_group_resync(self.conn, GID)
        await self.drain()
        self.assertEqual(self.forgot, [GID])

    async def test_kick_success_forgets_cache(self):
        with mock.patch.object(self.svc.manage, "_member_action", mock.AsyncMock()) as action:
            await self.svc.manage.kick(GID, "Memb3r9Zzz9Z")
        action.assert_awaited_once()
        self.assertEqual(self.forgot, [GID])

    async def test_kick_failure_keeps_cache(self):
        boom = mock.AsyncMock(side_effect=UserError("Relay 不可用", 502))
        with mock.patch.object(self.svc.manage, "_member_action", boom):
            with self.assertRaises(UserError):
                await self.svc.manage.kick(GID, "Memb3r9Zzz9Z")
        self.assertEqual(self.forgot, [])

    async def test_deactivate_forgets_cache_even_if_already_inactive(self):
        self.svc._deactivate(GID, "kicked")
        self.svc._deactivate(GID, "kicked")              # 状态未变的提前返回分支同样清缓存
        await self.drain()
        self.assertEqual(self.forgot, [GID, GID])
        self.assertEqual(self.svc.groups[GID]["status"], "kicked")


class OwnerEventCatchUpTests(Base):
    """2.3：群主离线 / resync 期间遗漏的 provider_misbehaving 由 GroupService 独立补拉写入本地告警栏（不依赖 Bot）。"""

    BAD = "Bad5eed1Abc2"

    async def asyncSetUp(self):
        await super().asyncSetUp()
        self.svc.groups[GID]["role"] = "owner"
        self.assertIsNone(self.svc.bots)                       # 没有启用 Bot
        cache = self.svc.cache(GID)
        cache["info"] = {"last_event_id": 10}
        cache["posts_ver"], cache["profile_version"], cache["profile"] = 5, 3, {"name": "群"}
        self.events = [
            {"event_id": 11, "event_type": "post_created", "ref_id": "PostA0000001", "meta": {}},
            {"event_id": 12, "event_type": "provider_misbehaving", "ref_id": self.BAD, "meta": {}},
            {"event_id": 13, "event_type": "provider_misbehaving", "ref_id": self.BAD, "meta": {}},
        ]
        self.list_calls = []
        test = self

        class Client:
            async def list_events(self, gid, after, limit=100):
                test.list_calls.append(after)
                evs = [e for e in test.events if e["event_id"] > after]
                return {"events": [dict(e) for e in evs], "has_more": False, "last_event_id": 13}

        async def client(gid):
            return Client()
        self.svc.client = client
        for obj, name in ((self.svc, "sync_posts"), (self.svc.manage, "refresh"),
                          (self.svc.seed, "register_groups")):
            patcher = mock.patch.object(obj, name, mock.AsyncMock(return_value=None))
            patcher.start()
            self.addCleanup(patcher.stop)

    def alerts(self):
        return [a for a in self.svc.cache(GID).get("alerts") or [] if a.get("type") == "provider_misbehaving"]

    async def test_offline_m3_recovered_after_auth_without_bot(self):
        self.svc.on_group_auth_ack(self.conn, {"accepted": [{"group_id": GID, "role": "owner", "posts_ver": 5,
                                                             "profile_version": 3, "last_event_id": 13}],
                                               "rejected": []})
        await self.drain()
        self.assertEqual(self.list_calls, [10])                 # 从离线前的本地水位补拉，不跳过离线期间事件
        alerts = self.alerts()
        self.assertEqual(len(alerts), 1)                         # 同一成员 1 小时去重
        self.assertEqual(alerts[0]["member_id"], self.BAD)
        self.assertEqual(self.svc.cache(GID)["owner_event_id"], 13)
        # 再次认证且无新事件：不重复拉取
        self.svc.on_group_auth_ack(self.conn, {"accepted": [{"group_id": GID, "role": "owner", "posts_ver": 5,
                                                             "profile_version": 3, "last_event_id": 13}],
                                               "rejected": []})
        await self.drain()
        self.assertEqual(self.list_calls, [10])

    async def test_resync_recovers_m3_without_bot(self):
        self.svc.cache(GID)["owner_event_id"] = 11
        self.svc.on_group_resync(self.conn, GID)
        await self.drain()
        self.assertEqual(self.list_calls, [11])
        self.assertEqual(len(self.alerts()), 1)
        self.assertEqual(self.svc.cache(GID)["owner_event_id"], 13)

    def _interleaved_client(self, on_call):
        """list_events 替身：先取事件快照，再在返回前执行 on_call（模拟响应处理前的新事件 / 并发 resync）。"""
        test = self

        class Client:
            async def list_events(self, gid, after, limit=100):
                test.list_calls.append(after)
                snap = [dict(e) for e in test.events if e["event_id"] > after]
                await on_call(gid)
                return {"events": snap, "has_more": False}

        async def client(gid):
            return Client()
        self.svc.client = client

    async def test_concurrent_resync_rechecks_after_current_catch_up(self):
        """2.3 ⑨：第一次补拉已取得最后一页快照、响应尚未处理完时新增 M3 告警并再次收到 group_resync：
        第二次请求登记待复检后立即返回；第一次补拉结束后从最新持久化水位再补一轮，新告警不丢。"""
        other = "Bad5eed2Abc3"
        self.svc.cache(GID)["owner_event_id"] = 10
        inner = []

        async def on_call(gid):
            if inner:
                return
            self.events.append({"event_id": 14, "event_type": "provider_misbehaving", "ref_id": other, "meta": {}})
            inner.append(await self.svc.catch_up_owner_events(gid))   # 并发补拉请求（resync）
        self._interleaved_client(on_call)
        alerted = await self.svc.catch_up_owner_events(GID)
        self.assertEqual(inner, [0])                              # 已有补拉在跑：只登记待复检
        self.assertEqual(self.list_calls, [10, 13])               # 结束后从持久化水位 13 再补一轮
        self.assertEqual(alerted, 3)
        self.assertEqual(sorted(a["member_id"] for a in self.alerts()), sorted([self.BAD, other]))
        self.assertEqual(self.svc.cache(GID)["owner_event_id"], 14)
        self.assertNotIn(GID, self.svc._event_catch_dirty)
        self.assertNotIn(GID, self.svc._owner_catching)
        # 复检完成后再次补拉：无新事件，只请求一次
        await self.svc.catch_up_owner_events(GID)
        self.assertEqual(self.list_calls, [10, 13, 14])

    async def test_concurrent_resync_recheck_is_bounded(self):
        """2.3 ⑨：每轮都被再次请求补拉时，复检最多追加 OWNER_CATCH_RERUNS 轮，不死循环。"""
        self.svc.cache(GID)["owner_event_id"] = 13

        async def on_call(gid):
            self.assertEqual(await self.svc.catch_up_owner_events(gid), 0)
        self._interleaved_client(on_call)
        await self.svc.catch_up_owner_events(GID)
        self.assertEqual(len(self.list_calls), self.svc.OWNER_CATCH_RERUNS + 1)
        self.assertNotIn(GID, self.svc._event_catch_dirty)
        self.assertNotIn(GID, self.svc._owner_catching)

    async def test_member_or_identity_change_skips_catch_up(self):
        self.svc.groups[GID]["role"] = "member"
        self.svc.cache(GID)["owner_event_id"] = 10
        self.assertEqual(await self.svc.catch_up_owner_events(GID), 0)
        self.assertEqual(self.list_calls, [])
        self.svc.groups[GID]["role"] = "owner"
        real = self.svc.identity_epoch
        calls = iter([1, 2])                                     # 拉取期间身份代次变化
        self.svc.identity_epoch = lambda gid: next(calls, 2)
        try:
            self.assertEqual(await self.svc.catch_up_owner_events(GID), 0)
        finally:
            self.svc.identity_epoch = real
        self.assertEqual(self.alerts(), [])
        self.assertEqual(self.svc.cache(GID)["owner_event_id"], 10)


class SnapshotSyncTests(Base):
    async def asyncSetUp(self):
        await super().asyncSetUp()
        self.applied = []

        def apply(gid, cache, post):            # 不走解密：直接记进缓存，不触发自动追更
            cache["posts"][post["post_id"]] = {"revision": post["revision"]}
            self.applied.append(post["post_id"])
            return None
        self.svc._apply_post = apply

    def use(self, *pages):
        self.client = PagedClient(pages)

        async def client(gid):
            return self.client
        self.svc.client = client

    def cache(self):
        return self.svc.cache(GID)

    async def test_full_snapshot_follows_cursor(self):
        self.use(page("PostA0000001", "PostB0000001", nxt=2, more=True, cursor="v1.5.2", full=True),
                 page("PostC0000001", nxt=5, full=True))
        await self.svc.sync_posts(GID)
        self.assertEqual(self.client.calls, [(0, None), (0, "v1.5.2")])
        self.assertEqual(self.applied, ["PostA0000001", "PostB0000001", "PostC0000001"])
        self.assertEqual(self.cache()["posts_ver"], 5)
        self.assertNotIn("sync_incomplete", self.cache())

    async def test_consecutive_resets_abort(self):
        self.cache()["posts_ver"] = 10
        self.use(page(nxt=1, more=True, cursor="v1.9.1", reset=True, full=True),
                 page(nxt=2, more=True, cursor="v1.9.2", reset=True, full=True))
        with self.assertRaises(UserError) as cm:
            await self.svc.sync_posts(GID)
        self.assertEqual(cm.exception.status, 502)
        self.assertEqual(self.cache()["posts_ver"], 0)            # 快照未完成：下次重新全量
        self.assertIn("sync_incomplete", self.cache())

    async def test_cursor_not_advancing_aborts(self):
        self.use(page("PostA0000001", nxt=2, more=True, cursor="v1.5.2", full=True),
                 page("PostB0000001", nxt=3, more=True, cursor="v1.5.2", full=True))
        with self.assertRaises(UserError):
            await self.svc.sync_posts(GID)
        self.assertEqual(self.cache()["posts_ver"], 0)
        self.assertIn("游标", self.cache()["sync_incomplete"]["reason"])

    async def test_incremental_watermark_not_advancing_keeps_watermark(self):
        self.cache()["posts_ver"] = 10
        self.use(page(posts_ver=12, nxt=10, more=True))
        with self.assertRaises(UserError):
            await self.svc.sync_posts(GID)
        self.assertEqual(self.cache()["posts_ver"], 10)           # 增量失败：不推进也不归零
        self.assertIn("sync_incomplete", self.cache())

    async def test_incremental_legacy_paging(self):
        self.cache()["posts_ver"] = 10
        self.use(page("PostA0000001", posts_ver=15, nxt=12, more=True), page(posts_ver=15, nxt=15))
        await self.svc.sync_posts(GID)
        self.assertEqual(self.client.calls, [(10, None), (12, None)])
        self.assertEqual(self.cache()["posts_ver"], 15)

    async def test_success_clears_previous_incomplete(self):
        self.cache()["sync_incomplete"] = {"reason": "x", "at": 1}
        self.use(page(nxt=5))
        await self.svc.sync_posts(GID)
        self.assertNotIn("sync_incomplete", self.cache())

    async def test_page_limit_aborts(self):
        self.cache()["posts_ver"] = 1
        self.use(*[page(posts_ver=99, nxt=2 + i, more=True) for i in range(5)])
        with mock.patch.object(rapid_groups, "MAX_SYNC_PAGES", 3):
            with self.assertRaises(UserError):
                await self.svc.sync_posts(GID)
        self.assertEqual(len(self.client.calls), 3)
        self.assertIn("上限", self.cache()["sync_incomplete"]["reason"])

    async def test_large_snapshot_resumes_across_rounds(self):
        """2.2：全量快照超过单轮翻页预算：持久化 snapshot_cursor / snapshot_ver，下一轮从断点继续，
        不从第 1 页重头拉；最终页 has_more=false 才清断点并提交 posts_ver。"""
        self.use(page("PostA0000001", posts_ver=9, nxt=1, more=True, cursor="v1.9.1", full=True),
                 page("PostB0000001", posts_ver=9, nxt=2, more=True, cursor="v1.9.2", full=True))
        with mock.patch.object(rapid_groups, "MAX_SYNC_PAGES", 2):
            with self.assertRaises(UserError):
                await self.svc.sync_posts(GID)
        self.assertEqual(self.client.calls, [(0, None), (0, "v1.9.1")])
        self.assertEqual(self.cache()["posts_ver"], 0)                 # 本地列表尚不完整：不提交水位
        self.assertEqual(self.cache()["snapshot_cursor"], "v1.9.2")
        self.assertEqual(self.cache()["snapshot_ver"], 9)
        self.assertTrue(self.cache()["sync_incomplete"]["resumable"])
        # 第二轮：直接从断点继续，绝不重新请求第 1 页
        self.use(page("PostC0000001", posts_ver=9, nxt=3, more=True, cursor="v1.9.3", full=True),
                 page("PostD0000001", posts_ver=9, nxt=9, full=True))
        with mock.patch.object(rapid_groups, "MAX_SYNC_PAGES", 2):
            await self.svc.sync_posts(GID)
        self.assertEqual(self.client.calls, [(0, "v1.9.2"), (0, "v1.9.3")])
        self.assertEqual(self.applied, ["PostA0000001", "PostB0000001", "PostC0000001", "PostD0000001"])
        self.assertEqual(self.cache()["posts_ver"], 9)
        self.assertNotIn("snapshot_cursor", self.cache())
        self.assertNotIn("snapshot_ver", self.cache())
        self.assertNotIn("sync_incomplete", self.cache())

    async def test_resume_reset_restarts_snapshot(self):
        """2.2：续传途中 Relay 返回 reset：清空旧断点重开新快照。"""
        self.cache().update(posts_ver=0, snapshot_cursor="v1.9.2", snapshot_ver=9)
        self.use(page("PostA0000001", posts_ver=12, nxt=2, more=True, cursor="v1.12.1", reset=True, full=True),
                 page("PostB0000001", posts_ver=12, nxt=12, full=True))
        await self.svc.sync_posts(GID)
        self.assertEqual(self.client.calls, [(0, "v1.9.2"), (0, "v1.12.1")])
        self.assertEqual(self.cache()["posts_ver"], 12)
        self.assertNotIn("snapshot_cursor", self.cache())

    async def test_resume_abort_drops_cursor(self):
        """2.2：续传中异常中止（游标不前进）：丢弃断点，下次重开新快照。"""
        self.cache().update(posts_ver=0, snapshot_cursor="v1.9.2", snapshot_ver=9)
        self.use(page("PostA0000001", posts_ver=9, nxt=3, more=True, cursor="v1.9.2", full=True))
        with self.assertRaises(UserError):
            await self.svc.sync_posts(GID)
        self.assertEqual(self.cache()["posts_ver"], 0)
        self.assertNotIn("snapshot_cursor", self.cache())
        self.assertNotIn("snapshot_ver", self.cache())

    def _follow_setup(self):
        """2.2 ⑧：apply 返回 pid（视为新帖 / revision 变化），自动追更入口换成 AsyncMock 记录调用。"""
        def apply(gid, cache, post):
            cache["posts"][post["post_id"]] = {"revision": post["revision"]}
            self.applied.append(post["post_id"])
            return post["post_id"]
        self.svc._apply_post = apply
        self.svc.known_revision = lambda gid, pid: self.cache()["posts"].get(pid, {}).get("revision", 0)
        follow = mock.AsyncMock()
        self.svc.sync.on_posts_changed = follow
        return follow

    async def test_resume_keeps_follow_changes_and_prefers_snapshot_ver(self):
        """2.2 ⑧：大群快照跨轮续传：第一轮中断时持久化累计变更并为自动追更帖子登记 pending_revision，
        快照版本优先取 snapshot_ver；最终页完成后对完整累计集合（去重）只触发一次 on_posts_changed。"""
        a, b, c = "PostA0000001", "PostB0000001", "PostC0000001"
        follow = self._follow_setup()
        self.svc.gstore.save_saved({f"{GID}:{a}": {"auto_follow": True, "saved_revision": 0}})
        p1 = page(a, posts_ver=20, nxt=1, more=True, cursor="v1.9.1", full=True)
        p2 = page(b, posts_ver=21, nxt=2, more=True, cursor="v1.9.2", full=True)
        p1["snapshot_ver"] = p2["snapshot_ver"] = 9              # 持续发帖：posts_ver 前进，snapshot_ver 固定
        self.use(p1, p2)
        with mock.patch.object(rapid_groups, "MAX_SYNC_PAGES", 2):
            with self.assertRaises(UserError):
                await self.svc.sync_posts(GID)
        await self.drain()
        self.assertEqual(self.cache()["snapshot_ver"], 9)          # 优先 snapshot_ver，而非 posts_ver=21
        self.assertEqual(self.cache()["snapshot_changed"], [a, b])
        follow.assert_not_called()                                 # 快照未完成：暂不追更
        # 中途重启也不漏：已开自动追更的帖子已登记待追版本
        self.assertEqual(self.svc.gstore.load_saved()[f"{GID}:{a}"]["pending_revision"], 1)
        # 第二轮续传到最终页：合并前序累计变更（a 重复出现只算一次）
        p3 = page(c, a, posts_ver=22, nxt=9, full=True)
        p3["snapshot_ver"] = 9
        self.use(p3)
        changed = await self.svc.sync_posts(GID)
        await self.drain()
        self.assertEqual(self.client.calls, [(0, "v1.9.2")])
        self.assertEqual(changed, [a, b, c])
        follow.assert_called_once_with(GID, [a, b, c])
        self.assertEqual(self.cache()["posts_ver"], 9)
        for key in ("snapshot_cursor", "snapshot_ver", "snapshot_changed", "sync_incomplete"):
            self.assertNotIn(key, self.cache())

    async def test_resume_reset_drops_carried_changes(self):
        """2.2 ⑧：续传途中收到 reset：清空旧 snapshot_changed 重新累计，只追新快照里的变更。"""
        follow = self._follow_setup()
        self.cache().update(posts_ver=0, snapshot_cursor="v1.9.2", snapshot_ver=9,
                            snapshot_changed=["PostA0000001"])
        self.use(page("PostB0000001", posts_ver=12, nxt=12, reset=True, full=True))
        changed = await self.svc.sync_posts(GID)
        await self.drain()
        self.assertEqual(changed, ["PostB0000001"])
        follow.assert_called_once_with(GID, ["PostB0000001"])
        self.assertNotIn("snapshot_changed", self.cache())


class AuthAckTests(Base):
    async def asyncSetUp(self):
        await super().asyncSetUp()
        self.after = []

        async def after(relay, entries):
            self.after.append([e["group_id"] for e in entries])
        self.svc._after_auth = after

    async def test_split_frames_processed_independently(self):
        self.svc.on_group_auth_ack(self.conn, {"type": "group_auth_ack", "more": True,
                                               "accepted": [{"group_id": GID, "role": "member", "posts_ver": 3}],
                                               "rejected": []})
        self.svc.on_group_auth_ack(self.conn, {"type": "group_auth_ack", "accepted": [],
                                               "rejected": [{"group_id": GID2, "reason": "kicked"}]})
        await self.drain()
        self.assertEqual(self.after, [[GID]])
        self.assertEqual(self.svc.groups[GID]["status"], "active")
        self.assertEqual(self.svc.groups[GID2]["status"], "kicked")
        self.assertIn((RELAY, GID2), self.hub.unregistered)

    async def test_permanent_reasons_deactivate(self):
        for reason in ("left", "rejected", "dissolved", "not_found"):
            with self.subTest(reason=reason):
                self.svc.groups[GID]["status"] = "active"
                self.svc.on_group_auth_ack(self.conn, {"rejected": [{"group_id": GID, "reason": reason}]})
                await self.drain()
                self.assertEqual(self.svc.groups[GID]["status"], reason)

    async def test_temporary_and_unknown_reasons_keep_state(self):
        for reason in ("too_many_groups", "member_kicked", "whatever", "<b>"):
            with self.subTest(reason=reason):
                self.svc.on_group_auth_ack(self.conn, {"rejected": [{"group_id": GID, "reason": reason}]})
                await self.drain()
                self.assertEqual(self.svc.groups[GID]["status"], "active")
                self.assertNotIn("auth_error", self.svc.groups[GID])

    async def test_temporary_reasons_keep_credentials_and_backoff_retry(self):
        """2.3：§10.2 临时拒绝 rate_limited / retry_later / too_many_groups：保留凭证、绝不 _deactivate()，
        写本地告警并按退避对该群单独重发 group_auth；认证成功后退避归零。"""
        self.svc.AUTH_RETRY_BASE = 0.01
        for reason in ("rate_limited", "retry_later", "too_many_groups"):
            with self.subTest(reason=reason):
                self.hub.authed.clear()
                with mock.patch.object(self.svc, "_deactivate") as deact:
                    self.svc.on_group_auth_ack(self.conn, {"rejected": [{"group_id": GID, "reason": reason}]})
                    await self.drain()
                deact.assert_not_called()
                rec = self.svc.groups[GID]
                self.assertEqual(rec["status"], "active")
                self.assertNotIn("auth_error", rec)
                self.assertEqual(rec["member_secret"], "stub")                 # 凭证保留
                self.assertIn(GID, [g for g, _ in self.svc.group_credentials(RELAY)])
                alerts = [a for a in self.svc.cache(GID).get("alerts") or [] if a.get("type") == "auth_retry"]
                self.assertTrue(any(a.get("reason") == reason for a in alerts))
                self.assertIn(GID, self.svc._auth_retry)
                await asyncio.sleep(0.2)                                         # 等退避到期
                await self.drain()
                self.assertIn((RELAY, [GID]), self.hub.authed)                   # 只对该群重认证
                self.assertNotIn(GID2, [g for _, gs in self.hub.authed for g in gs])
                self.svc.on_group_auth_ack(self.conn, {"accepted": [{"group_id": GID, "role": "member"}],
                                                       "rejected": []})
                await self.drain()
                self.assertNotIn(GID, self.svc._auth_retry)                      # 成功后退避归零

    async def test_temporary_backoff_grows_and_cancelled_on_deactivate(self):
        """2.3：连续临时拒绝退避递增；群停用时取消待触发的重认证。"""
        first = self.svc._schedule_auth_retry(RELAY, GID)
        second = self.svc._schedule_auth_retry(RELAY, GID)
        self.assertGreater(second, first)
        _count, handle = self.svc._auth_retry[GID]
        self.svc._deactivate(GID, "kicked")
        await self.drain()
        self.assertNotIn(GID, self.svc._auth_retry)
        self.assertTrue(handle.cancelled())

    async def test_not_plugin_marks_auth_error_and_stops_auth(self):
        self.svc.on_group_auth_ack(self.conn, {"rejected": [{"group_id": GID, "reason": "not_plugin"}]})
        await self.drain()
        rec = self.svc.groups[GID]
        self.assertEqual(rec["status"], "active")
        self.assertEqual(rec["auth_error"], "not_plugin")
        self.assertNotIn(GID, [g for g, _ in self.svc.group_credentials(RELAY)])
        self.assertIn(GID2, [g for g, _ in self.svc.group_credentials(RELAY)])

    async def test_other_relay_ack_ignored(self):
        other = types.SimpleNamespace(relay_url="https://evil.example.com")
        self.svc.on_group_auth_ack(other, {"accepted": [{"group_id": GID}],
                                           "rejected": [{"group_id": GID2, "reason": "kicked"}]})
        await self.drain()
        self.assertEqual(self.after, [])
        self.assertEqual(self.svc.groups[GID2]["status"], "active")


class AfterAuthTests(Base):
    async def asyncSetUp(self):
        await super().asyncSetUp()
        cache = self.svc.cache(GID)
        cache["posts_ver"], cache["profile_version"], cache["profile"] = 5, 3, {"name": "群"}
        self.svc.sync_posts = mock.AsyncMock(return_value=[])
        self.refresh = mock.AsyncMock(return_value={"status": "active"})
        self.register = mock.AsyncMock()
        for obj, name, value in ((self.svc.manage, "refresh", self.refresh),
                                 (self.svc.seed, "register_groups", self.register)):
            patcher = mock.patch.object(obj, name, value)
            patcher.start()
            self.addCleanup(patcher.stop)

    async def run_entry(self, **entry):
        self.svc.sync_posts.reset_mock()
        self.refresh.reset_mock()
        await self.svc._after_auth(RELAY, [{"group_id": GID, **entry}])
        return self.svc.sync_posts.await_count, self.refresh.await_count

    async def test_pulls_only_changed_versions(self):
        self.assertEqual(await self.run_entry(posts_ver=5, profile_version=3), (0, 0))
        self.assertEqual(await self.run_entry(posts_ver=6, profile_version=3), (1, 0))
        self.assertEqual(await self.run_entry(posts_ver=5, profile_version=4), (0, 1))
        self.assertEqual(await self.run_entry(), (1, 1))                 # 旧 Relay 不给版本：全量
        self.register.assert_awaited()

    async def test_missing_local_profile_refreshes(self):
        self.svc.cache(GID)["profile"] = None
        self.assertEqual(await self.run_entry(posts_ver=5, profile_version=3), (0, 1))

class GroupRegisterAckTests(Base):
    """2.5：group_register_ack 只消费本连接已发送、仍待确认且 revision 一致的条目；伪造 / 跨 Relay / 旧 revision /
    已作废的回执绝不删除保种映射或帖子缓存；合法 not_found 单次生效。走真实 RelayConnection → GroupService → SeedManager。"""

    PID = "P0st1Abc2DeF"

    async def asyncSetUp(self):
        await super().asyncSetUp()
        self.real = self.make_conn(RELAY)
        self.svc.seed.upsert(GID, self.PID, 1, 0, {})
        self.assertIsNotNone(self.svc.seed.get(GID, self.PID))

    def make_conn(self, relay):
        conn = RelayConnection(relay, lambda: None, lambda: [], lambda *a: None, lambda *a: None,
                               logging.getLogger(LOG))
        conn._groups = self.svc
        conn.forwarded = []

        def forward(name, c, msg):
            conn.forwarded.append(msg)
            getattr(self.svc, name)(c, msg)
        conn._group_callback = forward

        async def fake_send(frame, prepare=None):
            if prepare is not None:
                prepare()                     # 2.5 ⑩：模拟真实发送路径在 send_str 前转入待确认
            return True
        conn._group_send = fake_send
        return conn

    def ack(self, conn, reason="not_found"):
        import json
        conn._dispatch(json.dumps({"type": "group_register_ack", "accepted": [], "rejected": [
            {"group_id": GID, "post_id": self.PID, "reason": reason}]}))

    def mapped(self):
        return self.svc.seed.get(GID, self.PID) is not None

    async def test_forged_or_unsent_ack_ignored(self):
        self.assertEqual(self.real._pending_group_posts, {})
        self.ack(self.real)
        await self.drain()
        self.assertEqual(self.real.forwarded, [])
        self.assertTrue(self.mapped())

    async def test_late_ack_for_old_revision_ignored(self):
        await self.real.group_register([(GID, [{"post_id": self.PID, "revision": 1, "items": "all"}])])
        self.assertEqual(self.real._pending_group_posts, {(GID, self.PID): 1})
        self.svc.seed.upsert(GID, self.PID, 2, 0, {}, replace=True)    # 本地已升级到 revision 2
        self.ack(self.real)
        await self.drain()
        self.assertEqual(len(self.real.forwarded), 1)                   # 连接层附上发送时的 revision=1
        self.assertEqual(self.real.forwarded[0]["rejected"][0]["revision"], 1)
        self.assertTrue(self.mapped())                                  # 保种模块核对 revision 不一致：忽略
        self.assertEqual(self.svc.seed.get(GID, self.PID)["revision"], 2)

    async def test_cross_relay_ack_ignored(self):
        other = self.make_conn("https://other.example.com")
        await other.group_register([(GID, [{"post_id": self.PID, "revision": 1, "items": "all"}])])
        self.ack(other)
        await self.drain()
        self.assertEqual(len(other.forwarded), 1)
        self.assertTrue(self.mapped())                                  # 群不属于该 Relay：GroupService 过滤

    async def test_clear_pending_and_unregister_drop_pending(self):
        entry = [(GID, [{"post_id": self.PID, "revision": 1, "items": "all"}])]
        await self.real.group_register(entry)
        self.real.clear_group_pending(GID)                              # 身份变化 / 隔离
        self.ack(self.real)
        await self.real.group_register(entry)
        await self.real.group_unregister(GID, [self.PID])               # 停止保种该帖
        self.ack(self.real)
        await self.real.group_register(entry)
        await self.real.stop()                                          # 断线 / 卸载
        self.ack(self.real)
        await self.drain()
        self.assertEqual(self.real.forwarded, [])
        self.assertEqual(self.real._pending_group_posts, {})
        self.assertTrue(self.mapped())

    async def test_valid_not_found_applies_exactly_once(self):
        await self.real.group_register([(GID, [{"post_id": self.PID, "revision": 1, "items": "all"}])])
        self.ack(self.real)
        await self.drain()
        self.assertFalse(self.mapped())                                 # 合法拒绝：删除映射
        self.assertEqual(self.real._pending_group_posts, {})
        self.svc.seed.upsert(GID, self.PID, 1, 0, {})
        self.ack(self.real)                                             # 重复回执：已消费，不再处理
        await self.drain()
        self.assertEqual(len(self.real.forwarded), 1)
        self.assertTrue(self.mapped())

    def _record_frames(self, conn):
        """2.5 ⑩：记录真实发出的 group_register 帧；连接视为在线且该群已通过认证（补发前提）。"""
        conn.frames = []

        async def send(frame, prepare=None):
            if prepare is not None:           # 2.5 ⑩：模拟真实发送路径在 send_str 前转入待确认
                frame = prepare()
                if frame is None:
                    return True
            conn.frames.append(frame)
            return True
        conn._group_send = send
        conn.connected = True
        conn.group_accepted[GID] = {"group_id": GID, "role": "member"}

    @staticmethod
    def _revs(frame):
        return [(g["group_id"], p["post_id"], p["revision"]) for g in frame["groups"] for p in g["posts"]]

    async def _settle_conn(self, conn):
        for _ in range(5):
            await asyncio.gather(*list(getattr(conn, "_handlers", []) or []), return_exceptions=True)
            await asyncio.sleep(0)
        await self.drain()

    async def test_inflight_register_queues_newer_revision_until_ack(self):
        """2.5 ⑩：先发 rev 1，ACK 未到前再发 rev 2：rev 2 不发送、不覆盖在途登记；随后到达的 rev 1
        not_found ACK 只归属 rev 1（保种核对 revision 不一致不删 rev 2 映射）；rev 2 在 ACK 后被补发并正常确认。"""
        import json
        conn = self.real
        self._record_frames(conn)
        key = (GID, self.PID)
        await conn.group_register([(GID, [{"post_id": self.PID, "revision": 1, "items": "all"}])])
        self.assertEqual(len(conn.frames), 1)
        self.svc.seed.upsert(GID, self.PID, 2, 0, {}, replace=True)     # 本地升级到 revision 2
        await conn.group_register([(GID, [{"post_id": self.PID, "revision": 2, "items": "all"}])])
        self.assertEqual(len(conn.frames), 1)                           # rev 1 在途：rev 2 暂不发送
        self.assertEqual(conn._pending_group_posts, {key: 1})           # 在途登记未被覆盖
        self.assertEqual(conn._queued_group_posts[key]["revision"], 2)
        # rev 1 的拒绝 ACK 迟到：只归属 rev 1
        self.ack(conn, "not_found")
        await self._settle_conn(conn)
        self.assertEqual(len(conn.forwarded), 1)
        self.assertEqual(conn.forwarded[0]["rejected"][0]["revision"], 1)
        self.assertTrue(self.mapped())                                  # rev 2 映射绝不被删
        self.assertEqual(self.svc.seed.get(GID, self.PID)["revision"], 2)
        # ACK 后补发积压的 rev 2
        self.assertEqual(len(conn.frames), 2)
        self.assertEqual(self._revs(conn.frames[1]), [(GID, self.PID, 2)])
        self.assertEqual(conn._pending_group_posts, {key: 2})
        self.assertEqual(conn._queued_group_posts, {})
        # rev 2 的接受 ACK 正常消费并附上 revision=2
        conn._dispatch(json.dumps({"type": "group_register_ack",
                                   "accepted": [{"group_id": GID, "post_id": self.PID}], "rejected": []}))
        await self._settle_conn(conn)
        self.assertEqual(len(conn.forwarded), 2)
        self.assertEqual(conn.forwarded[1]["accepted"][0]["revision"], 2)
        self.assertEqual(conn._pending_group_posts, {})
        self.assertTrue(self.mapped())
        self.assertEqual(len(conn.frames), 2)                           # 没有多余补发

    async def test_queued_register_dropped_on_clear_unregister_and_stop(self):
        """2.5 ⑩：clear_group_pending / group_unregister / stop 同步清空积压的待补发声明，迟到 ACK 不触发补发。"""
        conn = self.real
        self._record_frames(conn)
        key = (GID, self.PID)
        rev1 = [(GID, [{"post_id": self.PID, "revision": 1, "items": "all"}])]
        rev2 = [(GID, [{"post_id": self.PID, "revision": 2, "items": "all"}])]
        for drop in ("clear", "unregister", "stop"):
            with self.subTest(drop=drop):
                conn._pending_group_posts.clear()
                conn._queued_group_posts.clear()
                await conn.group_register(rev1)
                await conn.group_register(rev2)
                self.assertIn(key, conn._queued_group_posts)
                if drop == "clear":
                    conn.clear_group_pending(GID)
                elif drop == "unregister":
                    await conn.group_unregister(GID, [self.PID])
                else:
                    await conn.stop()
                self.assertEqual(conn._queued_group_posts, {})
                sent = len(conn.frames)
                self.ack(conn)
                await self._settle_conn(conn)
                self.assertEqual(len(conn.frames), sent)                # 不补发
                self._record_frames(conn) if drop != "stop" else None
        self.assertTrue(self.mapped())

    async def test_multiframe_register_concurrent_never_overwrites_pending(self):
        """2.5 ⑩：A 的一批拆成 2 帧（P 的 rev 1 在第 2 帧），第 1 帧发送暂停期间 B 并发注册 P 的 rev 2：
        B 被 _group_reg_lock 串行化，且 A 在首次 await 前已整批预占，B 只能进积压队列，绝不覆盖 rev 1 的
        待确认登记；随后 P 的 ACK 只归属 rev 1，rev 2 在 ACK 后补发。"""
        import rapid_provider
        conn = self.real
        self._record_frames(conn)
        key, other = (GID, self.PID), (GID, "Q0st1Abc2DeF")
        entered, gate = asyncio.Event(), asyncio.Event()

        async def send(frame, prepare=None):
            if prepare is not None:           # 2.5 ⑩：模拟真实发送路径在 send_str 前转入待确认
                frame = prepare()
                if frame is None:
                    return True
            conn.frames.append(frame)
            if len(conn.frames) == 1:
                entered.set()
                await gate.wait()
            return True
        conn._group_send = send
        with mock.patch.object(rapid_provider, "GROUP_POSTS_PER_FRAME", 1):
            a = asyncio.create_task(conn.group_register([(GID, [
                {"post_id": other[1], "revision": 1, "items": "all"},
                {"post_id": self.PID, "revision": 1, "items": "all"}])]))
            await entered.wait()
            # 2.5 ⑩：首次 await 前整批预占；只有正在发送的第 1 帧转入待确认，第 2 帧的 P 仅预占
            self.assertEqual(conn._pending_group_posts, {other: 1})
            self.assertEqual(conn._reserved_group_posts, {key: 1})
            self.svc.seed.upsert(GID, self.PID, 2, 0, {}, replace=True)
            b = asyncio.create_task(conn.group_register(
                [(GID, [{"post_id": self.PID, "revision": 2, "items": "all"}])]))
            for _ in range(5):
                await asyncio.sleep(0)
            self.assertFalse(b.done())                                        # B 被锁阻塞
            self.assertEqual(conn._reserved_group_posts[key], 1)
            gate.set()
            self.assertEqual(await a, 2)
            self.assertEqual(await b, 0)                                      # B 只入积压队列，不发帧
        self.assertEqual([self._revs(f) for f in conn.frames],
                         [[(GID, other[1], 1)], [(GID, self.PID, 1)]])
        self.assertEqual(conn._pending_group_posts, {other: 1, key: 1})       # rev 1 登记未被覆盖
        self.assertEqual(conn._reserved_group_posts, {})
        self.assertEqual(conn._queued_group_posts[key]["revision"], 2)
        self.ack(conn, "not_found")
        await self._settle_conn(conn)
        self.assertEqual(conn.forwarded[-1]["rejected"][0]["revision"], 1)   # ACK 只归属 rev 1
        self.assertTrue(self.mapped())                                        # rev 2 映射绝不被删
        self.assertEqual(self.svc.seed.get(GID, self.PID)["revision"], 2)
        self.assertEqual(self._revs(conn.frames[-1]), [(GID, self.PID, 2)])  # ACK 后补发 rev 2
        self.assertEqual(conn._pending_group_posts, {other: 1, key: 2})
        self.assertEqual(conn._queued_group_posts, {})

    async def test_stale_queued_register_not_resent_after_newer_direct_register(self):
        """2.5 ⑩：rev 1 在途、rev 2 积压；rev 1 的 ACK 消费后积压声明仍留在队列（不提前取出），补发任务尚未执行时
        rev 3 直接取得发送资格并同步淘汰 rev 2；即使 rev 3 也已确认后旧补发任务才执行，rev 2 绝不再被发送。"""
        import json
        conn = self.real
        self._record_frames(conn)
        key = (GID, self.PID)
        spawned = []
        conn._spawn = spawned.append                                          # 延后执行补发任务
        await conn.group_register([(GID, [{"post_id": self.PID, "revision": 1, "items": "all"}])])
        await conn.group_register([(GID, [{"post_id": self.PID, "revision": 2, "items": "all"}])])
        self.assertEqual(conn._queued_group_posts[key]["revision"], 2)
        accepted = json.dumps({"type": "group_register_ack",
                               "accepted": [{"group_id": GID, "post_id": self.PID}], "rejected": []})
        conn._dispatch(accepted)
        self.assertEqual(len(spawned), 1)
        self.assertEqual(conn._pending_group_posts, {})
        self.assertEqual(conn._queued_group_posts[key]["revision"], 2)       # ACK 后未被提前取出
        self.svc.seed.upsert(GID, self.PID, 3, 0, {}, replace=True)
        await conn.group_register([(GID, [{"post_id": self.PID, "revision": 3, "items": "all"}])])
        self.assertEqual(conn._pending_group_posts, {key: 3})
        self.assertEqual(conn._queued_group_posts, {})                        # 直接发送淘汰旧积压
        conn._dispatch(accepted)                                              # rev 3 也已确认
        self.assertEqual(len(spawned), 1)                                     # 无积压：不再派生补发
        for coro in spawned:
            await coro                                                        # 迟到的旧补发任务
        await self._settle_conn(conn)
        self.assertEqual([self._revs(f) for f in conn.frames],
                         [[(GID, self.PID, 1)], [(GID, self.PID, 3)]])        # rev 2 从未发送
        self.assertEqual([m["accepted"][0]["revision"] for m in conn.forwarded], [1, 3])
        self.assertEqual(conn._pending_group_posts, {})
        self.assertEqual(conn._queued_group_posts, {})

    async def test_multiframe_send_failure_rolls_back_only_this_batch(self):
        """2.5 ⑩：多帧批次第 1 帧发送失败时，只撤销本批（含未发出的后续帧）且 revision 仍匹配的登记，
        其他批次的在途登记保持不变。"""
        import rapid_provider
        conn = self.real
        self._record_frames(conn)
        keep = (GID, "K0st1Abc2DeF")
        conn._pending_group_posts[keep] = 5                                   # 其他批次的在途登记

        async def fail(frame, prepare=None):
            conn.frames.append(frame)
            return False
        conn._group_send = fail
        with mock.patch.object(rapid_provider, "GROUP_POSTS_PER_FRAME", 1):
            await conn.group_register([(GID, [
                {"post_id": "Q0st1Abc2DeF", "revision": 1, "items": "all"},
                {"post_id": self.PID, "revision": 1, "items": "all"}])])
        self.assertEqual(len(conn.frames), 1)                                 # 失败后不再发后续帧
        self.assertEqual(conn._pending_group_posts, {keep: 5})
        self.assertEqual(conn._reserved_group_posts, {})                      # 未发帧的预占已撤回

    def _gate_first_frame(self, conn):
        """2.5 ⑩：第 1 帧发送时暂停，直到 gate 放行；其余帧照常记录。"""
        entered, gate = asyncio.Event(), asyncio.Event()

        async def send(frame, prepare=None):
            if prepare is not None:           # 2.5 ⑩：模拟真实发送路径在 send_str 前转入待确认
                frame = prepare()
                if frame is None:
                    return True
            conn.frames.append(frame)
            if len(conn.frames) == 1:
                entered.set()
                await gate.wait()
            return True
        conn._group_send = send
        return entered, gate

    async def test_multiframe_unsent_frame_ack_not_consumed_early(self):
        """2.5 ⑩：P 在多帧批次的第 2 帧；第 1 帧发送暂停期间到达针对 P 的 not_found 伪造 / 迟到 ACK：P 仅预占、
        尚未发出，该 ACK 被完全忽略（保种映射与帖子缓存绝不删除）；两帧都发出后针对 P 的正常 ACK 被正确消费。"""
        import rapid_provider
        conn = self.real
        self._record_frames(conn)
        key, other = (GID, self.PID), (GID, "Q0st1Abc2DeF")
        entered, gate = self._gate_first_frame(conn)
        with mock.patch.object(self.svc, "forget_post", wraps=self.svc.forget_post) as forget, \
                mock.patch.object(rapid_provider, "GROUP_POSTS_PER_FRAME", 1):
            task = asyncio.create_task(conn.group_register([(GID, [
                {"post_id": other[1], "revision": 1, "items": "all"},
                {"post_id": self.PID, "revision": 1, "items": "all"}])]))
            await entered.wait()
            self.assertEqual(conn._pending_group_posts, {other: 1})
            self.assertEqual(conn._reserved_group_posts, {key: 1})
            self.ack(conn, "not_found")                                      # 针对尚未发出的 P
            await self._settle_conn(conn)
            self.assertEqual(conn.forwarded, [])                              # 完全忽略
            self.assertTrue(self.mapped())                                    # 保种映射未删
            forget.assert_not_called()                                        # 帖子缓存未清
            self.assertEqual(conn._reserved_group_posts, {key: 1})
            gate.set()
            self.assertEqual(await task, 2)
            self.assertEqual([self._revs(f) for f in conn.frames],
                             [[(GID, other[1], 1)], [(GID, self.PID, 1)]])
            self.assertEqual(conn._pending_group_posts, {other: 1, key: 1})
            self.assertEqual(conn._reserved_group_posts, {})
            self.ack(conn, "not_found")                                      # 第 2 帧发出后的正常 ACK
            await self._settle_conn(conn)
            self.assertEqual(len(conn.forwarded), 1)
            self.assertEqual(conn.forwarded[0]["rejected"][0]["revision"], 1)
            self.assertFalse(self.mapped())                                   # 正确消费：删除映射
            forget.assert_called_once_with(GID, self.PID)
        self.assertEqual(conn._pending_group_posts, {other: 1})

    async def test_multiframe_reserved_post_cancelled_before_send_is_skipped(self):
        """2.5 ⑩：第 1 帧发送暂停期间，仅预占在第 2 帧的 P 被 group_unregister 取消：第 2 帧剔除 P 不发送，
        预占 / 待确认都不残留，之后针对 P 的 ACK 一律忽略。"""
        import rapid_provider
        conn = self.real
        self._record_frames(conn)
        other = (GID, "Q0st1Abc2DeF")
        entered, gate = self._gate_first_frame(conn)
        with mock.patch.object(rapid_provider, "GROUP_POSTS_PER_FRAME", 1):
            task = asyncio.create_task(conn.group_register([(GID, [
                {"post_id": other[1], "revision": 1, "items": "all"},
                {"post_id": self.PID, "revision": 1, "items": "all"}])]))
            await entered.wait()
            await conn.group_unregister(GID, [self.PID])
            self.assertEqual(conn._reserved_group_posts, {})
            gate.set()
            self.assertEqual(await task, 2)
        regs = [self._revs(f) for f in conn.frames if f.get("type") != "group_unregister"]
        self.assertEqual(regs, [[(GID, other[1], 1)]])                        # P 未被发送
        self.assertEqual(conn._pending_group_posts, {other: 1})
        self.assertEqual(conn._reserved_group_posts, {})
        self.ack(conn, "not_found")
        await self._settle_conn(conn)
        self.assertEqual(conn.forwarded, [])
        self.assertTrue(self.mapped())

    async def test_ack_ignored_while_waiting_for_bucket_or_send_lock(self):
        """2.5 ⑩：走真实发送路径。当前帧卡在令牌桶 / 发送锁期间尚未实际 ws.send_str，针对其帖子的 not_found ACK
        被完全忽略；放行实际 ws.send_str 后条目才转入待确认，正常 ACK 被消费。"""
        import json
        conn = self.make_conn(RELAY)
        del conn._group_send                                                  # 恢复真实 _group_send → send
        key = (GID, self.PID)

        class WS:
            closed = False

            def __init__(self):
                self.sent = []

            async def send_str(self, data):
                self.sent.append(json.loads(data))
        ws = conn._ws = WS()
        entered, release = asyncio.Event(), asyncio.Event()

        async def take():
            entered.set()
            await release.wait()
        conn._bucket = types.SimpleNamespace(take=take)
        await conn._send_lock.acquire()                                       # 令牌放行后仍卡在发送锁
        task = asyncio.create_task(conn.group_register(
            [(GID, [{"post_id": self.PID, "revision": 1, "items": "all"}])]))
        await asyncio.wait_for(entered.wait(), 1)
        for stage in ("bucket", "send_lock"):
            self.ack(conn, "not_found")
            await self._settle_conn(conn)
            self.assertEqual(conn.forwarded, [], stage)                       # 完全忽略
            self.assertTrue(self.mapped(), stage)
            self.assertEqual(conn._pending_group_posts, {}, stage)
            self.assertEqual(conn._reserved_group_posts, {key: 1}, stage)
            self.assertEqual(ws.sent, [], stage)
            release.set()                                                     # 放行令牌桶，转而等待发送锁
            for _ in range(5):
                await asyncio.sleep(0)
        self.assertFalse(task.done())
        conn._send_lock.release()                                             # 放行实际 ws.send_str
        self.assertEqual(await asyncio.wait_for(task, 1), 1)
        self.assertEqual(self._revs(ws.sent[0]), [(GID, self.PID, 1)])
        self.assertEqual(conn._pending_group_posts, {key: 1})
        self.assertEqual(conn._reserved_group_posts, {})
        self.ack(conn, "not_found")
        await self._settle_conn(conn)
        self.assertEqual(len(conn.forwarded), 1)
        self.assertEqual(conn.forwarded[0]["rejected"][0]["revision"], 1)
        self.assertFalse(self.mapped())                                       # 正常 ACK 被消费


class VerifyIdentityTests(Base):
    """2.6 ②：备份导入的待审批身份带 needs_verify；审批通过后 refresh() 必须走 verify_identity()：
    群资料能用当前群密钥解密才激活并连接 Relay，密钥错误绝不激活、绝不发 group_auth。"""

    async def asyncSetUp(self):
        await super().asyncSetUp()
        self.rec = self.svc.groups[GID]
        self.rec.update(status="pending", needs_verify=True, key_b64u="EBESExQVFhcYGRobHB0eHw")
        self.me = {"status": "pending", "role": "member"}
        self.info = {"profile_version": 1, "encrypted_profile": "bm90LWEtcmVhbC1jaXBoZXJ0ZXh0"}
        self.got = 0
        test = self

        class Client:
            async def me(self, gid):
                return dict(test.me)

            async def get_group(self, gid):
                test.got += 1
                return dict(test.info)

        async def fake_client(*args, **kw):
            return Client()
        self.svc.manage._client = fake_client

    def alerts(self):
        return [a.get("type") for a in self.svc.cache(GID).get("alerts") or []]

    async def test_still_pending_keeps_needs_verify_and_never_connects(self):
        out = await self.svc.manage.refresh(GID)
        self.assertEqual(out["status"], "pending")
        self.assertEqual(self.rec["status"], "pending")
        self.assertTrue(self.rec.get("needs_verify"))
        self.assertEqual(self.got, 0)
        self.assertEqual(self.hub.authed, [])

    async def test_approved_with_wrong_key_never_activates_or_connects(self):
        self.me["status"] = "active"
        out = await self.svc.manage.refresh(GID)
        self.assertEqual(out["status"], "verifying")
        self.assertIn("key_warning", out)
        self.assertEqual(self.rec["status"], "verifying")
        self.assertTrue(self.rec.get("needs_verify"))
        self.assertEqual(self.got, 1)
        self.assertEqual(self.hub.authed, [])                 # 绝不连 Relay
        self.assertIn("key_mismatch", self.alerts())
        # 再次刷新仍走核验，不会绕过
        out = await self.svc.manage.refresh(GID)
        self.assertEqual(out["status"], "verifying")
        self.assertEqual(self.hub.authed, [])

    async def test_approved_with_readable_profile_activates_then_connects(self):
        self.me["status"] = "active"
        self.svc.manage._apply_info = lambda gid, info: True   # 群资料可用当前密钥解密
        out = await self.svc.manage.refresh(GID)
        self.assertEqual(out["status"], "active")
        self.assertEqual(self.rec["status"], "active")
        self.assertNotIn("needs_verify", self.rec)
        self.assertEqual(self.hub.authed, [(RELAY, [GID])])


if __name__ == "__main__":
    unittest.main()


class EventAlertDeactivateTests(Base):
    """2.3：group_resync 合并刷新并通知 auth_listeners；posts_bulk_deleted 补帖子；
    provider_misbehaving 群主本地告警（去重、只记成员 ID）；_deactivate 通知 deactivate_listeners。"""

    REF = "Prov1der2Abc"
    EVIL = "https://evil.example.com"

    async def asyncSetUp(self):
        await super().asyncSetUp()
        self.svc.sync_posts = mock.AsyncMock(return_value=[])
        self.refresh = mock.AsyncMock(return_value={"status": "active"})
        for obj, name, value in ((self.svc.manage, "refresh", self.refresh), (rapid_groups, "REFRESH_DELAY", 0)):
            patcher = mock.patch.object(obj, name, value)
            patcher.start()
            self.addCleanup(patcher.stop)
        self.now = 1_700_000_000
        self.svc.clock = lambda: self.now
        self.events = []
        self.svc.event_listeners.append(lambda gid, ev: self.events.append((gid, ev.get("event_type"))))

    def event(self, kind, ref="", conn=None, **meta):
        ev = {"event_id": 10, "event_type": kind, "ref_id": ref, "meta": meta, "created_at": self.now}
        self.svc.on_group_event(conn or self.conn, {"type": "group_event", "group_id": GID, "event": ev})

    def alerts(self):
        return [a for a in self.svc.cache(GID)["alerts"] if a.get("type") == "provider_misbehaving"]

    async def test_resync_refreshes_and_notifies_auth_listeners(self):
        seen = []
        self.svc.auth_listeners.append(lambda gid, entry: seen.append((gid, entry)))
        self.svc.on_group_resync(self.conn, GID)
        await self.drain()
        self.svc.sync_posts.assert_awaited_once_with(GID)
        self.refresh.assert_awaited_once_with(GID)
        self.assertEqual(seen, [(GID, {"group_id": GID, "resync": True})])

    async def test_resync_from_other_relay_ignored(self):
        seen = []
        self.svc.auth_listeners.append(lambda gid, entry: seen.append(gid))
        self.svc.on_group_resync(types.SimpleNamespace(relay_url=self.EVIL), GID)
        await self.drain()
        self.svc.sync_posts.assert_not_awaited()
        self.refresh.assert_not_awaited()
        self.assertEqual(seen, [])

    async def test_resync_listener_error_isolated(self):
        seen = []

        def boom(gid, entry):
            raise RuntimeError("boom")
        self.svc.auth_listeners.extend([boom, lambda gid, entry: seen.append(gid)])
        self.svc.on_group_resync(self.conn, GID)
        await self.drain()
        self.assertEqual(seen, [GID])

    async def test_posts_bulk_deleted_syncs_posts(self):
        self.event("posts_bulk_deleted", count=3, reason="kicked")
        await self.drain()
        self.svc.sync_posts.assert_awaited_once_with(GID)
        self.assertIn((GID, "posts_bulk_deleted"), self.events)

    async def test_misbehaving_owner_alert_dedup(self):
        self.svc.groups[GID]["role"] = "owner"
        self.event("provider_misbehaving", self.REF)
        self.event("provider_misbehaving", self.REF)
        await self.drain()
        alerts = self.alerts()
        self.assertEqual(len(alerts), 1)
        self.assertEqual(alerts[0]["member_id"], self.REF)
        self.assertLessEqual(set(alerts[0]), {"type", "message", "at", "member_id", "key"})
        self.assertNotIn("stub", str(alerts))                 # 不带 member_secret 等敏感字段
        self.assertEqual(self.events.count((GID, "provider_misbehaving")), 2)   # 照常转给 Bot
        self.now += 3601
        self.event("provider_misbehaving", self.REF)
        self.assertEqual(len(self.alerts()), 2)

    async def test_misbehaving_ignored_for_member_bad_ref_or_other_relay(self):
        self.event("provider_misbehaving", self.REF)           # 本机不是群主
        self.svc.groups[GID]["role"] = "owner"
        for ref in ("", "<b>", "a b/c"):
            self.event("provider_misbehaving", ref)
        self.svc.on_group_event(self.conn, {"group_id": GID,
                                            "event": {"event_type": "provider_misbehaving", "ref_id": 123}})
        self.event("provider_misbehaving", self.REF, conn=types.SimpleNamespace(relay_url=self.EVIL))
        await self.drain()
        self.assertEqual(self.alerts(), [])

    async def test_deactivate_notifies_listeners(self):
        calls = []

        def boom(gid, status):
            raise RuntimeError("boom")
        self.svc.deactivate_listeners.extend([boom, lambda gid, status: calls.append((gid, status))])
        self.svc._deactivate(GID, "kicked")
        self.svc._deactivate(GID, "kicked")                    # 状态未变：不重复通知
        await self.drain()
        self.assertEqual(calls, [(GID, "kicked")])
        self.assertEqual(self.svc.groups[GID]["status"], "kicked")
        self.assertIn((RELAY, GID), self.hub.unregistered)


class CreateTokenOriginTests(Base):
    """P0-05 A：建群口令严格按规范化 origin 取用，绝不把一个 Relay 的口令发给另一个 Relay。"""

    OTHER = "https://other.example.com"

    async def asyncSetUp(self):
        await super().asyncSetUp()
        self.settings = {"relay_url": RELAY + "/", "group_create_token": "tok-global"}
        self.svc.get_settings = lambda: self.settings
        self.sent = []
        self.targets = []                 # P0-05 ⑥：(relay, token) 实际发送目标，用于断言绝不跨源
        self.fail = False
        self.real_client = self.svc.manage._client
        test = self

        class FakeClient:
            def __init__(self, relay):
                self.relay = relay

            async def create_group(self, body, token):
                test.sent.append(token)
                test.targets.append((self.relay, token))
                if test.fail:
                    raise RuntimeError("relay down")
                return {"group_id": body["group_id"], "member_id": body["member_id"], "member_secret": "ms"}

        async def fake_client(relay, secret=""):
            return FakeClient(relay)
        patcher = mock.patch.object(self.svc.manage, "_client", fake_client)
        patcher.start()
        self.addCleanup(patcher.stop)

    def pick(self, relay, tokens=None):
        return self.svc.manage._create_token_for(relay, {"create_tokens": dict(tokens or {})})

    def save_tokens(self, tokens):
        config = self.svc.gstore.load_config()
        config["create_tokens"] = dict(tokens)
        self.svc.gstore.save_config(config)

    async def create(self, **kw):
        return await self.svc.manage.create_group(name="测试群", nickname="群主", **kw)

    def test_default_relay_prefers_setting_then_cache(self):
        self.assertEqual(self.pick(RELAY, {RELAY: "tok-cached"}), "tok-global")
        self.settings["group_create_token"] = "  "
        self.assertEqual(self.pick(RELAY, {RELAY: " tok-cached "}), "tok-cached")
        self.assertEqual(self.pick(RELAY), "")

    def test_other_relay_never_gets_global_token(self):
        self.assertEqual(self.pick(self.OTHER), "")
        self.assertEqual(self.pick(self.OTHER, {RELAY: "tok-cached"}), "")
        self.assertEqual(self.pick(self.OTHER, {self.OTHER: "tok-other"}), "tok-other")
        self.assertEqual(self.pick("https://r.example.com:8443", {RELAY: "tok-cached"}), "")   # 端口不同即不同 origin

    def test_unconfigured_or_invalid_default_sends_no_global(self):
        for relay_url in ("", "ftp://x", "https://r.example.com/path"):
            with self.subTest(relay_url=relay_url):
                self.settings["relay_url"] = relay_url
                self.assertEqual(self.pick(RELAY), "")
                self.assertEqual(self.pick(RELAY, {RELAY: "tok-cached"}), "tok-cached")

    async def test_create_group_on_other_relay_uses_only_its_cache(self):
        await self.create(relay=self.OTHER)
        self.save_tokens({self.OTHER: "tok-other"})
        await self.create(relay=self.OTHER)
        await self.create()                                      # 默认 Relay：设置口令
        self.assertEqual(self.sent, ["", "tok-other", "tok-global"])

    async def test_explicit_token_cached_per_origin_on_success_only(self):
        self.fail = True
        with self.assertRaises(RuntimeError):
            await self.create(relay=self.OTHER, create_token=" tok-bad ")
        self.assertEqual(self.svc.gstore.load_config()["create_tokens"], {})
        self.fail = False
        await self.create(relay=self.OTHER, create_token=" tok-other ")
        self.assertEqual(self.sent, ["tok-bad", "tok-other"])
        self.assertEqual(self.svc.gstore.load_config()["create_tokens"], {self.OTHER: "tok-other"})
        await self.create()                                      # 缓存的 OTHER 口令不会被发到默认 Relay
        self.assertEqual(self.sent[-1], "tok-global")

    async def test_pinned_relay_never_resent_after_default_switch(self):
        """P0-05 ⑥：前端核验默认 Relay=A 后把 relay=A 与口令一并提交；提交前另一页面把默认 Relay 改成 B，
        后端固定只向 A 发送，A 的口令绝不发往 B，B 的全局口令也不会被发给 A。"""
        self.settings["relay_url"] = self.OTHER                  # 并发：默认 Relay 已被改成 B
        self.settings["group_create_token"] = "tok-b-global"
        await self.create(relay=RELAY, create_token=" tok-a ")
        self.assertEqual(self.targets, [(RELAY, "tok-a")])
        self.assertNotIn(self.OTHER, [r for r, _ in self.targets])
        self.assertEqual(self.svc.gstore.load_config()["create_tokens"], {RELAY: "tok-a"})
        # 未带显式口令：A 只用自己缓存的口令，绝不拿 B 的全局口令
        await self.create(relay=RELAY)
        self.assertEqual(self.targets[-1], (RELAY, "tok-a"))
        self.assertNotIn("tok-b-global", [t for r, t in self.targets if r == RELAY])
        # 默认 Relay（B）建群才使用 B 的全局口令
        await self.create()
        self.assertEqual(self.targets[-1], (self.OTHER, "tok-b-global"))
        self.assertEqual([t for r, t in self.targets if r == self.OTHER], ["tok-b-global"])

    async def test_pinned_private_relay_rejected_after_default_switch(self):
        """P0-05 ⑥：固定的 A 为内网地址，而默认 Relay 已被改成 B：session_for(A, configured=B) 直接拒绝，
        既不发给 A 也绝不改发给 B。"""
        from rapid_common import UserError
        fake = self.svc.manage._client
        real = self.real_client

        async def guarded(relay, secret=""):
            await real(relay, secret)                            # 走真实 session_for 的跨源校验
            return await fake(relay, secret)
        private_a = "https://10.0.0.5"
        self.settings["relay_url"] = self.OTHER
        with mock.patch.object(self.svc.manage, "_client", guarded):
            with self.assertRaises(UserError):
                await self.create(relay=private_a, create_token="tok-a")
        self.assertEqual(self.targets, [])                       # 没有任何口令被发送
        self.assertNotIn("tok-a", self.svc.gstore.load_config()["create_tokens"].values())
