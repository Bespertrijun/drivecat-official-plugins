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


class FirstSaveAutoFollowTests(Base):
    """接收侧首次转存勾选自动追更：
    - 3A：至少 1 个文件成功/已存在落账时生效，全失败或提前取消不开启；
    - 2A：部分勾选 + 自动追更把未选旧文件记入 skipped_sha1s，后续只追未来新增文件、不补旧，卡片仍准确展示部分已存；
    - 首存执行期间帖子升版 → 原子记 pending_revision 并在任务结束回调立即补追；
    - auto_follow_gen 防止旧任务完成覆盖并发手动关闭；
    - 群设置 remote_save_auto_follow 仅对连载生效，且尊重用户显式关闭。"""

    def _setup_receiver(self):
        ctx = types.SimpleNamespace(
            list_drives=lambda: [{"id": 7, "name": "我的115", "drive_type": "115", "is_active": True}],
        )
        rs = rapid_receive.ReceiveService(ctx, self.store, None, lambda: {}, logging.getLogger(LOG))
        rs.groups = self.svc
        self.svc.receiver = rs
        return rs

    async def test_first_save_auto_follow_3a_success_enables_and_all_failed_skips(self):
        rs = self._setup_receiver()
        self.svc.cache(GID)["posts"][PID] = {"post_id": PID, "revision": 1, "card": {"title": "剧A", "is_series": True, "file_count": 2}}
        m1 = manifest(("1", SHA_A), ("2", SHA_B))
        self.svc.load_manifest = mock.AsyncMock(return_value=({"post_id": PID, "revision": 1, "card": {"title": "剧A", "is_series": True}}, m1))

        pub = await rs.create_group_task(
            group_id=GID, post_id=PID, drive_id=7, parent_id="100", target_label="/追剧",
            enable_auto_follow=True,
        )
        t_obj = rs.tasks[pub["id"]]
        self.assertFalse(t_obj["auto_follow"])             # 首次手动秒存进手动池，不进自动追更池
        self.assertIs(t_obj["source"]["enable_auto_follow"], True)

        # 1) 全失败（0 个成功）→ 不落台账、不开启自动追更
        self.svc.record_saved(t_obj, [item("1", SHA_A, status="failed"), item("2", SHA_B, status="failed")])
        self.assertIsNone(self.saved())

        # 2) 至少 1 个文件成功（即使部分失败）→ 落台账并开启自动追更
        self.svc.record_saved(t_obj, [item("1", SHA_A, status="success"), item("2", SHA_B, status="failed")])
        entry = self.saved()
        self.assertIsNotNone(entry)
        self.assertTrue(entry["auto_follow"])
        self.assertEqual(entry["saved_revision"], 1)
        self.assertEqual(entry["saved_sha1s"], [SHA_A])
        self.assertEqual(entry["drive_id"], 7)
        self.assertEqual(entry["parent_id"], "100")

    async def test_partial_selection_skipped_sha1s_follows_only_new_files_and_keeps_exact_count(self):
        rs = self._setup_receiver()
        sha_d = "e" * 40
        card1 = {"title": "剧B", "is_series": True, "file_count": 3}
        self.svc.cache(GID)["posts"][PID] = {"post_id": PID, "revision": 1, "card": card1}
        m1 = manifest(("1", SHA_A), ("2", SHA_B), ("3", SHA_C))
        self.svc.gstore.save_post_file(GID, "manifests", PID, {"revision": 1, "manifest": m1})
        self.svc.load_manifest = mock.AsyncMock(return_value=({"post_id": PID, "revision": 1, "card": card1}, m1))

        # 仅勾选第 3 集 + 开启自动追更
        pub = await rs.create_group_task(
            group_id=GID, post_id=PID, drive_id=7, parent_id="100", target_label="/追剧",
            selected_item_ids=["3"], enable_auto_follow=True,
        )
        t_obj = rs.tasks[pub["id"]]
        self.assertEqual(t_obj["source"].get("skipped_sha1s"), sorted([SHA_A, SHA_B]))
        t_obj["status"] = "done"
        self.svc.record_saved(t_obj, [item("3", SHA_C, status="success")])

        # 卡片状态准确反映已存 1/3（不把 skipped_sha1s 混进已存数），且 auto_follow=True
        st = self.svc.ledger.state(GID, PID)
        self.assertEqual((st["saved_count"], st["total"], st["status"], st["auto_follow"]), (1, 3, "partial", True))
        self.assertEqual(self.saved()["skipped_sha1s"], sorted([SHA_A, SHA_B]))

        # 作者发 r2 新增第 4 集（清单含 1,2,3,4）→ 自动追更只选 ["4"]，绝不补存跳过的 1 和 2
        card2 = {"title": "剧B", "is_series": True, "file_count": 4}
        m2 = manifest(("1", SHA_A), ("2", SHA_B), ("3", SHA_C), ("4", sha_d))
        self.svc.cache(GID)["posts"][PID] = {"post_id": PID, "revision": 2, "card": card2}
        self.svc.load_manifest = mock.AsyncMock(return_value=({"post_id": PID, "revision": 2, "card": card2}, m2))
        follow_spy = mock.AsyncMock(wraps=rs.create_group_task)
        rs.create_group_task = follow_spy
        await self.svc.sync.on_posts_changed(GID, [PID])
        follow_spy.assert_awaited_once()
        self.assertEqual(follow_spy.await_args.kwargs["selected_item_ids"], ["4"])
        self.assertIs(follow_spy.await_args.kwargs["auto_follow"], True)

        # 第 4 集追更完成后：saved_sha1s 含 3 和 4，skipped_sha1s 仍保留 1 和 2
        follow_tid = self.saved()["follow_task_id"]
        self.svc.record_saved(rs.tasks[follow_tid], [item("4", sha_d, status="success")])
        self.assertEqual(self.saved()["saved_sha1s"], sorted([SHA_C, sha_d]))
        self.assertEqual(self.saved()["skipped_sha1s"], sorted([SHA_A, SHA_B]))

        # 手动补存跳过的第 1 集 → 自动移出 skipped_sha1s
        pub_manual = await rs.create_group_task(
            group_id=GID, post_id=PID, drive_id=7, parent_id="100", target_label="/追剧",
            selected_item_ids=["1"],
        )
        self.svc.record_saved(rs.tasks[pub_manual["id"]], [item("1", SHA_A, status="success")])
        self.assertEqual(self.saved()["skipped_sha1s"], [SHA_B])

        # 再次全选保存（即使 B 这次失败且 skipped 里还残留旧版本已删 sha1）：full_selection 必须整体清空 skipped_sha1s
        sha_stale = "9" * 40
        raw_saved = self.svc.gstore.load_saved()
        raw_saved[f"{GID}:{PID}"]["skipped_sha1s"] = sorted([SHA_B, sha_stale])
        self.svc.gstore.save_saved(raw_saved)
        pub_full = await rs.create_group_task(
            group_id=GID, post_id=PID, drive_id=7, parent_id="100", target_label="/追剧",
            enable_auto_follow=True,
        )
        self.svc.record_saved(
            rs.tasks[pub_full["id"]],
            [item("1", SHA_A, status="success"), item("2", SHA_B, status="failed")],
        )
        self.assertNotIn("skipped_sha1s", self.saved())

    async def test_new_revision_during_first_save_triggers_immediate_catchup_and_gen_protects_manual_off(self):
        rs = self._setup_receiver()
        card1 = {"title": "剧C", "is_series": True, "file_count": 1}
        m1 = manifest(("1", SHA_A))
        self.svc.cache(GID)["posts"][PID] = {"post_id": PID, "revision": 1, "card": card1}
        self.svc.load_manifest = mock.AsyncMock(return_value=({"post_id": PID, "revision": 1, "card": card1}, m1))

        # 1) 首存 r1 建任务（此时 known_revision=1）
        pub1 = await rs.create_group_task(
            group_id=GID, post_id=PID, drive_id=7, parent_id="100", target_label="/追剧",
            enable_auto_follow=True,
        )
        # 首存运行期间帖子升到 r2 新增文件 2
        card2 = {"title": "剧C", "is_series": True, "file_count": 2}
        m2 = manifest(("1", SHA_A), ("2", SHA_B))
        self.svc.cache(GID)["posts"][PID] = {"post_id": PID, "revision": 2, "card": card2}
        self.svc.load_manifest = mock.AsyncMock(return_value=({"post_id": PID, "revision": 2, "card": card2}, m2))

        # 首存 r1 完成 → record_saved 写 auto_follow=True 与 pending_revision=2，_on_task_done 立即补追 r2
        follow_spy = mock.AsyncMock(wraps=rs.create_group_task)
        rs.create_group_task = follow_spy
        rs.tasks[pub1["id"]]["status"] = "done"
        self.svc.record_saved(rs.tasks[pub1["id"]], [item("1", SHA_A, status="success")])
        await asyncio.gather(*list(self.svc.sync._bg), return_exceptions=True)
        follow_spy.assert_awaited_once()
        self.assertEqual(follow_spy.await_args.kwargs["selected_item_ids"], ["2"])
        self.assertIs(follow_spy.await_args.kwargs["auto_follow"], True)

        # 2) 并发保护：旧任务携带 enable_auto_follow=True 运行期间，用户手动关闭追更 → 旧任务完成后不得重新打开
        pub2 = await rs.create_group_task(
            group_id=GID, post_id=PID, drive_id=7, parent_id="100", target_label="/追剧",
            enable_auto_follow=True,
        )
        self.svc.sync.set_auto_follow(GID, PID, False)
        self.assertIs(self.saved()["auto_follow"], False)
        self.assertIs(self.saved()["auto_follow_disabled"], True)
        self.svc.record_saved(rs.tasks[pub2["id"]], [item("2", SHA_B, status="success")])
        self.assertIs(self.saved()["auto_follow"], False)
        self.assertIs(self.saved()["auto_follow_disabled"], True)

    async def test_remote_save_auto_follow_setting_series_only_and_respects_manual_disable(self):
        rs = self._setup_receiver()
        self.svc.groups[GID].update(
            remote_save_enabled=True, remote_save_auto_follow=False,
            default_drive_id=7, default_parent_id="200", default_target_label="/默认",
        )
        pid_series = "P0stSeri3s01"
        pid_movie = "P0stM0vi3002"
        m_s = manifest(("1", SHA_A))
        m_m = manifest(("1", SHA_B))
        self.svc.cache(GID)["posts"][pid_series] = {"post_id": pid_series, "revision": 1, "card": {"title": "连载1", "is_series": True}}
        self.svc.cache(GID)["posts"][pid_movie] = {"post_id": pid_movie, "revision": 1, "card": {"title": "电影1", "is_series": False}}

        async def _load(gid, pid):
            if pid == pid_series:
                return ({"post_id": pid, "revision": self.svc.known_revision(gid, pid), "card": {"title": "连载1", "is_series": True}}, m_s)
            return ({"post_id": pid, "revision": 1, "card": {"title": "电影1", "is_series": False}}, m_m)

        self.svc.load_manifest = _load

        # 1) 开关默认关闭：连载远程 /save 不开启自动追更
        code1, msg1 = await self.svc.ledger.remote_save(GID, pid_series, {})
        self.assertEqual(code1, "queued")
        self.assertNotIn("自动追更", msg1)
        t1 = rs.tasks[self.svc.ledger._remote[f"{GID}:{pid_series}"]]
        self.assertNotIn("enable_auto_follow", t1["source"])
        t1["status"] = "done"

        # 2) 打开 remote_save_auto_follow：非连载不开启，连载自动带 enable_auto_follow=True 且回执提示
        self.svc.groups[GID]["remote_save_auto_follow"] = True
        code_m, msg_m = await self.svc.ledger.remote_save(GID, pid_movie, {})
        self.assertEqual(code_m, "queued")
        self.assertNotIn("自动追更", msg_m)
        self.assertNotIn("enable_auto_follow", rs.tasks[self.svc.ledger._remote[f"{GID}:{pid_movie}"]]["source"])

        code2, msg2 = await self.svc.ledger.remote_save(GID, pid_series, {})
        self.assertEqual(code2, "queued")
        self.assertIn("完成后自动追更", msg2)
        t2 = rs.tasks[self.svc.ledger._remote[f"{GID}:{pid_series}"]]
        self.assertIs(t2["source"].get("enable_auto_follow"), True)
        self.svc.record_saved(t2, [item("1", SHA_A, status="success")])
        t2["status"] = "done"
        self.assertIs(self.svc.gstore.load_saved()[f"{GID}:{pid_series}"]["auto_follow"], True)

        # 3) 用户手动关闭该连载追更后，r2 再次触发远程 /save 不强行重新打开追更
        self.svc.sync.set_auto_follow(GID, pid_series, False)
        self.svc.cache(GID)["posts"][pid_series]["revision"] = 2
        m_s = manifest(("1", SHA_A), ("2", SHA_C))
        code3, msg3 = await self.svc.ledger.remote_save(GID, pid_series, {})
        self.assertEqual(code3, "queued")
        self.assertNotIn("自动追更", msg3)
        t3 = rs.tasks[self.svc.ledger._remote[f"{GID}:{pid_series}"]]
        self.assertNotIn("enable_auto_follow", t3["source"])

    async def test_p1_01_cancelled_and_interrupted_partial_success_never_commits_follow(self):
        """P1-01：真实 _run_task 路径——部分文件成功后取消，不得创建首次台账、不得开启追更或补追；
        interrupted / auth_expired 保留 source 暂不落账，恢复并 done 后一次性原子提交。"""
        rs = self._setup_receiver()
        card1 = {"title": "剧Cancel", "is_series": True, "file_count": 2}
        m1 = manifest(("1", SHA_A), ("2", SHA_B))
        self.svc.cache(GID)["posts"][PID] = {"post_id": PID, "revision": 1, "card": card1}
        self.svc.load_manifest = mock.AsyncMock(return_value=({"post_id": PID, "revision": 1, "card": card1}, m1))
        pub = await rs.create_group_task(
            group_id=GID, post_id=PID, drive_id=7, parent_id="100", target_label="/追剧",
            enable_auto_follow=True,
        )
        t = rs.tasks[pub["id"]]
        # 模拟运行期间 r2 已发布
        self.svc.cache(GID)["posts"][PID] = {"post_id": PID, "revision": 2, "card": {**card1, "file_count": 3}}

        started_second = asyncio.Event()
        gate = asyncio.Event()

        class CancelEngine:
            auth_failed = False

            async def run(_self):
                rs._items[t["id"]]["items"][0]["status"] = "success"
                started_second.set()
                await gate.wait()

        rs._build_engine = mock.AsyncMock(return_value=CancelEngine())
        runner = asyncio.create_task(rs._run_task(t))
        rs._current_id, rs._current = t["id"], runner
        await asyncio.wait_for(started_second.wait(), 1)
        await rs.cancel(t["id"])
        self.assertEqual(t["status"], "cancelled")
        await asyncio.gather(*list(self.svc.sync._bg), return_exceptions=True)
        self.assertIsNone(self.saved())                                     # 取消绝不写首存台账或开启追更

        # 可恢复状态（auth_expired / interrupted）：部分文件已成功也不提前开启追更；恢复跑完 done 后一次提交
        pub2 = await rs.create_group_task(
            group_id=GID, post_id=PID, drive_id=7, parent_id="100", target_label="/追剧",
            enable_auto_follow=True,
        )
        t2 = rs.tasks[pub2["id"]]
        self.svc.cache(GID)["posts"][PID] = {"post_id": PID, "revision": 1, "card": card1}

        class AuthFailEngine:
            auth_failed = True

            async def run(_self):
                rs._items[t2["id"]]["items"][0]["status"] = "success"

        rs._build_engine = mock.AsyncMock(return_value=AuthFailEngine())
        await rs._run_task(t2)
        self.assertEqual(t2["status"], "auth_expired")
        self.assertIsNone(self.saved())                                     # 登录失效等待恢复，不提前提交

        class FinishEngine:
            auth_failed = False

            async def run(_self):
                rs._items[t2["id"]]["items"][1]["status"] = "success"

        rs._build_engine = mock.AsyncMock(return_value=FinishEngine())
        await rs.retry(t2["id"])
        await rs._run_task(t2)
        self.assertEqual(t2["status"], "done")
        entry = self.saved()
        self.assertIsNotNone(entry)
        self.assertIs(entry["auto_follow"], True)
        self.assertEqual(entry["saved_sha1s"], sorted([SHA_A, SHA_B]))

    async def test_p1_02_put_auto_follow_during_load_manifest_blocks_stale_save(self):
        """P1-02：create_group_task 等待 load_manifest 期间发生显式 PUT 关闭/开启追更，旧请求完成后不得覆盖。"""
        rs = self._setup_receiver()
        card1 = {"title": "剧Gen", "is_series": True, "file_count": 2}
        m1 = manifest(("1", SHA_A), ("2", SHA_B))
        self.svc.cache(GID)["posts"][PID] = {"post_id": PID, "revision": 1, "card": card1}
        self.svc.gstore.save_saved({f"{GID}:{PID}": {
            "saved_revision": 1, "saved_sha1s": [SHA_A], "total_items": 2,
            "drive_id": 7, "parent_id": "100", "target_label": "/追剧",
            "auto_follow": True, "auto_follow_gen": 4,
        }})

        # 方向 1：请求 A（勾追更）卡在 load_manifest，期间显式 PUT 关闭追更 → A 完成后保持关闭
        entered, gate = asyncio.Event(), asyncio.Event()

        async def slow_load(gid, pid):
            entered.set()
            await gate.wait()
            return ({"post_id": pid, "revision": 1, "card": card1}, m1)

        self.svc.load_manifest = slow_load
        job_a = asyncio.create_task(rs.create_group_task(
            group_id=GID, post_id=PID, drive_id=7, parent_id="100", target_label="/追剧",
            enable_auto_follow=True,
        ))
        await asyncio.wait_for(entered.wait(), 1)
        self.svc.sync.set_auto_follow(GID, PID, False)
        gate.set()
        pub_a = await asyncio.wait_for(job_a, 1)
        self.svc.record_saved(rs.tasks[pub_a["id"]], [item("2", SHA_B, status="success")])
        self.assertIs(self.saved()["auto_follow"], False)
        self.assertIs(self.saved()["auto_follow_disabled"], True)

        # 方向 2：请求 B（取消追更）卡在 load_manifest，期间显式 PUT 开启追更 → B 完成后保持开启
        entered2, gate2 = asyncio.Event(), asyncio.Event()

        async def slow_load2(gid, pid):
            entered2.set()
            await gate2.wait()
            return ({"post_id": pid, "revision": 1, "card": card1}, m1)

        self.svc.load_manifest = slow_load2
        job_b = asyncio.create_task(rs.create_group_task(
            group_id=GID, post_id=PID, drive_id=7, parent_id="100", target_label="/追剧",
            enable_auto_follow=False,
        ))
        await asyncio.wait_for(entered2.wait(), 1)
        self.svc.sync.set_auto_follow(GID, PID, True)
        gate2.set()
        pub_b = await asyncio.wait_for(job_b, 1)
        self.svc.record_saved(rs.tasks[pub_b["id"]], [item("2", SHA_B, status="success")])
        self.assertIs(self.saved()["auto_follow"], True)
        self.assertNotIn("auto_follow_disabled", self.saved())

    async def test_p1_03_overlapping_remote_default_resume_and_selection_ordering(self):
        """P1-03：重叠保存任务（含远程默认双顺序）、恢复旧任务、旧全选任务均不得覆盖更新的追更/跳过意图。"""
        rs = self._setup_receiver()
        self.svc.groups[GID].update(
            remote_save_enabled=True, remote_save_auto_follow=True,
            default_drive_id=7, default_parent_id="200", default_target_label="/默认",
        )
        card = {"title": "剧Race", "is_series": True, "file_count": 3}
        m = manifest(("1", SHA_A), ("2", SHA_B), ("3", SHA_C))

        # A1 & A2：手动取消追更与远程 /save 默认开启重叠，无论谁先完成，显式关闭均胜出
        for remote_first in (False, True):
            pid = f"P0stR4c3{'1' if remote_first else '0'}000"
            self.svc.cache(GID)["posts"][pid] = {"post_id": pid, "revision": 1, "card": card}
            self.svc.load_manifest = mock.AsyncMock(return_value=({"post_id": pid, "revision": 1, "card": card}, m))
            pub_m = await rs.create_group_task(
                group_id=GID, post_id=pid, drive_id=7, parent_id="100", target_label="/手",
                enable_auto_follow=False,
            )
            code_r, _ = await self.svc.ledger.remote_save(GID, pid, {})
            self.assertEqual(code_r, "queued")
            t_m = rs.tasks[pub_m["id"]]
            t_r = rs.tasks[self.svc.ledger._remote[f"{GID}:{pid}"]]
            order = (t_r, t_m) if remote_first else (t_m, t_r)
            for tk in order:
                self.svc.record_saved(tk, [item("1", SHA_A, status="success")])
                tk["status"] = "done"
            ent = self.svc.gstore.load_saved()[f"{GID}:{pid}"]
            self.assertIs(ent["auto_follow"], False, f"remote_first={remote_first}")
            self.assertIs(ent["auto_follow_disabled"], True, f"remote_first={remote_first}")

        # B：旧任务 A（勾选追更）中断 → 新任务 B（取消追更）完成 → 继续 A 并完成 → 仍保持关闭
        pid_b = "P0stR3sum301"
        self.svc.cache(GID)["posts"][pid_b] = {"post_id": pid_b, "revision": 1, "card": card}
        self.svc.load_manifest = mock.AsyncMock(return_value=({"post_id": pid_b, "revision": 1, "card": card}, m))
        pub_a = await rs.create_group_task(
            group_id=GID, post_id=pid_b, drive_id=7, parent_id="100", target_label="/手",
            enable_auto_follow=True,
        )
        t_a = rs.tasks[pub_a["id"]]
        t_a["status"] = "interrupted"
        pub_b = await rs.create_group_task(
            group_id=GID, post_id=pid_b, drive_id=7, parent_id="100", target_label="/手",
            enable_auto_follow=False,
        )
        t_b = rs.tasks[pub_b["id"]]
        t_b["status"] = "done"
        self.svc.record_saved(t_b, [item("1", SHA_A, status="success")])
        self.assertIs(self.svc.gstore.load_saved()[f"{GID}:{pid_b}"]["auto_follow"], False)
        t_a["status"] = "done"
        self.svc.record_saved(t_a, [item("2", SHA_B, status="success")])
        self.assertIs(self.svc.gstore.load_saved()[f"{GID}:{pid_b}"]["auto_follow"], False)

        # C：旧全选任务 A 创建在先，新部分勾选任务 B（跳过 C）完成在先 → 旧 A 晚到完成不得抹掉 B 的 skipped_sha1s
        pid_c = "P0stSk1pOrdr"
        self.svc.cache(GID)["posts"][pid_c] = {"post_id": pid_c, "revision": 1, "card": card}
        self.svc.load_manifest = mock.AsyncMock(return_value=({"post_id": pid_c, "revision": 1, "card": card}, m))
        pub_old_full = await rs.create_group_task(
            group_id=GID, post_id=pid_c, drive_id=7, parent_id="100", target_label="/手",
            enable_auto_follow=True,
        )
        pub_new_part = await rs.create_group_task(
            group_id=GID, post_id=pid_c, drive_id=7, parent_id="100", target_label="/手",
            selected_item_ids=["1", "2"], enable_auto_follow=True,
        )
        self.svc.record_saved(rs.tasks[pub_new_part["id"]], [item("1", SHA_A, status="success")])
        self.assertEqual(self.svc.gstore.load_saved()[f"{GID}:{pid_c}"]["skipped_sha1s"], [SHA_C])
        # 旧全选任务只成功了 item 1（未实际保存 C）→ 不能靠旧 full_selection 清掉较新的跳过名单
        self.svc.record_saved(rs.tasks[pub_old_full["id"]], [item("1", SHA_A, status="success")])
        self.assertEqual(self.svc.gstore.load_saved()[f"{GID}:{pid_c}"]["skipped_sha1s"], [SHA_C])

    async def test_p1_04_clear_blocks_stale_task_resurrection_and_keeps_active_remote_dedup(self):
        """P1-04：clear() 递增单帖 clear_gen 防止清除前任务复活台账，且运行中的远程任务保持去重不重复入队。"""
        rs = self._setup_receiver()
        self.svc.groups[GID].update(
            remote_save_enabled=True, remote_save_auto_follow=True,
            default_drive_id=7, default_parent_id="200", default_target_label="/默认",
        )
        card = {"title": "剧Clear", "is_series": True, "file_count": 2}
        m = manifest(("1", SHA_A), ("2", SHA_B))
        self.svc.cache(GID)["posts"][PID] = {"post_id": PID, "revision": 1, "card": card}
        self.svc.load_manifest = mock.AsyncMock(return_value=({"post_id": PID, "revision": 1, "card": card}, m))

        code1, _ = await self.svc.ledger.remote_save(GID, PID, {})
        self.assertEqual(code1, "queued")
        tid = self.svc.ledger._remote[f"{GID}:{PID}"]
        old_task = rs.tasks[tid]
        old_task["status"] = "running"

        # 清除台账：运行中远程任务去重映射仍在 → 第二次 /save 直接回 queued 不建第二个任务
        self.svc.ledger.clear(GID, PID)
        code2, msg2 = await self.svc.ledger.remote_save(GID, PID, {})
        self.assertEqual(code2, "queued")
        self.assertIn("已在秒存队列中", msg2)
        self.assertEqual(len(rs.tasks), 1)

        # 旧任务完成：clear_gen 过期，绝不复活台账或追更
        old_task["status"] = "done"
        self.svc.record_saved(old_task, [item("1", SHA_A, status="success")])
        self.assertIsNone(self.saved())

        # 清除后重新保存（显式关闭追更）：新任务携带新 clear_gen 正常落账，旧任务再次回写仍被拒绝
        pub_new = await rs.create_group_task(
            group_id=GID, post_id=PID, drive_id=7, parent_id="100", target_label="/新",
            enable_auto_follow=False,
        )
        self.svc.record_saved(rs.tasks[pub_new["id"]], [item("1", SHA_A, status="success")])
        self.assertIs(self.saved()["auto_follow"], False)
        self.svc.record_saved(old_task, [item("2", SHA_B, status="success")])
        self.assertIs(self.saved()["auto_follow"], False)
        self.assertEqual(self.saved()["saved_sha1s"], [SHA_A])

    async def test_p1_05_partial_save_stale_expected_revision_rejected_409(self):
        """P1-05：详情打开 r1 后帖子升版到 r2 新增文件 C，提交旧 expected_revision=1 被 409 拒绝，绝不把 C 误记跳过。"""
        from rapid_common import UserError
        rs = self._setup_receiver()
        card2 = {"title": "剧Rev", "is_series": True, "file_count": 3}
        m2 = manifest(("1", SHA_A), ("2", SHA_B), ("3", SHA_C))
        self.svc.cache(GID)["posts"][PID] = {"post_id": PID, "revision": 2, "card": card2}
        self.svc.load_manifest = mock.AsyncMock(return_value=({"post_id": PID, "revision": 2, "card": card2}, m2))

        with self.assertRaises(UserError) as cm:
            await rs.create_group_task(
                group_id=GID, post_id=PID, drive_id=7, parent_id="100", target_label="/追剧",
                selected_item_ids=["2"], enable_auto_follow=True, expected_revision=1,
            )
        self.assertEqual(cm.exception.status, 409)
        self.assertEqual(rs.tasks, {})

        # 确认 r2 后以 expected_revision=2 提交才成功
        pub = await rs.create_group_task(
            group_id=GID, post_id=PID, drive_id=7, parent_id="100", target_label="/追剧",
            selected_item_ids=["2", "3"], enable_auto_follow=True, expected_revision=2,
        )
        self.assertEqual(rs.tasks[pub["id"]]["source"]["skipped_sha1s"], [SHA_A])

    async def test_p1_06_follow_rechecks_ledger_after_load_manifest(self):
        """P1-06：_follow 等待 load_manifest 期间关闭追更、清除台账或新增 skipped_sha1s，返回后必须按最新台账判定。"""
        rs = self._setup_receiver()
        card2 = {"title": "剧Follow", "is_series": True, "file_count": 3}
        m2 = manifest(("1", SHA_A), ("2", SHA_B), ("3", SHA_C))
        self.svc.cache(GID)["posts"][PID] = {"post_id": PID, "revision": 2, "card": card2}
        base_entry = {
            "saved_revision": 1, "saved_sha1s": [SHA_A], "total_items": 1,
            "drive_id": 7, "parent_id": "100", "target_label": "/追剧", "auto_follow": True,
        }

        # 场景 1：等待 load_manifest 期间用户关闭追更 → 返回后绝不建追更任务
        self.svc.gstore.save_saved({f"{GID}:{PID}": dict(base_entry)})
        entered, gate = asyncio.Event(), asyncio.Event()

        async def slow_load(gid, pid):
            entered.set()
            await gate.wait()
            return ({"post_id": pid, "revision": 2, "card": card2}, m2)

        self.svc.load_manifest = slow_load
        job = asyncio.create_task(self.svc.sync.on_posts_changed(GID, [PID]))
        await asyncio.wait_for(entered.wait(), 1)
        self.svc.sync.set_auto_follow(GID, PID, False)
        gate.set()
        await asyncio.wait_for(job, 1)
        self.assertEqual(rs.tasks, {})

        # 场景 2：等待 load_manifest 期间手动部分保存写入了 skipped_sha1s=[SHA_B] → 只追 SHA_C，不补存 SHA_B
        self.svc.gstore.save_saved({f"{GID}:{PID}": dict(base_entry)})
        entered2, gate2 = asyncio.Event(), asyncio.Event()

        async def slow_load2(gid, pid):
            entered2.set()
            await gate2.wait()
            return ({"post_id": pid, "revision": 2, "card": card2}, m2)

        self.svc.load_manifest = slow_load2
        job2 = asyncio.create_task(self.svc.sync.on_posts_changed(GID, [PID]))
        await asyncio.wait_for(entered2.wait(), 1)
        cur = self.svc.gstore.load_saved()
        cur[f"{GID}:{PID}"]["skipped_sha1s"] = [SHA_B]
        self.svc.gstore.save_saved(cur)
        gate2.set()
        await asyncio.wait_for(job2, 1)
        self.assertEqual(len(rs.tasks), 1)
        tid = next(iter(rs.tasks))
        self.assertEqual([i["id"] for i in rs._items[tid]["items"]], ["3"])

    async def test_p1_07_restart_recovers_interrupted_queued_follow_without_overriding_cancel(self):
        """P1-07：首存升版触发补追入队后立即重启（pending_revision 已清、follow 任务标为 interrupted），
        recover_pending_follows() 必须恢复 r2；若用户主动取消 follow 任务，重启不得重新拉起。"""
        rs = self._setup_receiver()
        card1 = {"title": "剧Restart", "is_series": True, "file_count": 1}
        card2 = {"title": "剧Restart", "is_series": True, "file_count": 2}
        m1 = manifest(("1", SHA_A))
        m2 = manifest(("1", SHA_A), ("2", SHA_B))
        self.svc.cache(GID)["posts"][PID] = {"post_id": PID, "revision": 1, "card": card1}
        self.svc.load_manifest = mock.AsyncMock(return_value=({"post_id": PID, "revision": 1, "card": card1}, m1))
        pub1 = await rs.create_group_task(
            group_id=GID, post_id=PID, drive_id=7, parent_id="100", target_label="/追剧",
            enable_auto_follow=True,
        )
        # 首存运行中升版到 r2
        self.svc.cache(GID)["posts"][PID] = {"post_id": PID, "revision": 2, "card": card2}
        self.svc.load_manifest = mock.AsyncMock(return_value=({"post_id": PID, "revision": 2, "card": card2}, m2))

        # 验证 _record_saved 原子写入 pending_revision=2（在 _on_task_done 运行前）
        rs.tasks[pub1["id"]]["status"] = "done"
        self.svc._record_saved(rs.tasks[pub1["id"]], [item("1", SHA_A, status="success")])
        self.assertEqual(self.saved()["pending_revision"], 2)

        # 触发 _on_task_done 入队 r2 追更任务 t2，随后 pending_revision 被清
        self.svc.sync._on_task_done(rs.tasks[pub1["id"]], [item("1", SHA_A, status="success")])
        await asyncio.gather(*list(self.svc.sync._bg), return_exceptions=True)
        t2_id = self.saved()["follow_task_id"]
        self.assertEqual(self.saved()["follow_revision"], 2)
        self.assertNotIn("pending_revision", self.saved())

        # 模拟重启：t2 尚未执行即被 ReceiveService.start() 标为 interrupted → recover_pending_follows 必须补追
        rs.tasks[t2_id]["status"] = "interrupted"
        await self.svc.sync.recover_pending_follows()
        t3_id = self.saved()["follow_task_id"]
        self.assertNotEqual(t3_id, t2_id)
        self.assertEqual([i["id"] for i in rs._items[t3_id]["items"]], ["2"])

        # 若用户主动取消 t3：重启恢复绝不覆盖用户取消
        rs.tasks[t3_id]["status"] = "cancelled"
        await self.svc.sync.recover_pending_follows()
        self.assertEqual(self.saved()["follow_task_id"], t3_id)

    async def test_p2_01_02_03_04_06_edge_cases(self):
        """覆盖 P2-01（显式传满 ID 全选）、P2-02（手动标记后真实部分保存）、P2-03（同 SHA1 / 同名异 SHA1）、
        P2-04（损坏 skipped/saved 容器降级）、P2-06（远程回执保留后缀 + 重加群重置开关）。"""
        rs = self._setup_receiver()
        # P2-01：显式传满所有 item ID 且部分失败，等价全选清空 skipped_sha1s
        card = {"title": "剧P2", "is_series": True, "file_count": 2}
        m2 = manifest(("1", SHA_A), ("2", SHA_B))
        self.svc.cache(GID)["posts"][PID] = {"post_id": PID, "revision": 1, "card": card}
        self.svc.load_manifest = mock.AsyncMock(return_value=({"post_id": PID, "revision": 1, "card": card}, m2))
        self.svc.gstore.save_saved({f"{GID}:{PID}": {
            "saved_revision": 1, "saved_sha1s": [SHA_A], "skipped_sha1s": [SHA_B, "8" * 40],
            "total_items": 2, "drive_id": 7, "parent_id": "100", "target_label": "/追剧", "auto_follow": True,
        }})
        pub_all = await rs.create_group_task(
            group_id=GID, post_id=PID, drive_id=7, parent_id="100", target_label="/追剧",
            selected_item_ids=["1", "2"], enable_auto_follow=True,
        )
        self.assertIs(rs.tasks[pub_all["id"]]["source"].get("full_selection"), True)
        self.svc.record_saved(
            rs.tasks[pub_all["id"]],
            [item("1", SHA_A, status="success"), item("2", SHA_B, status="failed")],
        )
        self.assertNotIn("skipped_sha1s", self.saved())

        # P2-02：先手动标记已存（甚至标记到 r2），再首次真实部分保存 r1（1/3）→ 不再显示完整，且登记 r2 补追
        pid_m = "P0stM4rk3d01"
        m3 = manifest(("1", SHA_A), ("2", SHA_B), ("3", SHA_C))
        self.svc.cache(GID)["posts"][pid_m] = {"post_id": pid_m, "revision": 1, "card": {**card, "file_count": 3}}
        self.svc.gstore.save_post_file(GID, "manifests", pid_m, {"revision": 1, "manifest": m3})
        self.svc.load_manifest = mock.AsyncMock(return_value=({"post_id": pid_m, "revision": 1, "card": card}, m3))
        self.svc.ledger.mark(GID, pid_m)
        pub_part = await rs.create_group_task(
            group_id=GID, post_id=pid_m, drive_id=7, parent_id="100", target_label="/追剧",
            selected_item_ids=["1"], enable_auto_follow=True,
        )
        # 首存 r1 期间帖子升版到 r2 并被手动标记
        self.svc.cache(GID)["posts"][pid_m] = {"post_id": pid_m, "revision": 2, "card": {**card, "file_count": 3}}
        self.svc.gstore.save_post_file(GID, "manifests", pid_m, {"revision": 2, "manifest": m3})
        self.svc.ledger.mark(GID, pid_m)
        self.svc._record_saved(rs.tasks[pub_part["id"]], [item("1", SHA_A, status="success")])
        ent_m = self.svc.gstore.load_saved()[f"{GID}:{pid_m}"]
        self.assertIs(ent_m["manual_marked"], False)
        self.assertEqual(ent_m["saved_revision"], 1)
        self.assertEqual(ent_m["pending_revision"], 2)
        st_m = self.svc.ledger.state(GID, pid_m)
        self.assertEqual((st_m["saved_count"], st_m["total"], st_m["complete"]), (1, 3, False))

        # P2-03：同 SHA1 双副本按内容去重（不记跳过，交集 2/2）；同名异 SHA1 独立计入跳过
        pid_dup = "P0stDupSh401"
        m_dup = {
            "items": [
                {"id": "1", "path": "A/ep.mkv", "size": 100, "sha1": SHA_A},
                {"id": "2", "path": "B/ep.mkv", "size": 100, "sha1": SHA_A},
                {"id": "3", "path": "C/ep.mkv", "size": 100, "sha1": SHA_B},
            ],
            "empty_dirs": [],
        }
        self.svc.cache(GID)["posts"][pid_dup] = {"post_id": pid_dup, "revision": 1, "card": {**card, "file_count": 3}}
        self.svc.gstore.save_post_file(GID, "manifests", pid_dup, {"revision": 1, "manifest": m_dup})
        self.svc.load_manifest = mock.AsyncMock(return_value=({"post_id": pid_dup, "revision": 1, "card": card}, m_dup))
        pub_dup = await rs.create_group_task(
            group_id=GID, post_id=pid_dup, drive_id=7, parent_id="100", target_label="/追剧",
            selected_item_ids=["1"], enable_auto_follow=True,
        )
        self.assertEqual(rs.tasks[pub_dup["id"]]["source"].get("skipped_sha1s"), [SHA_B])
        self.svc.record_saved(rs.tasks[pub_dup["id"]], [item("1", SHA_A, status="success")])
        st_dup = self.svc.ledger.state(GID, pid_dup)
        self.assertEqual((st_dup["saved_count"], st_dup["total"]), (2, 3))

        # P2-04：损坏持久化容器（int / bare str）不抛 TypeError，也不按字符拆分
        pid_bad = "P0stC0rrupt1"
        self.svc.cache(GID)["posts"][pid_bad] = {"post_id": pid_bad, "revision": 2, "card": card}
        self.svc.load_manifest = mock.AsyncMock(return_value=({"post_id": pid_bad, "revision": 2, "card": card}, m2))
        for bad_val in (123, SHA_B):
            self.svc.gstore.save_saved({f"{GID}:{pid_bad}": {
                "saved_revision": 1, "saved_sha1s": bad_val, "skipped_sha1s": bad_val,
                "total_items": 2, "drive_id": 7, "parent_id": "100", "target_label": "/追剧", "auto_follow": True,
            }})
            pub_bad = await rs.create_group_task(
                group_id=GID, post_id=pid_bad, drive_id=7, parent_id="100", target_label="/追剧",
                selected_item_ids=["1"],
            )
            with self.assertLogs(LOG, "WARNING"):
                self.svc._record_saved(rs.tasks[pub_bad["id"]], [item("1", SHA_A, status="success")])
            self.assertEqual(self.svc.gstore.load_saved()[f"{GID}:{pid_bad}"]["saved_sha1s"], [SHA_A])

        # P2-06：超长标题与路径的远程 /save 回执 <= 200 字符且完整保留「（完成后自动追更）」
        pid_long = "P0stL0ngT1tl"
        long_title = "超长剧集标题" * 25
        long_label = "/" + ("很长目录名/" * 25)
        self.svc.groups[GID].update(
            remote_save_enabled=True, remote_save_auto_follow=True,
            default_drive_id=7, default_parent_id="200", default_target_label=long_label,
        )
        self.svc.cache(GID)["posts"][pid_long] = {"post_id": pid_long, "revision": 1, "card": {"title": long_title, "is_series": True}}
        self.svc.load_manifest = mock.AsyncMock(return_value=(
            {"post_id": pid_long, "revision": 1, "card": {"title": long_title, "is_series": True}}, m2,
        ))
        code_l, msg_l = await self.svc.ledger.remote_save(GID, pid_long, {})
        self.assertEqual(code_l, "queued")
        self.assertLessEqual(len(msg_l), rapid_groups.MAX_REPLY_MESSAGE)
        self.assertTrue(msg_l.endswith("（完成后自动追更）"), msg_l)

        # P2-06：退出后重新加入同群（新 member_id / identity_id）必须重置 remote_save_enabled 与 remote_save_auto_follow
        import rapid_group_crypto as gc
        from rapid_group_manage import GroupManager
        gid_rejoin = "Gr0upR3j01n1"
        self.svc.groups[gid_rejoin] = {
            "group_id": gid_rejoin, "relay": RELAY, "member_id": "OldM3mb3r001", "member_secret": "old",
            "key_b64u": "EBESExQVFhcYGRobHB0eHw", "role": "member", "status": "left",
            "remote_save_enabled": True, "remote_save_auto_follow": True, "auto_seed": True,
        }
        mgr = GroupManager(self.svc)
        fake_client = types.SimpleNamespace(join=mock.AsyncMock(return_value={"member_secret": "newsec", "status": "pending"}))
        mgr._client = mock.AsyncMock(return_value=fake_client)
        invite_url = gc.group_invite_link(RELAY, gid_rejoin, "InvCode123456789", "EBESExQVFhcYGRobHB0eHw")
        joined = await mgr.join_group(text=invite_url, nickname="新昵称")
        self.assertIs(joined["remote_save_enabled"], False)
        self.assertIs(joined["remote_save_auto_follow"], False)
        # 覆盖导入换身份：同样通过 LOCAL_DEFAULTS 重置 remote_save_auto_follow 为 False
        self.svc.groups[gid_rejoin].update(remote_save_enabled=True, remote_save_auto_follow=True)
        self.svc._save_index()
        other_rec = {
            "group_id": gid_rejoin, "relay": RELAY, "member_id": "NewM3mb3r999", "member_secret": "sec2",
            "key_b64u": "EBESExQVFhcYGRobHB0eHw", "role": "member", "nickname": "导入昵称", "joined_at": 1000,
        }
        import rapid_group_manage as gm
        blob = gm._export_backup([other_rec], "passphrase-1234")
        mgr.verify_identity = mock.AsyncMock(return_value={"status": "verifying"})
        imp = await mgr.import_backup(blob, "passphrase-1234", overwrite=True)
        self.assertEqual(imp["identity_reset"], [gid_rejoin])
        self.assertIs(self.svc.groups[gid_rejoin]["remote_save_enabled"], False)
        self.assertIs(self.svc.groups[gid_rejoin]["remote_save_auto_follow"], False)

    async def test_r2_p1_01_put_enable_follow_during_partial_save_preserves_skipped_sha1s(self):
        """R2-P1-01：部分保存进行中显式 PUT 开启追更（推进 auto_follow_gen），完成时仍必须保留本次部分跳过名单，
        下一版 r2 新增 D 时只追 D、绝不补存被跳过的 C。"""
        rs = self._setup_receiver()
        sha_d = "f" * 40
        card1 = {"title": "剧R2P101", "is_series": True, "file_count": 3}
        m1 = manifest(("1", SHA_A), ("2", SHA_B), ("3", SHA_C))
        self.svc.cache(GID)["posts"][PID] = {"post_id": PID, "revision": 1, "card": card1}
        self.svc.load_manifest = mock.AsyncMock(return_value=({"post_id": PID, "revision": 1, "card": card1}, m1))
        self.svc.gstore.save_saved({f"{GID}:{PID}": {
            "saved_revision": 1, "saved_sha1s": [SHA_A], "total_items": 3,
            "drive_id": 7, "parent_id": "100", "target_label": "/追剧", "auto_follow": False,
        }})
        # 只选 B + 勾选追更（未选 A、C）
        pub_b = await rs.create_group_task(
            group_id=GID, post_id=PID, drive_id=7, parent_id="100", target_label="/追剧",
            selected_item_ids=["2"], enable_auto_follow=True,
        )
        # B 完成前用户通过显式 PUT 开启追更（推进 auto_follow_gen）
        self.svc.sync.set_auto_follow(GID, PID, True)
        rs.tasks[pub_b["id"]]["status"] = "done"
        self.svc.record_saved(rs.tasks[pub_b["id"]], [item("2", SHA_B, status="success")])
        ent = self.saved()
        self.assertIs(ent["auto_follow"], True)
        self.assertEqual(ent["saved_sha1s"], sorted([SHA_A, SHA_B]))
        self.assertEqual(ent["skipped_sha1s"], [SHA_C])

        # r2 新增 D：自动追更只选 ["4"]，绝不补存 C
        card2 = {"title": "剧R2P101", "is_series": True, "file_count": 4}
        m2 = manifest(("1", SHA_A), ("2", SHA_B), ("3", SHA_C), ("4", sha_d))
        self.svc.cache(GID)["posts"][PID] = {"post_id": PID, "revision": 2, "card": card2}
        self.svc.load_manifest = mock.AsyncMock(return_value=({"post_id": PID, "revision": 2, "card": card2}, m2))
        await self.svc.sync.on_posts_changed(GID, [PID])
        follow_tid = self.saved()["follow_task_id"]
        self.assertEqual([i["id"] for i in rs._items[follow_tid]["items"]], ["4"])

    async def test_r2_p1_02_remote_save_cleared_or_target_changed_during_load_manifest(self):
        """R2-P1-02：远程 /save 等待 load_manifest 期间被 clear() 不得按新 clear_gen 复活台账；
        期间修改或清除默认目录，必须使用最新默认目录或返回 no_target。"""
        rs = self._setup_receiver()
        self.svc.groups[GID].update(
            remote_save_enabled=True, remote_save_auto_follow=True,
            default_drive_id=7, default_parent_id="200", default_target_label="/旧默认",
        )
        card = {"title": "剧RemRace", "is_series": True, "file_count": 2}
        m = manifest(("1", SHA_A), ("2", SHA_B))
        self.svc.cache(GID)["posts"][PID] = {"post_id": PID, "revision": 1, "card": card}
        self.svc.gstore.save_saved({f"{GID}:{PID}": {
            "saved_revision": 1, "saved_sha1s": [SHA_A], "total_items": 2,
            "drive_id": 7, "parent_id": "200", "target_label": "/旧默认", "auto_follow": False,
        }})

        # A：等待 load_manifest 期间用户 clear() → 远程请求返回错误且绝不建任务、不复活台账
        entered, gate = asyncio.Event(), asyncio.Event()

        async def slow_load(gid, pid):
            entered.set()
            await gate.wait()
            return ({"post_id": pid, "revision": 1, "card": card}, m)

        self.svc.load_manifest = slow_load
        job = asyncio.create_task(self.svc.ledger.remote_save(GID, PID, {}))
        await asyncio.wait_for(entered.wait(), 1)
        self.svc.ledger.clear(GID, PID)
        gate.set()
        code, msg = await asyncio.wait_for(job, 1)
        self.assertEqual(code, "error")
        self.assertIn("清除", msg)
        self.assertEqual(rs.tasks, {})
        self.assertIsNone(self.saved())

        # B：等待 load_manifest 期间更换默认目录 → 入队任务使用最新默认目录
        entered2, gate2 = asyncio.Event(), asyncio.Event()

        async def slow_load2(gid, pid):
            entered2.set()
            await gate2.wait()
            return ({"post_id": pid, "revision": 1, "card": card}, m)

        self.svc.load_manifest = slow_load2
        job2 = asyncio.create_task(self.svc.ledger.remote_save(GID, PID, {}))
        await asyncio.wait_for(entered2.wait(), 1)
        self.svc.groups[GID].update(default_parent_id="999", default_target_label="/新默认")
        gate2.set()
        code2, msg2 = await asyncio.wait_for(job2, 1)
        self.assertEqual(code2, "queued")
        self.assertIn("/新默认", msg2)
        t2 = rs.tasks[self.svc.ledger._remote[f"{GID}:{PID}"]]
        self.assertEqual((t2["target"]["parent_id"], t2["target"]["label"]), ("999", "/新默认"))
        t2["status"] = "done"

        # C：等待 load_manifest 期间清除默认目录 → 返回 no_target 且不建任务
        entered3, gate3 = asyncio.Event(), asyncio.Event()

        async def slow_load3(gid, pid):
            entered3.set()
            await gate3.wait()
            return ({"post_id": pid, "revision": 1, "card": card}, m)

        self.svc.load_manifest = slow_load3
        job3 = asyncio.create_task(self.svc.ledger.remote_save(GID, PID, {}))
        await asyncio.wait_for(entered3.wait(), 1)
        self.svc.groups[GID]["default_drive_id"] = None
        gate3.set()
        code3, _ = await asyncio.wait_for(job3, 1)
        self.assertEqual(code3, "no_target")
        self.assertEqual(len(rs.tasks), 1)

    async def test_r2_p1_03_same_revision_pending_cancelled_never_requeues_but_r3_follows(self):
        """R2-P1-03：r2 自动任务运行中关闭再重开追更不得写同版 pending；即使已存在同版 pending，
        主动取消 r2 后重启恢复不得重新入队 r2，但后续真正新版本 r3 仍正常自动追更。"""
        rs = self._setup_receiver()
        card2 = {"title": "剧R2P103", "is_series": True, "file_count": 2}
        m2 = manifest(("1", SHA_A), ("2", SHA_B))
        self.svc.cache(GID)["posts"][PID] = {"post_id": PID, "revision": 2, "card": card2}
        self.svc.load_manifest = mock.AsyncMock(return_value=({"post_id": PID, "revision": 2, "card": card2}, m2))
        self.svc.gstore.save_saved({f"{GID}:{PID}": {
            "saved_revision": 1, "saved_sha1s": [SHA_A], "total_items": 1,
            "drive_id": 7, "parent_id": "100", "target_label": "/追剧", "auto_follow": True,
        }})
        # 触发 r2 自动任务入队并处于运行中
        await self.svc.sync.on_posts_changed(GID, [PID])
        t2_id = self.saved()["follow_task_id"]
        rs.tasks[t2_id]["status"] = "running"

        # 关追更再开追更 → on_posts_changed 看到 r2 正在跑，不得写入同版 pending_revision=2
        self.svc.sync.set_auto_follow(GID, PID, False)
        self.svc.sync.set_auto_follow(GID, PID, True)
        await self.svc.sync.on_posts_changed(GID, [PID])
        self.assertNotIn("pending_revision", self.saved())

        # 防御纵深：即便磁盘上遗留了同版 pending_revision=2，主动取消 r2 后通过 _on_task_done 清掉，
        # 且就算仍残留 pending_revision=2，recover_pending_follows 也绝不重拉已取消的 r2
        self.svc.sync._mark_pending(GID, PID, 2)
        rs.tasks[t2_id]["status"] = "cancelled"
        self.svc.sync._on_task_done(rs.tasks[t2_id], [])
        self.assertNotIn("pending_revision", self.saved())
        self.svc.sync._mark_pending(GID, PID, 2)
        await self.svc.sync.recover_pending_follows()
        self.assertEqual(self.saved()["follow_task_id"], t2_id)             # 未重新创建 r2

        # 真正更新到 r3 新增 C：订阅仍有效，自动追更 r3
        card3 = {"title": "剧R2P103", "is_series": True, "file_count": 3}
        m3 = manifest(("1", SHA_A), ("2", SHA_B), ("3", SHA_C))
        self.svc.cache(GID)["posts"][PID] = {"post_id": PID, "revision": 3, "card": card3}
        self.svc.load_manifest = mock.AsyncMock(return_value=({"post_id": PID, "revision": 3, "card": card3}, m3))
        await self.svc.sync.on_posts_changed(GID, [PID])
        t3_id = self.saved()["follow_task_id"]
        self.assertNotEqual(t3_id, t2_id)
        self.assertEqual(self.saved()["follow_revision"], 3)

    async def test_r2_p1_05_resumed_old_task_preserves_newer_follow_target_directory(self):
        """R2-P1-05：旧任务选 /旧目录 中断后，新任务选 /新目录 开启追更并完成；
        恢复旧任务完成后只合并 SHA1，绝不把追更目标目录改回 /旧目录。"""
        ctx = types.SimpleNamespace(
            list_drives=lambda: [
                {"id": 7, "name": "旧115", "drive_type": "115", "is_active": True},
                {"id": 8, "name": "新115", "drive_type": "115", "is_active": True},
            ],
        )
        rs = rapid_receive.ReceiveService(ctx, self.store, None, lambda: {}, logging.getLogger(LOG))
        rs.groups = self.svc
        self.svc.receiver = rs
        card1 = {"title": "剧Target", "is_series": True, "file_count": 2}
        m1 = manifest(("1", SHA_A), ("2", SHA_B))
        self.svc.cache(GID)["posts"][PID] = {"post_id": PID, "revision": 1, "card": card1}
        self.svc.load_manifest = mock.AsyncMock(return_value=({"post_id": PID, "revision": 1, "card": card1}, m1))

        pub_old = await rs.create_group_task(
            group_id=GID, post_id=PID, drive_id=7, parent_id="100", target_label="/旧目录",
            enable_auto_follow=True,
        )
        pub_new = await rs.create_group_task(
            group_id=GID, post_id=PID, drive_id=8, parent_id="999", target_label="/新目录",
            enable_auto_follow=True,
        )
        # 新任务先完成
        rs.tasks[pub_new["id"]]["status"] = "done"
        self.svc.record_saved(rs.tasks[pub_new["id"]], [item("1", SHA_A, status="success")])
        self.assertEqual((self.saved()["drive_id"], self.saved()["parent_id"], self.saved()["target_label"]),
                         (8, "999", "/新目录"))
        # 旧任务晚到恢复完成：合并 SHA_B，但目标目录保持 /新目录
        rs.tasks[pub_old["id"]]["status"] = "done"
        self.svc.record_saved(rs.tasks[pub_old["id"]], [item("2", SHA_B, status="success")])
        ent = self.saved()
        self.assertEqual(ent["saved_sha1s"], sorted([SHA_A, SHA_B]))
        self.assertEqual((ent["drive_id"], ent["parent_id"], ent["target_label"]), (8, "999", "/新目录"))

        # r2 自动追更写入 /新目录（drive_id=8, parent_id="999"）
        card2 = {"title": "剧Target", "is_series": True, "file_count": 3}
        m2 = manifest(("1", SHA_A), ("2", SHA_B), ("3", SHA_C))
        self.svc.cache(GID)["posts"][PID] = {"post_id": PID, "revision": 2, "card": card2}
        self.svc.load_manifest = mock.AsyncMock(return_value=({"post_id": PID, "revision": 2, "card": card2}, m2))
        await self.svc.sync.on_posts_changed(GID, [PID])
        follow_tid = self.saved()["follow_task_id"]
        self.assertEqual((rs.tasks[follow_tid]["target"]["drive_id"], rs.tasks[follow_tid]["target"]["parent_id"]),
                         (8, "999"))

    async def test_r2_p1_06_cancel_between_worker_dequeue_and_run_task_start(self):
        """R2-P1-06：worker 已领取 queued 任务但 _run_task 尚未进入第一行时调用 cancel()，
        任务必须停在 cancelled，不构建引擎、不落台账、不开追更。"""
        rs = self._setup_receiver()
        card = {"title": "剧QueueCancel", "is_series": True, "file_count": 1}
        m = manifest(("1", SHA_A))
        self.svc.cache(GID)["posts"][PID] = {"post_id": PID, "revision": 1, "card": card}
        self.svc.load_manifest = mock.AsyncMock(return_value=({"post_id": PID, "revision": 1, "card": card}, m))
        engine_built = mock.AsyncMock()
        rs._build_engine = engine_built

        worker = asyncio.create_task(rs._worker())
        try:
            pub = await rs.create_group_task(
                group_id=GID, post_id=PID, drive_id=7, parent_id="100", target_label="/追剧",
                enable_auto_follow=True,
            )
            tid = pub["id"]
            # 让事件循环推进一次：_worker 领取任务并 create_task(_run_task)，此时 _run_task 尚未执行第一行
            await asyncio.sleep(0)
            self.assertEqual(rs._current_id, tid)
            self.assertEqual(rs.tasks[tid]["status"], "running")
            await rs.cancel(tid)
            await asyncio.sleep(0)
            self.assertEqual(rs.tasks[tid]["status"], "cancelled")
            engine_built.assert_not_called()
            self.assertIsNone(self.saved())
        finally:
            worker.cancel()
            await asyncio.gather(worker, return_exceptions=True)

    async def test_r2_p2_real_disk_reload_crash_ghost_invalid_id_and_rejoin_isolation(self):
        """R2-P2-02/03/04 与真实磁盘重启链路：
        1) 真实重新实例化 GroupService + ReceiveService，从磁盘重读 receive_tasks.json 与 group_saved_meta.json 恢复补追；
        2) clear() 写入 meta 后、删 saved 前崩溃残留的幽灵条目被所有读取与追更入口忽略；
        3) 非法 pid / 未知群不写入 group_saved_meta.json；
        4) 退群未 forget 直接重加同群隔离旧台账与旧订阅。"""
        from rapid_common import UserError
        import rapid_group_crypto as gc
        from rapid_group_manage import GroupManager

        rs = self._setup_receiver()
        card1 = {"title": "剧Disk", "is_series": True, "file_count": 1}
        card2 = {"title": "剧Disk", "is_series": True, "file_count": 2}
        m1 = manifest(("1", SHA_A))
        m2 = manifest(("1", SHA_A), ("2", SHA_B))
        self.svc.cache(GID)["posts"][PID] = {"post_id": PID, "revision": 1, "card": card1}
        self.svc.load_manifest = mock.AsyncMock(return_value=({"post_id": PID, "revision": 1, "card": card1}, m1))
        self.svc._save_index()
        self.svc._save_cache(GID)

        # 1) 首存 r1 → 期间 r2 到达 → 追更任务 t2 入队落盘 → 真实重启重建 GroupService & ReceiveService
        pub1 = await rs.create_group_task(
            group_id=GID, post_id=PID, drive_id=7, parent_id="100", target_label="/追剧",
            enable_auto_follow=True,
        )
        self.svc.cache(GID)["posts"][PID] = {"post_id": PID, "revision": 2, "card": card2}
        self.svc._save_cache(GID)
        self.svc.load_manifest = mock.AsyncMock(return_value=({"post_id": PID, "revision": 2, "card": card2}, m2))
        rs.tasks[pub1["id"]]["status"] = "done"
        self.svc.record_saved(rs.tasks[pub1["id"]], [item("1", SHA_A, status="success")])
        await asyncio.gather(*list(self.svc.sync._bg), return_exceptions=True)
        t2_id = self.saved()["follow_task_id"]
        rs._flush()                                                         # 真实落盘 receive_tasks.json

        # 用同一个目录重新构造全新 GroupService + ReceiveService（模拟真实重启）
        ctx2 = types.SimpleNamespace(
            list_drives=lambda: [{"id": 7, "name": "我的115", "drive_type": "115", "is_active": True}],
        )
        svc2 = rapid_groups.GroupService(None, self.store, None, lambda: {}, logging.getLogger(LOG), FakeHub())
        svc2.groups = svc2.gstore.load_index()
        svc2.load_manifest = mock.AsyncMock(return_value=({"post_id": PID, "revision": 2, "card": card2}, m2))
        rs2 = rapid_receive.ReceiveService(ctx2, self.store, None, lambda: {}, logging.getLogger(LOG))
        rs2.groups = svc2
        svc2.receiver = rs2
        await rs2.start()
        try:
            self.assertEqual(rs2.tasks[t2_id]["status"], "interrupted")     # start() 真实从磁盘加载并标为 interrupted
            self.assertGreater(svc2.gstore.load_saved_meta()[f"{GID}:{PID}"]["intent_gen"], 0)
            await svc2.sync.recover_pending_follows()
            t3_id = svc2.gstore.load_saved()[f"{GID}:{PID}"]["follow_task_id"]
            self.assertNotEqual(t3_id, t2_id)
            self.assertEqual([i["id"] for i in rs2._items[t3_id]["items"]], ["2"])
            # 真实执行恢复出的补追任务 t3 并完成最终落账
            class RecoveredEngine:
                auth_failed = False

                async def run(_self):
                    for it in rs2._items[t3_id]["items"]:
                        it["status"] = "success"
                        it["pickcode"] = "pc2"

            rs2._build_engine = mock.AsyncMock(return_value=RecoveredEngine())
            await rs2._run_task(rs2.tasks[t3_id])
            self.assertEqual(rs2.tasks[t3_id]["status"], "done")
            final_saved = svc2.gstore.load_saved()[f"{GID}:{PID}"]
            self.assertEqual(final_saved["saved_revision"], 2)
            self.assertEqual(final_saved["saved_sha1s"], sorted([SHA_A, SHA_B]))
        finally:
            await rs2.close()
            await svc2.close()

        # 2) R2-P2-02 / R3-P2-01：模拟 clear() 写 meta 后、删 saved 前崩溃（meta.clear_gen=1 > entry.clear_gen=0）
        pid_ghost = "P0stGh0st001"
        self.svc.cache(GID)["posts"][pid_ghost] = {"post_id": pid_ghost, "revision": 2, "card": card2}
        self.svc.gstore.save_saved({f"{GID}:{pid_ghost}": {
            "saved_revision": 1, "saved_sha1s": [SHA_A], "total_items": 1,
            "drive_id": 7, "parent_id": "100", "target_label": "/旧", "auto_follow": True,
        }})
        meta = self.svc.gstore.load_saved_meta()
        meta[f"{GID}:{pid_ghost}"] = {"clear_gen": 1, "intent_gen": 2}
        self.svc.gstore.save_saved_meta(meta)
        self.assertIsNone(self.svc.ledger.entry(GID, pid_ghost))
        self.assertEqual(self.svc.ledger.state(GID, pid_ghost), {"saved": False, "status": "unsaved"})
        # R3-P2-01：群级统计 _read_stats 与快照待追 _mark_snapshot_pending 同样忽略幽灵条目
        stats = self.svc._read_stats(GID, self.svc.groups[GID], self.svc.cache(GID))
        self.assertIs(stats["has_update"], False)
        self.svc._mark_snapshot_pending(GID, [pid_ghost])
        self.assertNotIn("pending_revision", self.svc.gstore.load_saved()[f"{GID}:{pid_ghost}"])
        with self.assertRaises(UserError) as cm_ghost:
            self.svc.sync.set_auto_follow(GID, pid_ghost, False)
        self.assertEqual(cm_ghost.exception.status, 409)
        before_tasks = set(rs.tasks)
        await self.svc.sync.recover_pending_follows()
        self.assertEqual(set(rs.tasks), before_tasks)                       # 幽灵条目绝不被恢复追更

        # 3) R2-P2-03 / R3-P2-02：非法 pid、未知群、以及合法格式但 404 不存在的帖子均不遗留元数据；
        #    同时绝不误删已有 clear_gen > 0 的有效清除代次
        meta_before = dict(self.svc.gstore.load_saved_meta())
        with self.assertRaises(UserError):
            await rs.create_group_task(group_id=GID, post_id="bad!pid", drive_id=7, parent_id="0", enable_auto_follow=True)
        with self.assertRaises(UserError):
            await rs.create_group_task(group_id="NoSuchGr0up1", post_id=PID, drive_id=7, parent_id="0", enable_auto_follow=True)
        with self.assertRaises(UserError):
            self.svc.ledger.clear(GID, "bad!pid")
        self.svc.load_manifest = mock.AsyncMock(side_effect=UserError("这个资源已被撤回或删除", 404))
        with self.assertRaises(UserError) as cm_404:
            await rs.create_group_task(group_id=GID, post_id="P0stN0tFnd01", drive_id=7, parent_id="0", enable_auto_follow=True)
        self.assertEqual(cm_404.exception.status, 404)
        self.svc.ledger.clear(GID, "P0stN0tFnd02")
        self.assertEqual(self.svc.gstore.load_saved_meta(), meta_before)
        # 已有 clear_gen > 0 的帖子遇到 404，绝不能误删其 clear_gen 保护
        with self.assertRaises(UserError):
            await rs.create_group_task(group_id=GID, post_id=pid_ghost, drive_id=7, parent_id="0", enable_auto_follow=True)
        self.assertEqual(self.svc.gstore.load_saved_meta()[f"{GID}:{pid_ghost}"]["clear_gen"], 1)

        # 4) R2-P2-04：退群未 forget 直接重加同群，彻底隔离旧台账、旧元数据与旧订阅
        gid_iso = "Gr0upIs0l4t1"
        self.svc.groups[gid_iso] = {
            "group_id": gid_iso, "relay": RELAY, "member_id": "OldM3mb3r777", "member_secret": "old",
            "key_b64u": "EBESExQVFhcYGRobHB0eHw", "role": "member", "status": "left",
            "remote_save_enabled": True, "remote_save_auto_follow": True, "auto_seed": True,
        }
        old_saved = self.svc.gstore.load_saved()
        old_saved[f"{gid_iso}:{PID}"] = {
            "saved_revision": 1, "saved_sha1s": [SHA_A], "drive_id": 7, "parent_id": "100",
            "auto_follow": True, "pending_revision": 2,
        }
        self.svc.gstore.save_saved(old_saved)
        old_meta = self.svc.gstore.load_saved_meta()
        old_meta[f"{gid_iso}:{PID}"] = {"clear_gen": 1, "intent_gen": 3}
        self.svc.gstore.save_saved_meta(old_meta)
        mgr = GroupManager(self.svc)
        mgr._client = mock.AsyncMock(return_value=types.SimpleNamespace(
            join=mock.AsyncMock(return_value={"member_secret": "newsec", "status": "pending"}),
        ))
        invite_url = gc.group_invite_link(RELAY, gid_iso, "InvCode123456789", "EBESExQVFhcYGRobHB0eHw")
        await mgr.join_group(text=invite_url, nickname="新成员")
        self.assertIsNone(self.svc.ledger.entry(gid_iso, PID))
        self.assertNotIn(f"{gid_iso}:{PID}", self.svc.gstore.load_saved_meta())
        self.assertEqual(self.svc.identity_epoch(gid_iso), 1)

    async def test_r3_p1_01_queued_cancel_then_retry_all_three_paths_runs_once(self):
        """R3-P1-01：真实 _worker 下覆盖排队取消再重试的三种路径：
        1) 旧队列项尚未消费即 retry；2) 旧队列项已被 worker 跳过后再 retry；3) 取消（含旧版残留 cancel_requested）重启后再 retry。
        均必须正常进入 running→done 且引擎严格只执行一次。"""
        rs = self._setup_receiver()
        card = {"title": "剧Retry", "is_series": True, "file_count": 1}
        m = manifest(("1", SHA_A))
        self.svc.cache(GID)["posts"][PID] = {"post_id": PID, "revision": 1, "card": card}
        self.svc.load_manifest = mock.AsyncMock(return_value=({"post_id": PID, "revision": 1, "card": card}, m))

        a_started, a_gate = asyncio.Event(), asyncio.Event()
        runs: dict = {}
        done_events: dict = {}

        async def build_engine(task, data):
            tid = task["id"]

            class Eng:
                auth_failed = False

                async def run(_self):
                    runs[tid] = runs.get(tid, 0) + 1
                    if tid == a_id:
                        a_started.set()
                        await a_gate.wait()
                    for it in data["items"]:
                        it["status"] = "success"
                        it["pickcode"] = "pc1"
                    ev = done_events.get(tid)
                    if ev:
                        ev.set()

            return Eng()

        rs._build_engine = build_engine
        worker = asyncio.create_task(rs._worker())
        try:
            # 1) A 正在运行，B 处于 queued → 取消 B → 旧队列项尚未消费直接 retry(B) → 放行 A → B 仅执行一次并 done
            a_id = (await rs.create_group_task(group_id=GID, post_id=PID, drive_id=7, parent_id="100")).get("id")
            b_id = (await rs.create_group_task(group_id=GID, post_id=PID, drive_id=7, parent_id="100", enable_auto_follow=True)).get("id")
            done_events[b_id] = asyncio.Event()
            await asyncio.wait_for(a_started.wait(), 1)
            self.assertEqual(rs.tasks[b_id]["status"], "queued")
            await rs.cancel(b_id)
            self.assertEqual(rs.tasks[b_id]["status"], "cancelled")
            self.assertNotIn("cancel_requested", rs.tasks[b_id])
            await rs.retry(b_id)
            a_gate.set()
            await asyncio.wait_for(done_events[b_id].wait(), 1)
            await asyncio.sleep(0.05)
            self.assertEqual(rs.tasks[b_id]["status"], "done")
            self.assertEqual(runs[b_id], 1)
            self.assertIs(self.saved()["auto_follow"], True)

            # 2) C 入队后立刻取消，等 worker 消费跳过旧队列项后再 retry(C) → 仅执行一次并 done
            c_id = (await rs.create_group_task(group_id=GID, post_id=PID, drive_id=7, parent_id="100")).get("id")
            await rs.cancel(c_id)
            await asyncio.sleep(0.05)
            self.assertEqual(rs.tasks[c_id]["status"], "cancelled")
            self.assertEqual(runs.get(c_id, 0), 0)
            done_events[c_id] = asyncio.Event()
            await rs.retry(c_id)
            await asyncio.wait_for(done_events[c_id].wait(), 1)
            await asyncio.sleep(0.05)
            self.assertEqual(rs.tasks[c_id]["status"], "done")
            self.assertEqual(runs[c_id], 1)

            # 3) 模拟旧版本在磁盘遗留 cancel_requested=True 的已取消任务，真实落盘并校验磁盘内容，重启加载后 retry 正常执行一次
            d_id = (await rs.create_group_task(group_id=GID, post_id=PID, drive_id=7, parent_id="100")).get("id")
            await rs.cancel(d_id)
            await asyncio.sleep(0.05)
            rs.tasks[d_id]["cancel_requested"] = True
            rs._index_dirty = True
            rs._flush()
            disk_tasks = {t["id"]: t for t in self.store.read(rapid_receive.INDEX_FILE, {}).get("tasks", [])}
            self.assertIs(disk_tasks[d_id].get("cancel_requested"), True)
        finally:
            worker.cancel()
            await asyncio.gather(worker, return_exceptions=True)

        rs2 = rapid_receive.ReceiveService(rs.ctx, self.store, None, lambda: {}, logging.getLogger(LOG))
        rs2.groups = self.svc
        d_done = asyncio.Event()
        d_runs = [0]

        async def build_engine2(task, data):
            class Eng2:
                auth_failed = False

                async def run(_self):
                    d_runs[0] += 1
                    for it in data["items"]:
                        it["status"] = "success"
                    d_done.set()

            return Eng2()

        rs2._build_engine = build_engine2
        await rs2.start()
        try:
            self.assertNotIn("cancel_requested", rs2.tasks[d_id])
            await rs2.retry(d_id)
            await asyncio.wait_for(d_done.wait(), 1)
            await asyncio.sleep(0.05)
            self.assertEqual(rs2.tasks[d_id]["status"], "done")
            self.assertEqual(d_runs[0], 1)
        finally:
            await rs2.close()

    async def test_r3_p1_02_real_put_route_while_partial_save_running_never_saves_skipped_c(self):
        """R3-P1-02：r1 已存 A（追更关）→ r2 新增 B、C → 手动部分保存只选 B+勾追更正在运行 →
        期间真实 PUT /auto-follow 开启追更（立刻调 on_posts_changed）不得抢先入队含 C 的自动任务；
        B 完成后 C 记入 skipped_sha1s 永不补存，后续 r3 仅追 D；若手动任务 0 成功失败，才补追 r2。"""
        rs = self._setup_receiver()
        sha_d = "f" * 40
        card2 = {"title": "剧R3P102", "is_series": True, "file_count": 3}
        m2 = manifest(("1", SHA_A), ("2", SHA_B), ("3", SHA_C))
        self.svc.cache(GID)["posts"][PID] = {"post_id": PID, "revision": 2, "card": card2}
        self.svc.load_manifest = mock.AsyncMock(return_value=({"post_id": PID, "revision": 2, "card": card2}, m2))
        self.svc.gstore.save_saved({f"{GID}:{PID}": {
            "saved_revision": 1, "saved_sha1s": [SHA_A], "total_items": 1,
            "drive_id": 7, "parent_id": "100", "target_label": "/追剧", "auto_follow": False,
        }})

        # 1) 用户只勾选 B + 勾选追更，任务正处于 running 状态
        pub_b = await rs.create_group_task(
            group_id=GID, post_id=PID, drive_id=7, parent_id="100", target_label="/追剧",
            selected_item_ids=["2"], enable_auto_follow=True,
        )
        t_b = rs.tasks[pub_b["id"]]
        t_b["status"] = "running"

        # 2) 走真实 PUT /auto-follow 路径：set_auto_follow(True) 后立即触发 on_posts_changed()
        self.svc.sync.set_auto_follow(GID, PID, True)
        await self.svc.sync.on_posts_changed(GID, [PID])
        # 手动部分保存仍在运行：延后自动追更，绝不提前创建包含 C 的自动任务
        self.assertEqual(list(rs.tasks), [pub_b["id"]])
        self.assertEqual(self.saved().get("pending_revision"), 2)

        # 3) 手动任务 B 成功落账 → saved={A,B}、skipped={C}、saved_revision=2，不会再拉起包含 C 的 r2 补追
        t_b["status"] = "done"
        self.svc.record_saved(t_b, [item("2", SHA_B, status="success")])
        await asyncio.gather(*list(self.svc.sync._bg), return_exceptions=True)
        self.assertEqual(list(rs.tasks), [pub_b["id"]])
        self.assertEqual(self.saved()["skipped_sha1s"], [SHA_C])
        self.assertNotIn("pending_revision", self.saved())

        # 4) r3 新增 D → 自动追更只选 ["4"]，绝不包含被跳过的 C
        card3 = {"title": "剧R3P102", "is_series": True, "file_count": 4}
        m3 = manifest(("1", SHA_A), ("2", SHA_B), ("3", SHA_C), ("4", sha_d))
        self.svc.cache(GID)["posts"][PID] = {"post_id": PID, "revision": 3, "card": card3}
        self.svc.load_manifest = mock.AsyncMock(return_value=({"post_id": PID, "revision": 3, "card": card3}, m3))
        await self.svc.sync.on_posts_changed(GID, [PID])
        f_tid = self.saved()["follow_task_id"]
        self.assertEqual([i["id"] for i in rs._items[f_tid]["items"]], ["4"])

        # 5) 对照：若手动部分保存 0 成功失败，跳过名单未提交，先前 PUT 开启的追更随后自动补追 r2
        pid_f = "P0stF41lP4rt"
        self.svc.cache(GID)["posts"][pid_f] = {"post_id": pid_f, "revision": 2, "card": card2}
        self.svc.load_manifest = mock.AsyncMock(return_value=({"post_id": pid_f, "revision": 2, "card": card2}, m2))
        self.svc.gstore.save_saved({f"{GID}:{pid_f}": {
            "saved_revision": 1, "saved_sha1s": [SHA_A], "total_items": 1,
            "drive_id": 7, "parent_id": "100", "target_label": "/追剧", "auto_follow": False,
        }})
        pub_fail = await rs.create_group_task(
            group_id=GID, post_id=pid_f, drive_id=7, parent_id="100", target_label="/追剧",
            selected_item_ids=["2"], enable_auto_follow=True,
        )
        t_fail = rs.tasks[pub_fail["id"]]
        t_fail["status"] = "running"
        self.svc.sync.set_auto_follow(GID, pid_f, True)
        await self.svc.sync.on_posts_changed(GID, [pid_f])
        t_fail["status"] = "done"
        self.svc.record_saved(t_fail, [item("2", SHA_B, status="failed")])
        await asyncio.gather(*list(self.svc.sync._bg), return_exceptions=True)
        ent_f = self.svc.gstore.load_saved()[f"{GID}:{pid_f}"]
        self.assertNotIn("skipped_sha1s", ent_f)
        self.assertIn("follow_task_id", ent_f)
        self.assertEqual([i["id"] for i in rs._items[ent_f["follow_task_id"]]["items"]], ["2", "3"])

    async def test_r3_p1_03_cancelled_r2_not_requeued_on_relay_full_reset_then_r3_follows(self):
        """R3-P1-03 / R4-P1-01 / R4-P2-01：通过真实 cancel()（排队态 & 协程首步前态）取消 r2 自动追更后：
        1) 立即持久化 cancelled_follow_revision=2；删除历史任务后 Relay 全量 reset 并等待所有后台复检结束，绝不重建 r2；
        2) 真正新增 r3 正常追更；
        3) 取消 r2 后保留历史记录并显式关闭再重开追更（set_auto_follow(True)），与删除历史记录一样立即解除阻挡并追更 r2。"""
        import rapid_group_crypto as gc
        rs = self._setup_receiver()
        card2 = {
            "v": 1, "title": "剧Reset", "description": "", "tags": [],
            "file_count": 2, "total_size": 200, "is_series": True,
            "change_summary": "", "created_at": 1000, "updated_at": 1000,
        }
        m2 = manifest(("1", SHA_A), ("2", SHA_B))
        self.svc.cache(GID)["posts"][PID] = {"post_id": PID, "revision": 2, "card": card2}
        self.svc.load_manifest = mock.AsyncMock(return_value=({"post_id": PID, "revision": 2, "card": card2}, m2))
        self.svc.gstore.save_saved({f"{GID}:{PID}": {
            "saved_revision": 1, "saved_sha1s": [SHA_A], "total_items": 1,
            "drive_id": 7, "parent_id": "100", "target_label": "/追剧", "auto_follow": True,
        }})

        # 1) r2 自动追更入队（queued）→ 走真实 rs.cancel(t2_id)（不手动调 _on_task_done）→ 持久化 cancelled_follow_revision=2
        await self.svc.sync.on_posts_changed(GID, [PID])
        t2_id = self.saved()["follow_task_id"]
        self.assertEqual(rs.tasks[t2_id]["status"], "queued")
        await rs.cancel(t2_id)
        self.assertEqual(rs.tasks[t2_id]["status"], "cancelled")
        self.assertEqual(self.saved()["cancelled_follow_revision"], 2)
        rs.delete(t2_id)
        while not rs._queue.empty():
            rs._queue.get_nowait()
        rs._enqueued.clear()
        self.assertEqual(rs.tasks, {})

        # 2) 模拟 Relay 全量 reset 返回相同 r2 快照 → sync_posts 清空并解密写入 r2、异步派发 on_posts_changed → 等全部后台任务结束后仍无任务
        keys = self.svc.keys(GID)
        enc_key, _ = keys.post_keys(GID, PID)
        enc_card2 = gc.seal("card", enc_key, gc.aad_card(GID, PID, "Memb3rMid567", 2), card2)
        fake_client = types.SimpleNamespace(
            list_posts=mock.AsyncMock(return_value={
                "reset": True, "next_since_ver": 10, "has_more": False, "next_cursor": "",
                "posts": [{
                    "post_id": PID, "seq": 1, "revision": 2, "change_ver": 10,
                    "author_member_id": "Memb3rMid567", "encrypted_card": enc_card2,
                    "online_seeders": 1, "invalid_reports": 0, "updated_at": 1000,
                }],
            })
        )
        self.svc.client = mock.AsyncMock(return_value=fake_client)
        changed = await self.svc.sync_posts(GID)
        self.assertEqual(changed, [PID])                                    # 确认 r2 卡片真正解密生效并进入 changed
        self.assertEqual(self.svc.known_revision(GID, PID), 2)
        await self.settle()
        await asyncio.gather(*list(self.svc.sync._bg), return_exceptions=True)
        self.assertEqual(rs.tasks, {})                                      # reset 后台复检跑完仍绝不重建 r2
        self.svc._mark_snapshot_pending(GID, [PID])
        self.assertNotIn("pending_revision", self.saved())

        # 3) R4-P2-01：r2 再次通过显式重开追更入队 → 在 worker 领取后、协程首步前用真实 cancel() 取消且保留历史记录 →
        #    显式关闭再重开追更，即使保留了旧取消历史也必须正常重拉 r2
        self.svc.sync.set_auto_follow(GID, PID, False)
        self.svc.sync.set_auto_follow(GID, PID, True)
        await self.svc.sync.on_posts_changed(GID, [PID])
        t2b_id = self.saved()["follow_task_id"]
        rs._build_engine = mock.AsyncMock()
        worker = asyncio.create_task(rs._worker())
        try:
            await asyncio.sleep(0)
            self.assertEqual(rs._current_id, t2b_id)
            self.assertEqual(rs.tasks[t2b_id]["status"], "running")
            await rs.cancel(t2b_id)
            await asyncio.sleep(0)
            self.assertEqual(rs.tasks[t2b_id]["status"], "cancelled")
            self.assertEqual(self.saved()["cancelled_follow_revision"], 2)
            rs._build_engine.assert_not_called()
        finally:
            worker.cancel()
            await asyncio.gather(worker, return_exceptions=True)
        # 保留 t2b_id 历史记录，用户显式关闭再开启追更 → 必须解除阻挡并建新追更任务（同时删掉旧 t2b_id）
        self.svc.sync.set_auto_follow(GID, PID, False)
        self.svc.sync.set_auto_follow(GID, PID, True)
        await self.svc.sync.on_posts_changed(GID, [PID])
        t2c_id = self.saved()["follow_task_id"]
        self.assertNotEqual(t2c_id, t2b_id)
        self.assertNotIn(t2b_id, rs.tasks)
        await rs.cancel(t2c_id)

        # 4) 真正新增 r3（含 C）→ 正常自动追更 r3
        card3 = {"title": "剧Reset", "is_series": True, "file_count": 3, "total_size": 300}
        m3 = manifest(("1", SHA_A), ("2", SHA_B), ("3", SHA_C))
        self.svc.cache(GID)["posts"][PID] = {"post_id": PID, "revision": 3, "card": card3}
        self.svc.load_manifest = mock.AsyncMock(return_value=({"post_id": PID, "revision": 3, "card": card3}, m3))
        await self.svc.sync.on_posts_changed(GID, [PID])
        self.assertEqual(self.saved()["follow_revision"], 3)

    async def test_r4_p1_02_partial_save_inflight_and_restart_interrupted_blocks_premature_follow(self):
        """R4-P1-02：覆盖手动部分保存的两个空窗：
        A) 手动请求正在等待 load_manifest()（尚未注册任务），并发 PUT 开启追更不得抢先补存 C；若手动创建失败则立即恢复补追；
        B) 手动部分保存任务重启后变为 interrupted，recover_pending_follows() 仍延后不补存 C；恢复完成保留跳过，删除放弃则解除阻塞。"""
        rs = self._setup_receiver()
        card2 = {"title": "剧R4P102", "is_series": True, "file_count": 3}
        m2 = manifest(("1", SHA_A), ("2", SHA_B), ("3", SHA_C))
        self.svc.cache(GID)["posts"][PID] = {"post_id": PID, "revision": 2, "card": card2}
        self.svc._save_index()
        self.svc._save_cache(GID)
        self.svc.gstore.save_saved({f"{GID}:{PID}": {
            "saved_revision": 1, "saved_sha1s": [SHA_A], "total_items": 1,
            "drive_id": 7, "parent_id": "100", "target_label": "/追剧", "auto_follow": False,
        }})

        # 空窗 A：手动部分保存正在等待 load_manifest()，并发 PUT 触发 on_posts_changed → 延后不建含 C 的自动任务
        entered, gate = asyncio.Event(), asyncio.Event()
        calls = [0]

        async def _slow_load(gid, pid):
            calls[0] += 1
            if calls[0] == 1:
                entered.set()
                await gate.wait()
            return ({"post_id": pid, "revision": 2, "card": card2}, m2)

        self.svc.load_manifest = _slow_load
        req_b = asyncio.create_task(rs.create_group_task(
            group_id=GID, post_id=PID, drive_id=7, parent_id="100", target_label="/追剧",
            selected_item_ids=["2"], enable_auto_follow=True,
        ))
        await asyncio.wait_for(entered.wait(), 1)
        self.svc.sync.set_auto_follow(GID, PID, True)
        await self.svc.sync.on_posts_changed(GID, [PID])
        self.assertEqual(rs.tasks, {})                                      # 等待清单期间绝不抢先建自动任务
        self.assertEqual(self.saved()["pending_revision"], 2)
        gate.set()
        pub_b = await asyncio.wait_for(req_b, 1)
        b_tid = pub_b["id"]

        # 空窗 B：此时重启（手动部分保存 b_tid 落盘并经 ReceiveService.start() 转为 interrupted）→
        # recover_pending_follows() 绝不抢先保存被跳过的 C
        rs._flush()
        svc2 = rapid_groups.GroupService(None, self.store, None, lambda: {}, logging.getLogger(LOG), FakeHub())
        svc2.groups = svc2.gstore.load_index()
        svc2.load_manifest = mock.AsyncMock(return_value=({"post_id": PID, "revision": 2, "card": card2}, m2))
        rs2 = rapid_receive.ReceiveService(rs.ctx, self.store, None, lambda: {}, logging.getLogger(LOG))
        rs2.groups = svc2
        svc2.receiver = rs2
        await rs2.start()
        try:
            self.assertEqual(rs2.tasks[b_tid]["status"], "interrupted")
            await svc2.sync.recover_pending_follows()
            self.assertEqual(list(rs2.tasks), [b_tid])                      # 未抢先建含 C 的恢复追更任务
            # 若用户删除放弃中断的 b_tid：解除阻塞，schedule_pending_if_idle 立即恢复补追 r2
            rs2.delete(b_tid)
            await asyncio.gather(*list(svc2.sync._bg), return_exceptions=True)
            self.assertEqual(len(rs2.tasks), 1)
            f_tid = next(iter(rs2.tasks))
            self.assertEqual([i["id"] for i in rs2._items[f_tid]["items"]], ["2", "3"])
        finally:
            await rs2.close()
            await svc2.close()

        # 空窗 A 失败分支：等待清单的手动请求最终 409 失败，自动触发 schedule_pending_if_idle 恢复补追
        pid_fail = "P0stInfF41l1"
        self.svc.cache(GID)["posts"][pid_fail] = {"post_id": pid_fail, "revision": 2, "card": card2}
        self.svc.gstore.save_saved({f"{GID}:{pid_fail}": {
            "saved_revision": 1, "saved_sha1s": [SHA_A], "total_items": 1,
            "drive_id": 7, "parent_id": "100", "target_label": "/追剧", "auto_follow": False,
        }})
        rs.tasks.clear()
        ent_f, gate_f = asyncio.Event(), asyncio.Event()
        calls_f = [0]

        async def _slow_fail(gid, pid):
            calls_f[0] += 1
            if calls_f[0] == 1:
                ent_f.set()
                await gate_f.wait()
            return ({"post_id": pid, "revision": 2, "card": card2}, m2)

        self.svc.load_manifest = _slow_fail
        req_f = asyncio.create_task(rs.create_group_task(
            group_id=GID, post_id=pid_fail, drive_id=7, parent_id="100", target_label="/追剧",
            selected_item_ids=["999"], enable_auto_follow=True,             # 空选将失败
        ))
        await asyncio.wait_for(ent_f.wait(), 1)
        self.svc.sync.set_auto_follow(GID, pid_fail, True)
        await self.svc.sync.on_posts_changed(GID, [pid_fail])
        self.assertEqual(rs.tasks, {})
        gate_f.set()
        from rapid_common import UserError
        with self.assertRaises(UserError):
            await asyncio.wait_for(req_f, 1)
        await asyncio.gather(*list(self.svc.sync._bg), return_exceptions=True)
        self.assertEqual(len(rs.tasks), 1)                                  # 手动请求失败后延后的补追立刻恢复

    async def test_r4_p1_03_and_r4_p2_02_concurrent_release_keeps_gen_and_unknown_post_clear(self):
        """R4-P1-03：三并发请求 A(等清单, gen=1) / B(空选失败, gen=2) / C(后发先落账, gen=3)，
        B 失败回收绝不删除仍有 A 在途的元数据，C 拿到更高 gen=3，A 晚到完成绝不覆盖 C 的追更/目录/跳过状态；
        R4-P2-02：本地尚未知帖子（known_revision=0）远程 /save 等待 sync_posts 期间执行 clear()，必须递增代次并拦截旧远程请求。"""
        from rapid_common import UserError
        ctx = types.SimpleNamespace(
            list_drives=lambda: [
                {"id": 7, "name": "旧115", "drive_type": "115", "is_active": True},
                {"id": 8, "name": "新115", "drive_type": "115", "is_active": True},
            ],
        )
        rs = rapid_receive.ReceiveService(ctx, self.store, None, lambda: {}, logging.getLogger(LOG))
        rs.groups = self.svc
        self.svc.receiver = rs
        card = {"title": "剧3Req", "is_series": True, "file_count": 2}
        m = manifest(("1", SHA_A), ("2", SHA_B))
        self.svc.cache(GID)["posts"][PID] = {"post_id": PID, "revision": 1, "card": card}

        a_entered, a_gate = asyncio.Event(), asyncio.Event()
        load_n = [0]

        async def _load(gid, pid):
            load_n[0] += 1
            if load_n[0] == 1:
                a_entered.set()
                await a_gate.wait()
            return ({"post_id": pid, "revision": 1, "card": card}, m)

        self.svc.load_manifest = _load
        # T1：请求 A（开追更、/旧、部分跳过 B）拿到 gen=1 并卡在 load_manifest
        req_a = asyncio.create_task(rs.create_group_task(
            group_id=GID, post_id=PID, drive_id=7, parent_id="100", target_label="/旧",
            selected_item_ids=["1"], enable_auto_follow=True,
        ))
        await asyncio.wait_for(a_entered.wait(), 1)
        # T2：同帖请求 B（空选失败）拿到 gen=2 后失败 → 因 A 仍在途，绝不回收删除元数据
        with self.assertRaises(UserError):
            await rs.create_group_task(
                group_id=GID, post_id=PID, drive_id=7, parent_id="100", target_label="/空",
                selected_item_ids=["999"], enable_auto_follow=True,
            )
        self.assertEqual(self.svc.gstore.load_saved_meta()[f"{GID}:{PID}"]["intent_gen"], 2)
        # T4：请求 C（关追更、/新、全选）拿到严格更大的 gen=3 并先完成落账
        pub_c = await rs.create_group_task(
            group_id=GID, post_id=PID, drive_id=8, parent_id="999", target_label="/新",
            enable_auto_follow=False,
        )
        self.assertEqual(rs.tasks[pub_c["id"]]["source"]["auto_follow_gen"], 3)
        rs.tasks[pub_c["id"]]["status"] = "done"
        self.svc.record_saved(rs.tasks[pub_c["id"]], [item("1", SHA_A, status="success")])
        # T6：放行最早的 A（gen=1）并完成 → 绝不能覆盖 C 的关闭状态、新目录或写入旧跳过名单
        a_gate.set()
        pub_a = await asyncio.wait_for(req_a, 1)
        self.assertEqual(rs.tasks[pub_a["id"]]["source"]["auto_follow_gen"], 1)
        rs.tasks[pub_a["id"]]["status"] = "done"
        self.svc.record_saved(rs.tasks[pub_a["id"]], [item("1", SHA_A, status="success")])
        ent = self.saved()
        self.assertIs(ent["auto_follow"], False)
        self.assertIs(ent["auto_follow_disabled"], True)
        self.assertEqual((ent["drive_id"], ent["parent_id"], ent["target_label"]), (8, "999", "/新"))
        self.assertNotIn("skipped_sha1s", ent)

        # R4-P2-02：本地尚未知帖子（known_revision=0）时，远程 /save 等待 sync_posts 期间执行 clear() 必须递增代次拦截旧远程请求
        pid_unk = "P0stUnkn0wn1"
        self.svc.groups[GID].update(
            remote_save_enabled=True, remote_save_auto_follow=True,
            default_drive_id=7, default_parent_id="200", default_target_label="/默认",
        )
        sync_entered, sync_gate = asyncio.Event(), asyncio.Event()

        async def _slow_sync(gid):
            sync_entered.set()
            await sync_gate.wait()
            self.svc.cache(gid)["posts"][pid_unk] = {"post_id": pid_unk, "revision": 1, "card": card}
            return [pid_unk]

        self.svc.sync_posts = _slow_sync
        self.svc.load_manifest = mock.AsyncMock(return_value=({"post_id": pid_unk, "revision": 1, "card": card}, m))
        rem_job = asyncio.create_task(self.svc.ledger.remote_save(GID, pid_unk, {}))
        await asyncio.wait_for(sync_entered.wait(), 1)
        self.svc.ledger.clear(GID, pid_unk)
        self.assertEqual(self.svc.ledger.clear_gen(GID, pid_unk), 1)
        sync_gate.set()
        code, msg = await asyncio.wait_for(rem_job, 1)
        self.assertEqual(code, "error")
        self.assertIn("清除", msg)

    async def test_r5_p1_01_superseded_recoverable_partial_save_does_not_block_follow(self):
        """R5-P1-01：旧部分保存任务进入 interrupted / auth_expired 后，用户新发起全选保存并成功，
        保留旧任务历史不删除也不重试，后续 r2 新增 C 必须立即触发自动追更且仅保存 C。"""
        ctx = types.SimpleNamespace(
            list_drives=lambda: [{"id": 7, "name": "主115", "drive_type": "115", "is_active": True}],
        )
        for stale_status in ("interrupted", "auth_expired"):
            with self.subTest(stale_status=stale_status):
                pid = f"P0stR5P1{stale_status[:4]}"
                rs = rapid_receive.ReceiveService(ctx, self.store, None, lambda: {}, logging.getLogger(LOG))
                rs.groups = self.svc
                self.svc.receiver = rs
                card1 = {"title": "剧R5", "is_series": True, "file_count": 2}
                card2 = {"title": "剧R5", "is_series": True, "file_count": 3}
                m1 = manifest(("1", SHA_A), ("2", SHA_B))
                m2 = manifest(("1", SHA_A), ("2", SHA_B), ("3", SHA_C))
                self.svc.cache(GID)["posts"][pid] = {"post_id": pid, "revision": 1, "card": card1}
                self.svc.load_manifest = mock.AsyncMock(return_value=({"post_id": pid, "revision": 1, "card": card1}, m1))
                # T1-T2：旧部分保存任务 X（只选 A，跳过 B，selection_gen=1）进入 interrupted / auth_expired
                pub_x = await rs.create_group_task(
                    group_id=GID, post_id=pid, drive_id=7, parent_id="100", target_label="/追剧",
                    selected_item_ids=["1"], enable_auto_follow=True,
                )
                x_tid = pub_x["id"]
                rs.tasks[x_tid]["status"] = stale_status
                self.assertTrue(self.svc.sync.is_blocking_recoverable_manual_save(rs.tasks[x_tid]))
                # T3-T4：新全选保存任务 Y（selection_gen=2）成功保存 A、B 并开启追更，保留 X 历史不动
                pub_y = await rs.create_group_task(
                    group_id=GID, post_id=pid, drive_id=7, parent_id="100", target_label="/追剧",
                    enable_auto_follow=True,
                )
                y_tid = pub_y["id"]
                rs.tasks[y_tid]["status"] = "done"
                self.svc.record_saved(rs.tasks[y_tid], [
                    item("1", SHA_A, status="success"),
                    item("2", SHA_B, status="success"),
                ])
                self.assertIn(x_tid, rs.tasks)
                self.assertEqual(rs.tasks[x_tid]["status"], stale_status)
                self.assertFalse(self.svc.sync.is_blocking_recoverable_manual_save(rs.tasks[x_tid]))
                # T5：r2 新增 C → 立即创建自动追更任务，仅包含 C，无需删除或继续旧任务 X
                self.svc.cache(GID)["posts"][pid] = {"post_id": pid, "revision": 2, "card": card2}
                self.svc.load_manifest = mock.AsyncMock(return_value=({"post_id": pid, "revision": 2, "card": card2}, m2))
                await self.svc.sync.on_posts_changed(GID, [pid])
                follow_tasks = [t for t in rs.tasks.values() if t.get("auto_follow")]
                self.assertEqual(len(follow_tasks), 1)
                ft = follow_tasks[0]
                self.assertEqual([i["id"] for i in rs._items[ft["id"]]["items"]], ["3"])

    async def test_r5_p1_02_prune_protects_live_recoverable_partial_save_and_prunes_once_superseded(self):
        """R5-P1-02：历史池超过 MAX_TASKS 上限时，仍承担跳过保护的 interrupted 手动部分保存任务不得被 _prune() 淘汰，
        重启恢复与新版本同步均继续保护未选文件；一旦被新全选保存覆盖，即可随下一次淘汰正常清理。"""
        ctx = types.SimpleNamespace(
            list_drives=lambda: [{"id": 7, "name": "主115", "drive_type": "115", "is_active": True}],
        )
        rs = rapid_receive.ReceiveService(ctx, self.store, None, lambda: {}, logging.getLogger(LOG))
        rs.groups = self.svc
        self.svc.receiver = rs
        card2 = {"title": "剧Prune", "is_series": True, "file_count": 3}
        card3 = {"title": "剧Prune", "is_series": True, "file_count": 4}
        m2 = manifest(("1", SHA_A), ("2", SHA_B), ("3", SHA_C))
        m3 = manifest(("1", SHA_A), ("2", SHA_B), ("3", SHA_C), ("4", SHA_B2))
        self.svc.cache(GID)["posts"][PID] = {"post_id": PID, "revision": 2, "card": card2}
        self.svc.gstore.save_saved({f"{GID}:{PID}": {
            "saved_revision": 1, "saved_sha1s": [SHA_A], "total_items": 1,
            "drive_id": 7, "parent_id": "100", "target_label": "/追剧", "auto_follow": False,
        }})
        self.svc.load_manifest = mock.AsyncMock(return_value=({"post_id": PID, "revision": 2, "card": card2}, m2))
        # 创建手动部分保存 X（只选 B，跳过 C），并发开启追更登记 pending_revision=2，随后 X 中断
        pub_x = await rs.create_group_task(
            group_id=GID, post_id=PID, drive_id=7, parent_id="100", target_label="/追剧",
            selected_item_ids=["2"], enable_auto_follow=True,
        )
        x_tid = pub_x["id"]
        rs.tasks[x_tid]["created_at"] = 100
        self.svc.sync.set_auto_follow(GID, PID, True)
        await self.svc.sync.on_posts_changed(GID, [PID])
        self.assertEqual(self.saved()["pending_revision"], 2)
        rs.tasks[x_tid]["status"] = "interrupted"
        self.assertTrue(self.svc.sync.is_blocking_recoverable_manual_save(rs.tasks[x_tid]))

        # 连续创建超过 MAX_TASKS 上限的普通已结束手动任务（created_at 全部晚于 X）
        other_pid = "P0stOth3r001"
        other_card = {"title": "普通资源", "is_series": False, "file_count": 1}
        other_m = manifest(("1", SHA_A))
        self.svc.cache(GID)["posts"][other_pid] = {"post_id": other_pid, "revision": 1, "card": other_card}
        self.svc.load_manifest = mock.AsyncMock(return_value=({"post_id": other_pid, "revision": 1, "card": other_card}, other_m))
        for idx in range(rapid_receive.MAX_TASKS + 5):
            pub_o = await rs.create_group_task(
                group_id=GID, post_id=other_pid, drive_id=7, parent_id="100", target_label="/其他",
            )
            rs.tasks[pub_o["id"]]["status"] = "done"
            rs.tasks[pub_o["id"]]["created_at"] = 200 + idx
        # X 必须仍保留在历史池中（不被 _prune 淘汰），普通历史池总数未无限膨胀
        self.assertIn(x_tid, rs.tasks)
        self.assertLessEqual(len([t for t in rs.tasks.values() if not t.get("auto_follow")]), rapid_receive.MAX_TASKS)
        # 恢复与新版本同步都不得绕过 X 自动保存 C
        self.svc.load_manifest = mock.AsyncMock(return_value=({"post_id": PID, "revision": 2, "card": card2}, m2))
        await self.svc.sync.recover_pending_follows()
        self.assertEqual([t for t in rs.tasks.values() if t.get("auto_follow")], [])
        self.svc.cache(GID)["posts"][PID] = {"post_id": PID, "revision": 3, "card": card3}
        self.svc.load_manifest = mock.AsyncMock(return_value=({"post_id": PID, "revision": 3, "card": card3}, m3))
        await self.svc.sync.on_posts_changed(GID, [PID])
        self.assertEqual([t for t in rs.tasks.values() if t.get("auto_follow")], [])

        # 一旦新全选保存成功覆盖 X 的选择代次，X 失去保护并在下一次建任务触发 _prune() 时被正常淘汰
        self.svc.load_manifest = mock.AsyncMock(return_value=({"post_id": PID, "revision": 2, "card": card2}, m2))
        pub_y = await rs.create_group_task(
            group_id=GID, post_id=PID, drive_id=7, parent_id="100", target_label="/追剧",
            enable_auto_follow=True,
        )
        rs.tasks[pub_y["id"]]["status"] = "done"
        rs.tasks[pub_y["id"]]["created_at"] = 1000
        self.svc.record_saved(rs.tasks[pub_y["id"]], [
            item("1", SHA_A, status="success"),
            item("2", SHA_B, status="success"),
            item("3", SHA_C, status="success"),
        ])
        self.assertFalse(self.svc.sync.is_blocking_recoverable_manual_save(rs.tasks[x_tid]))
        self.svc.load_manifest = mock.AsyncMock(return_value=({"post_id": other_pid, "revision": 1, "card": other_card}, other_m))
        await rs.create_group_task(
            group_id=GID, post_id=other_pid, drive_id=7, parent_id="100", target_label="/其他",
        )
        self.assertNotIn(x_tid, rs.tasks)

    async def test_r5_p2_01_all_failed_reverse_order_releases_saved_meta(self):
        """R5-P2-01：多同帖在途请求全部失败（含高代次先失败、低代次最后退出，以及远程秒存最后 404 退出）时，
        最后一个在途请求退出后安全回收孤立 saved_meta，同时保持期间代次保护不松动。"""
        from rapid_common import UserError
        ctx = types.SimpleNamespace(
            list_drives=lambda: [{"id": 7, "name": "主115", "drive_type": "115", "is_active": True}],
        )
        rs = rapid_receive.ReceiveService(ctx, self.store, None, lambda: {}, logging.getLogger(LOG))
        rs.groups = self.svc
        self.svc.receiver = rs
        pid_rev = "P0stR5Rev001"
        a_entered, a_gate = asyncio.Event(), asyncio.Event()
        calls = [0]

        async def _load_404(gid, pid):
            calls[0] += 1
            if calls[0] == 1:
                a_entered.set()
                await a_gate.wait()
            raise UserError("资源不存在或已撤回", 404)

        self.svc.load_manifest = _load_404
        # A(gen=1) 先进入等待，B(gen=2) 先 404 失败（因 A 仍在途，meta=2 保留），最后 A 404 失败 → meta 安全清空
        req_a = asyncio.create_task(rs.create_group_task(
            group_id=GID, post_id=pid_rev, drive_id=7, parent_id="100", target_label="/剧",
            enable_auto_follow=True,
        ))
        await asyncio.wait_for(a_entered.wait(), 1)
        with self.assertRaises(UserError):
            await rs.create_group_task(
                group_id=GID, post_id=pid_rev, drive_id=7, parent_id="100", target_label="/剧",
                enable_auto_follow=True,
            )
        self.assertEqual(self.svc.gstore.load_saved_meta()[f"{GID}:{pid_rev}"]["intent_gen"], 2)
        a_gate.set()
        with self.assertRaises(UserError):
            await asyncio.wait_for(req_a, 1)
        self.assertNotIn(f"{GID}:{pid_rev}", self.svc.gstore.load_saved_meta())

        # 远程 /save 在途等待期间手动创建先 404 失败，随后远程 /save 也 404 退出 → 同样不遗留孤立 meta
        pid_rem = "P0stR5Rem001"
        self.svc.groups[GID].update(
            remote_save_enabled=True, remote_save_auto_follow=True,
            default_drive_id=7, default_parent_id="200", default_target_label="/默认",
        )
        self.svc.cache(GID)["posts"][pid_rem] = {"post_id": pid_rem, "revision": 1, "card": {"title": "无", "is_series": True}}
        r_entered, r_gate = asyncio.Event(), asyncio.Event()
        rcalls = [0]

        async def _load_rem_404(gid, pid):
            rcalls[0] += 1
            if rcalls[0] == 1:
                r_entered.set()
                await r_gate.wait()
            raise UserError("资源不存在或已撤回", 404)

        self.svc.load_manifest = _load_rem_404
        rem_job = asyncio.create_task(self.svc.ledger.remote_save(GID, pid_rem, {}))
        await asyncio.wait_for(r_entered.wait(), 1)
        with self.assertRaises(UserError):
            await rs.create_group_task(
                group_id=GID, post_id=pid_rem, drive_id=7, parent_id="100", target_label="/剧",
                enable_auto_follow=True,
            )
        self.assertIn(f"{GID}:{pid_rem}", self.svc.gstore.load_saved_meta())
        r_gate.set()
        code, _ = await asyncio.wait_for(rem_job, 1)
        self.assertEqual(code, "post_not_found")
        self.assertNotIn(f"{GID}:{pid_rem}", self.svc.gstore.load_saved_meta())


if __name__ == "__main__":
    unittest.main()
