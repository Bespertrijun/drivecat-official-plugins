"""群来源接收的收尾：已存台账 group_saved.json 与自动保种（设计 §4.1、§4.2 第 4 条），
以及任务进行中帖子升级 revision 时的保种映射竞态（rapid_groups.GroupService.record_saved）。

用真实的 JsonStore / GroupStore / SeedManager（落在临时目录），只把 Relay 连接（hub）与清单拉取换成替身。
"""

import asyncio
import logging
import tempfile
import types
import unittest
from pathlib import Path
from unittest import mock

from rapid_upload_fakes import stubs

import rapid_groups
import rapid_receive
from rapid_store import JsonStore

GID = "Gr0up1Abc2De"
PID = "P0st1Xyz2Abc"
RELAY = "https://relay.example.com"
SHA_A, SHA_B, SHA_B2, SHA_C = "a" * 40, "b" * 40, "d" * 40, "c" * 40
LOG = "rapid-group-saved-test"


class FakeHub:
    def __init__(self):
        self.registered = []
        self.unregistered = []

    def attach_groups(self, groups):
        pass

    async def reconcile(self):
        pass

    async def group_auth(self, relay, gids):
        pass

    async def group_register(self, relay, entries):
        self.registered.append((relay, entries))
        return 1

    async def group_unregister(self, relay, gid, post_ids=None):
        self.unregistered.append((relay, gid, post_ids))

    def group_online(self, relay, gid):
        return False


def item(item_id, sha1, status="success", *, size=100, pickcode=None, path=None):
    return {"id": item_id, "path": path or f"S01/E{int(item_id):02d}.mkv", "size": size, "sha1": sha1,
            "status": status, "message": "", "file_id": f"f{item_id}", "parent_id": "d1",
            "pickcode": f"pc{item_id}" if pickcode is None else pickcode}


def task(revision=1, total=3):
    return {"id": "t1", "kind": "group",
            "target": {"drive_id": 7, "drive_name": "我的115", "parent_id": "0", "label": "/动画"},
            # 2.6 ⑪：与真实任务创建一致，来源携带创建时的成员 ID（缺少任何身份依据的任务会被拒绝）
            "source": {"kind": "group", "group_id": GID, "post_id": PID, "revision": revision,
                       "total_items": total, "member_id": "Memb3rMid567"}}


def manifest(*entries):
    return {"items": [{"id": i, "path": f"S01/E{int(i):02d}.mkv", "size": 100, "sha1": s} for i, s in entries],
            "empty_dirs": []}


def seed_entry(sha1, item_id):
    return {"drive_id": 7, "pickcode": f"pc{item_id}", "size": 100, "sha1": sha1,
            "path": f"S01/E{int(item_id):02d}.mkv", "file_id": f"f{item_id}", "parent_id": "d1"}


class Base(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.store = JsonStore(stubs.FileProxy(Path(self._tmp.name), True, True), logging.getLogger(LOG))
        self.hub = FakeHub()
        self.svc = rapid_groups.GroupService(None, self.store, None, lambda: {}, logging.getLogger(LOG), self.hub)
        self.svc.groups[GID] = {"group_id": GID, "relay": RELAY, "member_id": "Memb3rMid567", "member_secret": "s",
                                "key_b64u": "EBESExQVFhcYGRobHB0eHw", "role": "member", "status": "active",
                                "auto_seed": True}

    async def asyncTearDown(self):
        await self.svc.close()
        self._tmp.cleanup()

    async def settle(self):
        while self.svc._tasks:
            await asyncio.gather(*list(self.svc._tasks), return_exceptions=True)

    def saved(self):
        return self.svc.gstore.load_saved().get(f"{GID}:{PID}")

    def mapping(self):
        return self.svc.seed.get(GID, PID)


class LedgerTests(Base):
    async def test_only_done_items_are_recorded_and_merged(self):
        self.svc.groups[GID]["auto_seed"] = False
        self.svc.record_saved(task(1), [item("1", SHA_A), item("2", SHA_B, "skipped"), item("3", SHA_C, "failed")])
        rec = self.saved()
        self.assertEqual(rec["saved_sha1s"], sorted([SHA_A, SHA_B]))
        self.assertEqual((rec["saved_revision"], rec["total_items"], rec["drive_id"]), (1, 3, 7))
        self.assertEqual((rec["parent_id"], rec["target_label"], rec["drive_name"]), ("0", "/动画", "我的115"))

        saved = self.svc.gstore.load_saved()
        saved[f"{GID}:{PID}"]["auto_follow"] = True
        self.svc.gstore.save_saved(saved)
        self.svc.record_saved(task(2, 4), [item("4", SHA_C)])
        rec = self.saved()
        self.assertEqual(rec["saved_sha1s"], sorted([SHA_A, SHA_B, SHA_C]))
        self.assertEqual((rec["saved_revision"], rec["total_items"], rec["auto_follow"]), (2, 4, True))

        # 迟到的旧版本任务不能把 saved_revision 改小
        self.svc.record_saved(task(1), [item("1", SHA_A)])
        self.assertEqual(self.saved()["saved_revision"], 2)

    async def test_nothing_done_writes_nothing(self):
        self.svc.record_saved(task(1), [item("1", SHA_A, "failed"), item("2", SHA_B, "unavailable")])
        self.assertIsNone(self.saved())
        self.assertIsNone(self.mapping())

    async def test_unknown_group_is_ignored(self):
        t = task(1)
        t["source"]["group_id"] = "Zz9Other8Gid"
        self.svc.record_saved(t, [item("1", SHA_A)])
        self.assertEqual(self.svc.gstore.load_saved(), {})


class AutoSeedTests(Base):
    async def test_auto_seed_writes_mapping_and_registers_once(self):
        self.svc.record_saved(task(1, 2), [item("1", SHA_A), item("2", SHA_B, "skipped")])
        await self.settle()
        data = self.mapping()
        self.assertEqual((data["revision"], data["item_count"]), (1, 2))
        self.assertEqual(sorted(data["items"]), ["1", "2"])
        self.assertEqual(data["items"]["1"]["pickcode"], "pc1")
        self.assertEqual(data["items"]["2"]["drive_id"], 7)
        # M1：整个任务只发一批注册；持有全部文件时声明 "all"
        self.assertEqual(len(self.hub.registered), 1)
        relay, entries = self.hub.registered[0]
        self.assertEqual(relay, RELAY)
        self.assertEqual(entries, [(GID, [{"post_id": PID, "revision": 1, "items": "all"}])])
        # 映射已落盘
        self.assertIsNotNone(self.svc.gstore.load_post_file(GID, "seeding", PID))

    async def test_partial_holdings_use_range_encoding(self):
        self.svc.record_saved(task(1, 3), [item("1", SHA_A), item("3", SHA_C)])
        await self.settle()
        self.assertEqual(self.hub.registered[0][1][0][1][0]["items"], "1,3")

    async def test_no_seeding_when_disabled_inactive_or_without_pickcode(self):
        for case in ("off", "inactive", "no_pickcode"):
            with self.subTest(case=case):
                self.svc.seed.remove(GID, PID)
                self.hub.registered.clear()
                rec = self.svc.groups[GID]
                rec["auto_seed"], rec["status"] = case != "off", "pending" if case == "inactive" else "active"
                items = [item("1", SHA_A, pickcode="" if case == "no_pickcode" else None)]
                self.svc.record_saved(task(1), items)
                await self.settle()
                self.assertEqual(self.saved()["saved_sha1s"], [SHA_A])
                self.assertIsNone(self.mapping())
                self.assertEqual(self.hub.registered, [])


class RevisionRaceTests(Base):
    async def test_follow_up_on_newer_revision_keeps_still_valid_old_entries(self):
        # 本机映射是 r1（持有 1、2）；r2 里 2 的内容变了、新增 3；追更任务按 r2 只存了新增的 3
        self.svc.seed.upsert(GID, PID, 1, 2, {"1": seed_entry(SHA_A, "1"), "2": seed_entry(SHA_B, "2")})
        self.svc.load_manifest = mock.AsyncMock(return_value=(
            {"post_id": PID, "revision": 2}, manifest(("1", SHA_A), ("2", SHA_B2), ("3", SHA_C))))
        self.svc.record_saved(task(2, 3), [item("3", SHA_C)])
        await self.settle()
        data = self.mapping()
        self.assertEqual((data["revision"], data["item_count"]), (2, 3))
        self.assertEqual(sorted(data["items"]), ["1", "3"])      # 不再整体丢掉旧条目；只摘除内容变了的 2
        self.assertEqual(self.hub.registered[-1][1][0][1][0]["items"], "1,3")

    async def test_old_task_merges_into_newer_mapping_after_content_check(self):
        # 映射已是 r2（持有 1）；任务按 r1 存了 2（r2 中内容未变）和 3（r2 中已变）
        self.svc.seed.upsert(GID, PID, 2, 3, {"1": seed_entry(SHA_A, "1")})
        self.svc.load_manifest = mock.AsyncMock(return_value=(
            {"post_id": PID, "revision": 2}, manifest(("1", SHA_A), ("2", SHA_B), ("3", SHA_B2))))
        self.svc.record_saved(task(1, 3), [item("2", SHA_B), item("3", SHA_C)])
        await self.settle()
        data = self.mapping()
        self.assertEqual(data["revision"], 2)
        self.assertEqual(sorted(data["items"]), ["1", "2"])

    async def test_known_newer_revision_without_mapping_seeds_current_revision(self):
        self.svc.cache(GID)["posts"][PID] = {"post_id": PID, "revision": 2}
        self.svc.load_manifest = mock.AsyncMock(return_value=(
            {"post_id": PID, "revision": 2}, manifest(("1", SHA_A), ("2", SHA_B))))
        self.svc.record_saved(task(1, 2), [item("1", SHA_A)])
        await self.settle()
        data = self.mapping()
        self.assertEqual((data["revision"], data["item_count"], sorted(data["items"])), (2, 2, ["1"]))

    async def test_same_revision_takes_the_synchronous_path(self):
        self.svc.load_manifest = mock.AsyncMock(side_effect=AssertionError("不应拉取清单"))
        self.svc.record_saved(task(1, 1), [item("1", SHA_A)])
        self.assertIsNotNone(self.mapping())                    # 不等后台任务就已写入映射
        await self.settle()
        self.svc.load_manifest.assert_not_called()


class ReceiveWiringTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        store = JsonStore(stubs.FileProxy(Path(self._tmp.name), True, True), logging.getLogger(LOG))
        self.rs = rapid_receive.ReceiveService(None, store, None, lambda: {}, logging.getLogger(LOG))
        engine = types.SimpleNamespace(run=mock.AsyncMock(), auth_failed=False)
        self.rs._build_engine = mock.AsyncMock(return_value=engine)
        self.rs.groups = mock.Mock()

    async def asyncTearDown(self):
        self._tmp.cleanup()

    def add(self, kind):
        t = {**task(1), "kind": kind, "status": "queued", "message": "", "current": [], "warnings": [],
             "counts": {}, "created_at": 0, "updated_at": 0, "started_at": None, "finished_at": None,
             "title": "", "total": 1, "total_size": 100}
        items = [item("1", SHA_A)]
        self.rs.tasks[t["id"]] = t
        self.rs._items[t["id"]] = {"items": items, "empty_dirs": []}
        return t, items

    async def test_group_task_records_saved_on_finish(self):
        t, items = self.add("group")
        await self.rs._run_task(t)
        self.assertEqual(t["status"], "done")
        self.rs.groups.record_saved.assert_called_once_with(t, items)

    async def test_ledger_failure_does_not_change_final_status(self):
        t, _ = self.add("group")
        self.rs.groups.record_saved.side_effect = RuntimeError("disk full")
        with self.assertLogs(LOG, "WARNING"):
            await self.rs._run_task(t)
        self.assertEqual(t["status"], "done")

    async def test_share_task_does_not_touch_groups(self):
        t, _ = self.add("dc115")
        await self.rs._run_task(t)
        self.rs.groups.record_saved.assert_not_called()

    async def test_mismatched_identity_task_never_starts(self):
        """2.6 ①：身份已更换的旧群任务在执行前即失败，不构建引擎、不触碰网盘。"""
        t, _ = self.add("group")
        self.rs.groups.matches_identity.return_value = False
        await self.rs._run_task(t)
        self.assertEqual(t["status"], "failed")
        self.assertIn("身份", t["message"])
        self.rs._build_engine.assert_not_called()

    async def test_mismatched_identity_task_cannot_retry(self):
        """2.6 ①：身份已更换的旧群任务不能重试（409），也不会重新入队。"""
        from rapid_common import UserError
        t, _ = self.add("group")
        t["status"] = "failed"
        self.rs.groups.matches_identity.return_value = False
        with self.assertRaises(UserError) as cm:
            await self.rs.retry(t["id"])
        self.assertEqual(cm.exception.status, 409)
        self.assertEqual(t["status"], "failed")
        self.assertTrue(self.rs._queue.empty())

class IdentityEpochTests(Base):
    """2.6 ①：旧接收任务携带 identity_epoch；覆盖导入换身份（epoch 递增）后，旧任务完成时绝不回写新身份的
    已存台账 / 保种映射，也不触发追更 / 通知监听。"""

    def epoch_task(self, epoch):
        t = task(1)
        if epoch is not None:
            t["source"]["identity_epoch"] = epoch
        return t

    def listen(self):
        calls = []
        self.svc.task_listeners.append(lambda t, i: calls.append(t["id"]))
        return calls

    async def test_matching_epoch_records_and_notifies(self):
        calls = self.listen()
        self.assertEqual(self.svc.identity_epoch(GID), 0)
        self.svc.record_saved(self.epoch_task(0), [item("1", SHA_A)])
        await self.settle()
        self.assertIsNotNone(self.saved())
        self.assertIsNotNone(self.mapping())
        self.assertEqual(calls, ["t1"])

    async def test_old_identity_task_never_writes_new_identity_state(self):
        calls = self.listen()
        self.svc.groups[GID]["identity_epoch"] = 1          # 覆盖导入了不同身份
        for epoch in (0, None):                            # 旧身份任务 / 旧版未写字段的任务
            self.assertFalse(self.svc.matches_identity(self.epoch_task(epoch)["source"]))
            self.svc.record_saved(self.epoch_task(epoch), [item("1", SHA_A)])
        await self.settle()
        self.assertIsNone(self.saved())
        self.assertIsNone(self.mapping())
        self.assertEqual(calls, [])
        self.assertEqual(self.hub.registered if hasattr(self.hub, "registered") else [], [])
        # 新身份自己的任务照常生效
        self.assertTrue(self.svc.matches_identity(self.epoch_task(1)["source"]))
        self.svc.record_saved(self.epoch_task(1), [item("1", SHA_A)])
        await self.settle()
        self.assertIsNotNone(self.saved())
        self.assertEqual(calls, ["t1"])

    async def test_unknown_or_forgotten_group_rejected(self):
        self.assertFalse(self.svc.matches_identity({"group_id": "N0tAGr0up123", "identity_epoch": 0}))
        self.assertFalse(self.svc.matches_identity({"group_id": GID, "identity_epoch": "0"}))
        self.assertFalse(self.svc.matches_identity({}))


class IdentityIdTests(Base):
    """2.6 ⑪：不可复用的本地身份标识 identity_id。退群 + forget 后重新加入同一个群时代次回到 0，
    但 identity_id 新生成，旧任务据此被拒绝，绝不回写新身份的台账 / 保种。"""

    def ident_task(self, ident, epoch=0):
        t = task(1)
        t["source"]["identity_epoch"] = epoch
        if ident is not None:
            t["source"]["identity_id"] = ident
        return t

    async def test_rejoin_same_group_rejects_old_task(self):
        self.svc.groups[GID]["identity_id"] = "idOldIdentity"
        old = self.ident_task("idOldIdentity")
        self.assertTrue(self.svc.matches_identity(old["source"]))
        # 退群 + forget 后重新加入同群：代次仍为 0，但 identity_id 新生成
        self.svc.groups[GID]["identity_id"] = "idNewIdentity"
        self.assertEqual(self.svc.identity_epoch(GID), 0)
        self.assertFalse(self.svc.matches_identity(old["source"]))
        self.svc.record_saved(old, [item("1", SHA_A)])
        await self.settle()
        self.assertIsNone(self.saved())
        self.assertIsNone(self.mapping())
        self.assertEqual(self.hub.registered, [])
        # 新身份自己的任务照常生效
        self.assertTrue(self.svc.matches_identity(self.ident_task("idNewIdentity")["source"]))

    async def test_forgotten_group_rejects_old_task(self):
        self.svc.groups[GID]["identity_id"] = "idOldIdentity"
        old = self.ident_task("idOldIdentity")
        self.svc.groups.pop(GID)                            # forget() 清除本机记录
        self.assertFalse(self.svc.matches_identity(old["source"]))

    async def test_empty_or_non_string_identity_rejected(self):
        self.svc.groups[GID]["identity_id"] = "idOldIdentity"
        for bad in ("", 123, ["idOldIdentity"]):
            with self.subTest(bad=bad):
                self.assertFalse(self.svc.matches_identity(self.ident_task(bad)["source"]))

    async def test_identity_id_falls_back_to_fingerprint_without_leaking_key(self):
        self.svc.groups[GID].pop("identity_id", None)
        ident = self.svc.identity_id(GID)
        self.assertTrue(ident.startswith("fp:"))
        self.assertNotIn(self.svc.groups[GID]["key_b64u"], ident)
        self.assertEqual(ident, self.svc.identity_id(GID))   # 确定性：同一身份结果稳定
        self.assertTrue(self.svc.matches_identity(self.ident_task(ident)["source"]))
        self.svc.groups[GID]["member_id"] = "Oth3rMemb3r9"   # 成员身份变化 → 指纹变化
        self.assertNotEqual(ident, self.svc.identity_id(GID))
        self.assertFalse(self.svc.matches_identity(self.ident_task(ident)["source"]))

    async def test_legacy_task_without_identity_id_uses_member_check(self):
        self.svc.groups[GID]["identity_id"] = "idNewIdentity"
        legacy = self.ident_task(None)
        legacy["source"]["member_id"] = "Memb3rMid567"
        self.assertTrue(self.svc.matches_identity(legacy["source"]))
        legacy["source"]["member_id"] = "Oth3rMemb3r9"
        self.assertFalse(self.svc.matches_identity(legacy["source"]))


class IdentityRejoinIsolationTests(Base):
    """2.6 ⑪：A. 异步保种校对复核完整身份快照；B. 旧格式任务缺少身份依据时不得仅凭相同 epoch 放行，
    forget 时该群全部持久化任务统一打标失效。"""

    def rejoin(self):
        """退群 + forget + 重新加入同群：代次仍为 0、member_id 相同，但 identity_id 新生成。"""
        self.svc.groups[GID]["status"] = "left"
        self.svc.manage.forget(GID)
        self.assertNotIn(GID, self.svc.groups)
        self.svc.groups[GID] = {"group_id": GID, "relay": RELAY, "member_id": "Memb3rMid567", "member_secret": "s2",
                                "key_b64u": "EBESExQVFhcYGRobHB0eHw", "role": "member", "status": "active",
                                "auto_seed": True, "identity_id": "idNewIdentity"}
        self.assertEqual(self.svc.identity_epoch(GID), 0)

    async def test_async_reconcile_never_seeds_new_identity_after_rejoin(self):
        self.svc.receiver = None
        self.svc.groups[GID]["identity_id"] = "idOldIdentity"
        self.svc.seed.upsert(GID, PID, 2, 2, {"1": seed_entry(SHA_A, "1")})   # 映射已是 r2：走异步校对
        entered, gate = asyncio.Event(), asyncio.Event()

        async def load(gid, pid):
            entered.set()
            await gate.wait()
            return {"post_id": PID, "revision": 2}, manifest(("1", SHA_A), ("2", SHA_B))
        self.svc.load_manifest = load
        old = task(1, 2)
        old["source"].update(identity_epoch=0, identity_id="idOldIdentity")
        self.svc.record_saved(old, [item("2", SHA_B)])
        await asyncio.wait_for(entered.wait(), 1)                           # 校对正等待 load_manifest
        self.hub.registered.clear()
        self.rejoin()
        self.assertIsNone(self.mapping())
        gate.set()
        await self.settle()
        self.assertIsNone(self.mapping())                                   # 绝不写入新身份的保种映射
        self.assertEqual(self.hub.registered, [])
        self.assertIsNone(self.svc.gstore.load_post_file(GID, "seeding", PID))

    async def test_legacy_tasks_invalidated_on_forget_and_rejected_after_rejoin(self):
        from rapid_common import UserError
        rs = rapid_receive.ReceiveService(None, self.store, None, lambda: {}, logging.getLogger(LOG))
        rs.groups = self.svc
        self.svc.receiver = rs
        base = {"kind": "group", "status": "failed", "message": "", "current": [], "warnings": [], "counts": {},
                "created_at": 0, "updated_at": 0, "started_at": None, "finished_at": None, "title": "",
                "total": 1, "total_size": 100, "target": task()["target"]}
        bare = {"kind": "group", "group_id": GID, "post_id": PID, "revision": 1, "total_items": 1}
        rs.tasks["legacy"] = {**base, "id": "legacy", "source": dict(bare)}              # 无 identity_id / member_id
        rs.tasks["member"] = {**base, "id": "member", "status": "interrupted",
                              "source": dict(bare, member_id="Memb3rMid567")}             # 仅有 member_id
        rs.tasks["other"] = {**base, "id": "other",
                             "source": dict(bare, group_id="Zz9Other8Gid", member_id="Memb3rMid567")}
        self.assertFalse(self.svc.matches_identity(rs.tasks["legacy"]["source"]))   # 无身份依据：不凭 epoch 放行
        self.assertTrue(self.svc.matches_identity(rs.tasks["member"]["source"]))
        self.rejoin()
        for tid in ("legacy", "member"):
            self.assertIs(rs.tasks[tid]["source"].get("identity_invalidated"), True)
            self.assertFalse(self.svc.matches_identity(rs.tasks[tid]["source"]))
        self.assertNotIn("identity_invalidated", rs.tasks["other"]["source"])       # 其他群不受影响
        # 已持久化：重新加载任务索引后标记仍在，且重试被拒绝（409）、不入队
        rs2 = rapid_receive.ReceiveService(None, self.store, None, lambda: {}, logging.getLogger(LOG))
        await rs2.start()
        try:
            rs2.groups = self.svc
            for tid in ("legacy", "member"):
                self.assertIs(rs2.tasks[tid]["source"].get("identity_invalidated"), True)
                with self.assertRaises(UserError) as cm:
                    await rs2.retry(tid)
                self.assertEqual(cm.exception.status, 409)
            self.assertTrue(rs2._queue.empty())
        finally:
            await rs2.close()


class NestedRevalidateIdentityTests(Base):
    """2.6 ⑪：嵌套 seed.revalidate() 透传完整身份快照；其内部 load_manifest() 等待期间退群 + forget + 重加同群
    （epoch 0 → 0、identity_id 变化）时，无论清单正常返回还是 404，都不得写入或删除新身份的映射；
    load_manifest() 自身复核完整身份快照，身份变化时抛 409、不写回缓存。"""

    rejoin = IdentityRejoinIsolationTests.rejoin

    async def _nested_rejoin(self, outcome):
        from rapid_common import UserError
        self.svc.receiver = None
        self.svc.groups[GID]["identity_id"] = "idOldIdentity"
        self.svc.seed.upsert(GID, PID, 1, 1, {"1": seed_entry(SHA_A, "1")})   # 旧身份的 r1 映射
        snap = self.svc.identity_snapshot(GID)
        self.assertEqual((snap["identity_epoch"], snap["identity_id"]), (0, "idOldIdentity"))
        current = ({"post_id": PID, "revision": 2}, manifest(("1", SHA_A), ("2", SHA_B), ("3", SHA_C)))
        entered, gate = asyncio.Event(), asyncio.Event()
        calls = []

        async def load(gid, pid):
            calls.append(pid)
            if len(calls) == 1:
                return current                                              # 外层 load_manifest
            entered.set()                                                   # 嵌套 revalidate 内的 load_manifest
            await gate.wait()
            if outcome == "404":
                raise UserError("这个资源已被撤回或删除", 404)
            return current
        self.svc.load_manifest = load
        job = asyncio.create_task(self.svc._seed_saved_reconciled(
            GID, PID, {"2": seed_entry(SHA_B, "2")}, snap))
        await asyncio.wait_for(entered.wait(), 1)
        self.rejoin()                                                       # epoch 仍为 0，identity_id 已变
        self.assertEqual(self.svc.identity_epoch(GID), 0)
        self.assertFalse(self.svc.matches_identity(snap))
        self.assertIsNone(self.mapping())
        self.svc.seed.upsert(GID, PID, 2, 3, {"3": seed_entry(SHA_C, "3")})   # 新身份刚建的映射
        gate.set()
        self.assertIsNone(await asyncio.wait_for(job, 1))
        await self.settle()
        self.assertEqual(len(calls), 2)
        data = self.mapping()
        self.assertIsNotNone(data)                                          # 新身份映射绝不被删
        self.assertEqual(set(data["items"]), {"3"})                        # 旧映射 / 旧任务条目绝不写入
        self.assertEqual((data["revision"], data["item_count"]), (2, 3))

    async def test_nested_revalidate_drops_manifest_after_rejoin(self):
        await self._nested_rejoin("ok")

    async def test_nested_revalidate_404_after_rejoin_keeps_new_mapping(self):
        await self._nested_rejoin("404")

    async def test_load_manifest_rejects_with_409_after_rejoin(self):
        from rapid_common import UserError
        self.svc.receiver = None
        self.svc.groups[GID]["identity_id"] = "idOldIdentity"
        entered, gate = asyncio.Event(), asyncio.Event()

        class Client:
            async def get_post(_self, gid, pid):
                entered.set()
                await gate.wait()
                return {"post_id": PID, "author_member_id": "Memb3rMid567", "revision": 1,
                        "encrypted_card": "Y2FyZA", "encrypted_manifest": "bWFuaWZlc3Q"}

        async def client(gid):
            return Client()
        self.svc.client = client
        job = asyncio.create_task(self.svc.load_manifest(GID, PID))
        await asyncio.wait_for(entered.wait(), 1)
        self.rejoin()                                                       # epoch 0 → 0，identity_id 变化
        gate.set()
        with self.assertRaises(UserError) as cm:
            await asyncio.wait_for(job, 1)
        self.assertEqual(cm.exception.status, 409)
        self.assertIsNone(self.svc.gstore.load_post_file(GID, rapid_groups.MANIFESTS, PID))
        cache = self.svc.cache(GID)
        self.assertNotIn(PID, cache["posts"])                               # 不写回缓存
        self.assertNotIn(PID, cache["max_rev"])

    async def test_load_manifest_old_identity_member_left_never_deactivates_new_identity(self):
        """2.6 ⑪：get_post 等待期间退群 + forget + 重加同群，旧请求随后抛 member_left：抛 409，新身份保持 active。"""
        from rapid_common import UserError
        self.assertIn("member_left", rapid_groups.MEMBERSHIP_ERRORS)
        self.svc.receiver = None
        self.svc.groups[GID]["identity_id"] = "idOldIdentity"
        entered, gate = asyncio.Event(), asyncio.Event()

        class Client:
            async def get_post(_self, gid, pid):
                entered.set()
                await gate.wait()
                raise rapid_groups.RelayError(403, "member_left")

        async def client(gid):
            return Client()
        self.svc.client = client
        job = asyncio.create_task(self.svc.load_manifest(GID, PID))
        await asyncio.wait_for(entered.wait(), 1)
        self.rejoin()                                                       # epoch 0 → 0，identity_id 变化
        self.hub.unregistered.clear()
        gate.set()
        with self.assertRaises(UserError) as cm:
            await asyncio.wait_for(job, 1)
        self.assertEqual(cm.exception.status, 409)
        self.assertEqual(self.svc.groups[GID]["status"], "active")          # 新身份未被停用
        self.assertEqual(self.svc.identity_id(GID), "idNewIdentity")
        self.assertEqual(self.hub.unregistered, [])

    async def test_challenge_old_identity_member_left_never_deactivates_new_identity(self):
        """2.6 ⑪：challenge 等待期间重加同群，旧请求的 member_left 原样抛出但不停用新身份。"""
        self.svc.receiver = None
        self.svc.groups[GID]["identity_id"] = "idOldIdentity"
        entered, gate = asyncio.Event(), asyncio.Event()

        class Client:
            async def challenge(_self, *args):
                entered.set()
                await gate.wait()
                raise rapid_groups.RelayError(403, "member_left")

        async def client(gid):
            return Client()
        self.svc.client = client
        self.svc.keys = lambda gid: types.SimpleNamespace(post_keys=lambda g, p: (b"e" * 32, b"m" * 32))
        with mock.patch.object(rapid_groups.gc, "group_challenge_mac", return_value="mac"):
            job = asyncio.create_task(self.svc.challenge(GID, PID, "1", 0, 99))
            await asyncio.wait_for(entered.wait(), 1)
            self.rejoin()
            gate.set()
            with self.assertRaises(rapid_groups.RelayError):
                await asyncio.wait_for(job, 1)
        self.assertEqual(self.svc.groups[GID]["status"], "active")


class CancelGroupTasksTests(unittest.IsolatedAsyncioTestCase):
    """2.6 ⑪：ReceiveService.cancel_group_tasks 只取消指定群的排队 / 运行中任务。"""

    async def asyncSetUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        store = JsonStore(stubs.FileProxy(Path(self._tmp.name), True, True), logging.getLogger(LOG))
        self.rs = rapid_receive.ReceiveService(None, store, None, lambda: {}, logging.getLogger(LOG))
        self.release = asyncio.Event()

        async def blocked_run():
            await self.release.wait()

        engine = types.SimpleNamespace(run=blocked_run, auth_failed=False)
        self.rs._build_engine = mock.AsyncMock(return_value=engine)
        self.rs.groups = mock.Mock()
        self.rs.groups.matches_identity.return_value = True

    async def asyncTearDown(self):
        self.release.set()
        if self.rs._current is not None and not self.rs._current.done():
            self.rs._current.cancel()
            await asyncio.gather(self.rs._current, return_exceptions=True)
        self._tmp.cleanup()

    def add(self, task_id, *, gid=GID, kind="group", status="queued"):
        t = {**task(1), "id": task_id, "kind": kind, "status": status, "message": "", "current": [],
             "warnings": [], "counts": {}, "created_at": 0, "updated_at": 0, "started_at": None,
             "finished_at": None, "title": "", "total": 1, "total_size": 100}
        t["source"] = {**t["source"], "group_id": gid}
        if kind != "group":
            t["source"] = {"kind": kind}
        self.rs.tasks[task_id] = t
        self.rs._items[task_id] = {"items": [item("1", SHA_A)], "empty_dirs": []}
        return t

    async def test_cancels_only_queued_tasks_of_target_group(self):
        mine = self.add("t1")
        other = self.add("t2", gid="Zz9Other8Gid")
        share = self.add("t3", kind="dc115")
        done = self.add("t4", status="done")
        self.assertEqual(self.rs.cancel_group_tasks(GID), 1)
        self.assertEqual(mine["status"], "cancelled")
        self.assertIn("身份", mine["message"])
        self.assertEqual((other["status"], share["status"], done["status"]), ("queued", "queued", "done"))

    async def test_cancels_running_task_of_target_group(self):
        t = self.add("t1")
        self.rs._current_id = "t1"
        self.rs._current = asyncio.create_task(self.rs._run_task(t))
        for _ in range(5):
            await asyncio.sleep(0)
        self.assertEqual(t["status"], "running")
        self.assertEqual(self.rs.cancel_group_tasks(GID), 1)
        self.assertTrue(t["cancel_requested"])
        await asyncio.gather(self.rs._current, return_exceptions=True)
        self.assertEqual(t["status"], "cancelled")

    async def test_running_task_of_other_group_untouched(self):
        t = self.add("t1", gid="Zz9Other8Gid")
        self.rs._current_id = "t1"
        self.rs._current = asyncio.create_task(self.rs._run_task(t))
        for _ in range(5):
            await asyncio.sleep(0)
        self.assertEqual(self.rs.cancel_group_tasks(GID), 0)
        self.assertFalse(self.rs._current.done())
        self.assertEqual(t["status"], "running")

    async def test_invalid_gid_is_noop(self):
        self.add("t1")
        for bad in ("", None, 123):
            with self.subTest(bad=bad):
                self.assertEqual(self.rs.cancel_group_tasks(bad), 0)
        self.assertEqual(self.rs.tasks["t1"]["status"], "queued")


class CancelOnForgetAndIsolateTests(Base):
    """2.6 ⑪：forget() 与 _isolate_identity() 先取消该群旧接收任务，再清除本机状态；
    receiver 缺失或取消失败都不阻止清除。"""

    def receiver(self, side_effect=None):
        rs = mock.Mock()
        rs.cancel_group_tasks = mock.Mock(side_effect=side_effect, return_value=1)
        self.svc.receiver = rs
        return rs

    async def test_forget_cancels_old_tasks_before_clearing(self):
        self.svc.groups[GID]["status"] = "left"
        seen = []
        rs = self.receiver(side_effect=lambda gid: seen.append(gid in self.svc.groups) or 1)
        self.svc.manage.forget(GID)
        rs.cancel_group_tasks.assert_called_once_with(GID)
        self.assertEqual(seen, [True])                     # 取消发生在清除群记录之前
        self.assertNotIn(GID, self.svc.groups)

    async def test_forget_active_group_refused_without_cancelling(self):
        from rapid_common import UserError
        rs = self.receiver()
        with self.assertRaises(UserError):
            self.svc.manage.forget(GID)
        rs.cancel_group_tasks.assert_not_called()
        self.assertIn(GID, self.svc.groups)

    async def test_forget_without_receiver_or_on_cancel_error_still_clears(self):
        for case in ("none", "error"):
            with self.subTest(case=case):
                self.svc.groups[GID] = {"group_id": GID, "relay": RELAY, "member_id": "Memb3rMid567",
                                        "member_secret": "s", "key_b64u": "EBESExQVFhcYGRobHB0eHw",
                                        "role": "member", "status": "left"}
                if case == "none":
                    self.svc.receiver = None
                    self.svc.manage.forget(GID)
                else:
                    self.receiver(side_effect=RuntimeError("boom"))
                    with self.assertLogs(level="WARNING"):
                        self.svc.manage.forget(GID)
                self.assertNotIn(GID, self.svc.groups)

    async def test_isolate_identity_cancels_old_tasks_first(self):
        order = []
        self.receiver(side_effect=lambda gid: order.append("cancel") or 1)
        real_unregister = self.hub.group_unregister

        async def unregister(relay, gid, post_ids=None):
            order.append("unregister")
            await real_unregister(relay, gid, post_ids)

        self.hub.group_unregister = unregister
        old = dict(self.svc.groups[GID])
        await self.svc.manage._isolate_identity(GID, old)
        self.svc.receiver.cancel_group_tasks.assert_called_once_with(GID)
        self.assertEqual(order, ["cancel", "unregister"])  # 先停旧任务，再释放旧身份路由
        self.assertEqual(self.hub.unregistered, [(RELAY, GID, None)])

    async def test_isolate_identity_continues_on_cancel_error(self):
        self.receiver(side_effect=RuntimeError("boom"))
        old = dict(self.svc.groups[GID])
        with self.assertLogs(level="WARNING"):
            await self.svc.manage._isolate_identity(GID, old)
        self.assertEqual(self.hub.unregistered, [(RELAY, GID, None)])   # 隔离流程照常完成


class SeedSelfHealAndUnregisterTests(Base):
    """2.14：① 保种映射保留 file_id / parent_id 供 _source_missing() 自愈，旧记录缺坐标时兼容；
    ② remove() 幂等，同一帖子在 flush 前重复删除也绝不撤回已登记的待注销。"""

    def items(self):
        return {"1": seed_entry(SHA_A, "1"), "2": seed_entry(SHA_B, "2")}

    async def test_double_remove_before_flush_still_unregisters(self):
        self.svc.seed.upsert(GID, PID, 1, 2, self.items())
        await self.svc.seed.flush()
        self.hub.unregistered.clear()
        self.svc.seed.remove(GID, PID)
        self.svc.seed.remove(GID, PID)                      # 第二次映射已不存在
        self.assertIn((GID, PID), self.svc.seed._to_register)
        await self.svc.seed.flush()
        self.assertEqual(self.hub.unregistered, [(RELAY, GID, [PID])])
        self.assertIsNone(self.mapping())

    async def test_removing_unknown_post_registers_nothing(self):
        self.svc.seed.remove(GID, PID)
        self.assertNotIn((GID, PID), self.svc.seed._to_register)
        await self.svc.seed.flush()
        self.assertEqual(self.hub.unregistered, [])

    def test_mapping_keeps_coordinates_and_tolerates_legacy_records(self):
        files = [{"path": "a.mkv", "size": 1, "sha1": SHA_A, "pickcode": "pc1", "file_id": 11, "parent_id": "d1"},
                 {"path": "b.mkv", "size": 2, "sha1": SHA_B, "pickcode": "pc2", "id": "22"},
                 {"path": "c.mkv", "size": 3, "sha1": SHA_C, "pickcode": "pc3", "file_id": None, "parent_id": None}]
        out = self.svc.publisher._mapping(7, files, ["1", "2", "3"])
        self.assertEqual((out["1"]["file_id"], out["1"]["parent_id"]), ("11", "d1"))
        self.assertEqual((out["2"]["file_id"], out["2"]["parent_id"]), ("22", ""))
        self.assertEqual((out["3"]["file_id"], out["3"]["parent_id"]), ("", ""))

    async def test_source_missing_uses_parent_coordinate_and_skips_legacy(self):
        import types
        from unittest import mock
        drive = types.SimpleNamespace(list_files=mock.AsyncMock(return_value=[]))
        self.svc.ctx = types.SimpleNamespace(get_drive=mock.AsyncMock(return_value=drive))
        legacy = dict(seed_entry(SHA_A, "1"), parent_id="")
        self.assertIs(await self.svc.seed._source_missing(GID, PID, "1", legacy), False)
        drive.list_files.assert_not_called()
        self.assertIs(await self.svc.seed._source_missing(GID, PID, "2", seed_entry(SHA_B, "2")), True)
        drive.list_files.assert_awaited_once_with("d1")


if __name__ == "__main__":
    unittest.main()
