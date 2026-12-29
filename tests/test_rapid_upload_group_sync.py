"""连载事件总线与单资源自动追更（rapid_group_sync.SyncManager，设计 §4.2 第 6 条）。

用 DevRT 的事件总线（DevEventBus / PluginEvents，语义对齐宿主 app/plugin/events.py）与真实的
GroupService / JsonStore（临时目录）；网盘、扫描、重新发布、接收端换成替身。
"""

import asyncio
import logging
import tempfile
import types
import unittest
from pathlib import Path
from unittest import mock

from rapid_upload_fakes import FakeContext, stubs

import rapid_group_sync
import rapid_groups
from rapid_common import UserError
from rapid_store import JsonStore

GID, PID = "Gr0up1Abc2De", "P0st1Xyz2Abc"
LOG = "rapid-group-sync-test"
SHA_A, SHA_B = "a" * 40, "b" * 40
FILE_A = {"path": "Show/E01.mkv", "size": 100, "sha1": SHA_A}
FILE_B = {"path": "Show/E02.mkv", "size": 200, "sha1": SHA_B}
CHAIN = [{"id": "99", "name": "Show"}, {"id": "100", "name": "Season 1"}]


class Hub:
    def attach_groups(self, groups):
        pass

    async def reconcile(self):
        pass

    def group_online(self, relay, gid):
        return False


def series(**extra):
    """作者本地发布记录；传 None 表示去掉该字段。"""
    base = {"v": 1, "next_item_id": 2, "ids": {"1": dict(FILE_A)}, "drive_id": 1, "parent_id": "100",
            "selection": [{"id": "200"}], "is_series": True, "auto_sync": True,
            "cached_path": "Show/Season 1", "last_scan_at": 0, "source_missing": False}
    base.update(extra)
    return {k: v for k, v in base.items() if v is not None}


class Base(unittest.IsolatedAsyncioTestCase):
    events = True

    async def asyncSetUp(self):
        for name, value in (("DEBOUNCE_SECONDS", 0.05), ("MIN_SCAN_INTERVAL", 0)):
            patcher = mock.patch.object(rapid_group_sync, name, value)
            patcher.start()
            self.addCleanup(patcher.stop)
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.ctx = FakeContext("plugin-x", Path(self._tmp.name), {})
        self.bus = stubs.DevEventBus()
        if self.events:
            self.ctx.capabilities = stubs.HOST_CAPABILITIES
            self.ctx.events = stubs.PluginEvents(self.bus, "plugin-x", self.ctx.permissions, lambda: False)
        self.drive = types.SimpleNamespace(
            get_ancestors=mock.AsyncMock(return_value=[]),
            list_files=mock.AsyncMock(return_value=[types.SimpleNamespace(id="200")]))
        self.ctx.get_drive = mock.AsyncMock(return_value=self.drive)
        store = JsonStore(self.ctx.get_fs(), logging.getLogger(LOG))
        self.svc = rapid_groups.GroupService(self.ctx, store, None, lambda: {}, logging.getLogger(LOG), Hub())
        await self.svc.start()
        self.addAsyncCleanup(self.svc.close)
        self.sync = self.svc.sync
        await asyncio.gather(*list(self.sync._bg), return_exceptions=True)   # 启动时的 _prepare_missing
        self.svc.groups[GID] = {"group_id": GID, "status": "active", "relay": "https://r.example.com"}

    def put(self, **extra):
        self.svc.gstore.save_post_file(GID, "series", PID, series(**extra))
        self.sync.invalidate()

    def local(self):
        return self.svc.gstore.load_post_file(GID, "series", PID)

    def alerts(self):
        return [a["message"] for a in self.svc.cache(GID)["alerts"]]


class LifecycleTests(Base):
    async def test_subscribes_on_start_and_unsubscribes_on_close(self):
        self.assertTrue(self.sync.supported)
        self.assertTrue(self.bus.has_subscribers("after_upload"))
        self.assertTrue(self.bus.has_subscribers("after_transfer"))
        await self.svc.close()
        self.assertFalse(self.bus.has_subscribers("after_upload"))
        self.assertFalse(self.bus.has_subscribers("after_transfer"))


class OldHostTests(Base):
    events = False

    async def test_old_host_falls_back_to_manual_sync(self):
        self.assertFalse(self.sync.supported)
        self.assertFalse(self.bus.has_subscribers("after_upload"))
        self.put(auto_sync=False)
        with self.assertRaises(UserError) as cm:
            await self.sync.set_auto_sync(GID, PID, True)
        self.assertEqual(cm.exception.status, 409)
        self.assertFalse(self.local()["auto_sync"])
        self.assertFalse((await self.sync.set_auto_sync(GID, PID, False))["supported"])


class EventTests(Base):
    async def asyncSetUp(self):
        await super().asyncSetUp()
        self.put()
        self.calls = []

        async def fake_run(gid, pid, *, auto):
            self.calls.append((gid, pid, auto))
            return {"changed": False}
        self.sync.run_sync = fake_run

    async def settle(self):
        await asyncio.sleep(0.2)

    async def test_only_matching_events_trigger_and_are_debounced(self):
        await self.bus.emit("after_upload", {"drive_config_id": 2, "remote_path": "/Show/Season 1/E05.mkv"})
        await self.bus.emit("after_upload", {"drive_config_id": 1, "remote_path": "/Other/E05.mkv"})
        await self.bus.emit("after_upload", {"drive_config_id": 1, "remote_path": "/Show/Season 10/E05.mkv"})
        await self.bus.emit("after_transfer", {"target_drive_id": 1})
        await self.settle()
        self.assertEqual(self.calls, [])

        await self.bus.emit("after_upload", {"drive_config_id": 1, "remote_path": "/Show/Season 1/E05.mkv"})
        await self.bus.emit("after_transfer", {"target_drive_id": 1, "target_path": "Show/Season 1/sub/E06.mkv"})
        await self.bus.emit("after_upload", {"drive_config_id": 1, "remote_path": "\\Show\\Season 1\\E07.mkv"})
        self.assertTrue(self.sync.status(GID, PID)["scan_pending"])
        await self.settle()
        self.assertEqual(self.calls, [(GID, PID, True)])          # 防抖合批：三个事件只扫一次
        self.assertFalse(self.sync.status(GID, PID)["scan_pending"])

    async def test_dropped_events_trigger_one_rescan(self):
        unrelated = {"name": "after_upload", "data": {"drive_config_id": 9, "remote_path": "/x"}}
        await self.sync._on_event({**unrelated, "dropped": 3})
        await self.settle()
        self.assertEqual(self.calls, [(GID, PID, True)])
        await self.sync._on_event({**unrelated, "dropped": 3})   # 计数没变：不再补扫
        await self.settle()
        self.assertEqual(len(self.calls), 1)

    async def test_unwatched_series_ignore_events(self):
        hit = {"drive_config_id": 1, "remote_path": "/Show/Season 1/E05.mkv"}
        for extra in ({"auto_sync": False}, {"source_missing": True}, {"sync_error": "超限"},
                      {"is_series": False}, {"cached_path": None}):
            with self.subTest(extra=extra):
                self.put(**extra)
                await self.bus.emit("after_upload", hit)
                await self.settle()
                self.assertEqual(self.calls, [])


class PrepareTests(Base):
    async def test_empty_chain_for_non_root_folder_is_an_error(self):
        self.put(cached_path=None)
        with self.assertRaises(UserError) as cm:
            await self.sync.prepare(GID, PID)
        self.assertEqual(cm.exception.status, 502)
        self.assertNotIn("cached_path", self.local())             # 绝不把源路径记成根目录
        self.drive.get_ancestors.assert_awaited_once_with("100")

    async def test_chain_becomes_cached_path(self):
        self.put(cached_path=None)
        self.drive.get_ancestors.return_value = CHAIN
        self.assertEqual(await self.sync.prepare(GID, PID), "Show/Season 1")
        self.assertEqual(self.local()["cached_path"], "Show/Season 1")

    async def test_root_needs_no_lookup(self):
        self.put(cached_path=None, parent_id="0")
        self.assertEqual(await self.sync.prepare(GID, PID), "")
        self.drive.get_ancestors.assert_not_called()

    async def test_enabling_auto_sync_prepares_missing_path(self):
        self.put(cached_path=None, auto_sync=False)
        self.drive.get_ancestors.return_value = CHAIN
        status = await self.sync.set_auto_sync(GID, PID, True)
        self.assertTrue(status["auto_sync"] and status["watching"])
        self.assertEqual(self.local()["cached_path"], "Show/Season 1")


class RunSyncTests(Base):
    async def asyncSetUp(self):
        await super().asyncSetUp()
        self.svc.clock = lambda: 1000
        self.drive.get_ancestors.return_value = [{"id": "100", "name": "Show"}]
        self.scan = mock.AsyncMock(return_value=([dict(FILE_A)], [], []))
        self.republish = mock.AsyncMock(return_value={"revision": 2, "added": 1, "removed": 0})

        async def _contract_scan(drive_id, parent_id, selection, **kw):
            # P2-5：适配单遍三态扫描契约（无独立 _source_missing 双分支）
            scan_status_out = kw.get("scan_status_out")
            rows = await self.drive.list_files(parent_id)
            ids = {str(getattr(r, "id", "")) for r in rows}
            sel_ids = [str(i.get("id") or "") for i in (selection or []) if isinstance(i, dict) and i.get("id")]
            if not sel_ids or not any(sid in ids for sid in sel_ids):
                if scan_status_out is not None:
                    scan_status_out["status"] = "confirmed_missing"
                return [], [], []
            if scan_status_out is not None:
                scan_status_out["status"] = "present"
            return await self.scan(drive_id, parent_id, selection)

        self.svc.publisher._scan = _contract_scan
        self.svc.publisher.republish = self.republish

    async def test_unchanged_content_only_records_scan_time(self):
        self.put()
        self.assertEqual(await self.sync.run_sync(GID, PID, auto=True), {"changed": False})
        self.assertEqual(self.local()["last_scan_at"], 1000)
        self.republish.assert_not_called()

    async def test_changed_content_republishes_with_summary(self):
        self.put()
        self.scan.return_value = ([dict(FILE_A), dict(FILE_B)], [], [])
        result = await self.sync.run_sync(GID, PID, auto=True)
        self.assertTrue(result["changed"])
        self.republish.assert_awaited_once_with(
            GID, PID, change_summary="自动同步：新增 1 个文件",
            scanned=([dict(FILE_A), dict(FILE_B)], [], []),
            dir_ids={}, expected_source_epoch=0)

    async def test_missing_source_stops_auto_sync(self):
        self.put()
        self.drive.list_files.return_value = []                  # 选中的目录已不在上级目录里
        result = await self.sync.run_sync(GID, PID, auto=True)
        self.assertTrue(result["source_missing"])
        self.assertTrue(self.local()["source_missing"])
        self.assertFalse(self.sync.status(GID, PID)["watching"])
        self.assertIn("已不存在", self.alerts()[-1])
        self.scan.assert_not_called()                             # 不会去扫可能回落成根目录的列表
        with self.assertRaises(UserError) as cm:
            await self.sync.sync_now(GID, PID)
        self.assertEqual(cm.exception.status, 404)

        self.drive.list_files.return_value = [types.SimpleNamespace(id="200")]
        self.assertEqual(await self.sync.sync_now(GID, PID), {"changed": False})
        self.assertFalse(self.local()["source_missing"])

    async def test_limit_error_sets_sync_error_until_manual_sync(self):
        self.put()
        self.scan.return_value = ([dict(FILE_A), dict(FILE_B)], [], [])
        self.republish.side_effect = UserError("文件清单加密后超过上限（2 MiB）")
        result = await self.sync.run_sync(GID, PID, auto=True)
        self.assertIn("超过上限", result["error"])
        self.assertIn("超过上限", self.local()["sync_error"])
        self.assertFalse(self.sync.status(GID, PID)["watching"])
        self.assertIn("自动同步已停止", self.alerts()[-1])

        self.republish.side_effect = None
        self.assertTrue((await self.sync.sync_now(GID, PID))["changed"])
        self.assertNotIn("sync_error", self.local())

    async def test_temporary_error_waits_for_next_interval(self):
        self.put()
        self.scan.side_effect = UserError("读取网盘目录失败：timeout", 502)
        result = await self.sync.run_sync(GID, PID, auto=True)
        self.assertIn("读取网盘目录失败", result["error"])
        local = self.local()
        self.assertEqual(local["last_scan_at"], 1000)
        self.assertNotIn("sync_error", local)
        with self.assertRaises(UserError):
            await self.sync.run_sync(GID, PID, auto=False)        # 手动同步把错误直接报给用户

    async def test_unwatched_or_inactive_is_skipped(self):
        self.put(is_series=False)
        self.assertTrue((await self.sync.run_sync(GID, PID, auto=True))["skipped"])
        self.put()
        self.svc.groups[GID]["status"] = "kicked"
        self.assertTrue((await self.sync.run_sync(GID, PID, auto=True))["skipped"])
        self.scan.assert_not_called()


class AutoFollowTests(Base):
    async def asyncSetUp(self):
        await super().asyncSetUp()
        self.svc.cache(GID)["posts"][PID] = {"post_id": PID, "revision": 2}
        self.receiver = types.SimpleNamespace(tasks={}, delete=mock.Mock(),
                                              create_group_task=mock.AsyncMock(return_value={"id": "t2"}))
        self.svc.receiver = self.receiver
        self.svc.load_manifest = mock.AsyncMock(return_value=(
            {"post_id": PID, "revision": 2},
            {"items": [{"id": "1", "sha1": SHA_A}, {"id": "2", "sha1": SHA_B}], "empty_dirs": []}))

    def ledger(self, **extra):
        entry = {"saved_revision": 1, "saved_sha1s": [SHA_A], "total_items": 1, "drive_id": 2,
                 "parent_id": "inbox", "target_label": "/Inbox", "auto_follow": True, **extra}
        self.svc.gstore.save_saved({f"{GID}:{PID}": entry})

    def saved(self):
        return self.svc.gstore.load_saved()[f"{GID}:{PID}"]

    async def test_new_revision_saves_only_new_files_to_same_folder(self):
        self.ledger()
        await self.sync.on_posts_changed(GID, [PID])
        info, manifest = self.svc.load_manifest.return_value
        # 2.16：复用已验证的清单（preloaded）；2.13：追更任务计入独立历史池（auto_follow=True）
        self.receiver.create_group_task.assert_awaited_once_with(
            group_id=GID, post_id=PID, drive_id=2, parent_id="inbox", target_label="/Inbox",
            selected_item_ids=["2"], preloaded=(info, manifest), auto_follow=True)
        self.assertEqual(self.saved()["follow_task_id"], "t2")
        self.assertEqual(self.saved()["follow_revision"], 2)

    async def test_nothing_happens_when_off_already_saved_or_inactive(self):
        for extra, status in (({"auto_follow": False}, "active"), ({"saved_revision": 2}, "active"),
                              ({}, "kicked")):
            with self.subTest(extra=extra, status=status):
                self.ledger(**extra)
                self.svc.groups[GID]["status"] = status
                await self.sync.on_posts_changed(GID, [PID])
                self.receiver.create_group_task.assert_not_called()

    async def test_no_new_files_only_advances_saved_revision(self):
        self.ledger(saved_sha1s=[SHA_A, SHA_B])
        await self.sync.on_posts_changed(GID, [PID])
        self.receiver.create_group_task.assert_not_called()
        self.assertEqual(self.saved()["saved_revision"], 2)

    async def test_previous_follow_task_is_awaited_then_replaced(self):
        self.ledger(follow_task_id="t1")
        self.receiver.tasks["t1"] = {"id": "t1", "status": "running"}
        await self.sync.on_posts_changed(GID, [PID])
        self.receiver.create_group_task.assert_not_called()      # 上一轮还在跑：结束后由台账收尾

        self.receiver.tasks["t1"]["status"] = "done"
        await self.sync.on_posts_changed(GID, [PID])
        self.receiver.delete.assert_called_once_with("t1")         # 同一资源只保留一条追更记录
        self.receiver.create_group_task.assert_awaited_once()
        self.assertEqual(self.saved()["follow_task_id"], "t2")

    async def test_enabling_follow_requires_a_previous_save(self):
        with self.assertRaises(UserError) as cm:
            self.sync.set_auto_follow(GID, PID, True)
        self.assertEqual(cm.exception.status, 409)
        self.ledger(auto_follow=False)
        self.assertEqual(self.sync.set_auto_follow(GID, PID, True), {"auto_follow": True})
        self.assertTrue(self.saved()["auto_follow"])

class PendingRecoveryTests(AutoFollowTests):
    """2.13：追更任务执行中记下的 pending_revision 已持久化，插件重启（旧任务被标为 interrupted、
    不触发完成回调、posts_ver 也未变化）或群认证成功后，recover_pending_follows() 必须复检并复用现有入队逻辑。"""

    async def test_restart_recovers_interrupted_follow_with_pending_revision(self):
        self.ledger(follow_task_id="t1", follow_revision=1, pending_revision=2)
        self.receiver.tasks["t1"] = {"id": "t1", "status": "interrupted"}   # 重启后旧任务的终态
        await self.sync.recover_pending_follows()
        info, manifest = self.svc.load_manifest.return_value
        self.receiver.create_group_task.assert_awaited_once_with(
            group_id=GID, post_id=PID, drive_id=2, parent_id="inbox", target_label="/Inbox",
            selected_item_ids=["2"], preloaded=(info, manifest), auto_follow=True)
        self.receiver.delete.assert_called_once_with("t1")
        self.assertEqual(self.saved()["follow_task_id"], "t2")
        self.assertEqual(self.saved()["follow_revision"], 2)
        self.assertNotIn("pending_revision", self.saved())

    async def test_recovery_skips_entries_without_leading_pending(self):
        cases = (({"pending_revision": 2, "auto_follow": False}, "active"),   # 未启用追更
                 ({"pending_revision": 1}, "active"),                         # 未领先已存版本
                 ({}, "active"),                                              # 没有待追版本
                 ({"pending_revision": 2}, "kicked"))                         # 群不可用
        for extra, status in cases:
            with self.subTest(extra=extra, status=status):
                self.ledger(**extra)
                self.svc.groups[GID]["status"] = status
                await self.sync.recover_pending_follows()
                self.receiver.create_group_task.assert_not_called()
                self.svc.load_manifest.assert_not_called()
        self.svc.groups[GID]["status"] = "active"

    async def test_group_auth_recovery_only_rechecks_that_group(self):
        gid2 = "Gr0up2Abc3De"
        self.svc.groups[gid2] = {"group_id": gid2, "status": "active", "relay": "https://r.example.com"}
        entry = {"saved_revision": 1, "saved_sha1s": [SHA_A], "total_items": 1, "drive_id": 2,
                 "parent_id": "inbox", "target_label": "/Inbox", "auto_follow": True, "pending_revision": 2}
        self.svc.gstore.save_saved({f"{GID}:{PID}": dict(entry), f"{gid2}:{PID}": dict(entry)})
        self.sync.on_posts_changed = mock.AsyncMock()
        await self.sync.recover_pending_follows(gid2)
        self.sync.on_posts_changed.assert_awaited_once_with(gid2, [PID])
        self.sync.on_posts_changed.reset_mock()
        await self.sync.recover_pending_follows()                 # 启动时遍历全部群
        self.assertEqual(sorted(c.args[0] for c in self.sync.on_posts_changed.await_args_list),
                         sorted([GID, gid2]))

    async def test_recovery_during_running_follow_keeps_pending_without_duplicate(self):
        self.ledger(pending_revision=2)
        self.sync._following.add((GID, PID))                       # 启动与认证两处并发触发
        await self.sync.recover_pending_follows()
        self.receiver.create_group_task.assert_not_called()
        self.assertEqual(self.saved()["pending_revision"], 2)


class TargetedHookSyncTests(unittest.IsolatedAsyncioTestCase):
    """Hook 三级定点增量更新与消除双倍全树扫描（真实 PostManager + SyncManager + SeedManager）。"""

    async def asyncSetUp(self):
        for name, value in (("DEBOUNCE_SECONDS", 0.05), ("MIN_SCAN_INTERVAL", 0)):
            patcher = mock.patch.object(rapid_group_sync, name, value)
            patcher.start()
            self.addCleanup(patcher.stop)
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.now = 1000
        self.tree_nodes = {}  # id -> SimpleNamespace(id, name, is_dir, parent_id, size, content_hash, download_id)
        self.list_calls = []
        self.ancestor_calls = []
        self.put_calls = []
        self.relay_posts = {}
        self.sha_c = "c" * 40
        self.sha_d = "d" * 40

        # 网盘结构：0 -> Media(100) -> Show(200) -> S01(201)/E01.mkv(301), S02(202)/E01.mkv(302), S03(203)/E01.mkv(303)
        self._add_node("100", "Media", True, "0")
        self._add_node("200", "Show", True, "100")
        self._add_node("201", "S01", True, "200")
        self._add_node("202", "S02", True, "200")
        self._add_node("203", "S03", True, "200")
        self._add_node("301", "E01.mkv", False, "201", size=100, sha1=SHA_A, pickcode="pc301")
        self._add_node("302", "E01.mkv", False, "202", size=200, sha1=SHA_B, pickcode="pc302")
        self._add_node("303", "E01.mkv", False, "203", size=300, sha1=self.sha_c, pickcode="pc303")

        self.drive = types.SimpleNamespace(
            list_files=self._list_files,
            get_ancestors=self._get_ancestors,
            hash_range=mock.AsyncMock(return_value=SHA_A),
        )
        self.ctx = FakeContext("plugin-x", Path(self._tmp.name), {1: self.drive},
                               permission_map=stubs.DriveProxy.PERMISSION_MAP)
        self.bus = stubs.DevEventBus()
        self.ctx.capabilities = stubs.HOST_CAPABILITIES
        self.ctx.events = stubs.PluginEvents(self.bus, "plugin-x", self.ctx.permissions, lambda: False)
        store = JsonStore(self.ctx.get_fs(), logging.getLogger(LOG))
        self.svc = rapid_groups.GroupService(self.ctx, store, None, lambda: {}, logging.getLogger(LOG), Hub())
        self.svc.clock = lambda: self.now
        await self.svc.start()
        self.addAsyncCleanup(self.svc.close)
        await asyncio.gather(*list(self.svc.sync._bg), return_exceptions=True)

        import rapid_crypto as rc
        key_b64u = rc.b64u_encode(b"\x11" * 16)
        self.svc.groups[GID] = {
            "group_id": GID, "status": "active", "relay": "https://r.example.com",
            "member_id": "M0wNer123456", "member_secret": "sec", "key_b64u": key_b64u, "role": "owner",
        }
        self.svc.client = mock.AsyncMock(return_value=types.SimpleNamespace(
            create_post=self._fake_create_post,
            update_post=self._fake_update_post,
            get_post=self._fake_get_post,
        ))
        self.svc.seed.flush = mock.AsyncMock()
        post = await self.svc.publisher.publish(
            GID, drive_id=1, parent_id="100",
            items=[{"id": "200", "name": "Show", "is_dir": True, "parent_id": "100"}],
            title="Show", is_series=True,
        )
        self.pid = post["post_id"]
        self.list_calls.clear()
        self.ancestor_calls.clear()
        self.put_calls.clear()

    def _add_node(self, nid, name, is_dir, parent_id, *, size=0, sha1=None, pickcode=None):
        self.tree_nodes[str(nid)] = types.SimpleNamespace(
            id=str(nid), name=name, is_dir=is_dir, parent_id=str(parent_id),
            size=size, content_hash=sha1, download_id=pickcode,
        )

    async def _list_files(self, parent_id="0"):
        pid = str(parent_id)
        self.list_calls.append(pid)
        return [n for n in self.tree_nodes.values() if n.parent_id == pid]

    async def _get_ancestors(self, folder_id):
        fid = str(folder_id)
        self.ancestor_calls.append(fid)
        chain = []
        cur = self.tree_nodes.get(fid)
        while cur is not None:
            chain.append({"id": cur.id, "name": cur.name})
            cur = self.tree_nodes.get(cur.parent_id) if cur.parent_id != "0" else None
        return list(reversed(chain))

    async def _fake_create_post(self, gid, payload):
        self.relay_posts[payload["post_id"]] = {
            "post_id": payload["post_id"], "seq": 1, "revision": payload["revision"],
            "author_member_id": "M0wNer123456",
            "encrypted_card": payload["encrypted_card"],
            "encrypted_manifest": payload["encrypted_manifest"],
            "created_at": self.now, "updated_at": self.now,
        }
        return {"post_id": payload["post_id"], "seq": 1, "change_ver": 1}

    async def _fake_update_post(self, gid, pid, payload):
        self.put_calls.append(payload)
        self.relay_posts[pid] = {
            **self.relay_posts[pid], "revision": payload["revision"],
            "encrypted_card": payload["encrypted_card"],
            "encrypted_manifest": payload["encrypted_manifest"],
            "updated_at": self.now,
        }
        return {"post_id": pid, "seq": 1, "change_ver": payload["revision"]}

    async def _fake_get_post(self, gid, pid):
        return dict(self.relay_posts[pid])

    def _manifest(self):
        return self.svc.gstore.load_post_file(GID, "manifests", self.pid)["manifest"]

    def _local(self):
        return self.svc.gstore.load_post_file(GID, "series", self.pid)

    def _seeding(self):
        return self.svc.seed.get(GID, self.pid)

    async def test_full_sync_does_not_double_scan(self):
        """手动全量同步（或回退全扫）只扫一次目录树，绝不再在 republish 里扫第二遍。"""
        self._add_node("304", "E02.mkv", False, "201", size=400, sha1=self.sha_d, pickcode="pc304")
        res = await self.svc.sync.sync_now(GID, self.pid)
        self.assertTrue(res["changed"])
        self.assertEqual(res["revision"], 2)
        # 100 两次（_source_missing + scan_selection 顶层解析），但子目录 200/201/202/203 各只扫 1 次
        for cid in ("200", "201", "202", "203"):
            self.assertEqual(self.list_calls.count(cid), 1)

    async def test_tier1_after_upload_cached_dir_zero_list_calls(self):
        """Tier 1：新宿主 after_upload 带齐结果字段且目录已缓存 → 0 次 list_files、0 次 get_ancestors。"""
        await self.bus.emit("after_upload", {
            "drive_config_id": 1, "remote_path": "/Media/Show/S01/E02.mkv", "filename": "E02.mkv",
            "file_size": 400, "result_file_id": "304", "result_parent_id": "201",
            "result_content_hash": self.sha_d, "result_download_id": "pc304",
        })
        await self._drain_pending()
        self.assertEqual(self.list_calls, [])
        self.assertEqual(self.ancestor_calls, [])
        self.assertEqual(len(self.put_calls), 1)
        items = {i["path"]: i for i in self._manifest()["items"]}
        self.assertIn("Show/S01/E02.mkv", items)
        self.assertEqual(len(items), 4)
        seeding = self._seeding()
        self.assertEqual(seeding["revision"], 2)
        new_id = items["Show/S01/E02.mkv"]["id"]
        self.assertEqual(seeding["items"][new_id]["pickcode"], "pc304")
        self.assertEqual(seeding["items"][new_id]["file_id"], "304")
        self.assertEqual(seeding["items"][new_id]["parent_id"], "201")
        # 原有文件的保种 pickcode 完整保留
        old_id = items["Show/S03/E01.mkv"]["id"]
        self.assertEqual(seeding["items"][old_id]["pickcode"], "pc303")

    async def test_tier1_after_transfer_zero_list_calls(self):
        """Tier 1：新宿主 after_transfer（target_path 为目录 + filename）→ 0 次 list_files 直接入库。"""
        await self.bus.emit("after_transfer", {
            "target_drive_id": 1, "target_path": "/Media/Show/S02", "filename": "E02.mkv",
            "file_size": 450, "result_file_id": "305", "result_parent_id": "202",
            "result_content_hash": self.sha_d, "result_download_id": "pc305",
        })
        await self._drain_pending()
        self.assertEqual(self.list_calls, [])
        self.assertEqual(self.ancestor_calls, [])
        items = {i["path"]: i for i in self._manifest()["items"]}
        self.assertIn("Show/S02/E02.mkv", items)
        self.assertEqual(self._seeding()["items"][items["Show/S02/E02.mkv"]["id"]]["pickcode"], "pc305")

    async def test_tier1_new_subdir_verifies_chain_once_then_zero_calls(self):
        """Tier 1 遇到新建子目录 S04：首集 1 次 get_ancestors 校验并缓存 dir_id，次集 0 请求。"""
        self._add_node("204", "S04", True, "200")
        await self.bus.emit("after_upload", {
            "drive_config_id": 1, "remote_path": "/Media/Show/S04/E01.mkv", "filename": "E01.mkv",
            "file_size": 500, "result_file_id": "310", "result_parent_id": "204",
            "result_content_hash": self.sha_d, "result_download_id": "pc310",
        })
        await self._drain_pending()
        self.assertEqual(self.list_calls, [])
        self.assertEqual(self.ancestor_calls, ["204"])
        self.assertEqual(self._local()["dir_ids"]["Show/S04"], "204")

        self.ancestor_calls.clear()
        sha_e = "e" * 40
        await self.bus.emit("after_upload", {
            "drive_config_id": 1, "remote_path": "/Media/Show/S04/E02.mkv", "filename": "E02.mkv",
            "file_size": 510, "result_file_id": "311", "result_parent_id": "204",
            "result_content_hash": sha_e, "result_download_id": "pc311",
        })
        await self._drain_pending()
        self.assertEqual(self.list_calls, [])
        self.assertEqual(self.ancestor_calls, [])
        items = {i["path"]: i for i in self._manifest()["items"]}
        self.assertIn("Show/S04/E01.mkv", items)
        self.assertIn("Show/S04/E02.mkv", items)

    async def test_tier2_old_host_lists_only_dirty_dir_not_siblings(self):
        """Tier 2：旧宿主事件不带 sha1/pickcode → 只 list_files 变动的 S02，绝不扫 S01 / S03。"""
        self._add_node("306", "E02.mkv", False, "202", size=420, sha1=self.sha_d, pickcode="pc306")
        await self.bus.emit("after_upload", {
            "drive_config_id": 1, "remote_path": "/Media/Show/S02/E02.mkv", "filename": "E02.mkv",
            "file_size": 420,
        })
        await self._drain_pending()
        self.assertEqual(self.list_calls, ["202"])
        self.assertNotIn("201", self.list_calls)
        self.assertNotIn("203", self.list_calls)
        items = {i["path"]: i for i in self._manifest()["items"]}
        self.assertIn("Show/S02/E02.mkv", items)
        self.assertIn("Show/S01/E01.mkv", items)
        self.assertIn("Show/S03/E01.mkv", items)

    async def test_tier2_same_path_different_content_lists_only_that_dir(self):
        """Tier 1 命中已有路径但 SHA1 变化（重名或覆盖）→ 降级只 list S01 核实，不碰 S02/S03。"""
        self.tree_nodes["301"].content_hash = self.sha_d
        self.tree_nodes["301"].size = 999
        await self.bus.emit("after_upload", {
            "drive_config_id": 1, "remote_path": "/Media/Show/S01/E01.mkv", "filename": "E01.mkv",
            "file_size": 999, "result_file_id": "301", "result_parent_id": "201",
            "result_content_hash": self.sha_d, "result_download_id": "pc301",
        })
        await self._drain_pending()
        self.assertEqual(self.list_calls, ["201"])
        items = {i["path"]: i for i in self._manifest()["items"]}
        self.assertEqual(items["Show/S01/E01.mkv"]["sha1"], self.sha_d)

    async def test_tier3_root_replaced_falls_back_to_source_missing(self):
        """源目录被删后新建同名目录：事件 parent_id 不在 watch_id 链下 → 回退全扫并判定 source_missing。"""
        # 删掉旧 Show(200)，新建同名 Show(900)
        self.tree_nodes.pop("200")
        self._add_node("900", "Show", True, "100")
        await self.bus.emit("after_upload", {
            "drive_config_id": 1, "remote_path": "/Media/Show/E99.mkv", "filename": "E99.mkv",
            "file_size": 100, "result_file_id": "901", "result_parent_id": "900",
            "result_content_hash": self.sha_d, "result_download_id": "pc901",
        })
        await self._drain_pending()
        self.assertTrue(self._local()["source_missing"])
        self.assertEqual(self.put_calls, [])

    async def test_tier3_dropped_events_forces_full_scan(self):
        """事件总线 dropped 增大时强制回退全扫（即使带了 Tier 1 字段也不漏未知变更）。"""
        self._add_node("307", "E02.mkv", False, "203", size=350, sha1=self.sha_d, pickcode="pc307")
        await self.svc.sync._on_event({
            "name": "after_upload", "dropped": 1,
            "data": {"drive_config_id": 1, "remote_path": "/Media/Show/S01/E01.mkv", "filename": "E01.mkv",
                     "file_size": 100, "result_file_id": "301", "result_parent_id": "201",
                     "result_content_hash": SHA_A, "result_download_id": "pc301"},
        })
        await self._drain_pending()
        self.assertIn("203", self.list_calls)
        items = {i["path"]: i for i in self._manifest()["items"]}
        self.assertIn("Show/S03/E02.mkv", items)

    async def test_tier3_deleted_subdir_in_tier2_falls_back_to_full_scan(self):
        """Tier 2 扫描 Show 时发现原有子目录 S03 已消失 → 回退全扫以清理已删子目录的残留条目。"""
        self.tree_nodes.pop("203")
        self.tree_nodes.pop("303")
        self._add_node("308", "Top.mkv", False, "200", size=50, sha1=self.sha_d, pickcode="pc308")
        await self.bus.emit("after_upload", {
            "drive_config_id": 1, "remote_path": "/Media/Show/Top.mkv", "filename": "Top.mkv",
            "file_size": 50,
        })
        await self._drain_pending()
        items = {i["path"]: i for i in self._manifest()["items"]}
        self.assertIn("Show/Top.mkv", items)
        self.assertNotIn("Show/S03/E01.mkv", items)

    async def test_min_scan_interval_defer_preserves_tier1_batch(self):
        """受 MIN_SCAN_INTERVAL 推迟时保留 Tier 1 批，到点后依然 0 请求增量发布。"""
        with mock.patch.object(rapid_group_sync, "MIN_SCAN_INTERVAL", 10):
            await self.svc.sync._on_event({
                "name": "after_upload",
                "data": {"drive_config_id": 1, "remote_path": "/Media/Show/S01/E02.mkv", "filename": "E02.mkv",
                         "file_size": 400, "result_file_id": "304", "result_parent_id": "201",
                         "result_content_hash": self.sha_d, "result_download_id": "pc304"},
            })
            # 取消定时任务，手工模拟在间隔未到时先进入一次 run_sync（应 deferred 且不丢批）
            for t in list(self.svc.sync._pending.values()):
                t.cancel()
            self.svc.sync._pending.clear()
            res1 = await self.svc.sync.run_sync(GID, self.pid, auto=True)
            self.assertTrue(res1.get("deferred"))
            self.assertEqual(self.list_calls, [])

            # 时间前进超过 MIN_SCAN_INTERVAL 后再次执行：依然 0 请求走 Tier 1
            for t in list(self.svc.sync._pending.values()):
                t.cancel()
            self.svc.sync._pending.clear()
            self.now += 20
            res2 = await self.svc.sync.run_sync(GID, self.pid, auto=True)
            self.assertTrue(res2.get("changed"))
            self.assertEqual(self.list_calls, [])
            self.assertEqual(self.ancestor_calls, [])
            self.assertIn("Show/S01/E02.mkv", {i["path"] for i in self._manifest()["items"]})

    async def _wait(self, event: asyncio.Event):
        await asyncio.wait_for(event.wait(), timeout=5.0)

    async def _drain_pending(self, pid=None):
        """确定性等待指定帖子的防抖/补扫、后台恢复与监听重试任务全部结束，单任务带独立超时。"""
        key = (GID, pid or self.pid)
        for _ in range(50):
            bg_tasks = [t for t in list(self.svc.sync._bg) if not t.done()]
            if bg_tasks:
                await asyncio.wait_for(asyncio.gather(*bg_tasks, return_exceptions=True), timeout=5.0)
                continue
            wtask = self.svc.sync._watch_retry_tasks.get(key)
            if wtask is not None:
                await asyncio.wait_for(asyncio.gather(wtask, return_exceptions=True), timeout=5.0)
                continue
            task = self.svc.sync._pending.get(key)
            if task is None:
                await asyncio.sleep(0)
                task = self.svc.sync._pending.get(key)
            if (task is None and key not in self.svc.sync._scanning
                    and key not in self.svc.sync._dirty
                    and key not in self.svc.sync._watch_retry_tasks
                    and not any(not t.done() for t in self.svc.sync._bg)):
                return
            if task is not None:
                await asyncio.wait_for(asyncio.gather(task, return_exceptions=True), timeout=5.0)
            else:
                await asyncio.sleep(0.005)
        self.fail(f"后台同步任务未在预期内排空: key={key}")

    async def test_p0_tier2_expired_cid_root_fallback_never_publishes_root_files(self):
        """P0-1a：Tier 2 命中缓存 cid，但目录在防抖期间被删且 115 列表回落根目录 → 绝不发布根目录私人文件。"""
        self._add_node("999", "PrivateSecret.mkv", False, "0", size=888, sha1=self.sha_d, pickcode="pc999")
        # 模拟 115 失效 cid 列表回落根目录（且把返回的 parent_id 标成请求的 cid，模拟真实 drive_115_base）
        orig_list = self._list_files

        async def list_with_root_fallback(parent_id="0"):
            if str(parent_id) == "201" and "201" not in self.tree_nodes:
                self.list_calls.append("201")
                return [types.SimpleNamespace(
                    id="999", name="PrivateSecret.mkv", is_dir=False, parent_id="201",
                    size=888, content_hash=self.sha_d, download_id="pc999",
                )]
            return await orig_list(parent_id)

        self.drive.list_files = list_with_root_fallback
        # 事件带 hint result_parent_id=201，但缺 pickcode → 进入 Tier 2
        await self.bus.emit("after_upload", {
            "drive_config_id": 1, "remote_path": "/Media/Show/S01/E02.mkv", "filename": "E02.mkv",
            "file_size": 400, "result_file_id": "304", "result_parent_id": "201",
            "result_content_hash": self.sha_d,
        })
        # 防抖期间删掉 S01(201)
        self.tree_nodes.pop("201")
        self.tree_nodes.pop("301")
        await self._drain_pending()
        paths = {i["path"] for i in self._manifest()["items"]}
        self.assertNotIn("Show/S01/PrivateSecret.mkv", paths)
        self.assertNotIn("Show/S01/E01.mkv", paths)
        self.assertIn("Show/S02/E01.mkv", paths)

    async def test_p0_tier2_moved_subdir_out_of_scope_never_published(self):
        """P0-1b：Tier 2 命中缓存 cid，但目录被移出监听范围（cid 仍有效）→ 绝不发布移走目录中的私人文件。"""
        self._add_node("800", "Private", True, "0")
        await self.bus.emit("after_upload", {
            "drive_config_id": 1, "remote_path": "/Media/Show/S01/E02.mkv", "filename": "E02.mkv",
            "file_size": 400, "result_file_id": "304", "result_parent_id": "201",
            "result_content_hash": self.sha_d,
        })
        # 防抖期间把 S01(201) 移到 /Private 下，并在里面放私人文件
        self.tree_nodes["201"].parent_id = "800"
        self._add_node("801", "PrivateDoc.pdf", False, "201", size=777, sha1=self.sha_d, pickcode="pc801")
        await self._drain_pending()
        paths = {i["path"] for i in self._manifest()["items"]}
        self.assertNotIn("Show/S01/PrivateDoc.pdf", paths)
        self.assertNotIn("Show/S01/E01.mkv", paths)

    async def test_p0_source_switched_during_debounce_discards_old_batch(self):
        """P0-2：防抖期间把发布源从目录 A 换成同网盘目录 B → A 的延迟事件绝不污染 B 的清单。"""
        self._add_node("500", "OtherShow", True, "100")
        self._add_node("501", "B01.mkv", False, "500", size=123, sha1=self.sha_c, pickcode="pc501")
        # A 收到完整元数据事件，进入防抖
        await self.bus.emit("after_upload", {
            "drive_config_id": 1, "remote_path": "/Media/Show/S01/A99.mkv", "filename": "A99.mkv",
            "file_size": 999, "result_file_id": "399", "result_parent_id": "201",
            "result_content_hash": self.sha_d, "result_download_id": "pc399",
        })
        await asyncio.sleep(0.01)
        # 防抖尚未触发时，用户手动换源为目录 B
        await self.svc.publisher.republish(
            GID, self.pid, drive_id=1, parent_id="100",
            items=[{"id": "500", "name": "OtherShow", "is_dir": True, "parent_id": "100"}],
            change_summary="换源为 B",
        )
        await self._drain_pending()
        paths = {i["path"] for i in self._manifest()["items"]}
        self.assertEqual(paths, {"OtherShow/B01.mkv"})

    async def test_p1_transient_error_retries_with_backoff_and_succeeds(self):
        """P1-1a：Tier 1 首次遇 502，之后无新事件 → 保留批次按退避自动重试并成功发布。"""
        with mock.patch.object(rapid_group_sync, "RETRY_BACKOFFS", (0.02, 0.02)):
            orig_load = self.svc.load_manifest
            calls = [0]
            first_failed = asyncio.Event()

            async def flaky_load(gid, pid):
                calls[0] += 1
                if calls[0] == 1:
                    first_failed.set()
                    raise UserError("Relay 502", 502)
                return await orig_load(gid, pid)

            self.svc.load_manifest = flaky_load
            await self.bus.emit("after_upload", {
                "drive_config_id": 1, "remote_path": "/Media/Show/S01/E02.mkv", "filename": "E02.mkv",
                "file_size": 400, "result_file_id": "304", "result_parent_id": "201",
                "result_content_hash": self.sha_d, "result_download_id": "pc304",
            })
            await self._wait(first_failed)
            # 推进逻辑时钟让 retry_due 到期，再等待重试任务确定性完成
            self.now += 1
            await self._drain_pending()
            # 1 次首次 502 + 1 次重试 _run_targeted 读清单 + 1 次 publish_incremental 写锁内复核
            self.assertEqual(calls[0], 3)
            self.assertIn("Show/S01/E02.mkv", {i["path"] for i in self._manifest()["items"]})
            self.assertEqual(self.list_calls, [])

    async def test_p1_retries_exhausted_writes_alert_and_stops(self):
        """P1-1b：连续临时失败达到退避重试上限 → 写告警停手，不永久置 sync_error。"""
        with mock.patch.object(rapid_group_sync, "RETRY_BACKOFFS", (0.0, 0.0)):
            self.svc.load_manifest = mock.AsyncMock(side_effect=UserError("Relay 502", 502))
            await self.bus.emit("after_upload", {
                "drive_config_id": 1, "remote_path": "/Media/Show/S01/E02.mkv", "filename": "E02.mkv",
                "file_size": 400, "result_file_id": "304", "result_parent_id": "201",
                "result_content_hash": self.sha_d, "result_download_id": "pc304",
            })
            await self._drain_pending()
            # 1 次首次 + 2 次重试 = 3 次
            self.assertEqual(self.svc.load_manifest.await_count, 3)
            self.assertFalse(self._local().get("sync_error"))
            alerts = [a["message"] for a in self.svc.cache(GID)["alerts"]]
            self.assertTrue(any("连续重试 2 次仍失败" in m for m in alerts))

    async def test_p1_dropped_full_scan_transient_fail_retries_as_full_scan(self):
        """P1-1c：dropped 触发的全扫首次遇临时错误 → 重试仍为全量扫描并捕获变更。"""
        with mock.patch.object(rapid_group_sync, "RETRY_BACKOFFS", (0.0,)):
            self._add_node("307", "E02.mkv", False, "203", size=350, sha1=self.sha_d, pickcode="pc307")
            orig_scan = self.svc.publisher._scan
            calls = [0]

            async def flaky_scan(*a, **kw):
                calls[0] += 1
                if calls[0] == 1:
                    raise UserError("115 timeout", 502)
                return await orig_scan(*a, **kw)

            self.svc.publisher._scan = flaky_scan
            await self.svc.sync._on_event({"name": "after_upload", "dropped": 1, "data": {}})
            await self._drain_pending()
            self.assertEqual(calls[0], 2)
            self.assertIn("Show/S03/E02.mkv", {i["path"] for i in self._manifest()["items"]})

    async def test_p1_concurrent_manual_republish_not_overwritten_by_tier1(self):
        """P1-2：Tier 1 计算增量期间并发手动发布新 revision → 拒用旧基准覆盖，重试后合入新版本。"""
        with mock.patch.object(rapid_group_sync, "RETRY_BACKOFFS", (0.0,)):
            orig_inc = self.svc.publisher.publish_incremental
            interleaved = [False]

            async def interleave_publish(gid, pid, **kw):
                if not interleaved[0]:
                    interleaved[0] = True
                    # 在 Tier 1 拿到 r1 后、提交前，并发手动发了 r2（含 Manual.mkv）
                    self._add_node("390", "Manual.mkv", False, "202", size=222, sha1=self.sha_c, pickcode="pc390")
                    await self.svc.publisher.republish(gid, pid, change_summary="手动更新")
                return await orig_inc(gid, pid, **kw)

            self.svc.publisher.publish_incremental = interleave_publish
            await self.bus.emit("after_upload", {
                "drive_config_id": 1, "remote_path": "/Media/Show/S01/Auto.mkv", "filename": "Auto.mkv",
                "file_size": 400, "result_file_id": "304", "result_parent_id": "201",
                "result_content_hash": self.sha_d, "result_download_id": "pc304",
            })
            await self._drain_pending()
            paths = {i["path"] for i in self._manifest()["items"]}
            self.assertIn("Show/S02/Manual.mkv", paths)
            self.assertIn("Show/S01/Auto.mkv", paths)

    async def test_p1_replaced_same_name_subdir_purges_old_subtree(self):
        """P1-3：同名子目录 S01 被删后重建（新 cid=901）→ 回退全扫并清理旧 S01 的残留文件。"""
        self.tree_nodes.pop("201")
        self.tree_nodes.pop("301")
        self._add_node("901", "S01", True, "200")
        self._add_node("902", "E99.mkv", False, "901", size=999, sha1=self.sha_d, pickcode="pc902")
        await self.bus.emit("after_upload", {
            "drive_config_id": 1, "remote_path": "/Media/Show/S01/E99.mkv", "filename": "E99.mkv",
            "file_size": 999, "result_file_id": "902", "result_parent_id": "901",
            "result_content_hash": self.sha_d, "result_download_id": "pc902",
        })
        await self._drain_pending()
        paths = {i["path"] for i in self._manifest()["items"]}
        self.assertIn("Show/S01/E99.mkv", paths)
        self.assertNotIn("Show/S01/E01.mkv", paths)
        self.assertEqual(self._local()["dir_ids"]["Show/S01"], "901")

    async def test_p1_same_batch_duplicate_filename_downgrades_to_tier2(self):
        """P1-4：同一防抖批内出现同路径不同文件（115 允许重名）→ 降级 Tier 2 核实，不盲目用后一条覆盖。"""
        self._add_node("304", "E02.mkv", False, "201", size=400, sha1=self.sha_d, pickcode="pc304")
        sha_e = "e" * 40
        await self.bus.emit("after_upload", {
            "drive_config_id": 1, "remote_path": "/Media/Show/S01/E02.mkv", "filename": "E02.mkv",
            "file_size": 400, "result_file_id": "304", "result_parent_id": "201",
            "result_content_hash": self.sha_d, "result_download_id": "pc304",
        })
        await self.bus.emit("after_upload", {
            "drive_config_id": 1, "remote_path": "/Media/Show/S01/E02.mkv", "filename": "E02.mkv",
            "file_size": 450, "result_file_id": "305", "result_parent_id": "201",
            "result_content_hash": sha_e, "result_download_id": "pc305",
        })
        await self._drain_pending()
        self.assertEqual(self.list_calls, ["201"])
        items = {i["path"]: i for i in self._manifest()["items"]}
        self.assertEqual(items["Show/S01/E02.mkv"]["sha1"], self.sha_d)

    async def test_p1_same_content_reupload_refreshes_seeding_pickcode(self):
        """P1-5：同路径同内容删后重传（新 file_id/pickcode）→ 不升 revision、item_id 不变，但更新本地保种映射。"""
        old_item_id = {i["path"]: i["id"] for i in self._manifest()["items"]}["Show/S01/E01.mkv"]
        self.tree_nodes.pop("301")
        self._add_node("991", "E01.mkv", False, "201", size=100, sha1=SHA_A, pickcode="pc991")
        await self.bus.emit("after_upload", {
            "drive_config_id": 1, "remote_path": "/Media/Show/S01/E01.mkv", "filename": "E01.mkv",
            "file_size": 100, "result_file_id": "991", "result_parent_id": "201",
            "result_content_hash": SHA_A, "result_download_id": "pc991",
        })
        await self._drain_pending()
        self.assertEqual(self.put_calls, [])           # 内容未变，不发新 revision
        self.assertEqual(self.list_calls, ["201"])     # 只核实单层目录
        seeding = self._seeding()
        self.assertEqual(seeding["items"][old_item_id]["pickcode"], "pc991")
        self.assertEqual(seeding["items"][old_item_id]["file_id"], "991")

    async def test_p1_duplicate_root_names_disables_targeted_and_keeps_both_sources(self):
        """P1-6：多选不同父目录的同名根目录 → 自动回退全扫，更新其一时绝不误删另一来源文件。"""
        self._add_node("600", "Archive", True, "0")
        self._add_node("601", "Show", True, "600")
        self._add_node("602", "Arc.mkv", False, "601", size=600, sha1=self.sha_d, pickcode="pc602")
        post = await self.svc.publisher.publish(
            GID, drive_id=1, parent_id="100",
            items=[
                {"id": "200", "name": "Show", "is_dir": True, "parent_id": "100"},
                {"id": "601", "name": "Show", "is_dir": True, "parent_id": "600"},
            ],
            title="DualShow", is_series=True,
        )
        pid2 = post["post_id"]
        self.list_calls.clear()
        self._add_node("603", "Arc2.mkv", False, "601", size=610, sha1=SHA_A, pickcode="pc603")
        await self.bus.emit("after_upload", {
            "drive_config_id": 1, "remote_path": "/Archive/Show/Arc2.mkv", "filename": "Arc2.mkv",
            "file_size": 610,
        })
        await self._drain_pending(pid2)
        paths = {i["path"] for i in self.svc.gstore.load_post_file(GID, "manifests", pid2)["manifest"]["items"]}
        self.assertIn("Show/Arc.mkv", paths)
        self.assertIn("Show/Arc2.mkv", paths)
        self.assertIn("Show/S01/E01.mkv", paths)       # 来自 /Media/Show 的文件完好保留

    async def test_p1_seed_stopped_respected_and_paused_preserved(self):
        """P1-7 / 决策 2-A：暂停保种跨版本保持暂停；主动停止保种后增量与全扫都不擅自重开保种。"""
        # 1) 暂停保种：Tier 1 增量发布后仍保持 paused=True
        self.svc.seed.set_paused(GID, self.pid, True)
        await self.bus.emit("after_upload", {
            "drive_config_id": 1, "remote_path": "/Media/Show/S01/E02.mkv", "filename": "E02.mkv",
            "file_size": 400, "result_file_id": "304", "result_parent_id": "201",
            "result_content_hash": self.sha_d, "result_download_id": "pc304",
        })
        await self._drain_pending()
        self.assertTrue(self._seeding()["paused"])
        self.assertEqual(self._seeding()["revision"], 2)

        # 2) 主动停止保种：Tier 1 仍可 0 请求发布且不恢复保种；手动全扫也不恢复保种
        self.svc.seed.remove(GID, self.pid)
        self.svc.sync.set_seed_stopped(GID, self.pid, True)
        self.list_calls.clear()
        sha_e = "e" * 40
        await self.bus.emit("after_upload", {
            "drive_config_id": 1, "remote_path": "/Media/Show/S01/E03.mkv", "filename": "E03.mkv",
            "file_size": 410, "result_file_id": "305", "result_parent_id": "201",
            "result_content_hash": sha_e, "result_download_id": "pc305",
        })
        await self._drain_pending()
        self.assertEqual(self.list_calls, [])
        self.assertIsNone(self._seeding())
        self.assertIn("Show/S01/E03.mkv", {i["path"] for i in self._manifest()["items"]})

        self._add_node("306", "E04.mkv", False, "201", size=420, sha1=self.sha_d, pickcode="pc306")
        await self.svc.sync.sync_now(GID, self.pid)
        self.assertIsNone(self._seeding())

    async def test_p1_stale_seed_repaired_even_when_content_unchanged(self):
        """P1-7：非主动停止但保种映射版本落后（r1 < r2）或领先异常（r99 != r1）且内容不变时，均就地修复。"""
        # 1) 真实落后场景：先把帖子推进到 r2，再人为把保种版本回退到 r1
        await self.svc.publisher.edit_card(GID, self.pid, title="Show v2")
        self.assertEqual(self.svc.known_revision(GID, self.pid), 2)
        data = self._seeding()
        data["revision"] = 1
        self.svc.gstore.save_post_file(GID, "seeding", self.pid, data)
        self.svc.seed._cache.pop((GID, self.pid), None)
        await self.bus.emit("after_upload", {
            "drive_config_id": 1, "remote_path": "/Media/Show/S01/E01.mkv", "filename": "E01.mkv",
            "file_size": 100, "result_file_id": "301", "result_parent_id": "201",
            "result_content_hash": SHA_A, "result_download_id": "pc301",
        })
        await self._drain_pending()
        self.assertEqual(self._seeding()["revision"], 2)

        # 2) 领先异常场景：保种版本 99 != 当前 r2，同样修复回 r2
        data2 = self._seeding()
        data2["revision"] = 99
        self.svc.gstore.save_post_file(GID, "seeding", self.pid, data2)
        self.svc.seed._cache.pop((GID, self.pid), None)
        await self.bus.emit("after_upload", {
            "drive_config_id": 1, "remote_path": "/Media/Show/S01/E01.mkv", "filename": "E01.mkv",
            "file_size": 100, "result_file_id": "301", "result_parent_id": "201",
            "result_content_hash": SHA_A, "result_download_id": "pc301",
        })
        await self._drain_pending()
        self.assertEqual(self._seeding()["revision"], 2)

    async def test_p1_root_folder_renamed_refreshes_watch_paths(self):
        """P1-8：115 根目录改名（ID 不变）后同步成功，自动刷新 watch_paths 与 dir_ids。"""
        self.tree_nodes["200"].name = "ShowNew"
        await self.svc.sync.sync_now(GID, self.pid)
        watch = self._local()["watch_paths"]
        self.assertEqual(watch[0]["path"], "Media/ShowNew")
        self.assertEqual(watch[0]["root"], "ShowNew")
        self.assertNotIn("Show", self._local()["dir_ids"])
        self.assertEqual(self._local()["dir_ids"]["ShowNew"], "200")
        # 改名后新路径的 Hook 事件可继续 0 请求命中
        self.list_calls.clear()
        self.ancestor_calls.clear()
        await self.bus.emit("after_upload", {
            "drive_config_id": 1, "remote_path": "/Media/ShowNew/S01/E02.mkv", "filename": "E02.mkv",
            "file_size": 400, "result_file_id": "304", "result_parent_id": "201",
            "result_content_hash": self.sha_d, "result_download_id": "pc304",
        })
        await self._drain_pending()
        self.assertEqual(self.list_calls, [])
        self.assertIn("ShowNew/S01/E02.mkv", {i["path"] for i in self._manifest()["items"]})

    async def test_p2_empty_dirs_added_when_emptied_and_cleared_when_filled(self):
        """P2-1：Tier 2 清空子目录时记入 empty_dirs，后续 Tier 1 写入新文件时移出 empty_dirs。"""
        self.tree_nodes.pop("302")
        await self.bus.emit("after_upload", {
            "drive_config_id": 1, "remote_path": "/Media/Show/S02/tmp.part", "filename": "tmp.part",
            "file_size": 10,
        })
        await self._drain_pending()
        self.assertIn("Show/S02", self._manifest()["empty_dirs"])

        self.list_calls.clear()
        await self.bus.emit("after_upload", {
            "drive_config_id": 1, "remote_path": "/Media/Show/S02/E02.mkv", "filename": "E02.mkv",
            "file_size": 400, "result_file_id": "312", "result_parent_id": "202",
            "result_content_hash": self.sha_d, "result_download_id": "pc312",
        })
        await self._drain_pending()
        self.assertEqual(self.list_calls, [])
        self.assertNotIn("Show/S02", self._manifest()["empty_dirs"])
        self.assertIn("Show/S02/E02.mkv", {i["path"] for i in self._manifest()["items"]})

    async def test_p2_filename_preserves_spaces_and_re_enable_upgrades_legacy_watch(self):
        """P2-3 / P2-4：after_transfer 保留合法前导空格文件名、忽略缺失 target_path；重开自动同步升级旧监听。"""
        self.assertIsNone(rapid_group_sync._parse_event("after_transfer", {"target_drive_id": 1, "filename": "a.mkv"}))
        await self.bus.emit("after_transfer", {
            "target_drive_id": 1, "target_path": "/Media/Show/S01", "filename": " E02.mkv",
            "file_size": 400, "result_file_id": "315", "result_parent_id": "201",
            "result_content_hash": self.sha_d, "result_download_id": "pc315",
        })
        await self._drain_pending()
        self.assertIn("Show/S01/ E02.mkv", {i["path"] for i in self._manifest()["items"]})

        # 旧格式 watch_paths（缺 id/root）在关闭后重新开启自动同步时自动迁移升级
        local = self._local()
        local["auto_sync"] = False
        local["watch_paths"] = [{"path": "Media/Show", "dir": True}]
        self.svc.gstore.save_post_file(GID, "series", self.pid, local)
        await self.svc.sync.set_auto_sync(GID, self.pid, True)
        upgraded = self._local()["watch_paths"][0]
        self.assertEqual((upgraded.get("id"), upgraded.get("root")), ("200", "Show"))

    async def test_p0_whole_watched_root_moved_to_private_never_publishes_private_files(self):
        """二轮 P0-1：整个监听根目录 Show(200) 从 Media(100) 移到 Private(800) → Tier 2 绝不发布其中的私人文件。"""
        self._add_node("800", "Private", True, "0")
        await self.bus.emit("after_upload", {
            "drive_config_id": 1, "remote_path": "/Media/Show/S01/E02.mkv", "filename": "E02.mkv",
            "file_size": 400, "result_file_id": "304", "result_parent_id": "201",
            "result_content_hash": self.sha_d,
        })
        # 防抖期间将整个 Show(200) 移到 Private(800) 并新增私人文件
        self.tree_nodes["200"].parent_id = "800"
        self._add_node("802", "PrivateDoc.pdf", False, "201", size=777, sha1=self.sha_d, pickcode="pc802")
        await self._drain_pending()
        self.assertTrue(self._local()["source_missing"])
        paths = {i["path"] for i in self._manifest()["items"]}
        self.assertNotIn("Show/S01/PrivateDoc.pdf", paths)
        self.assertEqual(self.put_calls, [])

    async def test_p0_stale_prepare_finishing_after_source_switch_never_pollutes_new_source(self):
        """二轮 P0-2：旧 prepare() 被阻塞在网盘请求，期间换源为 B 并完成刷新，再放行旧 prepare() → 绝不污染 B。"""
        self._add_node("500", "OtherShow", True, "100")
        self._add_node("501", "B01.mkv", False, "500", size=123, sha1=self.sha_c, pickcode="pc501")
        started = asyncio.Event()
        release = asyncio.Event()
        orig_anc = self._get_ancestors
        blocked_once = [False]

        async def blocking_anc(folder_id):
            if str(folder_id) == "100" and not blocked_once[0]:
                blocked_once[0] = True
                started.set()
                await self._wait(release)
            return await orig_anc(folder_id)

        self.drive.get_ancestors = blocking_anc
        stale_prepare = asyncio.create_task(self.svc.sync.prepare(GID, self.pid))
        await self._wait(started)

        # 换源为 B（source_epoch 升到 2，B 完成自己的 refresh_watch）
        await self.svc.publisher.republish(
            GID, self.pid, drive_id=1, parent_id="100",
            items=[{"id": "500", "name": "OtherShow", "is_dir": True, "parent_id": "100"}],
            change_summary="换源为 B",
        )
        # 放行旧 A 的 prepare()
        release.set()
        await stale_prepare

        local = self._local()
        self.assertEqual(local["source_epoch"], 2)
        self.assertEqual([w["id"] for w in local["watch_paths"]], ["500"])
        self.assertEqual([w["root"] for w in local["watch_paths"]], ["OtherShow"])
        self.assertIn("OtherShow", local["dir_ids"])
        self.assertNotIn("Show", local["dir_ids"])

    async def test_p1_full_scan_concurrent_manual_republish_not_overwritten_and_retries(self):
        """二轮 P1-1：自动全扫过程中同源手动 republish 新增 Manual.mkv → 绑定 expected_revision 拒覆盖并重试保真。"""
        with mock.patch.object(rapid_group_sync, "RETRY_BACKOFFS", (0.0,)):
            scan_entered = asyncio.Event()
            resume_scan = asyncio.Event()
            orig_scan = self.svc.publisher._scan
            calls = [0]

            async def gated_scan(*a, **kw):
                calls[0] += 1
                if calls[0] == 1:
                    # 第一次全扫先扫到旧状态（只有 E01 + Auto.mkv，没有后来的 Manual.mkv），再挂起等并发发布
                    res = await orig_scan(*a, **kw)
                    scan_entered.set()
                    await self._wait(resume_scan)
                    return res
                return await orig_scan(*a, **kw)

            self.svc.publisher._scan = gated_scan
            self._add_node("304", "Auto.mkv", False, "201", size=400, sha1=self.sha_d, pickcode="pc304")
            # 通过 dropped 触发自动全扫
            await self.svc.sync._on_event({"name": "after_upload", "dropped": 1, "data": {}})
            await self._wait(scan_entered)

            # 自动全扫持有旧快照期间，同源手动发布 r2 加入 Manual.mkv（epoch 不变，revision 1→2）
            self._add_node("390", "Manual.mkv", False, "202", size=222, sha1=self.sha_c, pickcode="pc390")
            await self.svc.publisher.republish(GID, self.pid, change_summary="手动更新")
            self.assertEqual(self.svc.known_revision(GID, self.pid), 2)

            # 放行旧全扫：提交时命中 expected_revision=1 != 2 报 409，绝不覆盖 Manual.mkv，自动重试补齐
            resume_scan.set()
            await self._drain_pending()
            paths = {i["path"] for i in self._manifest()["items"]}
            self.assertIn("Show/S02/Manual.mkv", paths)
            self.assertIn("Show/S01/Auto.mkv", paths)

    async def test_p1_delete_seed_during_put_never_resurrects_seeding(self):
        """二轮 P1-2a：发布提交等待 _put() 期间用户主动停止保种（DELETE /seed）→ 完成后不复活保种。"""
        put_entered = asyncio.Event()
        release_put = asyncio.Event()
        orig_put = self.svc.publisher._put

        async def gated_put(*a, **kw):
            put_entered.set()
            await self._wait(release_put)
            return await orig_put(*a, **kw)

        self.svc.publisher._put = gated_put
        await self.bus.emit("after_upload", {
            "drive_config_id": 1, "remote_path": "/Media/Show/S01/E02.mkv", "filename": "E02.mkv",
            "file_size": 400, "result_file_id": "304", "result_parent_id": "201",
            "result_content_hash": self.sha_d, "result_download_id": "pc304",
        })
        await self._wait(put_entered)

        # 模拟用户在 _put() 等待期间点击「停止保种」并关闭自动同步
        self.svc.seed.remove(GID, self.pid)
        self.svc.sync.set_seed_stopped(GID, self.pid, True)
        await self.svc.sync.set_auto_sync(GID, self.pid, False)

        release_put.set()
        await self._drain_pending()
        self.assertTrue(self._local()["seed_stopped"])
        self.assertFalse(self._local()["auto_sync"])
        self.assertIsNone(self._seeding())

    async def test_p1_delete_seed_during_unchanged_full_scan_never_resurrects_seeding(self):
        """二轮 P1-2b：无变化全扫过程中用户主动停止保种 → 扫完后绝不重新 upsert 保种映射。"""
        scan_entered = asyncio.Event()
        release_scan = asyncio.Event()
        orig_scan = self.svc.publisher._scan

        async def gated_scan(*a, **kw):
            scan_entered.set()
            await self._wait(release_scan)
            return await orig_scan(*a, **kw)

        self.svc.publisher._scan = gated_scan
        sync_task = asyncio.create_task(self.svc.sync.sync_now(GID, self.pid))
        await self._wait(scan_entered)

        # 扫描期间用户主动停止保种
        self.svc.seed.remove(GID, self.pid)
        self.svc.sync.set_seed_stopped(GID, self.pid, True)

        release_scan.set()
        res = await sync_task
        self.assertFalse(res["changed"])
        self.assertTrue(self._local()["seed_stopped"])
        self.assertIsNone(self._seeding())

    async def test_p1_manual_sync_missing_after_source_switch_never_corrupts_new_source(self):
        """二轮 P1-3：手动 sync_now() 扫描旧源 A 期间换源为 B，旧源 A 随后判定 missing → 绝不破坏 B。"""
        self._add_node("500", "OtherShow", True, "100")
        self._add_node("501", "B01.mkv", False, "500", size=123, sha1=self.sha_c, pickcode="pc501")
        scan_entered = asyncio.Event()
        release_scan = asyncio.Event()
        orig_scan = self.svc.publisher._scan

        async def gated_scan(*a, **kw):
            scan_entered.set()
            await self._wait(release_scan)
            return await orig_scan(*a, **kw)

        self.svc.publisher._scan = gated_scan
        manual_task = asyncio.create_task(self.svc.sync.sync_now(GID, self.pid))
        await self._wait(scan_entered)

        # 换源为 B，同时删掉旧源 Show(200)
        self.svc.publisher._scan = orig_scan
        await self.svc.publisher.republish(
            GID, self.pid, drive_id=1, parent_id="100",
            items=[{"id": "500", "name": "OtherShow", "is_dir": True, "parent_id": "100"}],
            change_summary="换源为 B",
        )
        self.tree_nodes.pop("200")
        release_scan.set()

        with self.assertRaises(UserError) as cm:
            await manual_task
        self.assertEqual(cm.exception.status, 409)
        local = self._local()
        self.assertEqual(local["source_epoch"], 2)
        self.assertEqual(local["selection"][0]["id"], "500")
        self.assertFalse(local["source_missing"])

    async def test_p1_manual_sync_failure_preserves_pending_auto_batch_and_merges_new_event(self):
        """二轮 P1-4：A 批次在防抖中，手动 sync_now 介入并 502 失败，随后 B 到达 → A 和 B 最终都同步。"""
        with mock.patch.object(rapid_group_sync, "DEBOUNCE_SECONDS", 5.0):
            # 1) A 进入防抖批（定时较长，尚未跑）
            self._add_node("304", "A.mkv", False, "201", size=400, sha1=self.sha_d, pickcode="pc304")
            await self.bus.emit("after_upload", {
                "drive_config_id": 1, "remote_path": "/Media/Show/S01/A.mkv", "filename": "A.mkv",
                "file_size": 400, "result_file_id": "304", "result_parent_id": "201",
                "result_content_hash": self.sha_d, "result_download_id": "pc304",
            })
            await asyncio.sleep(0)
            # 2) 手动 sync_now 介入并 502 失败
            orig_scan = self.svc.publisher._scan
            self.svc.publisher._scan = mock.AsyncMock(side_effect=UserError("115 502", 502))
            with self.assertRaises(UserError):
                await self.svc.sync.sync_now(GID, self.pid)
            self.svc.publisher._scan = orig_scan

        # 3) 恢复后收到 B 事件，触发自动同步 → A 与 B 都必须入清单
        sha_e = "e" * 40
        for t in list(self.svc.sync._pending.values()):
            t.cancel()
        self.svc.sync._pending.clear()
        self._add_node("305", "B.mkv", False, "202", size=410, sha1=sha_e, pickcode="pc305")
        await self.bus.emit("after_upload", {
            "drive_config_id": 1, "remote_path": "/Media/Show/S02/B.mkv", "filename": "B.mkv",
            "file_size": 410, "result_file_id": "305", "result_parent_id": "202",
            "result_content_hash": sha_e, "result_download_id": "pc305",
        })
        await self._drain_pending()
        paths = {i["path"] for i in self._manifest()["items"]}
        self.assertIn("Show/S01/A.mkv", paths)
        self.assertIn("Show/S02/B.mkv", paths)

    async def test_p1_legacy_record_missing_subdir_cid_detects_replaced_subdir(self):
        """二轮 P1-5：旧记录只缓存了根 Show cid，S01 被删后重建同名 S01 → 列举 Show 时回退全扫并清除旧 E01。"""
        # 模拟旧记录：dir_ids 只含根 Show，不含 Show/S01
        local = self._local()
        local["dir_ids"] = {"Show": "200"}
        self.svc.gstore.save_post_file(GID, "series", self.pid, local)
        # 删除旧 S01(201)/E01(301)，重建同名 S01(901)/E03(903)
        self.tree_nodes.pop("201")
        self.tree_nodes.pop("301")
        self._add_node("901", "S01", True, "200")
        self._add_node("903", "E03.mkv", False, "901", size=900, sha1=self.sha_d, pickcode="pc903")
        # 旧宿主事件命中顶层 Show（触发对 Show 的 Tier 2 列表）
        self._add_node("308", "Top.mkv", False, "200", size=50, sha1=self.sha_c, pickcode="pc308")
        await self.bus.emit("after_upload", {
            "drive_config_id": 1, "remote_path": "/Media/Show/Top.mkv", "filename": "Top.mkv",
            "file_size": 50,
        })
        await self._drain_pending()
        paths = {i["path"] for i in self._manifest()["items"]}
        self.assertIn("Show/Top.mkv", paths)
        self.assertIn("Show/S01/E03.mkv", paths)
        self.assertNotIn("Show/S01/E01.mkv", paths)
        self.assertEqual(self._local()["dir_ids"]["Show/S01"], "901")

    async def test_p2_stale_manifest_cache_502_retries_without_using_stale_revision(self):
        """二轮 P2-1：无变化全扫时本地 manifest 缓存落后于 known_revision 且 load_manifest 返回 502 → 不使用过期缓存修复映射，进入重试。"""
        with mock.patch.object(rapid_group_sync, "RETRY_BACKOFFS", (0.0,)):
            # 推进到 r2，但把磁盘 manifests 缓存改旧成 r1，且删掉保种映射模拟待修复
            await self.svc.publisher.edit_card(GID, self.pid, title="Show v2")
            stale_doc = self.svc.gstore.load_post_file(GID, "manifests", self.pid)
            stale_doc["revision"] = 1
            self.svc.gstore.save_post_file(GID, "manifests", self.pid, stale_doc)
            self.svc.seed.remove(GID, self.pid)

            orig_load = self.svc.load_manifest
            calls = [0]

            async def flaky_load(gid, pid):
                calls[0] += 1
                if calls[0] == 1:
                    raise UserError("Relay 502", 502)
                return await orig_load(gid, pid)

            self.svc.load_manifest = flaky_load
            # 构造自动全扫批直接进入无变化全扫路径
            batch = rapid_group_sync._Batch(self._local()["source_epoch"])
            batch.mark_full()
            self.svc.sync._batches[(GID, self.pid)] = batch
            res1 = await self.svc.sync.run_sync(GID, self.pid, auto=True)
            self.assertTrue(res1.get("retry_scheduled"))
            self.assertIsNone(self._seeding())          # 绝不能用过期的 r1 缓存去 upsert

            # 重试时 load_manifest 恢复，正确用 r2 修复保种映射
            await self._drain_pending()
            self.assertIsNotNone(self._seeding())
            self.assertEqual(self._seeding()["revision"], 2)

    async def test_p2_batch_add_dir_detects_conflict_with_existing_files_before_pop(self):
        """二轮 P2-2：_Batch 先收完整文件事件(parent_id=201)，再收同目录缺字段事件(hint=901) → 必须识别冲突坍缩为 full。"""
        batch = rapid_group_sync._Batch(1)
        batch.add_file({
            "path": "Show/S01/E02.mkv", "dir": "Show/S01", "watch_id": "200", "root": "Show",
            "size": 100, "sha1": SHA_A, "pickcode": "pc1", "file_id": "301", "parent_id": "201", "name": "E02.mkv",
        })
        batch.add_dir("Show/S01", ("200", "Show", "901"))
        self.assertTrue(batch.full)

    async def test_p2_dynamic_rename_to_duplicate_roots_refreshes_watch_and_disables_targeted(self):
        """二轮 P2-4：多选两个不同名根目录，其中一个在网盘改名成与另一个同名 → 同步刷新监听并禁用定点替换。"""
        self._add_node("600", "Archive", True, "0")
        self._add_node("601", "OtherName", True, "600")
        self._add_node("602", "Arc.mkv", False, "601", size=600, sha1=self.sha_d, pickcode="pc602")
        post = await self.svc.publisher.publish(
            GID, drive_id=1, parent_id="100",
            items=[
                {"id": "200", "name": "Show", "is_dir": True, "parent_id": "100"},
                {"id": "601", "name": "OtherName", "is_dir": True, "parent_id": "600"},
            ],
            title="RenameToDup", is_series=True,
        )
        pid2 = post["post_id"]
        # 把 601 从 OtherName 改成与 200 同名的 Show
        self.tree_nodes["601"].name = "Show"
        await self.svc.sync.sync_now(GID, pid2)
        local2 = self.svc.gstore.load_post_file(GID, "series", pid2)
        self.assertTrue(rapid_group_sync._has_duplicate_roots(local2))

    async def test_r3_p0_deleted_parent_and_root_moved_to_zero_never_publishes_via_fallback(self):
        """三轮 P0-1：原父目录 Media(100) 被删、Show(200) 移到根目录 '0'，且 115 失效 cid 回落根列表并伪装 parent_id → 绝不发布私人文件。"""
        await self.bus.emit("after_upload", {
            "drive_config_id": 1, "remote_path": "/Media/Show/S01/E02.mkv", "filename": "E02.mkv",
            "file_size": 400, "result_file_id": "304", "result_parent_id": "201",
            "result_content_hash": self.sha_d,
        })
        # 防抖期间把 Show(200) 移至根 '0'、删除 Media(100)，并往 Show/S01 放入私人文件
        self.tree_nodes["200"].parent_id = "0"
        self.tree_nodes.pop("100")
        self._add_node("809", "PrivateRootSecret.mkv", False, "201", size=999, sha1=self.sha_d, pickcode="pc809")

        # 模拟 115：对失效 cid=100 回落返回根目录 '0' 列表，且每条的 parent_id 被驱动填成请求的 "100"
        orig_list = self._list_files

        async def list_with_parent_fallback(parent_id="0"):
            if str(parent_id) == "100" and "100" not in self.tree_nodes:
                self.list_calls.append("100")
                root_children = [n for n in self.tree_nodes.values() if n.parent_id == "0"]
                return [
                    types.SimpleNamespace(
                        id=n.id, name=n.name, is_dir=n.is_dir, parent_id="100",
                        size=n.size, content_hash=n.content_hash, download_id=n.download_id,
                    )
                    for n in root_children
                ]
            return await orig_list(parent_id)

        self.drive.list_files = list_with_parent_fallback
        await self._drain_pending()
        self.assertTrue(self._local()["source_missing"])
        paths = {i["path"] for i in self._manifest()["items"]}
        self.assertNotIn("Show/S01/PrivateRootSecret.mkv", paths)
        self.assertEqual(self.put_calls, [])

        # 直接走手动 republish()（不经过 _source_missing）同样必须拒绝发布
        with self.assertRaises(UserError):
            await self.svc.publisher.republish(GID, self.pid, change_summary="手动试探")
        self.assertNotIn("Show/S01/PrivateRootSecret.mkv", {i["path"] for i in self._manifest()["items"]})

    async def test_r3_p1_cold_cache_and_stopped_seed_still_binds_expected_revision(self):
        """三轮 P1-1a：manifest 缓存、群缓存、保种全部缺失时，全扫前拉取权威基准 revision，绝不覆盖同源并发更新。"""
        with mock.patch.object(rapid_group_sync, "RETRY_BACKOFFS", (0.0,)):
            # 清空本地 manifests 缓存、群 posts/max_rev 缓存，并主动停止保种
            self.svc.gstore.delete_post_file(GID, "manifests", self.pid)
            cache = self.svc.cache(GID)
            cache["posts"].pop(self.pid, None)
            cache["max_rev"].pop(self.pid, None)
            self.svc._save_cache(GID)
            self.svc.seed.remove(GID, self.pid)
            self.svc.sync.set_seed_stopped(GID, self.pid, True)

            scan_entered = asyncio.Event()
            release_scan = asyncio.Event()
            orig_scan = self.svc.publisher._scan
            calls = [0]

            async def gated_scan(*a, **kw):
                calls[0] += 1
                res = await orig_scan(*a, **kw)
                if calls[0] == 1:
                    scan_entered.set()
                    await self._wait(release_scan)
                return res

            self.svc.publisher._scan = gated_scan
            self._add_node("304", "Auto.mkv", False, "201", size=400, sha1=self.sha_d, pickcode="pc304")
            await self.svc.sync._on_event({"name": "after_upload", "dropped": 1, "data": {}})
            await self._wait(scan_entered)

            # 并发同源手动发布 r2 加入 Manual.mkv
            self._add_node("390", "Manual.mkv", False, "202", size=222, sha1=self.sha_c, pickcode="pc390")
            await self.svc.publisher.republish(GID, self.pid, change_summary="并发手动发布")
            self.assertEqual(self.svc.known_revision(GID, self.pid), 2)

            release_scan.set()
            await self._drain_pending()
            paths = {i["path"] for i in self._manifest()["items"]}
            self.assertIn("Show/S02/Manual.mkv", paths)
            self.assertIn("Show/S01/Auto.mkv", paths)

    async def test_r3_p1_ahead_seeding_revision_99_does_not_poison_full_scan_baseline(self):
        """三轮 P1-1b：保种版本异常领先为 99、实际 revision 为 2 且内容变化时，仍能正常发布 r3 并修复保种。"""
        await self.svc.publisher.edit_card(GID, self.pid, title="Show v2")
        self.assertEqual(self.svc.known_revision(GID, self.pid), 2)
        data = self._seeding()
        data["revision"] = 99
        self.svc.gstore.save_post_file(GID, "seeding", self.pid, data)
        self.svc.seed._cache.pop((GID, self.pid), None)

        self._add_node("304", "E02.mkv", False, "201", size=400, sha1=self.sha_d, pickcode="pc304")
        await self.bus.emit("after_upload", {
            "drive_config_id": 1, "remote_path": "/Media/Show/S01/E02.mkv", "filename": "E02.mkv",
            "file_size": 400, "result_file_id": "304", "result_parent_id": "201",
            "result_content_hash": self.sha_d, "result_download_id": "pc304",
        })
        await self._drain_pending()
        self.assertEqual(self.svc.known_revision(GID, self.pid), 3)
        self.assertEqual(self._seeding()["revision"], 3)
        self.assertIn("Show/S01/E02.mkv", {i["path"] for i in self._manifest()["items"]})

    async def test_r3_p1_unchanged_scan_load_manifest_race_never_downgrades_seeding_or_dir_ids(self):
        """三轮 P1-2：无变化全扫阻塞在 load_manifest()，期间同源手动发布 r2 → 旧扫描绝不把保种或 dir_ids 倒退回 r1。"""
        with mock.patch.object(rapid_group_sync, "RETRY_BACKOFFS", (0.0,)):
            # 删掉本地 manifest 缓存与保种，使无变化全扫必须异步调用 load_manifest()
            self.svc.gstore.delete_post_file(GID, "manifests", self.pid)
            self.svc.seed.remove(GID, self.pid)

            load_entered = asyncio.Event()
            release_load = asyncio.Event()
            orig_load = self.svc.load_manifest
            intercepted = [False]

            async def gated_load(gid, pid):
                if not intercepted[0]:
                    intercepted[0] = True
                    # 先取走 r1 的清单结果，再挂起等待同源手动发布 r2
                    r1 = await orig_load(gid, pid)
                    load_entered.set()
                    await self._wait(release_load)
                    return r1
                return await orig_load(gid, pid)

            self.svc.load_manifest = gated_load
            batch = rapid_group_sync._Batch(self._local()["source_epoch"])
            batch.mark_full()
            self.svc.sync._batches[(GID, self.pid)] = batch
            auto_task = asyncio.create_task(self.svc.sync.run_sync(GID, self.pid, auto=True))
            await self._wait(load_entered)

            # 期间同源手动发布 r2（新增 S04/New.mkv，保种升到 r2，dir_ids 增加 Show/S04）
            self._add_node("204", "S04", True, "200")
            self._add_node("399", "New.mkv", False, "204", size=555, sha1=self.sha_d, pickcode="pc399")
            await self.svc.publisher.republish(GID, self.pid, change_summary="手动发布 r2")
            self.assertEqual(self._seeding()["revision"], 2)

            release_load.set()
            res = await auto_task
            self.assertTrue(res.get("retry_scheduled"))
            await self._drain_pending()
            self.assertEqual(self._seeding()["revision"], 2)
            self.assertIn("Show/S04", self._local()["dir_ids"])
            self.assertIn("Show/S04/New.mkv", {i["path"] for i in self._manifest()["items"]})

    async def test_r3_p1_legacy_missing_intermediate_cid_deep_new_subdir_purges_old_subtree(self):
        """三轮 P1-3：旧记录仅缓存根 Show=200，删并重建同名 S01 后直接上传到新建深层目录 Special/E02 → 清除旧 E01。"""
        local = self._local()
        local["dir_ids"] = {"Show": "200"}
        self.svc.gstore.save_post_file(GID, "series", self.pid, local)

        # 删除旧 S01(201)/E01(301)，重建同名 S01(901) 并新建子目录 Special(902) + E02.mkv(903)
        self.tree_nodes.pop("201")
        self.tree_nodes.pop("301")
        self._add_node("901", "S01", True, "200")
        self._add_node("902", "Special", True, "901")
        self._add_node("903", "E02.mkv", False, "902", size=888, sha1=self.sha_d, pickcode="pc903")

        await self.bus.emit("after_upload", {
            "drive_config_id": 1, "remote_path": "/Media/Show/S01/Special/E02.mkv", "filename": "E02.mkv",
            "file_size": 888, "result_file_id": "903", "result_parent_id": "902",
            "result_content_hash": self.sha_d, "result_download_id": "pc903",
        })
        await self._drain_pending()
        paths = {i["path"] for i in self._manifest()["items"]}
        self.assertIn("Show/S01/Special/E02.mkv", paths)
        self.assertNotIn("Show/S01/E01.mkv", paths)
        self.assertEqual(self._local()["dir_ids"]["Show/S01"], "901")
        self.assertEqual(self._local()["dir_ids"]["Show/S01/Special"], "902")

    async def test_r3_p1_event_arriving_during_source_switch_refresh_watch_is_not_lost(self):
        """三轮 P1-4：换源提交后阻塞在新源 B 的 prepare()，期间新源 B 收到上传事件 → 刷新结束后重放并同步，同时忽略旧源 A 事件。"""
        self._add_node("500", "OtherShow", True, "100")
        self._add_node("501", "B01.mkv", False, "500", size=123, sha1=self.sha_c, pickcode="pc501")

        prep_entered = asyncio.Event()
        release_prep = asyncio.Event()
        orig_prep = self.svc.sync.prepare

        async def gated_prep(gid, pid, **kw):
            prep_entered.set()
            await self._wait(release_prep)
            return await orig_prep(gid, pid, **kw)

        self.svc.sync.prepare = gated_prep
        repub_task = asyncio.create_task(self.svc.publisher.republish(
            GID, self.pid, drive_id=1, parent_id="100",
            items=[{"id": "500", "name": "OtherShow", "is_dir": True, "parent_id": "100"}],
            change_summary="换源为 B",
        ))
        await self._wait(prep_entered)

        # 换源刷新窗口内：同时收到旧源 A 事件（应被丢弃）与新源 B 新增事件（应被缓冲并最终入清单）
        self._add_node("502", "B02.mkv", False, "500", size=456, sha1=self.sha_d, pickcode="pc502")
        await self.bus.emit("after_upload", {
            "drive_config_id": 1, "remote_path": "/Media/Show/S01/OldA.mkv", "filename": "OldA.mkv",
            "file_size": 111, "result_file_id": "398", "result_parent_id": "201",
            "result_content_hash": SHA_A, "result_download_id": "pc398",
        })
        await self.bus.emit("after_upload", {
            "drive_config_id": 1, "remote_path": "/Media/OtherShow/B02.mkv", "filename": "B02.mkv",
            "file_size": 456, "result_file_id": "502", "result_parent_id": "500",
            "result_content_hash": self.sha_d, "result_download_id": "pc502",
        })
        await asyncio.sleep(0)

        release_prep.set()
        await repub_task
        await self._drain_pending()
        paths = {i["path"] for i in self._manifest()["items"]}
        self.assertEqual(paths, {"OtherShow/B01.mkv", "OtherShow/B02.mkv"})

    async def test_r3_p1_cross_drive_claimed_seeding_keeps_claimed_drive_id_on_tier1(self):
        """三轮 P1-5：网盘 1 发布、停止保种后在网盘 2 认领保种，网盘 1 新增文件走 Tier 1 → 旧文件完整保留网盘 2 坐标。"""
        # 模拟在网盘 2 认领了 r1 的 3 个文件
        cur_items = self._manifest()["items"]
        claimed_map = {
            i["id"]: {
                "drive_id": 2, "pickcode": f"pc-drive2-{i['id']}",
                "size": i["size"], "sha1": i["sha1"], "path": i["path"],
                "file_id": f"fid-d2-{i['id']}", "parent_id": "d2-parent",
            }
            for i in cur_items
        }
        self.svc.seed.upsert(GID, self.pid, 1, len(cur_items), claimed_map, replace=True)
        self.svc.sync.set_seed_stopped(GID, self.pid, False)

        # 网盘 1 新增 E02.mkv 走 Tier 1
        await self.bus.emit("after_upload", {
            "drive_config_id": 1, "remote_path": "/Media/Show/S01/E02.mkv", "filename": "E02.mkv",
            "file_size": 400, "result_file_id": "304", "result_parent_id": "201",
            "result_content_hash": self.sha_d, "result_download_id": "pc304",
        })
        await self._drain_pending()
        seeding = self._seeding()
        self.assertEqual(seeding["revision"], 2)
        by_path = {i["path"]: i["id"] for i in self._manifest()["items"]}
        # 旧文件保持网盘 2 的完整坐标
        old_entry = seeding["items"][by_path["Show/S01/E01.mkv"]]
        self.assertEqual(old_entry["drive_id"], 2)
        self.assertEqual(old_entry["pickcode"], f"pc-drive2-{by_path['Show/S01/E01.mkv']}")
        # 新文件记录网盘 1 的坐标
        new_entry = seeding["items"][by_path["Show/S01/E02.mkv"]]
        self.assertEqual(new_entry["drive_id"], 1)
        self.assertEqual(new_entry["pickcode"], "pc304")

    async def test_r3_p2_swapped_identical_roots_refresh_watch_without_content_change(self):
        """三轮 P2-1：两个内容完全相同的选中根目录互换名称 → 清单内容不变，无变化全扫仍刷新 watch_paths。"""
        self._add_node("600", "AlphaParent", True, "0")
        self._add_node("601", "Alpha", True, "600")
        self._add_node("602", "Same.mkv", False, "601", size=100, sha1=SHA_A, pickcode="pc602")
        self._add_node("700", "BetaParent", True, "0")
        self._add_node("701", "Beta", True, "700")
        self._add_node("702", "Same.mkv", False, "701", size=100, sha1=SHA_A, pickcode="pc702")
        post = await self.svc.publisher.publish(
            GID, drive_id=1, parent_id="600",
            items=[
                {"id": "601", "name": "Alpha", "is_dir": True, "parent_id": "600"},
                {"id": "701", "name": "Beta", "is_dir": True, "parent_id": "700"},
            ],
            title="SwappedRoots", is_series=True,
        )
        pid2 = post["post_id"]
        # 互换两个目录的名称：清单内容集合仍是 {Alpha/Same.mkv, Beta/Same.mkv}
        self.tree_nodes["601"].name = "Beta"
        self.tree_nodes["701"].name = "Alpha"
        res = await self.svc.sync.sync_now(GID, pid2)
        self.assertFalse(res["changed"])
        watch_by_id = {w["id"]: w for w in self.svc.gstore.load_post_file(GID, "series", pid2)["watch_paths"]}
        self.assertEqual(watch_by_id["601"]["path"], "AlphaParent/Beta")
        self.assertEqual(watch_by_id["701"]["path"], "BetaParent/Alpha")

    async def test_r3_p2_source_switch_clears_old_sync_error_and_resumes_watching(self):
        """三轮 P2-2：旧源因超限置 sync_error 后换成合法新源 → 清除旧 sync_error 并恢复自动监听。"""
        local = self._local()
        local["sync_error"] = "文件数超过单个分享 5000 个的上限"
        self.svc.gstore.save_post_file(GID, "series", self.pid, local)
        self.assertFalse(self.svc.sync.status(GID, self.pid)["watching"])

        self._add_node("500", "SmallShow", True, "100")
        self._add_node("501", "S01.mkv", False, "500", size=123, sha1=self.sha_c, pickcode="pc501")
        await self.svc.publisher.republish(
            GID, self.pid, drive_id=1, parent_id="100",
            items=[{"id": "500", "name": "SmallShow", "is_dir": True, "parent_id": "100"}],
            change_summary="换小目录",
        )
        self.assertNotIn("sync_error", self._local())
        self.assertTrue(self.svc.sync.status(GID, self.pid)["watching"])

    async def test_r3_p2_manual_sync_success_cancels_stale_pending_and_failure_naturally_reschedules(self):
        """三轮 P2-3 + P1-4 自然调度：防抖期间手动全扫成功后旧定时任务不额外再扫；手动失败后不人工干预调度器也能自然同步 A 和 B。"""
        # 1) 防抖期间手动全扫成功 → 取消已被覆盖的旧 _pending，不再额外扫描
        self._add_node("304", "E02.mkv", False, "201", size=400, sha1=self.sha_d, pickcode="pc304")
        await self.bus.emit("after_upload", {
            "drive_config_id": 1, "remote_path": "/Media/Show/S01/E02.mkv", "filename": "E02.mkv",
            "file_size": 400, "result_file_id": "304", "result_parent_id": "201",
            "result_content_hash": self.sha_d, "result_download_id": "pc304",
        })
        await asyncio.sleep(0)
        self.assertIn((GID, self.pid), self.svc.sync._pending)
        res = await self.svc.sync.sync_now(GID, self.pid)
        self.assertTrue(res["changed"])
        self.list_calls.clear()
        await self._drain_pending()
        self.assertEqual(self.list_calls, [])

        # 2) 不人工清空 _pending：A 入防抖 → 手动 sync_now 502 失败 → B 到达 → 自然等定时任务跑完，A 与 B 都同步
        sha_e, sha_f = "e" * 40, "f" * 40
        self._add_node("320", "NatA.mkv", False, "201", size=401, sha1=sha_e, pickcode="pc320")
        await self.bus.emit("after_upload", {
            "drive_config_id": 1, "remote_path": "/Media/Show/S01/NatA.mkv", "filename": "NatA.mkv",
            "file_size": 401, "result_file_id": "320", "result_parent_id": "201",
            "result_content_hash": sha_e, "result_download_id": "pc320",
        })
        await asyncio.sleep(0)
        orig_scan = self.svc.publisher._scan
        self.svc.publisher._scan = mock.AsyncMock(side_effect=UserError("115 502", 502))
        with self.assertRaises(UserError):
            await self.svc.sync.sync_now(GID, self.pid)
        self.svc.publisher._scan = orig_scan

        self._add_node("321", "NatB.mkv", False, "202", size=402, sha1=sha_f, pickcode="pc321")
        await self.bus.emit("after_upload", {
            "drive_config_id": 1, "remote_path": "/Media/Show/S02/NatB.mkv", "filename": "NatB.mkv",
            "file_size": 402, "result_file_id": "321", "result_parent_id": "202",
            "result_content_hash": sha_f, "result_download_id": "pc321",
        })
        await self._drain_pending()
        paths = {i["path"] for i in self._manifest()["items"]}
        self.assertIn("Show/S01/NatA.mkv", paths)
        self.assertIn("Show/S02/NatB.mkv", paths)

    async def test_r4_p0_missing_get_ancestors_refuses_fallback_sync_and_republish(self):
        """四轮 P0-1：宿主缺少 get_ancestors 能力且失效父 cid 回落根目录时，同步与直接 republish 都必须拒绝越界发布。"""
        self.tree_nodes["200"].parent_id = "0"
        self.tree_nodes.pop("100")
        self._add_node("809", "PrivateNoAnc.mkv", False, "201", size=999, sha1=self.sha_d, pickcode="pc809")

        async def fallback_list(parent_id="0"):
            if str(parent_id) == "100":
                return [
                    types.SimpleNamespace(
                        id=n.id, name=n.name, is_dir=n.is_dir, parent_id="100",
                        size=n.size, content_hash=n.content_hash, download_id=n.download_id,
                    )
                    for n in self.tree_nodes.values() if n.parent_id == "0"
                ]
            return await self._list_files(parent_id)

        # 构造没有 get_ancestors 能力的旧宿主驱动
        old_drive = types.SimpleNamespace(list_files=fallback_list, hash_range=mock.AsyncMock())
        self.ctx._drives[1] = old_drive
        self.ctx._permission_map = {
            "drive.list": ["list_files"],
            "drive.download": ["hash_range"],
        }

        with self.assertRaises(UserError):
            await self.svc.sync.sync_now(GID, self.pid)
        with self.assertRaises(UserError):
            await self.svc.publisher.republish(GID, self.pid, change_summary="无祖先能力直发")
        self.assertNotIn("Show/S01/PrivateNoAnc.mkv", {i["path"] for i in self._manifest()["items"]})
        self.assertEqual(self.put_calls, [])

    async def test_r4_p1_multi_dir_transient_empty_chain_retries_without_shrinking_manifest(self):
        """四轮 P1-1：多选目录 A 正常、B 临时返回空祖先链 → 绝不发 PUT、绝不缩减清单与保种，保留 full batch 退避重试。"""
        with mock.patch.object(rapid_group_sync, "RETRY_BACKOFFS", (0.0, 0.0)):
            self._add_node("600", "DirBParent", True, "0")
            self._add_node("601", "DirB", True, "600")
            self._add_node("602", "B01.mkv", False, "601", size=600, sha1=self.sha_d, pickcode="pc602")
            post = await self.svc.publisher.publish(
                GID, drive_id=1, parent_id="100",
                items=[
                    {"id": "200", "name": "Show", "is_dir": True, "parent_id": "100"},
                    {"id": "601", "name": "DirB", "is_dir": True, "parent_id": "600"},
                ],
                title="MultiDir", is_series=True,
            )
            pid2 = post["post_id"]
            self.put_calls.clear()
            before_seed = dict(self.svc.seed.get(GID, pid2)["items"])

            # 模拟 DirB(601) 第 1 次（_source_missing）和第 2 次（scan_selection）都返回空链，第 3 次恢复
            orig_anc = self._get_ancestors
            b_calls = [0]

            async def flaky_anc(folder_id):
                if str(folder_id) == "601":
                    b_calls[0] += 1
                    if b_calls[0] in (1, 3):
                        return []
                return await orig_anc(folder_id)

            self.drive.get_ancestors = flaky_anc
            # 第 1 轮：_source_missing 撞到 DirB 空链 → 必须 502 重试，绝不发 PUT / 删保种
            batch = rapid_group_sync._Batch(self.svc.gstore.load_post_file(GID, "series", pid2)["source_epoch"])
            batch.mark_full()
            self.svc.sync._batches[(GID, pid2)] = batch
            res1 = await self.svc.sync.run_sync(GID, pid2, auto=True)
            self.assertTrue(res1.get("retry_scheduled"))
            self.assertEqual(self.put_calls, [])
            self.assertEqual(self.svc.seed.get(GID, pid2)["items"], before_seed)
            # 第 2 轮（退避重试）：_source_missing(b_calls=2) 通过，但 scan_selection(b_calls=3) 撞到空链 → 仍 502 不发 PUT
            # 取消自动后台，手动单步验证第 2 轮同样被 scan_selection 严守拦下
            for t in list(self.svc.sync._pending.values()):
                t.cancel()
            self.svc.sync._pending.clear()
            self.svc.sync._dirty.discard((GID, pid2))
            self.svc.sync._retry_due.pop((GID, pid2), None)
            res2 = await self.svc.sync.run_sync(GID, pid2, auto=True)
            self.assertTrue(res2.get("retry_scheduled"))
            self.assertEqual(self.put_calls, [])
            self.assertEqual(self.svc.seed.get(GID, pid2)["items"], before_seed)
            # 第 3 轮：恢复正常，新增 B02.mkv 成功发布，A 与 B 全量保留
            self._add_node("603", "B02.mkv", False, "601", size=610, sha1=SHA_A, pickcode="pc603")
            await self._drain_pending(pid2)
            paths = {i["path"] for i in self.svc.gstore.load_post_file(GID, "manifests", pid2)["manifest"]["items"]}
            self.assertIn("Show/S01/E01.mkv", paths)
            self.assertIn("DirB/B01.mkv", paths)
            self.assertIn("DirB/B02.mkv", paths)

    async def test_r4_p1_source_switch_committed_refresh_watch_502_and_cancel_compensates(self):
        """四轮 P1-2：换源已提交后 refresh_watch 遇 502 或被取消 → 保留 needs_resync，恢复监听后自动补偿全扫不漏新文件。"""
        with mock.patch.object(rapid_group_sync, "RETRY_BACKOFFS", (0.01, 0.01)):
            # 场景 A：换源提交成功，但 refresh_watch 首次 502 失败，期间新源新增 B02.mkv
            self._add_node("500", "OtherShow", True, "100")
            self._add_node("501", "B01.mkv", False, "500", size=123, sha1=self.sha_c, pickcode="pc501")
            orig_prep = self.svc.sync.prepare
            prep_calls = [0]

            async def flaky_prep(gid, pid, **kw):
                prep_calls[0] += 1
                if prep_calls[0] == 1:
                    raise UserError("115 502", 502)
                return await orig_prep(gid, pid, **kw)

            self.svc.sync.prepare = flaky_prep
            await self.svc.publisher.republish(
                GID, self.pid, drive_id=1, parent_id="100",
                items=[{"id": "500", "name": "OtherShow", "is_dir": True, "parent_id": "100"}],
                change_summary="换源为 B（刷新 502）",
            )
            self.assertTrue(self._local().get("needs_resync"))
            # 监听恢复前，新源 B 写入 B02.mkv
            self._add_node("502", "B02.mkv", False, "500", size=456, sha1=self.sha_d, pickcode="pc502")
            await self._drain_pending()
            self.assertFalse(self._local().get("needs_resync"))
            self.assertEqual({i["path"] for i in self._manifest()["items"]}, {"OtherShow/B01.mkv", "OtherShow/B02.mkv"})

            # 场景 B：换源为 C 已提交落盘，但在等待 refresh_watch 时任务被取消 → 仍保留 needs_resync 并自动补偿 C02.mkv
            self._add_node("550", "ThirdShow", True, "100")
            self._add_node("551", "C01.mkv", False, "550", size=200, sha1=SHA_A, pickcode="pc551")
            entered = asyncio.Event()
            never = asyncio.Event()
            cancel_once = [True]

            async def blocking_prep(gid, pid, **kw):
                if cancel_once[0]:
                    cancel_once[0] = False
                    entered.set()
                    await self._wait(never)
                return await orig_prep(gid, pid, **kw)

            self.svc.sync.prepare = blocking_prep
            task = asyncio.create_task(self.svc.publisher.republish(
                GID, self.pid, drive_id=1, parent_id="100",
                items=[{"id": "550", "name": "ThirdShow", "is_dir": True, "parent_id": "100"}],
                change_summary="换源为 C（刷新时取消）",
            ))
            await self._wait(entered)
            task.cancel()
            with self.assertRaises(asyncio.CancelledError):
                await task
            self.assertTrue(self._local().get("needs_resync"))
            self._add_node("552", "C02.mkv", False, "550", size=222, sha1=self.sha_d, pickcode="pc552")
            await self._drain_pending()
            self.assertFalse(self._local().get("needs_resync"))
            self.assertEqual({i["path"] for i in self._manifest()["items"]}, {"ThirdShow/C01.mkv", "ThirdShow/C02.mkv"})

    async def test_r4_p1_swapped_roots_event_during_refresh_watch_is_not_lost(self):
        """四轮 P1-3：同内容根目录 Alpha/Beta 互换，refresh_watch 阻塞期间新路径收到上传事件 → 刷新后重放不丢文件。"""
        self._add_node("600", "AlphaParent", True, "0")
        self._add_node("601", "Alpha", True, "600")
        self._add_node("602", "Same.mkv", False, "601", size=100, sha1=SHA_A, pickcode="pc602")
        self._add_node("700", "BetaParent", True, "0")
        self._add_node("701", "Beta", True, "700")
        self._add_node("702", "Same.mkv", False, "701", size=100, sha1=SHA_A, pickcode="pc702")
        post = await self.svc.publisher.publish(
            GID, drive_id=1, parent_id="600",
            items=[
                {"id": "601", "name": "Alpha", "is_dir": True, "parent_id": "600"},
                {"id": "701", "name": "Beta", "is_dir": True, "parent_id": "700"},
            ],
            title="SwappedWindow", is_series=True,
        )
        pid2 = post["post_id"]
        self.tree_nodes["601"].name = "Beta"
        self.tree_nodes["701"].name = "Alpha"

        prep_entered = asyncio.Event()
        release_prep = asyncio.Event()
        orig_prep = self.svc.sync.prepare

        async def gated_prep(gid, pid, **kw):
            prep_entered.set()
            await self._wait(release_prep)
            return await orig_prep(gid, pid, **kw)

        self.svc.sync.prepare = gated_prep
        sync_task = asyncio.create_task(self.svc.sync.sync_now(GID, pid2))
        await self._wait(prep_entered)

        # 在 refresh_watch 尚未写回新 watch_paths 期间，新路径 /AlphaParent/Beta/New.mkv 收到上传事件
        self._add_node("609", "New.mkv", False, "601", size=333, sha1=self.sha_d, pickcode="pc609")
        await self.bus.emit("after_upload", {
            "drive_config_id": 1, "remote_path": "/AlphaParent/Beta/New.mkv", "filename": "New.mkv",
            "file_size": 333, "result_file_id": "609", "result_parent_id": "601",
            "result_content_hash": self.sha_d, "result_download_id": "pc609",
        })
        await asyncio.sleep(0)

        release_prep.set()
        await sync_task
        await self._drain_pending(pid2)
        paths = {i["path"] for i in self.svc.gstore.load_post_file(GID, "manifests", pid2)["manifest"]["items"]}
        self.assertIn("Beta/New.mkv", paths)

    async def test_r4_p2_stable_duplicate_roots_do_not_re_prepare_on_unchanged_full_scan(self):
        """四轮 P2-1：稳定的同名根目录在无变化全扫时不再重复触发 refresh_watch / prepare。"""
        self._add_node("600", "Archive", True, "0")
        self._add_node("601", "Show", True, "600")
        self._add_node("602", "Arc.mkv", False, "601", size=600, sha1=self.sha_d, pickcode="pc602")
        post = await self.svc.publisher.publish(
            GID, drive_id=1, parent_id="100",
            items=[
                {"id": "200", "name": "Show", "is_dir": True, "parent_id": "100"},
                {"id": "601", "name": "Show", "is_dir": True, "parent_id": "600"},
            ],
            title="StableDup", is_series=True,
        )
        pid2 = post["post_id"]
        refresh_spy = mock.AsyncMock(wraps=self.svc.sync.refresh_watch)
        self.svc.sync.refresh_watch = refresh_spy
        res = await self.svc.sync.sync_now(GID, pid2)
        self.assertFalse(res["changed"])
        refresh_spy.assert_not_called()

    async def test_r5_p1_multi_dir_truncated_wrong_tail_chain_retries_without_shrinking(self):
        """五轮 P1-1：多选目录 B 返回非空但末尾 ID 错误的残缺祖先链 → 绝不缩减清单与保种，按 502 重试恢复。"""
        with mock.patch.object(rapid_group_sync, "RETRY_BACKOFFS", (0.0, 0.0)):
            self._add_node("600", "DirBParent", True, "0")
            self._add_node("601", "DirB", True, "600")
            self._add_node("602", "B01.mkv", False, "601", size=600, sha1=self.sha_d, pickcode="pc602")
            post = await self.svc.publisher.publish(
                GID, drive_id=1, parent_id="100",
                items=[
                    {"id": "200", "name": "Show", "is_dir": True, "parent_id": "100"},
                    {"id": "601", "name": "DirB", "is_dir": True, "parent_id": "600"},
                ],
                title="MultiTruncated", is_series=True,
            )
            pid2 = post["post_id"]
            self.put_calls.clear()
            before_seed = dict(self.svc.seed.get(GID, pid2)["items"])

            orig_anc = self._get_ancestors
            b_calls = [0]

            async def truncated_anc(folder_id):
                if str(folder_id) == "601":
                    b_calls[0] += 1
                    # 第 1 次（_source_missing）与第 3 次（scan_selection）返回非空残缺链（缺末尾 601）
                    if b_calls[0] in (1, 3):
                        return [{"id": "600", "name": "DirBParent"}]
                return await orig_anc(folder_id)

            self.drive.get_ancestors = truncated_anc
            batch = rapid_group_sync._Batch(self.svc.gstore.load_post_file(GID, "series", pid2)["source_epoch"])
            batch.mark_full()
            self.svc.sync._batches[(GID, pid2)] = batch
            res1 = await self.svc.sync.run_sync(GID, pid2, auto=True)
            self.assertTrue(res1.get("retry_scheduled"))
            self.assertEqual(self.put_calls, [])
            self.assertEqual(self.svc.seed.get(GID, pid2)["items"], before_seed)
            self.assertFalse(self.svc.gstore.load_post_file(GID, "series", pid2).get("source_missing"))

            # 第 2 轮：_source_missing(b_calls=2) 正常，scan_selection(b_calls=3) 撞到残缺尾 ID → 仍 502 不发 PUT
            for t in list(self.svc.sync._pending.values()):
                t.cancel()
            self.svc.sync._pending.clear()
            self.svc.sync._dirty.discard((GID, pid2))
            self.svc.sync._retry_due.pop((GID, pid2), None)
            res2 = await self.svc.sync.run_sync(GID, pid2, auto=True)
            self.assertTrue(res2.get("retry_scheduled"))
            self.assertEqual(self.put_calls, [])
            self.assertEqual(self.svc.seed.get(GID, pid2)["items"], before_seed)

            # 第 3 轮：恢复正常并发布新文件，A 与 B 完整保留
            self._add_node("603", "B02.mkv", False, "601", size=610, sha1=SHA_A, pickcode="pc603")
            await self._drain_pending(pid2)
            paths = {i["path"] for i in self.svc.gstore.load_post_file(GID, "manifests", pid2)["manifest"]["items"]}
            self.assertIn("Show/S01/E01.mkv", paths)
            self.assertIn("DirB/B01.mkv", paths)
            self.assertIn("DirB/B02.mkv", paths)

    async def test_r5_p1_sync_now_prescanned_root_rename_cancel_during_refresh_recovers(self):
        """五轮 P1-2：根改名经 sync_now() 复用 scanned 发布，提交后在 refresh_watch 期间被取消 → 自动恢复监听并补偿新文件。"""
        with mock.patch.object(rapid_group_sync, "RETRY_BACKOFFS", (0.01, 0.01)):
            self.tree_nodes["200"].name = "ShowV2"
            entered = asyncio.Event()
            never = asyncio.Event()
            orig_prep = self.svc.sync.prepare
            cancel_once = [True]

            async def blocking_prep(gid, pid, **kw):
                if cancel_once[0]:
                    cancel_once[0] = False
                    entered.set()
                    await self._wait(never)
                return await orig_prep(gid, pid, **kw)

            self.svc.sync.prepare = blocking_prep
            task = asyncio.create_task(self.svc.sync.sync_now(GID, self.pid))
            await self._wait(entered)
            task.cancel()
            with self.assertRaises(asyncio.CancelledError):
                await task

            # 提交已落盘，监听尚未刷新：磁盘保留 watch_dirty + needs_resync，且本进程已排监听恢复任务
            self.assertTrue(self._local().get("watch_dirty"))
            self.assertTrue(self._local().get("needs_resync"))
            self.assertIn((GID, self.pid), self.svc.sync._watch_retry_tasks)

            # 恢复窗口内新增文件 → 监听恢复后自动触发补偿全扫，将其纳入清单并清除标记
            self._add_node("399", "MissedDuringCancel.mkv", False, "201", size=505, sha1=self.sha_d, pickcode="pc399")
            await self._drain_pending()
            local = self._local()
            self.assertFalse(local.get("watch_dirty"))
            self.assertFalse(local.get("needs_resync"))
            self.assertEqual(local["watch_paths"][0]["path"], "Media/ShowV2")
            self.assertIn("ShowV2/S01/MissedDuringCancel.mkv", {i["path"] for i in self._manifest()["items"]})

    async def test_r5_p1_restart_recovery_covers_stale_watch_502_and_mid_compensation_restart(self):
        """五轮 P1-3 场景 A/B/C：重启消费 watch_dirty（即使旧 watch_paths 完整）、启动遇 502 自动退避、补偿扫描前再次重启不丢责任。"""
        with mock.patch.object(rapid_group_sync, "RETRY_BACKOFFS", (0.01, 0.01)):
            # 场景 A + B：磁盘仍有完整的旧 watch_paths (Media/Show)，但存在 watch_dirty=True & needs_resync=True；
            # 实际目录已改名为 ShowV2 并新增文件，且重启后首次 prepare() 遭遇 502
            self.tree_nodes["200"].name = "ShowV2"
            self._add_node("388", "AfterRestart.mkv", False, "201", size=444, sha1=self.sha_d, pickcode="pc388")
            local = self._local()
            local["watch_dirty"] = True
            local["needs_resync"] = True
            self.svc.gstore.save_post_file(GID, "series", self.pid, local)

            orig_prep = self.svc.sync.prepare
            calls = [0]

            async def flaky_startup_prep(gid, pid, **kw):
                calls[0] += 1
                if calls[0] == 1:
                    raise UserError("115 502", 502)
                return await orig_prep(gid, pid, **kw)

            self.svc.sync.prepare = flaky_startup_prep
            await self.svc.sync._prepare_missing()
            # 首次 502 后必须已排定后台 watch retry
            self.assertIn((GID, self.pid), self.svc.sync._watch_retry_tasks)
            await self._drain_pending()
            self.assertEqual(self._local()["watch_paths"][0]["path"], "Media/ShowV2")
            self.assertFalse(self._local().get("watch_dirty"))
            self.assertFalse(self._local().get("needs_resync"))
            self.assertIn("ShowV2/S01/AfterRestart.mkv", {i["path"] for i in self._manifest()["items"]})

            # 场景 C：监听已恢复（watch_dirty 已清，watch_paths 指向 ShowV2），但补偿全扫尚未跑完就重启
            self.svc.sync.prepare = orig_prep
            self._add_node("389", "SecondRestart.mkv", False, "202", size=445, sha1=SHA_A, pickcode="pc389")
            with mock.patch.object(rapid_group_sync, "DEBOUNCE_SECONDS", 60.0):
                local = self._local()
                local["watch_dirty"] = True
                local["needs_resync"] = True
                self.svc.gstore.save_post_file(GID, "series", self.pid, local)
                await self.svc.sync.prepare(GID, self.pid)
                # 监听恢复成功：watch_dirty 已清除，但补偿全扫尚未执行 → needs_resync 必须仍在磁盘上！
                self.assertFalse(self._local().get("watch_dirty"))
                self.assertTrue(self._local().get("needs_resync"))
                # 模拟进程退出（取消内存定时任务、清空内存批），磁盘保留 needs_resync=True
                for t in list(self.svc.sync._pending.values()):
                    t.cancel()
                self.svc.sync._pending.clear()
                self.svc.sync._batches.clear()
                self.svc.sync._dirty.clear()

            # 再次启动 _prepare_missing()：识别 needs_resync=True，立刻排补偿全扫，完成后清除标记
            await self.svc.sync._prepare_missing()
            await self._drain_pending()
            self.assertFalse(self._local().get("needs_resync"))
            self.assertIn("ShowV2/S02/SecondRestart.mkv", {i["path"] for i in self._manifest()["items"]})

    async def test_r6_p0_subdir_deleted_mid_recursive_walk_root_fallback_never_publishes(self):
        """六轮 P0-1：全扫 Show(200) 已收集子目录 S01(201)，递归读 S01 前 S01 被删且 115 回落根列表 → 绝不发布私人文件。"""
        with mock.patch.object(rapid_group_sync, "RETRY_BACKOFFS", (0.0,)):
            self._add_node("999", "PrivateRootFile.mkv", False, "0", size=888, sha1=self.sha_d, pickcode="pc999")
            orig_list = self._list_files
            deleted_once = [False]

            async def list_delete_mid_walk(parent_id="0"):
                # 当递归走到 S01(201) 时模拟 S01 刚被删、115 对失效 cid=201 回落返回根目录私人文件且伪装 parent_id="201"
                if str(parent_id) == "201" and not deleted_once[0]:
                    deleted_once[0] = True
                    self.tree_nodes.pop("201", None)
                    self.tree_nodes.pop("301", None)
                    self.list_calls.append("201")
                    return [types.SimpleNamespace(
                        id="999", name="PrivateRootFile.mkv", is_dir=False, parent_id="201",
                        size=888, content_hash=self.sha_d, download_id="pc999",
                    )]
                return await orig_list(parent_id)

            self.drive.list_files = list_delete_mid_walk
            batch = rapid_group_sync._Batch(self._local()["source_epoch"])
            batch.mark_full()
            self.svc.sync._batches[(GID, self.pid)] = batch
            res = await self.svc.sync.run_sync(GID, self.pid, auto=True)
            self.assertTrue(res.get("retry_scheduled"))
            self.assertEqual(self.put_calls, [])
            # 重试后 S01 已不在 Show(200) 下，干净发布移除 S01，绝不含 PrivateRootFile.mkv
            await self._drain_pending()
            paths = {i["path"] for i in self._manifest()["items"]}
            self.assertNotIn("Show/S01/PrivateRootFile.mkv", paths)
            self.assertNotIn("Show/S01/E01.mkv", paths)
            self.assertIn("Show/S02/E01.mkv", paths)
            self.assertTrue(all(
                e["pickcode"] != "pc999" for e in (self._seeding() or {}).get("items", {}).values()
            ))

    async def test_r6_p1_prepare_rejects_wrong_tail_id_and_preserves_watch_dirty(self):
        """六轮 P1-1①：prepare() 收到名称非空但尾 ID 不等于请求父目录的残缺链 → 报 502、不写错误监听、保留 watch_dirty。"""
        local = self._local()
        local["watch_dirty"] = True
        local["needs_resync"] = True
        self.svc.gstore.save_post_file(GID, "series", self.pid, local)

        orig_anc = self._get_ancestors

        async def wrong_tail_anc(folder_id):
            if str(folder_id) == "100":
                return [{"id": "99", "name": "WrongParent"}]
            return await orig_anc(folder_id)

        self.drive.get_ancestors = wrong_tail_anc
        with self.assertRaises(UserError) as cm:
            await self.svc.sync.prepare(GID, self.pid)
        self.assertEqual(cm.exception.status, 502)
        self.assertTrue(self._local().get("watch_dirty"))
        self.assertTrue(self._local().get("needs_resync"))
        self.assertEqual(self._local()["watch_paths"][0]["path"], "Media/Show")

    async def test_r6_p1_missing_parent_empty_or_malformed_chain_retries_without_source_missing(self):
        """六轮 P1-1②：非根父目录返回空链或缺 ID 残缺链且列表找不到选中项 → 按 502 重试，绝不永久置 source_missing。"""
        with mock.patch.object(rapid_group_sync, "RETRY_BACKOFFS", (0.0,)):
            orig_list = self._list_files
            orig_anc = self._get_ancestors
            for bad_chain in ([], [{"name": "Media"}]):
                with self.subTest(bad_chain=bad_chain):
                    async def empty_list(parent_id="0"):
                        if str(parent_id) == "100":
                            return []
                        return await orig_list(parent_id)

                    async def bad_anc(folder_id):
                        if str(folder_id) in ("100", "200"):
                            return list(bad_chain)
                        return await orig_anc(folder_id)

                    self.drive.list_files = empty_list
                    self.drive.get_ancestors = bad_anc
                    batch = rapid_group_sync._Batch(self._local()["source_epoch"])
                    batch.mark_full()
                    self.svc.sync._batches[(GID, self.pid)] = batch
                    res = await self.svc.sync.run_sync(GID, self.pid, auto=True)
                    self.assertTrue(res.get("retry_scheduled"))
                    self.assertFalse(self._local().get("source_missing"))
                    # 清理后台任务供下一 subtest 独立验证
                    for t in list(self.svc.sync._pending.values()):
                        t.cancel()
                    self.svc.sync._pending.clear()
                    self.svc.sync._retries.clear()
                    self.svc.sync._retry_due.clear()
                    self.svc.sync._dirty.clear()
                    self.svc.sync._batches.clear()

    async def test_r6_p1_stale_swapped_prepare_after_source_switch_never_replays_or_clears_new_resync(self):
        """六轮 P1-2：同内容根互换进入无变化 refresh_watch 阻塞，期间换源为 B 且 B 留有 needs_resync，再放行旧 A → 绝不重放到 B 或误清 B 的 needs_resync。"""
        self._add_node("600", "AlphaParent", True, "0")
        self._add_node("601", "Alpha", True, "600")
        self._add_node("602", "Same.mkv", False, "601", size=100, sha1=SHA_A, pickcode="pc602")
        self._add_node("700", "BetaParent", True, "0")
        self._add_node("701", "Beta", True, "700")
        self._add_node("702", "Same.mkv", False, "701", size=100, sha1=SHA_A, pickcode="pc702")
        self._add_node("500", "SourceB", True, "100")
        self._add_node("501", "B01.mkv", False, "500", size=123, sha1=self.sha_c, pickcode="pc501")

        post = await self.svc.publisher.publish(
            GID, drive_id=1, parent_id="600",
            items=[
                {"id": "601", "name": "Alpha", "is_dir": True, "parent_id": "600"},
                {"id": "701", "name": "Beta", "is_dir": True, "parent_id": "700"},
            ],
            title="StaleTokenGuard", is_series=True,
        )
        pid2 = post["post_id"]
        # 互换名称使 sync_now 进入无变化根改名 refresh_watch，并把旧 A 的 get_ancestors 阻塞在网盘请求
        self.tree_nodes["601"].name = "Beta"
        self.tree_nodes["701"].name = "Alpha"
        old_entered = asyncio.Event()
        release_old = asyncio.Event()
        orig_anc = self._get_ancestors
        base_gen = self.svc.sync._prepare_gen.get((GID, pid2), 0)
        blocked_once = [False]

        async def gate_old_prepare(folder_id):
            # 仅在 old_sync 真正进入 refresh_watch() -> prepare()（_prepare_gen 递增后）查 600 时阻塞
            if (str(folder_id) == "600" and not blocked_once[0]
                    and self.svc.sync._prepare_gen.get((GID, pid2), 0) > base_gen):
                blocked_once[0] = True
                old_entered.set()
                await self._wait(release_old)
            return await orig_anc(folder_id)

        self.drive.get_ancestors = gate_old_prepare
        old_sync = asyncio.create_task(self.svc.sync.sync_now(GID, pid2))
        await self._wait(old_entered)

        # 在旧 A 阻塞期间，先在网盘 1 发出一条早于 B 的虚假事件进入旧 A 的缓冲，再换源为 B
        await self.bus.emit("after_upload", {
            "drive_config_id": 1, "remote_path": "/Media/SourceB/StaleGhost.mkv", "filename": "StaleGhost.mkv",
            "file_size": 999, "result_file_id": "599", "result_parent_id": "500",
            "result_content_hash": self.sha_d, "result_download_id": "pc599",
        })
        await asyncio.sleep(0)
        await self.svc.publisher.republish(
            GID, pid2, drive_id=1, parent_id="100",
            items=[{"id": "500", "name": "SourceB", "is_dir": True, "parent_id": "100"}],
            change_summary="换源为 B",
        )
        # 人为给新源 B 保留 needs_resync=True，确认旧 A 释放后绝不能清掉它、也不能重放 StaleGhost.mkv
        local_b = self.svc.gstore.load_post_file(GID, "series", pid2)
        local_b["needs_resync"] = True
        self.svc.gstore.save_post_file(GID, "series", pid2, local_b)
        self.svc.sync._batches.pop((GID, pid2), None)

        release_old.set()
        await old_sync
        self.assertTrue(self.svc.gstore.load_post_file(GID, "series", pid2).get("needs_resync"))
        self.assertNotIn((GID, pid2), self.svc.sync._batches)
        self.assertEqual(
            {i["path"] for i in self.svc.gstore.load_post_file(GID, "manifests", pid2)["manifest"]["items"]},
            {"SourceB/B01.mkv"},
        )

    async def test_r6_p1_exhausted_compensation_scan_forced_full_on_next_tier1_event(self):
        """六轮 P1-3：补偿全扫重试耗尽后，后续收到另一目录 Tier 1 事件必须强制全扫补齐遗漏文件，再清除 needs_resync。"""
        with mock.patch.object(rapid_group_sync, "RETRY_BACKOFFS", (0.0,)):
            # 模拟监听缺失期间遗漏了 S01/MissedA.mkv，磁盘保留 needs_resync=True
            self._add_node("351", "MissedA.mkv", False, "201", size=351, sha1=self.sha_d, pickcode="pc351")
            local = self._local()
            local["needs_resync"] = True
            self.svc.gstore.save_post_file(GID, "series", self.pid, local)

            # 补偿全扫连续 502 至重试耗尽（停手，但磁盘保留 needs_resync=True）
            orig_scan = self.svc.publisher._scan
            self.svc.publisher._scan = mock.AsyncMock(side_effect=UserError("115 502", 502))
            batch = rapid_group_sync._Batch(self._local()["source_epoch"])
            batch.mark_full()
            self.svc.sync._batches[(GID, self.pid)] = batch
            await self.svc.sync.run_sync(GID, self.pid, auto=True)
            await self._drain_pending()
            self.assertTrue(self._local().get("needs_resync"))
            self.assertNotIn("Show/S01/MissedA.mkv", {i["path"] for i in self._manifest()["items"]})

            # 网盘恢复，随后 S02 收到完整 Tier 1 事件 NewB.mkv → 必须按 needs_resync 强制全扫，同时补齐 MissedA 与 NewB
            self.svc.publisher._scan = orig_scan
            sha_e = "e" * 40
            self._add_node("352", "NewB.mkv", False, "202", size=352, sha1=sha_e, pickcode="pc352")
            await self.bus.emit("after_upload", {
                "drive_config_id": 1, "remote_path": "/Media/Show/S02/NewB.mkv", "filename": "NewB.mkv",
                "file_size": 352, "result_file_id": "352", "result_parent_id": "202",
                "result_content_hash": sha_e, "result_download_id": "pc352",
            })
            await self._drain_pending()
            paths = {i["path"] for i in self._manifest()["items"]}
            self.assertIn("Show/S01/MissedA.mkv", paths)
            self.assertIn("Show/S02/NewB.mkv", paths)
            self.assertFalse(self._local().get("needs_resync"))

    async def test_r6_p2_same_source_root_rename_cancelled_before_commit_recovers_watch(self):
        """六轮 P2-1：同源根改名全扫在提交落盘前被取消 → 仍持久化 watch_dirty 并恢复监听，后续新路径事件可命中。"""
        with mock.patch.object(rapid_group_sync, "RETRY_BACKOFFS", (0.01, 0.01)):
            self.tree_nodes["200"].name = "ShowV3"
            put_entered = asyncio.Event()
            never = asyncio.Event()
            orig_put = self.svc.publisher._put
            cancel_once = [True]

            async def blocking_put(*a, **kw):
                if cancel_once[0]:
                    cancel_once[0] = False
                    put_entered.set()
                    await self._wait(never)
                return await orig_put(*a, **kw)

            self.svc.publisher._put = blocking_put
            task = asyncio.create_task(self.svc.sync.sync_now(GID, self.pid))
            await self._wait(put_entered)
            task.cancel()
            with self.assertRaises(asyncio.CancelledError):
                await task

            # 提交前取消：外层 finally 仍识别已检测到的根改名，持久化 watch_dirty 并安排监听恢复
            self.assertTrue(self._local().get("watch_dirty"))
            await self._drain_pending()
            self.assertFalse(self._local().get("watch_dirty"))
            self.assertEqual(self._local()["watch_paths"][0]["path"], "Media/ShowV3")

            # 恢复后新路径 Tier 1 事件可正常 0 请求命中
            self.list_calls.clear()
            await self.bus.emit("after_upload", {
                "drive_config_id": 1, "remote_path": "/Media/ShowV3/S01/After.mkv", "filename": "After.mkv",
                "file_size": 400, "result_file_id": "360", "result_parent_id": "201",
                "result_content_hash": self.sha_d, "result_download_id": "pc360",
            })
            await self._drain_pending()
            self.assertEqual(self.list_calls, [])
            self.assertIn("ShowV3/S01/After.mkv", {i["path"] for i in self._manifest()["items"]})

    async def test_r7_p0_watched_root_moved_mid_recursive_walk_never_publishes_private_files(self):
        """七轮 P0-1a：根目录列表校验结束后、递归 S01 前整个 Show(200) 移入 Private(800) 并放入私人文件 → 绝不发布私人文件。"""
        with mock.patch.object(rapid_group_sync, "RETRY_BACKOFFS", (0.0,)):
            self._add_node("800", "Private", True, "0")
            orig_list = self._list_files
            moved_once = [False]

            async def list_move_root_mid_walk(parent_id="0"):
                # 当递归进入 S01(201) 前模拟整个 Show(200) 刚被移到 Private(800) 并写入私人文件
                if str(parent_id) == "201" and not moved_once[0]:
                    moved_once[0] = True
                    self.tree_nodes["200"].parent_id = "800"
                    self._add_node("888", "PrivateWalkDoc.pdf", False, "201", size=777, sha1=self.sha_d, pickcode="pc888")
                return await orig_list(parent_id)

            self.drive.list_files = list_move_root_mid_walk
            batch = rapid_group_sync._Batch(self._local()["source_epoch"])
            batch.mark_full()
            self.svc.sync._batches[(GID, self.pid)] = batch
            res = await self.svc.sync.run_sync(GID, self.pid, auto=True)
            self.assertTrue(res.get("retry_scheduled"))
            self.assertEqual(self.put_calls, [])
            await self._drain_pending()
            self.assertTrue(self._local()["source_missing"])
            paths = {i["path"] for i in self._manifest()["items"]}
            self.assertNotIn("Show/S01/PrivateWalkDoc.pdf", paths)
            self.assertEqual(self.put_calls, [])
            self.assertTrue(all(
                e["pickcode"] != "pc888" for e in (self._seeding() or {}).get("items", {}).values()
            ))

    async def test_r7_p0_tier2_dir_moved_between_verify_and_list_never_publishes_private_files(self):
        """七轮 P0-1b：Tier 2 前置祖先校验通过后、list_files 返回前目标子目录移入 Private → 后置复核拒绝消费越界列表。"""
        self._add_node("800", "Private", True, "0")
        orig_list = self._list_files
        moved_once = [False]

        async def list_move_s01_during_call(parent_id="0"):
            if str(parent_id) == "201" and not moved_once[0]:
                moved_once[0] = True
                # 前置 _verify_dir_chain 已通过；在列表读取窗口内 S01(201) 移入 Private(800) 且加入私人文件
                self.tree_nodes["201"].parent_id = "800"
                self._add_node("889", "PrivateWindow.mkv", False, "201", size=789, sha1=self.sha_d, pickcode="pc889")
            return await orig_list(parent_id)

        self.drive.list_files = list_move_s01_during_call
        # 缺 pickcode 触发 Tier 2
        await self.bus.emit("after_upload", {
            "drive_config_id": 1, "remote_path": "/Media/Show/S01/E02.mkv", "filename": "E02.mkv",
            "file_size": 400, "result_file_id": "304", "result_parent_id": "201",
            "result_content_hash": self.sha_d,
        })
        await self._drain_pending()
        paths = {i["path"] for i in self._manifest()["items"]}
        self.assertNotIn("Show/S01/PrivateWindow.mkv", paths)
        self.assertNotIn("Show/S01/E01.mkv", paths)
        self.assertIn("Show/S02/E01.mkv", paths)
        self.assertTrue(all(
            e["pickcode"] != "pc889" for e in (self._seeding() or {}).get("items", {}).values()
        ))

    async def test_r7_p1_multi_selection_confirmed_moved_root_with_deleted_parent_does_not_block_healthy_root(self):
        """七轮 P1-1：多选 A/B，A 移至根目录且原父目录删除（含失效 cid 回落），B 正常新增 → 跳过 A，B 完成同步且不发布 A 越界文件。"""
        self._add_node("600", "OtherParent", True, "0")
        self._add_node("601", "Drama", True, "600")
        self._add_node("602", "D01.mkv", False, "601", size=600, sha1=self.sha_c, pickcode="pc602")
        post = await self.svc.publisher.publish(
            GID, drive_id=1, parent_id="100",
            items=[
                {"id": "200", "name": "Show", "is_dir": True, "parent_id": "100"},
                {"id": "601", "name": "Drama", "is_dir": True, "parent_id": "600"},
            ],
            title="MultiOneMoved", is_series=True,
        )
        pid2 = post["post_id"]

        # A(Show 200) 移至根 '0'、原父目录 Media(100) 删除并放入私人文件；B(Drama 601) 正常新增 D02.mkv
        self.tree_nodes["200"].parent_id = "0"
        self.tree_nodes.pop("100")
        self._add_node("890", "MovedSecret.mkv", False, "201", size=900, sha1=self.sha_d, pickcode="pc890")
        self._add_node("603", "D02.mkv", False, "601", size=610, sha1=SHA_A, pickcode="pc603")

        # 模拟 115 失效 cid=100 回落返回根目录列表并伪装 parent_id="100"
        orig_list = self._list_files

        async def list_with_fallback(parent_id="0"):
            if str(parent_id) == "100":
                return [
                    types.SimpleNamespace(
                        id=n.id, name=n.name, is_dir=n.is_dir, parent_id="100",
                        size=n.size, content_hash=n.content_hash, download_id=n.download_id,
                    )
                    for n in self.tree_nodes.values() if n.parent_id == "0"
                ]
            return await orig_list(parent_id)

        self.drive.list_files = list_with_fallback
        res = await self.svc.sync.sync_now(GID, pid2)
        self.assertTrue(res["changed"])
        paths = {i["path"] for i in self.svc.gstore.load_post_file(GID, "manifests", pid2)["manifest"]["items"]}
        self.assertEqual(paths, {"Drama/D01.mkv", "Drama/D02.mkv"})
        self.assertNotIn("Show/S01/MovedSecret.mkv", paths)

    async def test_r7_p2_root_rename_cancelled_mid_deep_walk_still_recovers_watch(self):
        """七轮 P2-1：已读到新根名，任务在深层子目录递归 list_files 时被取消 → 仍持久化 watch_dirty 并恢复监听，新路径事件可命中。"""
        with mock.patch.object(rapid_group_sync, "RETRY_BACKOFFS", (0.01, 0.01)):
            self.tree_nodes["200"].name = "ShowDeepV4"
            walk_entered = asyncio.Event()
            never = asyncio.Event()
            orig_list = self._list_files
            cancel_once = [True]

            async def list_block_deep(parent_id="0"):
                # 顶层 100 已读完（scanned_roots 已记录 ShowDeepV4），深层 201 递归期间挂起并取消
                if str(parent_id) == "201" and cancel_once[0]:
                    cancel_once[0] = False
                    walk_entered.set()
                    await self._wait(never)
                return await orig_list(parent_id)

            self.drive.list_files = list_block_deep
            task = asyncio.create_task(self.svc.sync.sync_now(GID, self.pid))
            await self._wait(walk_entered)
            task.cancel()
            with self.assertRaises(asyncio.CancelledError):
                await task

            self.assertTrue(self._local().get("watch_dirty"))
            self.assertTrue(self._local().get("needs_resync"))
            await self._drain_pending()
            self.assertFalse(self._local().get("watch_dirty"))
            self.assertFalse(self._local().get("needs_resync"))
            self.assertEqual(self._local()["watch_paths"][0]["path"], "Media/ShowDeepV4")

            self.list_calls.clear()
            await self.bus.emit("after_upload", {
                "drive_config_id": 1, "remote_path": "/Media/ShowDeepV4/S01/AfterDeep.mkv", "filename": "AfterDeep.mkv",
                "file_size": 400, "result_file_id": "361", "result_parent_id": "201",
                "result_content_hash": self.sha_d, "result_download_id": "pc361",
            })
            await self._drain_pending()
            self.assertEqual(self.list_calls, [])
            self.assertIn("ShowDeepV4/S01/AfterDeep.mkv", {i["path"] for i in self._manifest()["items"]})

    async def test_r8_p1_multi_selection_deleted_parent_never_lists_invalid_parent_in_source_missing_or_scan(self):
        """八轮 P1-1①：多选 A/B，A 已明确移出且原父目录删除，失效父目录 list_files 调用即失败 → sync_now 成功、0 次列举失效父目录、B 正常发布。"""
        self._add_node("600", "OtherParent", True, "0")
        self._add_node("601", "Drama", True, "600")
        self._add_node("602", "D01.mkv", False, "601", size=600, sha1=self.sha_c, pickcode="pc602")
        post = await self.svc.publisher.publish(
            GID, drive_id=1, parent_id="100",
            items=[
                {"id": "200", "name": "Show", "is_dir": True, "parent_id": "100"},
                {"id": "601", "name": "Drama", "is_dir": True, "parent_id": "600"},
            ],
            title="MultiNoInvalidList", is_series=True,
        )
        pid2 = post["post_id"]

        self.tree_nodes["200"].parent_id = "0"
        self.tree_nodes.pop("100")
        self._add_node("890", "MovedSecret.mkv", False, "201", size=900, sha1=self.sha_d, pickcode="pc890")
        self._add_node("603", "D02.mkv", False, "601", size=610, sha1=SHA_A, pickcode="pc603")

        orig_list = self._list_files
        invalid_parent_calls = 0

        async def list_fail_on_deleted_parent(parent_id="0"):
            nonlocal invalid_parent_calls
            if str(parent_id) == "100":
                invalid_parent_calls += 1
                raise RuntimeError("deleted cid 100 must not be listed")
            return await orig_list(parent_id)

        self.drive.list_files = list_fail_on_deleted_parent
        res = await self.svc.sync.sync_now(GID, pid2)
        self.assertTrue(res["changed"])
        self.assertEqual(invalid_parent_calls, 0)
        paths = {i["path"] for i in self.svc.gstore.load_post_file(GID, "manifests", pid2)["manifest"]["items"]}
        self.assertEqual(paths, {"Drama/D01.mkv", "Drama/D02.mkv"})
        self.assertNotIn("Show/S01/MovedSecret.mkv", paths)
        seeding_items = (self.svc.seed.get(GID, pid2) or {}).get("items", {})
        self.assertTrue(all(e["pickcode"] != "pc890" for e in seeding_items.values()))
        self.assertTrue(any(e["pickcode"] == "pc603" for e in seeding_items.values()))

    async def test_r8_p1_multi_selection_deleted_default_parent_allows_healthy_root_rename_and_restart_prepare(self):
        """八轮 P1-1②：多选 A 已移出且默认父目录删除后，B 改名与重启恢复监听均能成功建立新监听、清除补偿标记，后续 Hook 正常命中。"""
        self._add_node("600", "OtherParent", True, "0")
        self._add_node("601", "Drama", True, "600")
        self._add_node("602", "D01.mkv", False, "601", size=600, sha1=self.sha_c, pickcode="pc602")
        post = await self.svc.publisher.publish(
            GID, drive_id=1, parent_id="100",
            items=[
                {"id": "200", "name": "Show", "is_dir": True, "parent_id": "100"},
                {"id": "601", "name": "Drama", "is_dir": True, "parent_id": "600"},
            ],
            title="MultiWatchRecover", is_series=True,
        )
        pid2 = post["post_id"]

        # A(Show 200) 移至根目录且默认父目录 100 删除；B(Drama 601) 改名并新增文件
        self.tree_nodes["200"].parent_id = "0"
        self.tree_nodes.pop("100")
        self.tree_nodes["601"].name = "DramaNew"
        self._add_node("603", "D02.mkv", False, "601", size=610, sha1=SHA_A, pickcode="pc603")

        orig_list = self._list_files
        invalid_parent_calls = 0

        async def list_fail_on_deleted_parent(parent_id="0"):
            nonlocal invalid_parent_calls
            if str(parent_id) == "100":
                invalid_parent_calls += 1
                raise RuntimeError("deleted cid 100 must not be listed")
            return await orig_list(parent_id)

        self.drive.list_files = list_fail_on_deleted_parent

        # 阶段 1：B 改名同步触发 refresh_watch，默认父目录 100 仍已删除
        res = await self.svc.sync.sync_now(GID, pid2)
        self.assertTrue(res["changed"])
        self.assertEqual(invalid_parent_calls, 0)
        local = self.svc.gstore.load_post_file(GID, "series", pid2)
        self.assertEqual(local["parent_id"], "100")
        self.assertFalse(local.get("watch_dirty"))
        self.assertFalse(local.get("needs_resync"))
        self.assertEqual(local["watch_paths"], [
            {"path": "OtherParent/DramaNew", "dir": True, "id": "601", "root": "DramaNew", "parent_id": "600"},
        ])
        self.assertEqual(local["cached_path"], "OtherParent")
        self.assertEqual(self.svc.cache(GID)["alerts"], [])

        # 阶段 2：模拟重启恢复（watch_dirty + needs_resync 且监听被清空，默认父目录 100 仍已删除）
        local["watch_dirty"] = True
        local["needs_resync"] = True
        local.pop("watch_paths", None)
        local.pop("cached_path", None)
        self.svc.gstore.save_post_file(GID, "series", pid2, local)
        self.svc.sync.invalidate()

        self.ancestor_calls.clear()
        await self.svc.sync._prepare_missing()
        # prepare() 只查一次失效父目录 100（不因补齐 cached_path 重复查已失效的 default）
        self.assertEqual(self.ancestor_calls.count("100"), 1)
        await self._drain_pending(pid2)
        self.assertEqual(invalid_parent_calls, 0)
        local2 = self.svc.gstore.load_post_file(GID, "series", pid2)
        self.assertFalse(local2.get("watch_dirty"))
        self.assertFalse(local2.get("needs_resync"))
        self.assertEqual(local2["watch_paths"], [
            {"path": "OtherParent/DramaNew", "dir": True, "id": "601", "root": "DramaNew", "parent_id": "600"},
        ])
        self.assertEqual(local2["cached_path"], "OtherParent")
        self.assertEqual(self.svc.cache(GID)["alerts"], [])
        self.assertNotIn((GID, pid2), self.svc.sync._watch_retry_tasks)

        # 阶段 3：后续 B 新路径的 Tier 1 Hook 0 次 list_files 直接命中发布
        self.list_calls.clear()
        self._add_node("604", "D03.mkv", False, "601", size=620, sha1=self.sha_d, pickcode="pc604")
        await self.bus.emit("after_upload", {
            "drive_config_id": 1, "remote_path": "/OtherParent/DramaNew/D03.mkv", "filename": "D03.mkv",
            "file_size": 620, "result_file_id": "604", "result_parent_id": "601",
            "result_content_hash": self.sha_d, "result_download_id": "pc604",
        })
        await self._drain_pending(pid2)
        self.assertEqual(self.list_calls, [])
        paths = {i["path"] for i in self.svc.gstore.load_post_file(GID, "manifests", pid2)["manifest"]["items"]}
        self.assertEqual(paths, {"DramaNew/D01.mkv", "DramaNew/D02.mkv", "DramaNew/D03.mkv"})


class PeriodicFlatSyncTests(TargetedHookSyncTests):
    """发送侧定时平铺同步（方案 B + 双独立开关与周期配置）全链路测试。"""

    async def asyncSetUp(self):
        self.flat_calls = []
        await super().asyncSetUp()
        self.drive.list_files_flat = self._list_files_flat
        # 缩短定时巡检与错峰间隔方便测试控制
        for name, value in (("POLL_TICK_SECONDS", 3600), ("POLL_STAGGER_SECONDS", 0.0)):
            patcher = mock.patch.object(rapid_group_sync, name, value)
            patcher.start()
            self.addCleanup(patcher.stop)

    async def _list_files_flat(self, folder_id="0", *, max_items=None):
        fid = str(folder_id)
        self.flat_calls.append(fid)
        if fid != "0":
            node = self.tree_nodes.get(fid)
            if node is None or not node.is_dir:
                raise RuntimeError(f"115 平铺列举 cid={fid} 响应路径不匹配")
        out = []
        queue = [fid]
        seen = {fid}
        while queue:
            cur = queue.pop(0)
            for n in self.tree_nodes.values():
                if n.parent_id != cur:
                    continue
                if n.is_dir:
                    if n.id not in seen:
                        seen.add(n.id)
                        queue.append(n.id)
                else:
                    out.append(types.SimpleNamespace(
                        id=n.id, name=n.name, size=n.size, is_dir=False,
                        parent_id=n.parent_id, content_hash=n.content_hash, download_id=n.download_id,
                    ))
        if max_items is not None and max_items > 0 and len(out) > max_items:
            raise RuntimeError(f"115 平铺列举 cid={fid} 文件总数 {len(out)} 超过安全上限 {max_items}")
        return out

    async def test_defaults_legacy_record_disabled_and_new_series_6h(self):
        """新发布连载默认 6h 定时（21600）+ Hook 开；老记录缺 poll_interval 默认关闭；from-share 禁止开定时。"""
        self.assertTrue(self.svc.sync.poll_supported)
        local = self._local()
        self.assertTrue(local["auto_sync"])
        self.assertEqual(local["poll_interval"], 21600)
        self.assertEqual(local["last_poll_at"], 1000)

        # 老记录没有 poll_interval → status 报告 0（关闭），_poll_tick 不触发
        legacy = dict(local)
        legacy.pop("poll_interval", None)
        self.svc.gstore.save_post_file(GID, "series", self.pid, legacy)
        st = self.svc.sync.status(GID, self.pid)
        self.assertEqual(st["poll_interval"], 0)
        self.assertIsNone(st["next_poll_at"])
        self.now += 100000
        await self.svc.sync._poll_tick()
        self.assertEqual(self.flat_calls, [])

        # from-share 无 selection → 默认关且 sync-config 拒绝开启
        fs_post = await self.svc.publisher.publish_files(
            GID, drive_id=1,
            files=[{"path": "One.mkv", "size": 100, "sha1": SHA_A, "pickcode": "pc1"}],
            title="FromShare", is_series=True,
        )
        fpid = fs_post["post_id"]
        flocal = self.svc.gstore.load_post_file(GID, "series", fpid)
        self.assertEqual(flocal["poll_interval"], 0)
        self.assertFalse(flocal["auto_sync"])
        with self.assertRaises(UserError) as cm:
            await self.svc.sync.set_sync_config(GID, fpid, poll_interval=3600)
        self.assertEqual(cm.exception.status, 409)

    async def test_poll_only_mode_without_events_and_no_watch_dirty_loop_on_root_rename(self):
        """双开关独立：无 events 总线（仅 poll_supported）也能独立启动并运行定时同步；
        关 Hook 仅开定时时，根目录改名不写 watch_dirty/needs_resync，不触发监听恢复循环。"""
        # 关掉 Hook、保持定时 1 小时
        st = await self.svc.sync.set_sync_config(GID, self.pid, auto_sync=False, poll_interval=3600)
        self.assertFalse(st["auto_sync"])
        self.assertEqual(st["poll_interval"], 3600)

        # 根目录改名 + 外部新增文件
        self.tree_nodes["200"].name = "ShowRenamedPollOnly"
        self._add_node("310", "E09.mkv", False, "201", size=500, sha1=self.sha_d, pickcode="pc310")
        self.now += 3600
        await self.svc.sync._poll_tick()

        local = self._local()
        self.assertFalse(local.get("watch_dirty"))
        self.assertFalse(local.get("needs_resync"))
        self.assertNotIn("watch_paths", local)           # 过期监听已清，等以后再开 Hook 时重建
        self.assertNotIn((GID, self.pid), self.svc.sync._watch_retry_tasks)
        paths = {i["path"] for i in self._manifest()["items"]}
        self.assertIn("ShowRenamedPollOnly/S01/E09.mkv", paths)

        # 再跑一轮定检：走纯平铺短路，不再触发全扫
        self.list_calls.clear()
        self.flat_calls.clear()
        self.now += 3600
        await self.svc.sync._poll_tick()
        self.assertEqual(self.flat_calls, ["200"])
        self.assertEqual(self.list_calls, [])

        # 验证无 events 能力的宿主仅靠 drive.list_files_flat 也能独立启动 _poll_task
        ctx2 = FakeContext("plugin-poll-only", Path(self._tmp.name) / "poll_only", {1: self.drive},
                           permission_map=stubs.DriveProxy.PERMISSION_MAP)
        ctx2.capabilities = frozenset({"drive.list_files_flat", "drive.get_ancestors"})
        store2 = JsonStore(ctx2.get_fs(), logging.getLogger(LOG))
        svc2 = rapid_groups.GroupService(ctx2, store2, None, lambda: {}, logging.getLogger(LOG), Hub())
        await svc2.start()
        try:
            self.assertFalse(svc2.sync.supported)
            self.assertTrue(svc2.sync.poll_supported)
            self.assertIsNotNone(svc2.sync._poll_task)
        finally:
            await svc2.close()
            self.assertIsNone(svc2.sync._poll_task)

    async def test_flat_poll_no_change_shortcut_updates_last_poll_and_repairs_seeding_respecting_stopped(self):
        """无变化短路：0 次 list_files、0 次 PUT、更新 last_poll_at；未停保种就地修 pickcode，已停保种绝不复活。"""
        # 场景 1：未停保种且 pickcode 变化 + paused=True → 就地修复并保留 paused
        self.svc.seed.set_paused(GID, self.pid, True)
        self.tree_nodes["301"].download_id = "pc301_new"
        self.now += 21600
        await self.svc.sync._poll_tick()
        self.assertEqual(self.flat_calls, ["200"])
        self.assertEqual(self.list_calls, [])
        self.assertEqual(self.put_calls, [])
        self.assertEqual(self._local()["last_poll_at"], self.now)
        seeding = self._seeding()
        self.assertTrue(seeding["paused"])
        self.assertTrue(any(e["pickcode"] == "pc301_new" for e in seeding["items"].values()))

        # 场景 2：主动停止保种后，定时平铺无变化/有变化都不复活保种
        self.svc.seed.remove(GID, self.pid)
        self.svc.sync.set_seed_stopped(GID, self.pid, True)
        self.now += 21600
        await self.svc.sync._poll_tick()
        self.assertIsNone(self._seeding())

    async def test_flat_poll_deep_add_delete_rename_overwrite_zero_recursive_list_files(self):
        """方案 B 核心：深层新建子目录新增、旧文件改名、同名换 SHA1、深层删除 → 0 次递归 list_files 直接平铺发布。"""
        # 1) 外部在新建子目录 S04 新增文件 + 改名 S02/E01.mkv + 替换 S03/E01.mkv 内容 + 删除 S01/E01.mkv
        self._add_node("204", "S04", True, "200")
        self._add_node("304", "E01.mkv", False, "204", size=444, sha1=self.sha_d, pickcode="pc304")
        self.tree_nodes["302"].name = "E01_Renamed.mkv"
        self.tree_nodes["303"].content_hash = "e" * 40
        self.tree_nodes["303"].size = 333
        self.tree_nodes.pop("301")

        self.list_calls.clear()
        self.ancestor_calls.clear()
        self.flat_calls.clear()
        self.now += 21600
        await self.svc.sync._poll_tick()

        self.assertEqual(self.list_calls, [])            # 全程 0 次 list_files
        self.assertEqual(self.flat_calls, ["200"])
        # S04 新目录已入 dir_ids，供后续 Hook Tier 1 直接 0 请求命中
        self.assertEqual(self._local()["dir_ids"].get("Show/S04"), "204")
        items = {i["path"]: (i["size"], i["sha1"]) for i in self._manifest()["items"]}
        self.assertEqual(items, {
            "Show/S02/E01_Renamed.mkv": (200, SHA_B),
            "Show/S03/E01.mkv": (333, "e" * 40),
            "Show/S04/E01.mkv": (444, self.sha_d),
        })

        # 2) 验证后续 Hook Tier 1 对 S04 直接 0 请求命中
        self.list_calls.clear()
        self.ancestor_calls.clear()
        await self.bus.emit("after_upload", {
            "drive_config_id": 1, "remote_path": "/Media/Show/S04/E02.mkv", "filename": "E02.mkv",
            "file_size": 450, "result_file_id": "305", "result_parent_id": "204",
            "result_content_hash": SHA_A, "result_download_id": "pc305",
        })
        await self._drain_pending()
        self.assertEqual(self.list_calls, [])
        self.assertEqual(self.ancestor_calls, [])
        self.assertIn("Show/S04/E02.mkv", {i["path"] for i in self._manifest()["items"]})

    async def test_hook_tier1_does_not_postpone_periodic_poll(self):
        """Hook Tier 1 实时同步只更新 last_scan_at，绝不推迟抓外部变动的定时检查 last_poll_at。"""
        base_poll = self._local()["last_poll_at"]
        self.now += 20000
        await self.bus.emit("after_upload", {
            "drive_config_id": 1, "remote_path": "/Media/Show/S01/HookEp.mkv", "filename": "HookEp.mkv",
            "file_size": 120, "result_file_id": "311", "result_parent_id": "201",
            "result_content_hash": self.sha_d, "result_download_id": "pc311",
        })
        await self._drain_pending()
        self.assertEqual(self._local()["last_poll_at"], base_poll)
        self.assertEqual(self._local()["last_scan_at"], self.now)

        # 外部再加一个 Hook 看不到的文件，推进到 21600 到期即立刻被定检捕获
        self._add_node("311", "HookEp.mkv", False, "201", size=120, sha1=self.sha_d, pickcode="pc311")
        self._add_node("312", "External.mkv", False, "202", size=220, sha1="f" * 40, pickcode="pc312")
        self.now = base_poll + 21600
        await self.svc.sync._poll_tick()
        self.assertIn("Show/S02/External.mkv", {i["path"] for i in self._manifest()["items"]})

    async def test_flat_poll_security_moved_root_mid_pagination_and_deleted_fallback_never_publishes(self):
        """安全边界：分页期间根目录移至 Private(800) → 后置复核拦下；失效回落 15 万文件 → 502 重试且绝不误标 sync_error。"""
        self._add_node("800", "Private", True, "0")
        self._add_node("888", "Secret.mkv", False, "201", size=999, sha1=self.sha_d, pickcode="pc888")

        orig_flat = self._list_files_flat

        async def move_root_during_flat(folder_id="0", *, max_items=None):
            res = await orig_flat(folder_id, max_items=max_items)
            self.tree_nodes["200"].parent_id = "800"     # 拉完平铺后根目录已被移走
            return res

        self.drive.list_files_flat = move_root_during_flat
        res = await self.svc.sync.run_poll(GID, self.pid)
        self.assertTrue(res.get("retry_scheduled"))
        self.assertEqual(self.put_calls, [])
        self.assertNotIn("Show/S01/Secret.mkv", {i["path"] for i in self._manifest()["items"]})
        self.assertEqual(self._local().get("sync_error", ""), "")

        # 场景 2：模拟失效 cid 触发平铺安全上限（15 万根盘文件）且后置校验发现根已删 → 502 绝不误标永久 sync_error
        self.tree_nodes["200"].parent_id = "100"
        self.svc.sync._clear_poll_failures((GID, self.pid))

        async def fallback_over_cap(folder_id="0", *, max_items=None):
            self.tree_nodes.pop("200", None)
            raise RuntimeError("115 平铺列举 cid=200 文件总数 150955 超过安全上限 10000")

        self.drive.list_files_flat = fallback_over_cap
        res2 = await self.svc.sync.run_poll(GID, self.pid)
        self.assertTrue(res2.get("retry_scheduled"))
        self.assertEqual(self._local().get("sync_error", ""), "")

    async def test_flat_poll_multi_page_drift_prevents_false_delete_while_allowing_real_delete(self):
        """vstra P1 分页漂移防护：多页平铺因并发偏移漏掉 S01/E01.mkv → 单层复核发现仍在 → 502 不误删；真删后正常发布。"""
        with mock.patch.object(rapid_group_sync, "POLL_MULTI_PAGE_THRESHOLD", 2):
            orig_flat = self._list_files_flat

            async def drifted_flat(folder_id="0", *, max_items=None):
                rows = await orig_flat(folder_id, max_items=max_items)
                # 模拟翻页漂移丢掉 301（但网盘里 301 实际还在！）
                return [r for r in rows if r.id != "301"]

            self.drive.list_files_flat = drifted_flat
            res = await self.svc.sync.run_poll(GID, self.pid)
            self.assertTrue(res.get("retry_scheduled"))
            self.assertEqual(self.put_calls, [])
            self.assertIn("Show/S01/E01.mkv", {i["path"] for i in self._manifest()["items"]})

            # 真正删除 301 后，单层复核确认已消失 → 正常发布移除
            self.tree_nodes.pop("301")
            self.drive.list_files_flat = orig_flat
            self.svc.sync._clear_poll_failures((GID, self.pid))
            res2 = await self.svc.sync.run_poll(GID, self.pid)
            self.assertTrue(res2["changed"])
            self.assertNotIn("Show/S01/E01.mkv", {i["path"] for i in self._manifest()["items"]})

    async def test_flat_poll_multi_selection_deleted_parent_does_not_block_healthy_root(self):
        """多选 A/B，A 移至根目录且原父目录 100 删除（列举 100 即抛错）→ 定时平铺跳过 A，正常同步 B。"""
        self._add_node("600", "OtherParent", True, "0")
        self._add_node("601", "Drama", True, "600")
        self._add_node("602", "D01.mkv", False, "601", size=600, sha1=self.sha_c, pickcode="pc602")
        post = await self.svc.publisher.publish(
            GID, drive_id=1, parent_id="100",
            items=[
                {"id": "200", "name": "Show", "is_dir": True, "parent_id": "100"},
                {"id": "601", "name": "Drama", "is_dir": True, "parent_id": "600"},
            ],
            title="MultiPoll", is_series=True, poll_interval=3600,
        )
        pid2 = post["post_id"]
        self.tree_nodes["200"].parent_id = "0"
        self.tree_nodes.pop("100")
        self._add_node("603", "D02.mkv", False, "601", size=610, sha1=SHA_A, pickcode="pc603")

        orig_list = self._list_files
        bad_calls = 0

        async def fail_100(parent_id="0"):
            nonlocal bad_calls
            if str(parent_id) == "100":
                bad_calls += 1
                raise RuntimeError("deleted cid 100 must not be listed")
            return await orig_list(parent_id)

        self.drive.list_files = fail_100
        res = await self.svc.sync.run_poll(GID, pid2)
        self.assertTrue(res["changed"])
        self.assertEqual(bad_calls, 0)
        paths = {i["path"] for i in self.svc.gstore.load_post_file(GID, "manifests", pid2)["manifest"]["items"]}
        self.assertEqual(paths, {"Drama/D01.mkv", "Drama/D02.mkv"})

    async def test_flat_poll_touched_subfolder_rename_and_legacy_selection_without_is_dir(self):
        """变动子目录改名时顺手纠偏路径；旧记录 selection 缺 is_dir 字段也能正常定时平铺同步。"""
        # 去掉 selection 里的 is_dir 模拟老记录，并重命名 S01 且在其中新增一集
        local = self._local()
        local["selection"] = [{"id": "200", "parent_id": "100"}]
        self.svc.gstore.save_post_file(GID, "series", self.pid, local)

        self.tree_nodes["201"].name = "Season1"
        self._add_node("320", "E02.mkv", False, "201", size=222, sha1=self.sha_d, pickcode="pc320")
        res = await self.svc.sync.run_poll(GID, self.pid)
        self.assertTrue(res["changed"])
        paths = {i["path"] for i in self._manifest()["items"]}
        self.assertIn("Show/Season1/E01.mkv", paths)
        self.assertIn("Show/Season1/E02.mkv", paths)

    async def test_flat_poll_transient_backoff_exhaustion_defers_to_next_interval_without_disabling(self):
        """临时失败按退避重试，耗尽后写告警并顺延至下一个 poll_interval，绝不永久关闭定时同步。"""
        with mock.patch.object(rapid_group_sync, "POLL_RETRY_BACKOFFS", (10, 20)):
            async def boom(folder_id="0", *, max_items=None):
                raise RuntimeError("115 busy")

            self.drive.list_files_flat = boom
            r1 = await self.svc.sync.run_poll(GID, self.pid)
            self.assertTrue(r1.get("retry_scheduled"))
            self.assertEqual(self.svc.sync._poll_retry_due[(GID, self.pid)], self.now + 10)
            r2 = await self.svc.sync.run_poll(GID, self.pid)
            self.assertTrue(r2.get("retry_scheduled"))
            self.assertEqual(self.svc.sync._poll_retry_due[(GID, self.pid)], self.now + 20)
            r3 = await self.svc.sync.run_poll(GID, self.pid)
            self.assertTrue(r3.get("retries_exhausted"))
            # 定时未关闭，顺延至下一完整周期，且写告警
            self.assertEqual(self._local()["poll_interval"], 21600)
            self.assertEqual(self._local().get("sync_error", ""), "")
            self.assertEqual(self.svc.sync._poll_retry_due[(GID, self.pid)], self.now + 21600)
            self.assertTrue(any("定时同步连续重试" in a["message"] for a in self.svc.cache(GID)["alerts"]))

    async def test_flat_poll_same_drive_serial_and_delete_cleans_poll_state(self):
        """同一 drive_id 的多个连载定检严格串行不并发；撤回帖子清理定时退避态。"""
        self._add_node("600", "OtherParent", True, "0")
        self._add_node("601", "Drama", True, "600")
        self._add_node("602", "D01.mkv", False, "601", size=600, sha1=self.sha_c, pickcode="pc602")
        post2 = await self.svc.publisher.publish(
            GID, drive_id=1, parent_id="600",
            items=[{"id": "601", "name": "Drama", "is_dir": True, "parent_id": "600"}],
            title="Serial2", is_series=True, poll_interval=3600,
        )
        pid2 = post2["post_id"]
        await self.svc.sync.set_sync_config(GID, self.pid, poll_interval=3600)

        active = 0
        max_active = 0
        orig_flat = self._list_files_flat

        async def track_serial(folder_id="0", *, max_items=None):
            nonlocal active, max_active
            active += 1
            max_active = max(max_active, active)
            await asyncio.sleep(0.02)
            try:
                return await orig_flat(folder_id, max_items=max_items)
            finally:
                active -= 1

        self.drive.list_files_flat = track_serial
        self.now += 3600
        await self.svc.sync._poll_tick()
        self.assertEqual(max_active, 1)

        # 撤回帖子时清理 _poll_failures / _poll_retry_due
        self.svc.sync._poll_failures[(GID, pid2)] = 2
        self.svc.sync._poll_retry_due[(GID, pid2)] = self.now + 999
        self.svc.client.return_value.delete_post = mock.AsyncMock(return_value={})
        await self.svc.publisher.delete(GID, pid2)
        self.assertNotIn((GID, pid2), self.svc.sync._poll_failures)
        self.assertNotIn((GID, pid2), self.svc.sync._poll_retry_due)

    async def test_flat_poll_respects_expected_revision_on_concurrent_update(self):
        """并发手动发布推进了 revision → 定时平铺带 expected_revision 不会用旧快照覆盖新版本。"""
        self._add_node("330", "FromPoll.mkv", False, "201", size=330, sha1=self.sha_d, pickcode="pc330")
        orig_flat = self._list_files_flat
        bumped = [False]

        async def bump_rev_mid_flat(folder_id="0", *, max_items=None):
            rows = await orig_flat(folder_id, max_items=max_items)
            if not bumped[0]:
                bumped[0] = True
                # 模拟同源并发更新推进了 Relay 与本地 revision
                self.relay_posts[self.pid]["revision"] = 5
            return rows

        self.drive.list_files_flat = bump_rev_mid_flat
        res = await self.svc.sync.run_poll(GID, self.pid)
        self.assertTrue(res.get("retry_scheduled"))
        self.assertEqual(self.relay_posts[self.pid]["revision"], 5)

    # ── Astra 一轮评审回归测试（P0-1 ~ P2-3） ──

    async def test_r1_p0_1_moved_out_root_prunes_watch_and_blocks_stale_hook_republish(self):
        """P0-1：多选 A/B，A 收到完整元数据 Hook 后移出，定时同步先发布 B-only → 排除 A 的监听/dir_ids/待执行批，
        后续旧 Hook 绝不把 A 重新发回清单或保种映射；A 移回后下一轮定时可自动重新发现并恢复监听。"""
        self._add_node("600", "OtherParent", True, "0")
        self._add_node("601", "Drama", True, "600")
        self._add_node("602", "D01.mkv", False, "601", size=600, sha1=self.sha_c, pickcode="pc602")
        self._add_node("800", "Private", True, "0")
        post = await self.svc.publisher.publish(
            GID, drive_id=1, parent_id="100",
            items=[
                {"id": "200", "name": "Show", "is_dir": True, "parent_id": "100"},
                {"id": "601", "name": "Drama", "is_dir": True, "parent_id": "600"},
            ],
            title="MultiHookPoll", is_series=True, auto_sync=True, poll_interval=3600,
        )
        pid2 = post["post_id"]

        # 1) A 下触发完整元数据 Hook（先延长防抖，模拟防抖期间 A 被移走且定时先跑）
        with mock.patch.object(rapid_group_sync, "DEBOUNCE_SECONDS", 30.0):
            self._add_node("399", "PrivateNew.mkv", False, "201", size=777, sha1=self.sha_d, pickcode="pc399")
            await self.bus.emit("after_upload", {
                "drive_config_id": 1, "remote_path": "/Media/Show/S01/PrivateNew.mkv", "filename": "PrivateNew.mkv",
                "file_size": 777, "result_file_id": "399", "result_parent_id": "201",
                "result_content_hash": self.sha_d, "result_download_id": "pc399",
            })
            self.assertIn((GID, pid2), self.svc.sync._batches)

            # 2) 防抖期间把 A(200) 移入 Private(800)，定时同步先跑并收缩为 B-only
            self.tree_nodes["200"].parent_id = "800"
            res = await self.svc.sync.run_poll(GID, pid2)
            self.assertTrue(res["changed"])

        local = self.svc.gstore.load_post_file(GID, "series", pid2)
        self.assertEqual([w["id"] for w in local["watch_paths"]], ["601"])
        self.assertNotIn("Show", local["dir_ids"])
        self.assertNotIn("Show/S01", local["dir_ids"])
        self.assertEqual(len(local["selection"]), 2)            # 保留原始 selection 以便以后恢复
        self.assertNotIn((GID, pid2), self.svc.sync._batches)   # A 的待执行 Hook 批已清

        # 3) 即使强制把 A 的旧 Tier 1 批塞回并触发 Hook，也绝不把 A 或 PrivateNew.mkv 放回清单/保种
        stale_batch = rapid_group_sync._Batch(local["source_epoch"])
        stale_batch.add_file({
            "path": "Show/S01/PrivateNew.mkv", "dir": "Show/S01", "watch_id": "200", "root": "Show",
            "size": 777, "sha1": self.sha_d, "pickcode": "pc399", "file_id": "399", "parent_id": "201",
            "name": "PrivateNew.mkv",
        })
        self.svc.sync._batches[(GID, pid2)] = stale_batch
        await self.svc.sync.run_sync(GID, pid2, auto=True)
        paths = {i["path"] for i in self.svc.gstore.load_post_file(GID, "manifests", pid2)["manifest"]["items"]}
        self.assertEqual(paths, {"Drama/D01.mkv"})
        seed_paths = {e["path"] for e in self.svc.seed.get(GID, pid2)["items"].values()}
        self.assertEqual(seed_paths, {"Drama/D01.mkv"})

        # 4) 把 A 移回原父目录 Media(100) → 下一轮定时自动重新发现 A 并恢复 A 的监听
        self.tree_nodes["200"].parent_id = "100"
        res_back = await self.svc.sync.run_poll(GID, pid2)
        self.assertTrue(res_back["changed"])
        local_back = self.svc.gstore.load_post_file(GID, "series", pid2)
        self.assertEqual({w["id"] for w in local_back["watch_paths"]}, {"200", "601"})

    async def test_r1_p0_2_single_file_full_scan_parent_deleted_mid_list_root_fallback_blocked(self):
        """P0-2：单文件全扫回退期间，非根父目录 P 前置校验通过后被删且文件 F 移至根盘、list_files(P) 回落根列表 →
        独立后置 get_ancestors(P) 拦下，报 502 不发布且保留原清单。"""
        self._add_node("400", "SingleParent", True, "0")
        self._add_node("401", "Movie.mkv", False, "400", size=500, sha1=SHA_A, pickcode="pc401")
        post = await self.svc.publisher.publish(
            GID, drive_id=1, parent_id="400",
            items=[{"id": "401", "name": "Movie.mkv", "is_dir": False, "parent_id": "400"}],
            title="SingleFile", is_series=True, auto_sync=True, poll_interval=3600,
        )
        pid_s = post["post_id"]
        self.put_calls.clear()

        # 模拟前置校验 400 通过 → list_files("400") 期间 400 被删、401 被移到根目录 0、
        # 且 115 失效 cid 回落返回根目录列表并伪装 parent_id="400"（附带改后的内容）
        orig_list = self._list_files
        list_hits = [0]

        async def fallback_mid_list(parent_id="0"):
            if str(parent_id) == "400":
                list_hits[0] += 1
                self.tree_nodes["401"].parent_id = "0"
                self.tree_nodes["401"].content_hash = self.sha_d
                self.tree_nodes["401"].size = 999
                self.tree_nodes.pop("400", None)
                # 115 回落返回根目录下的 401，但宿主普通 list_files 会将 parent_id 填成请求的 "400"
                return [types.SimpleNamespace(
                    id="401", name="Movie.mkv", size=999, is_dir=False,
                    parent_id="400", content_hash=self.sha_d, download_id="pc401_new",
                )]
            return await orig_list(parent_id)

        self.drive.list_files = fallback_mid_list
        with self.assertRaises(UserError) as cm:
            await self.svc.sync.sync_now(GID, pid_s)
        self.assertEqual(cm.exception.status, 502)
        self.assertGreaterEqual(list_hits[0], 1)
        self.assertEqual(self.put_calls, [])
        items = self.svc.gstore.load_post_file(GID, "manifests", pid_s)["manifest"]["items"]
        self.assertEqual([(i["path"], i["size"], i["sha1"]) for i in items], [("Movie.mkv", 500, SHA_A)])

    async def test_r1_p1_2_multi_page_delete_entire_subfolder_falls_back_and_commits(self):
        """P1-2：超过单页阈值的目录整目录删除子目录 S01（get_ancestors(201) 返回空链）+ S02 新增文件 →
        不再永久卡 502，回退安全全扫确认真实删除并正常同步 S02 新增文件。"""
        with mock.patch.object(rapid_group_sync, "POLL_MULTI_PAGE_THRESHOLD", 2):
            self.tree_nodes.pop("301")
            self.tree_nodes.pop("201")
            self._add_node("322", "E02.mkv", False, "202", size=250, sha1=self.sha_d, pickcode="pc322")
            res = await self.svc.sync.run_poll(GID, self.pid)
            self.assertTrue(res["changed"])
            paths = {i["path"] for i in self._manifest()["items"]}
            self.assertEqual(paths, {"Show/S02/E01.mkv", "Show/S02/E02.mkv", "Show/S03/E01.mkv"})
            self.assertNotIn("Show/S01", self._local()["dir_ids"])

    async def test_r1_p1_3_renamed_subdir_with_only_delete_migrates_descendants_and_over_budget_falls_back(self):
        """P1-3：场景 A 子目录改名且仅删除部分文件时同步修正该目录及后代缓存；场景 B 超出纠偏预算时回退安全全扫。"""
        # 场景 A：S01(201) 下有子目录 Extras(205)，先同步进 dir_ids
        self._add_node("301b", "E02.mkv", False, "201", size=110, sha1=self.sha_d, pickcode="pc301b")
        self._add_node("205", "Extras", True, "201")
        self._add_node("305", "Bonus.mkv", False, "205", size=55, sha1="d" * 40, pickcode="pc305")
        await self.svc.sync.run_poll(GID, self.pid)
        self.assertEqual(self._local()["dir_ids"].get("Show/S01/Extras"), "205")

        # 改名 S01 -> Season1 且仅删除 E02.mkv（无任何新增文件）
        self.tree_nodes["201"].name = "Season1"
        self.tree_nodes.pop("301b")
        self.list_calls.clear()
        res = await self.svc.sync.run_poll(GID, self.pid)
        self.assertTrue(res["changed"])
        self.assertEqual(self.list_calls, [])           # 平铺路径直接纠偏，无需全扫
        paths = {i["path"] for i in self._manifest()["items"]}
        self.assertIn("Show/Season1/E01.mkv", paths)
        self.assertIn("Show/Season1/Extras/Bonus.mkv", paths)
        self.assertNotIn("Show/S01/E01.mkv", paths)
        self.assertEqual(self._local()["dir_ids"].get("Show/Season1/Extras"), "205")

        # 场景 B：超出 MAX_POLL_VERIFY_DIRS（设为 1，同时改 2 个已缓存目录 S02/S03 并改名）→ 回退全扫不静默跳过
        with mock.patch.object(rapid_group_sync, "MAX_POLL_VERIFY_DIRS", 1):
            self.tree_nodes["202"].name = "Season2"
            self.tree_nodes["203"].name = "Season3"
            self._add_node("302b", "E09.mkv", False, "202", size=209, sha1=SHA_A, pickcode="pc302b")
            self._add_node("303b", "E09.mkv", False, "203", size=309, sha1=SHA_B, pickcode="pc303b")
            self.list_calls.clear()
            res2 = await self.svc.sync.run_poll(GID, self.pid)
            self.assertTrue(res2["changed"])
            self.assertTrue(len(self.list_calls) > 0)   # 确认回退全扫
            paths2 = {i["path"] for i in self._manifest()["items"]}
            self.assertIn("Show/Season2/E01.mkv", paths2)
            self.assertIn("Show/Season2/E09.mkv", paths2)
            self.assertIn("Show/Season3/E01.mkv", paths2)
            self.assertIn("Show/Season3/E09.mkv", paths2)

    async def test_r1_p1_4_sync_config_prepare_502_is_atomic_and_publish_prepare_502_schedules_retry(self):
        """P1-4：(a) 双关切双开时 prepare() 502 不半提交配置；(b) 首次发布 prepare() 502 持久化恢复标记并排退避重试。"""
        # (a) 先切成双关
        await self.svc.sync.set_sync_config(GID, self.pid, auto_sync=False, poll_interval=0)
        self.assertFalse(self._local()["auto_sync"])
        self.assertEqual(self._local()["poll_interval"], 0)

        # 同时开启 Hook + 定时，让 get_ancestors 返回空链导致 prepare() 502
        orig_anc = self._get_ancestors

        async def empty_anc(fid):
            return []

        self.drive.get_ancestors = empty_anc
        with self.assertRaises(UserError) as cm:
            await self.svc.sync.set_sync_config(GID, self.pid, auto_sync=True, poll_interval=3600)
        self.assertEqual(cm.exception.status, 502)
        # 磁盘仍为双关（绝不半提交 poll_interval=3600 或 auto_sync=True）
        local = self._local()
        self.assertFalse(local["auto_sync"])
        self.assertEqual(local["poll_interval"], 0)
        self.drive.get_ancestors = orig_anc

        # (b) 首次 publish() 扫描未拿到完整监听路径（回退调用 sync.prepare()）且 prepare() 遭遇 502 → 持久化恢复标记并排退避重试
        orig_scan = self.svc.publisher._scan

        async def scan_no_watch(*args, **kwargs):
            kwargs.pop("watch_out", None)
            return await orig_scan(*args, **kwargs)

        with mock.patch.object(rapid_group_sync, "RETRY_BACKOFFS", (0.01,)):
            with mock.patch.object(self.svc.publisher, "_scan", side_effect=scan_no_watch):
                with mock.patch.object(self.svc.sync, "prepare", side_effect=UserError("临时 502", 502)):
                    post2 = await self.svc.publisher.publish(
                        GID, drive_id=1, parent_id="100",
                        items=[{"id": "200", "name": "Show", "is_dir": True, "parent_id": "100"}],
                        title="PubPrepFail", is_series=True, auto_sync=True, poll_interval=3600,
                    )
            pid2 = post2["post_id"]
            loc2 = self.svc.gstore.load_post_file(GID, "series", pid2)
            self.assertTrue(loc2.get("watch_dirty"))
            self.assertTrue(loc2.get("needs_resync"))
            self.assertIn((GID, pid2), self.svc.sync._watch_retry_tasks)
            # 等待退避恢复任务跑完（此时 prepare 已恢复正常）
            await self._drain_pending(pid2)
        loc2_after = self.svc.gstore.load_post_file(GID, "series", pid2)
        self.assertFalse(loc2_after.get("watch_dirty"))
        self.assertFalse(loc2_after.get("needs_resync"))
        self.assertTrue(bool(loc2_after.get("watch_paths")))

    async def test_r1_p1_5_disable_hook_with_watch_dirty_and_needs_resync_returns_to_flat_poll(self):
        """P1-5：磁盘残留 watch_dirty + needs_resync 时关闭 Hook 仅留定时 → 跑 1 次补偿全扫清标记，之后恢复纯平铺。"""
        await self.svc.sync.set_sync_config(GID, self.pid, auto_sync=True, poll_interval=3600)
        local = self._local()
        local["watch_dirty"] = True
        local["needs_resync"] = True
        self.svc.gstore.save_post_file(GID, "series", self.pid, local)

        # 关闭 Hook（保留定时）
        await self.svc.sync.set_sync_config(GID, self.pid, auto_sync=False)
        loc1 = self._local()
        self.assertFalse(loc1["auto_sync"])
        self.assertFalse(loc1.get("watch_dirty"))
        self.assertNotIn("watch_paths", loc1)
        self.assertTrue(loc1.get("needs_resync"))       # 保留一次补偿全扫责任

        # 下一轮定检：执行 1 次补偿全扫并清除 needs_resync
        self.list_calls.clear()
        self.flat_calls.clear()
        self.now += 3600
        await self.svc.sync._poll_tick()
        self.assertTrue(len(self.list_calls) > 0)
        self.assertFalse(self._local().get("needs_resync"))
        self.assertFalse(self._local().get("watch_dirty"))

        # 再下一轮定检：彻底回到纯平铺模式（0 次 list_files）
        self.list_calls.clear()
        self.flat_calls.clear()
        self.now += 3600
        await self.svc.sync._poll_tick()
        self.assertEqual(self.flat_calls, ["200"])
        self.assertEqual(self.list_calls, [])

    async def test_r1_p1_6_corrupted_false_is_dir_on_disk_does_not_drop_directory(self):
        """P1-6：即使旧记录磁盘里把目录误标为 is_dir=False，定时平铺也能通过真实列表识别为目录而不删目录文件。"""
        local = self._local()
        local["selection"] = [{"id": "200", "name": "Show", "is_dir": False, "parent_id": "100"}]
        self.svc.gstore.save_post_file(GID, "series", self.pid, local)
        self._add_node("333", "NewInDir.mkv", False, "201", size=333, sha1=self.sha_d, pickcode="pc333")

        res = await self.svc.sync.run_poll(GID, self.pid)
        self.assertTrue(res["changed"])
        paths = {i["path"] for i in self._manifest()["items"]}
        self.assertIn("Show/S01/E01.mkv", paths)
        self.assertIn("Show/S01/NewInDir.mkv", paths)

    async def test_r1_p1_7_delayed_put_during_eviction_or_delete_never_resurrects_cache(self):
        """P1-7：定时 PUT 响应延迟期间被 Relay 淘汰或并发删帖 → 返回后绝不复活本地缓存、清单、series 记录或保种。"""
        # 场景 A：定时 PUT 响应延迟期间，另一帖子发布导致本帖被 Relay evicted_post_ids 淘汰
        self._add_node("340", "Late.mkv", False, "201", size=340, sha1=self.sha_d, pickcode="pc340")
        put_entered = asyncio.Event()
        put_release = asyncio.Event()
        orig_put = self.svc.publisher._put

        async def slow_put(gid, pid, rev, author, card, manifest):
            if pid == self.pid:
                put_entered.set()
                await self._wait(put_release)
            return await orig_put(gid, pid, rev, author, card, manifest)

        self.svc.publisher._put = slow_put
        poll_task = asyncio.create_task(self.svc.sync.run_poll(GID, self.pid))
        await self._wait(put_entered)

        # 在途期间模拟 Relay 通过另一帖写入淘汰了 self.pid
        self.svc.publisher._after_write(
            GID, "0therP0st123", rev=1, author="author1",
            card={"v": 1, "title": "Other", "description": "", "tags": [], "file_count": 1,
                  "total_size": 1, "is_series": False, "change_summary": "", "created_at": 1, "updated_at": 1},
            manifest={"v": 1, "title": "Other", "created_at": 1,
                      "items": [{"id": "1", "path": "x.bin", "size": 1, "sha1": SHA_A, "preid": ""}],
                      "empty_dirs": []},
            data={"seq": 99, "evicted_post_ids": [self.pid]},
        )
        put_release.set()
        await asyncio.wait_for(poll_task, timeout=5.0)

        # 确认本地缓存、清单、series、保种全部不存在（绝未复活）
        self.assertNotIn(self.pid, self.svc.cache(GID)["posts"])
        self.assertIsNone(self.svc.gstore.load_post_file(GID, "manifests", self.pid))
        self.assertIsNone(self.svc.gstore.load_post_file(GID, "series", self.pid))
        self.assertIsNone(self.svc.seed.get(GID, self.pid))

        # 场景 B：新帖子在途 PUT 期间并发调用 delete() → 写锁串行化，最终本地彻底清空无复活
        self.svc.publisher._put = orig_put
        post2 = await self.svc.publisher.publish(
            GID, drive_id=1, parent_id="100",
            items=[{"id": "200", "name": "Show", "is_dir": True, "parent_id": "100"}],
            title="DelRace", is_series=True, auto_sync=True, poll_interval=3600,
        )
        pid2 = post2["post_id"]
        self._add_node("341", "Late2.mkv", False, "201", size=341, sha1="e" * 40, pickcode="pc341")
        put2_entered = asyncio.Event()
        put2_release = asyncio.Event()

        async def slow_put2(gid, pid, rev, author, card, manifest):
            if pid == pid2:
                put2_entered.set()
                await self._wait(put2_release)
            return await orig_put(gid, pid, rev, author, card, manifest)

        self.svc.publisher._put = slow_put2
        self.svc.client.return_value.delete_post = mock.AsyncMock(return_value={})
        t_poll = asyncio.create_task(self.svc.sync.run_poll(GID, pid2))
        await self._wait(put2_entered)
        t_del = asyncio.create_task(self.svc.publisher.delete(GID, pid2))
        await asyncio.sleep(0.02)
        self.assertFalse(t_del.done())                  # delete() 正在等待 _write_lock
        put2_release.set()
        await asyncio.wait_for(asyncio.gather(t_poll, t_del), timeout=5.0)

        self.assertNotIn(pid2, self.svc.cache(GID)["posts"])
        self.assertIsNone(self.svc.gstore.load_post_file(GID, "manifests", pid2))
        self.assertIsNone(self.svc.gstore.load_post_file(GID, "series", pid2))
        self.assertIsNone(self.svc.seed.get(GID, pid2))

    async def test_r1_p2_3_duplicate_filename_collision_falls_back_to_full_scan(self):
        """P2-3：跨目录选中的同名顶层文件发生路径冲突时，定时平铺回退全扫保持与 scan_selection 一致的选择顺序。"""
        self._add_node("500", "DirA", True, "0")
        self._add_node("501", "DirB", True, "0")
        self._add_node("901", "Dup.mkv", False, "500", size=101, sha1=SHA_A, pickcode="pc901")
        self._add_node("102", "Dup.mkv", False, "501", size=202, sha1=SHA_B, pickcode="pc102")
        post = await self.svc.publisher.publish(
            GID, drive_id=1, parent_id="0",
            items=[
                {"id": "901", "name": "Dup.mkv", "is_dir": False, "parent_id": "500"},
                {"id": "102", "name": "Dup.mkv", "is_dir": False, "parent_id": "501"},
            ],
            title="DupFiles", is_series=True, auto_sync=False, poll_interval=3600,
        )
        pid_d = post["post_id"]
        # 首次全扫按 selection 顺序选中 901（SHA_A），而非按字符串 fid 排在前面的 "102"
        self.assertEqual(
            self.svc.gstore.load_post_file(GID, "manifests", pid_d)["manifest"]["items"][0]["sha1"],
            SHA_A,
        )
        self.put_calls.clear()
        res = await self.svc.sync.run_poll(GID, pid_d)
        self.assertFalse(res["changed"])
        self.assertEqual(self.put_calls, [])            # 绝不因排序差异切换成 102（SHA_B）
        self.assertEqual(
            self.svc.gstore.load_post_file(GID, "manifests", pid_d)["manifest"]["items"][0]["sha1"],
            SHA_A,
        )

    # ── Astra 二轮复核回归测试（P0-R2-1、P1-R2-1 ~ P1-R2-5、P2-R2-2） ──

    async def test_r2_p0_1_moved_internal_subdir_and_failed_publish_block_stale_tier1_hook(self):
        """P0-R2-1：(a) 内部子目录 S01 移至 Private(800) 且定时同步成功后，旧 Tier 1 Hook 绝不把 S01 越界发回；
        (b) 即使定时同步后续发布遇 502，已确认移出的子目录/根也会在发布前收敛缓存并阻断旧 Hook。"""
        self._add_node("800", "Private", True, "0")
        with mock.patch.object(rapid_group_sync, "DEBOUNCE_SECONDS", 30.0):
            # 1) 防抖批里记录 S01 的完整元数据 Hook，随后把 S01(201) 移到 Private(800)
            self._add_node("391", "PrivateSub.mkv", False, "201", size=777, sha1=self.sha_d, pickcode="pc391")
            await self.bus.emit("after_upload", {
                "drive_config_id": 1, "remote_path": "/Media/Show/S01/PrivateSub.mkv", "filename": "PrivateSub.mkv",
                "file_size": 777, "result_file_id": "391", "result_parent_id": "201",
                "result_content_hash": self.sha_d, "result_download_id": "pc391",
            })
            self.tree_nodes["201"].parent_id = "800"

            # 2) 先模拟定时同步发布阶段遇到 502（发布未提交）→ 仍应提前清理 Show/S01 缓存并降级旧批
            orig_put = self.svc.publisher._put

            async def fail_put(*args, **kwargs):
                raise UserError("Relay 502", 502)

            self.svc.publisher._put = fail_put
            res_502 = await self.svc.sync.run_poll(GID, self.pid)
            self.assertTrue(res_502.get("retry_scheduled"))
            self.assertNotIn("Show/S01", self._local()["dir_ids"])
            self.svc.publisher._put = orig_put

            # 此时立刻触发待执行 Hook（在 502 之后、正常定时成功之前），也绝不发布 PrivateSub.mkv
            await self.svc.sync.run_sync(GID, self.pid, auto=True)
            paths_mid = {i["path"] for i in self._manifest()["items"]}
            self.assertNotIn("Show/S01/PrivateSub.mkv", paths_mid)
            self.assertNotIn("Show/S01/E01.mkv", paths_mid)

            # 3) 即使强制把 S01 的旧 Tier 1 批塞回并触发 Hook，因 dir_ids 已无 Show/S01，必经链核验拒绝
            stale = rapid_group_sync._Batch(self._local()["source_epoch"])
            stale.add_file({
                "path": "Show/S01/PrivateSub.mkv", "dir": "Show/S01", "watch_id": "200", "root": "Show",
                "size": 777, "sha1": self.sha_d, "pickcode": "pc391", "file_id": "391", "parent_id": "201",
                "name": "PrivateSub.mkv",
            })
            self.svc.sync._batches[(GID, self.pid)] = stale
            await self.svc.sync.run_sync(GID, self.pid, auto=True)

        final_paths = {i["path"] for i in self._manifest()["items"]}
        self.assertEqual(final_paths, {"Show/S02/E01.mkv", "Show/S03/E01.mkv"})
        seed_paths = {e["path"] for e in self._seeding()["items"].values()}
        self.assertEqual(seed_paths, {"Show/S02/E01.mkv", "Show/S03/E01.mkv"})

    async def test_r2_p1_1_multipage_rename_with_new_unknown_child_dir_succeeds_without_drift_error(self):
        """P1-R2-1：多页目录 S01 改名为 Season1 且同轮新建未知下级目录 Season1/Extras → 正常同步，不误报分页漂移 502。"""
        with mock.patch.object(rapid_group_sync, "POLL_MULTI_PAGE_THRESHOLD", 2):
            self.tree_nodes["201"].name = "Season1"
            self._add_node("209", "Extras", True, "201")
            self._add_node("309", "SP.mkv", False, "209", size=88, sha1=self.sha_d, pickcode="pc309")
            res = await self.svc.sync.run_poll(GID, self.pid)
            self.assertTrue(res.get("changed"))
            self.assertFalse(res.get("retry_scheduled"))
            paths = {i["path"] for i in self._manifest()["items"]}
            self.assertIn("Show/Season1/E01.mkv", paths)
            self.assertIn("Show/Season1/Extras/SP.mkv", paths)
            self.assertNotIn("Show/S01/E01.mkv", paths)

    async def test_r2_p1_2_concurrent_disable_wins_over_in_flight_enable_prepare(self):
        """P1-R2-2：开启 Hook 等待 prepare() 期间并发关闭 Hook → 最终保持关闭，旧 prepare 不恢复监听。"""
        await self.svc.sync.set_sync_config(GID, self.pid, auto_sync=False, poll_interval=3600)
        prep_entered = asyncio.Event()
        prep_release = asyncio.Event()
        orig_anc = self._get_ancestors

        async def slow_anc(fid):
            prep_entered.set()
            await self._wait(prep_release)
            return await orig_anc(fid)

        self.drive.get_ancestors = slow_anc
        t_enable = asyncio.create_task(self.svc.sync.set_sync_config(GID, self.pid, auto_sync=True))
        await self._wait(prep_entered)
        # 并发关闭 Hook
        st_off = await self.svc.sync.set_sync_config(GID, self.pid, auto_sync=False)
        self.assertFalse(st_off["auto_sync"])
        prep_release.set()
        with self.assertRaises(UserError) as cm:
            await asyncio.wait_for(t_enable, timeout=5.0)
        self.assertEqual(cm.exception.status, 409)
        local = self._local()
        self.assertFalse(local["auto_sync"])
        self.assertNotIn("watch_paths", local)

    async def test_r2_p1_3_disable_hook_does_not_cancel_in_flight_relay_commit(self):
        """P1-R2-3：防抖已到期进入 run_sync 且 Relay 已接受新 revision 时关闭 Hook → 不取消在途提交，本地与远端版本保持一致。"""
        self._add_node("360", "InFlight.mkv", False, "201", size=360, sha1=self.sha_d, pickcode="pc360")
        relay_accepted = asyncio.Event()
        release_resp = asyncio.Event()
        orig_put = self.svc.publisher._put

        async def delayed_after_relay(gid, pid, rev, author, card, manifest):
            res = await orig_put(gid, pid, rev, author, card, manifest)
            relay_accepted.set()                        # Relay 已成功接收新 revision，响应尚未返回
            await self._wait(release_resp)
            return res

        self.svc.publisher._put = delayed_after_relay
        await self.bus.emit("after_upload", {
            "drive_config_id": 1, "remote_path": "/Media/Show/S01/InFlight.mkv", "filename": "InFlight.mkv",
            "file_size": 360, "result_file_id": "360", "result_parent_id": "201",
            "result_content_hash": self.sha_d, "result_download_id": "pc360",
        })
        await self._wait(relay_accepted)

        # Relay 已接收写入，此时用户关闭 Hook
        await self.svc.sync.set_sync_config(GID, self.pid, auto_sync=False)
        release_resp.set()
        await self._drain_pending()

        # 本地 revision 与 Relay 一致，且关闭状态得以保留
        self.assertEqual(self._local()["auto_sync"], False)
        self.assertEqual(self.svc.cache(GID)["posts"][self.pid]["revision"], self.relay_posts[self.pid]["revision"])
        self.assertIn("Show/S01/InFlight.mkv", {i["path"] for i in self._manifest()["items"]})

    async def test_r2_p1_4_resubmit_same_selection_omitting_is_dir_preserves_seed_stopped(self):
        """P1-R2-4：用户主动停止保种后，通过 republish 省略 is_dir 重交相同选择 → 不误判换源、不重置 seed_stopped。"""
        self.svc.seed.remove(GID, self.pid)
        self.svc.sync.set_seed_stopped(GID, self.pid, True)
        orig_epoch = self._local()["source_epoch"]
        self._add_node("370", "SameSrc.mkv", False, "201", size=370, sha1=self.sha_d, pickcode="pc370")

        await self.svc.publisher.republish(
            GID, self.pid,
            drive_id=1, parent_id="100",
            items=[{"id": "200", "name": "Show", "is_dir": None, "parent_id": "100"}],
        )
        local = self._local()
        self.assertEqual(local["source_epoch"], orig_epoch)
        self.assertTrue(local["seed_stopped"])
        self.assertIsNone(self._seeding())

    async def test_r2_p1_5_delete_during_initial_publish_prepare_never_resurrects_seeding(self):
        """P1-R2-5：首次 publish() 等待 prepare() 期间删帖 → 返回后绝不重新登记保种。"""
        prep_entered = asyncio.Event()
        prep_release = asyncio.Event()
        created_pid = [None]
        orig_prepare = self.svc.sync.prepare

        async def slow_prepare(gid, pid, *, clear_resync=True):
            created_pid[0] = pid
            prep_entered.set()
            await self._wait(prep_release)
            return await orig_prepare(gid, pid, clear_resync=clear_resync)

        self.svc.sync.prepare = slow_prepare
        self.svc.client.return_value.delete_post = mock.AsyncMock(return_value={})
        orig_scan = self.svc.publisher._scan

        async def scan_no_watch(*args, **kwargs):
            kwargs.pop("watch_out", None)
            return await orig_scan(*args, **kwargs)

        with mock.patch.object(self.svc.publisher, "_scan", side_effect=scan_no_watch):
            pub_task = asyncio.create_task(self.svc.publisher.publish(
                GID, drive_id=1, parent_id="100",
                items=[{"id": "200", "name": "Show", "is_dir": True, "parent_id": "100"}],
                title="DelDuringPrep", is_series=True, auto_sync=True, poll_interval=3600,
            ))
            await self._wait(prep_entered)
            pid_new = created_pid[0]
            await self.svc.publisher.delete(GID, pid_new)
            prep_release.set()
            await asyncio.wait_for(pub_task, timeout=5.0)
        self.assertIsNone(self.svc.seed.get(GID, pid_new))
        self.assertIsNone(self.svc.gstore.load_post_file(GID, "series", pid_new))

    async def test_r2_p2_2_direct_republish_single_file_parent_fallback_blocked_in_scan_selection(self):
        """P2-R2-2：绕过 _source_missing 直接走 publisher.republish() → 独立锁定 scan_selection 后置父核验。"""
        self._add_node("410", "DirectParent", True, "0")
        self._add_node("411", "Solo.mkv", False, "410", size=510, sha1=SHA_A, pickcode="pc411")
        post = await self.svc.publisher.publish(
            GID, drive_id=1, parent_id="410",
            items=[{"id": "411", "name": "Solo.mkv", "is_dir": False, "parent_id": "410"}],
            title="DirectRepub", is_series=True, auto_sync=False, poll_interval=0,
        )
        pid_r = post["post_id"]
        self.put_calls.clear()
        orig_list = self._list_files

        async def fallback_mid_list(parent_id="0"):
            if str(parent_id) == "410":
                self.tree_nodes["411"].parent_id = "0"
                self.tree_nodes.pop("410", None)
                return [types.SimpleNamespace(
                    id="411", name="Solo.mkv", size=999, is_dir=False,
                    parent_id="410", content_hash=self.sha_d, download_id="pc411_bad",
                )]
            return await orig_list(parent_id)

        self.drive.list_files = fallback_mid_list
        with self.assertRaises(UserError) as cm:
            await self.svc.publisher.republish(GID, pid_r)
        self.assertEqual(cm.exception.status, 502)
        self.assertEqual(self.put_calls, [])

    async def test_r3_p0_1_manual_full_scan_empty_manifest_prunes_moved_subdir_and_blocks_restored_hook(self):
        """P0-R3-1：唯一有文件的内部子目录 S01 移至 Private(800)，手动全扫得到空清单抛 400 后，
        必须提前收敛 dir_ids 并降级恢复的旧 Hook 批，绝不把移出目录中的新文件发布或登记保种。"""
        self._add_node("800", "Private", True, "0")
        # 保留仅 S01 有文件的干净目录结构：移除 S02/S03 并发布新连载
        self._add_node("250", "SoloShow", True, "100")
        self._add_node("251", "OnlyS01", True, "250")
        self._add_node("351", "E01.mkv", False, "251", size=150, sha1=SHA_A, pickcode="pc351")
        post = await self.svc.publisher.publish(
            GID, drive_id=1, parent_id="100",
            items=[{"id": "250", "name": "SoloShow", "is_dir": True, "parent_id": "100"}],
            title="SoloSubdir", is_series=True, auto_sync=True, poll_interval=3600,
        )
        pid_e = post["post_id"]
        self.assertEqual(
            self.svc.gstore.load_post_file(GID, "series", pid_e)["dir_ids"].get("SoloShow/OnlyS01"), "251"
        )
        self.put_calls.clear()

        with mock.patch.object(rapid_group_sync, "DEBOUNCE_SECONDS", 30.0):
            # 1) OnlyS01 收到完整元数据 Hook 进入防抖批
            self._add_node("352", "PrivateSecret.mkv", False, "251", size=999, sha1=self.sha_d, pickcode="pc352")
            await self.bus.emit("after_upload", {
                "drive_config_id": 1, "remote_path": "/Media/SoloShow/OnlyS01/PrivateSecret.mkv",
                "filename": "PrivateSecret.mkv", "file_size": 999,
                "result_file_id": "352", "result_parent_id": "251",
                "result_content_hash": self.sha_d, "result_download_id": "pc352",
            })
            self.assertIn((GID, pid_e), self.svc.sync._batches)

            # 2) 将唯一的子目录 OnlyS01 整体移至 Private(800)，SoloShow 变空
            self.tree_nodes["251"].parent_id = "800"

            # 3) 用户先手动「同步更新」→ 完整扫描后因无有效文件抛 400（保留禁止发布空清单语义），
            #    但必须同步剔除 SoloShow/OnlyS01 缓存并降级已恢复的旧 Hook 批
            with self.assertRaises(UserError) as cm:
                await self.svc.sync.sync_now(GID, pid_e)
            self.assertEqual(cm.exception.status, 400)
            self.assertIn("没有可发布的文件", str(cm.exception))
            self.assertNotIn("SoloShow/OnlyS01", self.svc.gstore.load_post_file(GID, "series", pid_e)["dir_ids"])

            # 4) 随后防抖到期执行恢复后的旧 Hook → 绝不能发布 PrivateSecret.mkv 或登记其保种
            await self.svc.sync.run_sync(GID, pid_e, auto=True)

        self.assertEqual(self.put_calls, [])
        paths = {i["path"] for i in self.svc.gstore.load_post_file(GID, "manifests", pid_e)["manifest"]["items"]}
        self.assertEqual(paths, {"SoloShow/OnlyS01/E01.mkv"})
        self.assertNotIn("SoloShow/OnlyS01/PrivateSecret.mkv", paths)
        seed_pcs = {e["pickcode"] for e in self.svc.seed.get(GID, pid_e)["items"].values()}
        self.assertNotIn("pc352", seed_pcs)

    async def test_part_c_publish_reuses_watch_out_zero_prepare_and_detail_requests(self):
        """1.3.2 / P1-1：新宿主（list_files_flat_detail + list_files_detail）首次发布复用扫描 watch_out，
        sync.prepare() 调用 0 次，20 个子目录发布总计仅 2 次网盘请求。"""
        from devrt.stubs import ListDetailResult

        detail_calls: list = []
        flat_detail_calls: list = []

        async def _list_detail(parent_id="0"):
            detail_calls.append(str(parent_id))
            files = await self._list_files(parent_id)
            anc = [] if str(parent_id) == "0" else await self._get_ancestors(parent_id)
            return ListDetailResult(files=files, ancestors=anc)

        async def _flat_detail(folder_id="0", *, max_items=None):
            flat_detail_calls.append(str(folder_id))
            files = await self._list_files_flat(folder_id, max_items=max_items)
            anc = [] if str(folder_id) == "0" else await self._get_ancestors(folder_id)
            return ListDetailResult(files=files, ancestors=anc)

        big_root = "700"
        self._add_node(big_root, "BigLib", True, "100")
        for i in range(20):
            sid = str(710 + i)
            self._add_node(sid, f"Sub{i:02d}", True, big_root)
            self._add_node(str(810 + i), f"ep{i:02d}.mkv", False, sid, size=100 + i, sha1=SHA_A, pickcode=f"pc{810 + i}")

        self.drive.list_files_detail = _list_detail
        self.drive.list_files_flat_detail = _flat_detail
        self.list_calls.clear()
        self.ancestor_calls.clear()
        prep_spy = mock.AsyncMock(wraps=self.svc.sync.prepare)
        with mock.patch.object(self.svc.sync, "prepare", prep_spy):
            post = await self.svc.publisher.publish(
                GID, drive_id=1, parent_id="100",
                items=[{"id": big_root, "name": "BigLib", "is_dir": True, "parent_id": "100"}],
                title="BigSeries", is_series=True, auto_sync=True, poll_interval=3600,
            )
        pid_b = post["post_id"]
        prep_spy.assert_not_awaited()
        # 仅 1 次 flat_detail(700) + 1 次 detail(700)（展开首层 20 个子目录）
        self.assertEqual(flat_detail_calls, [big_root])
        self.assertEqual(detail_calls, [big_root])
        local = self.svc.gstore.load_post_file(GID, "series", pid_b)
        self.assertEqual(local["cached_path"], "Media")
        self.assertEqual(local["watch_paths"], [{
            "path": "Media/BigLib", "dir": True, "id": big_root, "root": "BigLib", "parent_id": "100",
        }])
        # 立刻接收后续 Hook 事件（Tier 1 0 请求增量命中）
        self.put_calls.clear()
        self.list_calls.clear()
        self.ancestor_calls.clear()
        detail_calls.clear()
        flat_detail_calls.clear()
        await self.bus.emit("after_upload", {
            "drive_config_id": 1, "remote_path": "/Media/BigLib/Sub00/ep_new.mkv", "filename": "ep_new.mkv",
            "file_size": 999, "result_file_id": "999", "result_parent_id": "710",
            "result_content_hash": self.sha_d, "result_download_id": "pc999",
        })
        await self._drain_pending(pid_b)
        self.assertEqual(len(self.put_calls), 1)
        self.assertEqual(detail_calls, [])
        self.assertEqual(flat_detail_calls, [])

    async def test_part_c_full_scan_merges_source_missing_single_pass_and_three_state(self):
        """P0-4 / 1.3.2：全扫合并 _source_missing 为单遍扫描（父目录只列 1 次），同时覆盖旧能力三态与新宿主 detail 四态。"""
        from devrt.stubs import ListDetailResult

        # Part A：旧能力分支单遍扫描 + 三态区分
        self.list_calls.clear()
        res = await self.svc.sync.sync_now(GID, self.pid)
        self.assertFalse(res["changed"])
        # 合并前父目录 100 会被列 2 次（_source_missing + scan_selection）；合并后只列 1 次
        self.assertEqual(self.list_calls.count("100"), 1)

        # 健康空目录：Show(200) 仍在，只是清空了所有文件 → 报 400（绝不误标 source_missing=True）
        saved_files = {fid: self.tree_nodes.pop(fid) for fid in ("301", "302", "303")}
        with self.assertRaises(UserError) as cm_empty:
            await self.svc.sync.sync_now(GID, self.pid)
        self.assertEqual(cm_empty.exception.status, 400)
        self.assertFalse(self._local().get("source_missing"))

        # 源彻底删除：Show(200) 消失 → 报 404 且持久化 source_missing=True
        saved_show = self.tree_nodes.pop("200")
        with self.assertRaises(UserError) as cm_missing:
            await self.svc.sync.sync_now(GID, self.pid)
        self.assertEqual(cm_missing.exception.status, 404)
        self.assertTrue(self._local().get("source_missing"))

        # Part B：安装 list_files_detail + list_files_flat_detail 后验证四态（健康 / 空目录 400 / 临时 502 / 确认删除 404）
        self.tree_nodes["200"] = saved_show
        self.tree_nodes.update(saved_files)
        local = self._local()
        local["source_missing"] = False
        self.svc.gstore.save_post_file(GID, "series", self.pid, local)

        def _pure_anc(fid):
            chain = []
            cur = self.tree_nodes.get(str(fid))
            while cur is not None:
                chain.append({"id": cur.id, "name": cur.name})
                cur = self.tree_nodes.get(cur.parent_id) if cur.parent_id != "0" else None
            return list(reversed(chain))

        detail_calls = []
        fail_502 = [False]

        async def _detail(parent_id="0"):
            detail_calls.append(str(parent_id))
            if fail_502[0] and str(parent_id) == "100":
                return ListDetailResult(files=[], ancestors=[])   # 残缺祖先链 → 临时 502
            files = [n for n in self.tree_nodes.values() if n.parent_id == str(parent_id)]
            anc = [] if str(parent_id) == "0" else _pure_anc(parent_id)
            return ListDetailResult(files=files, ancestors=anc)

        async def _flat_detail(folder_id="0", *, max_items=None):
            files = await self._list_files_flat(folder_id, max_items=max_items)
            anc = [] if str(folder_id) == "0" else _pure_anc(folder_id)
            return ListDetailResult(files=files, ancestors=anc)

        self.drive.list_files_detail = _detail
        self.drive.list_files_flat_detail = _flat_detail
        self.list_calls.clear()
        self.ancestor_calls.clear()

        # 态 1：健康无变化，父目录 100 仅 1 次 list_files_detail（0 次独立 list_files）
        res_d = await self.svc.sync.sync_now(GID, self.pid)
        self.assertFalse(res_d["changed"])
        self.assertEqual(detail_calls.count("100"), 1)
        self.assertEqual(self.list_calls, [])

        # 态 2：临时 502（残缺链）→ 报 502，不设 source_missing
        fail_502[0] = True
        with self.assertRaises(UserError) as cm_502:
            await self.svc.sync.sync_now(GID, self.pid)
        self.assertEqual(cm_502.exception.status, 502)
        self.assertFalse(self._local().get("source_missing"))
        fail_502[0] = False

        # 态 3：健康空目录 → 报 400，不设 source_missing
        for fid in ("301", "302", "303"):
            self.tree_nodes.pop(fid, None)
        with self.assertRaises(UserError) as cm_empty2:
            await self.svc.sync.sync_now(GID, self.pid)
        self.assertEqual(cm_empty2.exception.status, 400)
        self.assertFalse(self._local().get("source_missing"))

        # 态 4：源彻底删除 → 报 404 且持久化 source_missing=True
        self.tree_nodes.pop("200", None)
        with self.assertRaises(UserError) as cm_missing2:
            await self.svc.sync.sync_now(GID, self.pid)
        self.assertEqual(cm_missing2.exception.status, 404)
        self.assertTrue(self._local().get("source_missing"))

    async def test_part_c_periodic_flat_poll_single_request_and_rate_limit_429_temp_retry(self):
        """1.3.2 + P1-5：新宿主 list_files_flat_detail 下单目录定时检查仅 1 次请求（0 次插件独立 get_ancestors）；429 走退避重试。"""
        from devrt.stubs import ListDetailResult
        from rapid_upload_fakes import DriveRateLimitError

        def _inline_anc(folder_id):
            chain = []
            cur = self.tree_nodes.get(str(folder_id))
            while cur is not None:
                chain.append({"id": cur.id, "name": cur.name})
                cur = self.tree_nodes.get(cur.parent_id) if cur.parent_id != "0" else None
            return list(reversed(chain))

        flat_detail_calls: list = []

        async def _flat_detail(folder_id="0", *, max_items=None):
            flat_detail_calls.append(str(folder_id))
            # 模拟宿主同响应内联 path，不触发插件侧 drive.get_ancestors()
            files = await self._list_files_flat(folder_id, max_items=max_items)
            anc = [] if str(folder_id) == "0" else _inline_anc(folder_id)
            return ListDetailResult(files=files, ancestors=anc)

        async def _list_detail(parent_id="0"):
            files = [n for n in self.tree_nodes.values() if n.parent_id == str(parent_id)]
            anc = [] if str(parent_id) == "0" else _inline_anc(parent_id)
            return ListDetailResult(files=files, ancestors=anc)

        self.drive.list_files_flat_detail = _flat_detail
        self.drive.list_files_detail = _list_detail
        self.list_calls.clear()
        self.ancestor_calls.clear()
        flat_detail_calls.clear()

        # 单目录无变化定时检查：仅 1 次 list_files_flat_detail，0 次独立 list_files，0 次独立 get_ancestors
        r_noop = await self.svc.sync.run_poll(GID, self.pid)
        self.assertFalse(r_noop["changed"])
        self.assertEqual(flat_detail_calls, ["200"])
        self.assertEqual(self.list_calls, [])
        self.assertEqual(self.ancestor_calls, [])

        # 触发 DriveRateLimitError（HTTP 429）→ 定时与 Hook 均走临时退避重试，绝不设 sync_error 或 source_missing
        async def _rate_limited(*args, **kwargs):
            raise DriveRateLimitError("115 接口触发频率限制，请稍等几分钟再试")

        self.drive.list_files_flat_detail = _rate_limited
        self.drive.list_files_detail = _rate_limited
        self.drive.list_files = _rate_limited
        self.drive.get_ancestors = _rate_limited

        r_poll_429 = await self.svc.sync.run_poll(GID, self.pid)
        self.assertTrue(r_poll_429.get("retry_scheduled"))
        self.assertFalse(r_poll_429.get("stopped"))
        self.assertFalse(self._local().get("source_missing"))
        self.assertFalse(self._local().get("sync_error"))

        with self.assertRaises(UserError) as cm_429:
            await self.svc.sync.sync_now(GID, self.pid)
        self.assertEqual(cm_429.exception.status, 429)
        self.assertFalse(self._local().get("sync_error"))

    async def test_astra_p0_1_manual_scan_aborted_429_502_cancel_blocks_restored_moved_hook(self):
        """Astra P0-1：多选 A+B 时 A/S01 移出原范围，手动全扫在扫 B 时遇 429/502/取消（或定时遇 429）中断，
        恢复后的旧 Tier 1 Hook 批必须重新核验目录归属并回退全扫，绝不越界发布或登记保种。"""
        from rapid_upload_fakes import DriveRateLimitError

        self._add_node("800", "Private", True, "0")
        for mode in ("429", "502", "cancel", "poll_429"):
            with self.subTest(mode=mode):
                # 每轮构造独立多选根 A + B
                aid, sub_id, afid = f"a_{mode}", f"s_{mode}", f"af_{mode}"
                bid, bfid = f"b_{mode}", f"bf_{mode}"
                sec_fid, sec_pc = f"sec_{mode}", f"pc_sec_{mode}"
                self._add_node(aid, f"RootA_{mode}", True, "100")
                self._add_node(sub_id, "SubS", True, aid)
                self._add_node(afid, "A01.mkv", False, sub_id, size=111, sha1=SHA_A, pickcode=f"pc_a_{mode}")
                self._add_node(bid, f"RootB_{mode}", True, "100")
                self._add_node(bfid, "B01.mkv", False, bid, size=222, sha1=SHA_B, pickcode=f"pc_b_{mode}")

                post = await self.svc.publisher.publish(
                    GID, drive_id=1, parent_id="100",
                    items=[
                        {"id": aid, "name": f"RootA_{mode}", "is_dir": True, "parent_id": "100"},
                        {"id": bid, "name": f"RootB_{mode}", "is_dir": True, "parent_id": "100"},
                    ],
                    title=f"Multi_{mode}", is_series=True, auto_sync=True, poll_interval=3600,
                )
                pid_m = post["post_id"]
                self.put_calls.clear()

                with mock.patch.object(rapid_group_sync, "DEBOUNCE_SECONDS", 30.0):
                    # 1) SubS 收到带齐 SHA1/pickcode/parent_id 的 Tier 1 上传事件进入防抖批
                    self._add_node(sec_fid, "Secret.mkv", False, sub_id, size=999, sha1=self.sha_d, pickcode=sec_pc)
                    await self.bus.emit("after_upload", {
                        "drive_config_id": 1, "remote_path": f"/Media/RootA_{mode}/SubS/Secret.mkv",
                        "filename": "Secret.mkv", "file_size": 999,
                        "result_file_id": sec_fid, "result_parent_id": sub_id,
                        "result_content_hash": self.sha_d, "result_download_id": sec_pc,
                    })
                    self.assertIn((GID, pid_m), self.svc.sync._batches)

                    # 2) 防抖期间把 RootA 整体移到 Private(800)
                    self.tree_nodes[aid].parent_id = "800"

                    # 3) 扫描在扫到 RootB 时因 429 / 502 / CancelledError 中断
                    orig_list = self.drive.list_files
                    orig_flat = self.drive.list_files_flat
                    b_hit = asyncio.Event()
                    allow_b = asyncio.Event()

                    async def failing_list(parent_id="0"):
                        if str(parent_id) == bid:
                            if mode == "429":
                                raise DriveRateLimitError("429 busy")
                            if mode == "502":
                                raise RuntimeError("502 gateway")
                            if mode == "cancel":
                                b_hit.set()
                                await allow_b.wait()
                        return await orig_list(parent_id)

                    async def failing_flat(folder_id="0", *, max_items=None):
                        if str(folder_id) == bid and mode == "poll_429":
                            raise DriveRateLimitError("429 poll busy")
                        return await orig_flat(folder_id, max_items=max_items)

                    self.drive.list_files = failing_list
                    self.drive.list_files_flat = failing_flat
                    try:
                        if mode == "429":
                            with self.assertRaises(UserError) as cm:
                                await self.svc.sync.sync_now(GID, pid_m)
                            self.assertEqual(cm.exception.status, 429)
                        elif mode == "502":
                            with self.assertRaises(UserError) as cm:
                                await self.svc.sync.sync_now(GID, pid_m)
                            self.assertEqual(cm.exception.status, 502)
                        elif mode == "cancel":
                            t = asyncio.create_task(self.svc.sync.sync_now(GID, pid_m))
                            await self._wait(b_hit)
                            t.cancel()
                            with self.assertRaises(asyncio.CancelledError):
                                await t
                        elif mode == "poll_429":
                            rp = await self.svc.sync.run_poll(GID, pid_m)
                            self.assertTrue(rp.get("retry_scheduled"))
                    finally:
                        self.drive.list_files = orig_list
                        self.drive.list_files_flat = orig_flat

                    # 4) 恢复后的待执行 Hook 批触发自动同步 → 必须核验归属并回退全扫，绝不发布 Secret.mkv
                    await self.svc.sync.run_sync(GID, pid_m, auto=True)

                paths = {i["path"] for i in self.svc.gstore.load_post_file(GID, "manifests", pid_m)["manifest"]["items"]}
                self.assertNotIn(f"RootA_{mode}/SubS/Secret.mkv", paths)
                self.assertEqual(paths, {f"RootB_{mode}/B01.mkv"})
                seed_pcs = {e["pickcode"] for e in self.svc.seed.get(GID, pid_m)["items"].values()}
                self.assertNotIn(sec_pc, seed_pcs)

    async def test_astra_p1_1_multi_root_missing_data_snapshot_never_shrinks_manifest_or_marks_missing(self):
        """Astra P1-1：多选 A+B 中 B 返回缺失 data 的残缺快照（宿主抛 DriveListError）→ 定时与手动全扫均报临时失败，
        绝不缩减清单或标记永久 source_missing。"""
        from devrt.stubs import ListDetailResult

        class DriveListError(RuntimeError):
            pass

        self._add_node("620", "HealthyA", True, "100")
        self._add_node("621", "A.mkv", False, "620", size=100, sha1=SHA_A, pickcode="pc621")
        self._add_node("630", "BrokenB", True, "100")
        self._add_node("631", "B.mkv", False, "630", size=200, sha1=SHA_B, pickcode="pc631")
        post = await self.svc.publisher.publish(
            GID, drive_id=1, parent_id="100",
            items=[
                {"id": "620", "name": "HealthyA", "is_dir": True, "parent_id": "100"},
                {"id": "630", "name": "BrokenB", "is_dir": True, "parent_id": "100"},
            ],
            title="MultiDetail", is_series=True, auto_sync=True, poll_interval=3600,
        )
        pid_d = post["post_id"]
        self.put_calls.clear()
        seed_before = dict(self.svc.seed.get(GID, pid_d)["items"])

        async def _broken_detail(parent_id="0"):
            if str(parent_id) == "630":
                raise DriveListError("115 目录列举响应缺少 data 字段")
            files = await self._list_files(parent_id)
            anc = [] if str(parent_id) == "0" else await self._get_ancestors(parent_id)
            return ListDetailResult(files=files, ancestors=anc)

        async def _broken_flat(folder_id="0", *, max_items=None):
            if str(folder_id) == "630":
                raise DriveListError("115 平铺列举响应缺少 data 字段")
            files = await self._list_files_flat(folder_id, max_items=max_items)
            anc = [] if str(folder_id) == "0" else await self._get_ancestors(folder_id)
            return ListDetailResult(files=files, ancestors=anc)

        self.drive.list_files_detail = _broken_detail
        self.drive.list_files_flat_detail = _broken_flat

        # 定时平铺同步：必须走临时重试，绝不缩减为仅 HealthyA，也不设 source_missing
        r_poll = await self.svc.sync.run_poll(GID, pid_d)
        self.assertTrue(r_poll.get("retry_scheduled"))
        self.assertEqual(self.put_calls, [])
        paths = {i["path"] for i in self.svc.gstore.load_post_file(GID, "manifests", pid_d)["manifest"]["items"]}
        self.assertEqual(paths, {"HealthyA/A.mkv", "BrokenB/B.mkv"})
        self.assertEqual(self.svc.seed.get(GID, pid_d)["items"], seed_before)
        self.assertFalse(self.svc.gstore.load_post_file(GID, "series", pid_d).get("source_missing"))

        # 手动全扫同样报 502，绝不缩减清单或标记 source_missing
        with self.assertRaises(UserError) as cm:
            await self.svc.sync.sync_now(GID, pid_d)
        self.assertEqual(cm.exception.status, 502)
        self.assertEqual(self.put_calls, [])
        self.assertFalse(self.svc.gstore.load_post_file(GID, "series", pid_d).get("source_missing"))

    async def test_astra_p1_5_invalid_root_name_excluded_from_watch_and_sole_invalid_root_not_source_missing(self):
        """Astra P1-5：(1) 合法根与非法名称根混选时，非法根绝不进入 watch_paths/dir_ids 且后续 Hook 不发布；
        (2) 唯一根被改名为不支持的名称时，定时平铺与手动全扫均绝不持久化 source_missing=True。"""
        from devrt.stubs import ListDetailResult

        async def _detail(parent_id="0"):
            files = await self._list_files(parent_id)
            anc = [] if str(parent_id) == "0" else await self._get_ancestors(parent_id)
            return ListDetailResult(files=files, ancestors=anc)

        async def _flat_detail(folder_id="0", *, max_items=None):
            files = await self._list_files_flat(folder_id, max_items=max_items)
            anc = [] if str(folder_id) == "0" else await self._get_ancestors(folder_id)
            return ListDetailResult(files=files, ancestors=anc)

        self.drive.list_files_detail = _detail
        self.drive.list_files_flat_detail = _flat_detail

        # 1) 混选合法根 ValidShow(700) + 非法名称根 Bad\Name(701)
        self._add_node("700", "ValidShow", True, "100")
        self._add_node("705", "V01.mkv", False, "700", size=120, sha1=SHA_A, pickcode="pc705")
        self._add_node("701", "Bad\\Name", True, "100")
        self._add_node("706", "Sneaky.mkv", False, "701", size=130, sha1=SHA_B, pickcode="pc706")

        post = await self.svc.publisher.publish(
            GID, drive_id=1, parent_id="100",
            items=[
                {"id": "700", "name": "ValidShow", "is_dir": True, "parent_id": "100"},
                {"id": "701", "name": "Bad\\Name", "is_dir": True, "parent_id": "100"},
            ],
            title="MixedInvalidRoot", is_series=True, auto_sync=True, poll_interval=3600,
        )
        pid_mix = post["post_id"]
        local_mix = self.svc.gstore.load_post_file(GID, "series", pid_mix)
        self.assertEqual([w["id"] for w in local_mix["watch_paths"]], ["700"])
        self.assertNotIn("Bad\\Name", local_mix["dir_ids"])
        self.assertNotIn("Bad/Name", local_mix["dir_ids"])
        self.put_calls.clear()

        # 向规范化后的 /Media/Bad/Name 投递完整 Hook → 绝不匹配、绝不发布
        await self.bus.emit("after_upload", {
            "drive_config_id": 1, "remote_path": "/Media/Bad/Name/Sneaky.mkv", "filename": "Sneaky.mkv",
            "file_size": 130, "result_file_id": "706", "result_parent_id": "701",
            "result_content_hash": SHA_B, "result_download_id": "pc706",
        })
        await self._drain_pending(pid_mix)
        self.assertEqual(self.put_calls, [])

        # 显式重跑 prepare() 也绝不把非法根加入 watch_paths
        await self.svc.sync.prepare(GID, pid_mix)
        local_mix2 = self.svc.gstore.load_post_file(GID, "series", pid_mix)
        self.assertEqual([w["id"] for w in local_mix2["watch_paths"]], ["700"])

        # 2) 唯一健康根 SoloValid(720) 发布后被改名为非法名称 Bad\Solo → 定时和全扫都不标记 source_missing=True
        self._add_node("720", "SoloValid", True, "100")
        self._add_node("721", "S01.mkv", False, "720", size=140, sha1=SHA_A, pickcode="pc721")
        post_solo = await self.svc.publisher.publish(
            GID, drive_id=1, parent_id="100",
            items=[{"id": "720", "name": "SoloValid", "is_dir": True, "parent_id": "100"}],
            title="SoloInvalid", is_series=True, auto_sync=True, poll_interval=3600,
        )
        pid_solo = post_solo["post_id"]
        self.put_calls.clear()
        self.tree_nodes["720"].name = "Bad\\Solo"

        # 2a) 新宿主 list_files_flat_detail 定时检查
        r_poll1 = await self.svc.sync.run_poll(GID, pid_solo)
        self.assertFalse(r_poll1.get("source_missing"))
        self.assertFalse(self.svc.gstore.load_post_file(GID, "series", pid_solo).get("source_missing"))
        self.assertEqual(self.put_calls, [])

        # 2b) 中间宿主（无 flat_detail）定时检查
        del self.drive.list_files_flat_detail
        del self.drive.list_files_detail
        r_poll2 = await self.svc.sync.run_poll(GID, pid_solo)
        self.assertFalse(r_poll2.get("source_missing"))
        self.assertFalse(self.svc.gstore.load_post_file(GID, "series", pid_solo).get("source_missing"))

        # 2c) 手动全扫报 400（没有可发布的文件），绝不误报 404 / source_missing=True
        with self.assertRaises(UserError) as cm_solo:
            await self.svc.sync.sync_now(GID, pid_solo)
        self.assertEqual(cm_solo.exception.status, 400)
        self.assertFalse(self.svc.gstore.load_post_file(GID, "series", pid_solo).get("source_missing"))

    async def test_astra_p1_6_initial_publish_window_upload_and_rename_buffered_and_compensated(self):
        """Astra P1-6：首次发布复用 watch_out 等待 Relay 创建帖子期间：
        (A) 命中目录的新上传被过渡缓冲自动重放；
        (B) 根目录改名 + 新路径上传（即便缺 result_parent_id）触发监听刷新与补偿全扫；
        (C) 根目录改名期间无事件，发布后带 result_parent_id 的上传经 CID 兜底自动全扫并刷新监听。"""
        from devrt.stubs import ListDetailResult

        async def _detail(parent_id="0"):
            files = await self._list_files(parent_id)
            anc = [] if str(parent_id) == "0" else await self._get_ancestors(parent_id)
            return ListDetailResult(files=files, ancestors=anc)

        async def _flat_detail(folder_id="0", *, max_items=None):
            files = await self._list_files_flat(folder_id, max_items=max_items)
            anc = [] if str(folder_id) == "0" else await self._get_ancestors(folder_id)
            return ListDetailResult(files=files, ancestors=anc)

        self.drive.list_files_detail = _detail
        self.drive.list_files_flat_detail = _flat_detail
        orig_create = self._fake_create_post

        # 场景 A：等待 Relay create_post 期间出现同路径上传
        self._add_node("740", "WinShowA", True, "100")
        self._add_node("741", "E01.mkv", False, "740", size=100, sha1=SHA_A, pickcode="pc741")
        entered_a, release_a = asyncio.Event(), asyncio.Event()

        async def gated_create_a(gid, payload):
            entered_a.set()
            await self._wait(release_a)
            return await orig_create(gid, payload)

        self.svc.client = mock.AsyncMock(return_value=types.SimpleNamespace(
            create_post=gated_create_a, update_post=self._fake_update_post, get_post=self._fake_get_post,
        ))
        pub_a = asyncio.create_task(self.svc.publisher.publish(
            GID, drive_id=1, parent_id="100",
            items=[{"id": "740", "name": "WinShowA", "is_dir": True, "parent_id": "100"}],
            title="WinA", is_series=True, auto_sync=True, poll_interval=0,
        ))
        await self._wait(entered_a)
        self._add_node("742", "DuringPub.mkv", False, "740", size=200, sha1=SHA_B, pickcode="pc742")
        await self.bus.emit("after_upload", {
            "drive_config_id": 1, "remote_path": "/Media/WinShowA/DuringPub.mkv", "filename": "DuringPub.mkv",
            "file_size": 200, "result_file_id": "742", "result_parent_id": "740",
            "result_content_hash": SHA_B, "result_download_id": "pc742",
        })
        release_a.set()
        pid_a = (await pub_a)["post_id"]
        await self._drain_pending(pid_a)
        paths_a = {i["path"] for i in self.svc.gstore.load_post_file(GID, "manifests", pid_a)["manifest"]["items"]}
        self.assertEqual(paths_a, {"WinShowA/E01.mkv", "WinShowA/DuringPub.mkv"})

        # 场景 B：等待 Relay create_post 期间根目录改名 + 新路径上传（不带 result_parent_id 模拟旧宿主事件）
        self._add_node("750", "OrigShowB", True, "100")
        self._add_node("751", "B01.mkv", False, "750", size=110, sha1=SHA_A, pickcode="pc751")
        entered_b, release_b = asyncio.Event(), asyncio.Event()

        async def gated_create_b(gid, payload):
            entered_b.set()
            await self._wait(release_b)
            return await orig_create(gid, payload)

        self.svc.client = mock.AsyncMock(return_value=types.SimpleNamespace(
            create_post=gated_create_b, update_post=self._fake_update_post, get_post=self._fake_get_post,
        ))
        pub_b = asyncio.create_task(self.svc.publisher.publish(
            GID, drive_id=1, parent_id="100",
            items=[{"id": "750", "name": "OrigShowB", "is_dir": True, "parent_id": "100"}],
            title="WinB", is_series=True, auto_sync=True, poll_interval=0,
        ))
        await self._wait(entered_b)
        self.tree_nodes["750"].name = "RenamedShowB"
        self._add_node("752", "AfterRename.mkv", False, "750", size=210, sha1=SHA_B, pickcode="pc752")
        await self.bus.emit("after_upload", {
            "drive_config_id": 1, "remote_path": "/Media/RenamedShowB/AfterRename.mkv", "filename": "AfterRename.mkv",
            "file_size": 210,
        })
        release_b.set()
        pid_b = (await pub_b)["post_id"]
        await self._drain_pending(pid_b)
        local_b = self.svc.gstore.load_post_file(GID, "series", pid_b)
        self.assertEqual(local_b["watch_paths"][0]["path"], "Media/RenamedShowB")
        self.assertFalse(local_b.get("watch_dirty"))
        self.assertFalse(local_b.get("needs_resync"))
        paths_b = {i["path"] for i in self.svc.gstore.load_post_file(GID, "manifests", pid_b)["manifest"]["items"]}
        self.assertEqual(paths_b, {"RenamedShowB/B01.mkv", "RenamedShowB/AfterRename.mkv"})

        # 场景 C：等待 create_post 期间目录改名且无并发事件（正常 0 次 prepare），
        # 发布结束后新路径上传携带 result_parent_id → CID 兜底触发全扫并刷新 watch_paths
        self._add_node("760", "SilentShowC", True, "100")
        self._add_node("761", "C01.mkv", False, "760", size=120, sha1=SHA_A, pickcode="pc761")
        entered_c, release_c = asyncio.Event(), asyncio.Event()

        async def gated_create_c(gid, payload):
            entered_c.set()
            await self._wait(release_c)
            return await orig_create(gid, payload)

        self.svc.client = mock.AsyncMock(return_value=types.SimpleNamespace(
            create_post=gated_create_c, update_post=self._fake_update_post, get_post=self._fake_get_post,
        ))
        prep_spy = mock.AsyncMock(wraps=self.svc.sync.prepare)
        with mock.patch.object(self.svc.sync, "prepare", prep_spy):
            pub_c = asyncio.create_task(self.svc.publisher.publish(
                GID, drive_id=1, parent_id="100",
                items=[{"id": "760", "name": "SilentShowC", "is_dir": True, "parent_id": "100"}],
                title="WinC", is_series=True, auto_sync=True, poll_interval=0,
            ))
            await self._wait(entered_c)
            self.tree_nodes["760"].name = "SilentRenamedC"
            release_c.set()
            pid_c = (await pub_c)["post_id"]
            prep_spy.assert_not_awaited()

        self._add_node("762", "LaterC.mkv", False, "760", size=220, sha1=self.sha_c, pickcode="pc762")
        await self.bus.emit("after_upload", {
            "drive_config_id": 1, "remote_path": "/Media/SilentRenamedC/LaterC.mkv", "filename": "LaterC.mkv",
            "file_size": 220, "result_file_id": "762", "result_parent_id": "760",
            "result_content_hash": self.sha_c, "result_download_id": "pc762",
        })
        await self._drain_pending(pid_c)
        local_c = self.svc.gstore.load_post_file(GID, "series", pid_c)
        self.assertEqual(local_c["watch_paths"][0]["path"], "Media/SilentRenamedC")
        paths_c = {i["path"] for i in self.svc.gstore.load_post_file(GID, "manifests", pid_c)["manifest"]["items"]}
        self.assertEqual(paths_c, {"SilentRenamedC/C01.mkv", "SilentRenamedC/LaterC.mkv"})

    async def test_astra_r2_p0_1_poll_fallback_full_cancel_and_file_move_block_stale_hook(self):
        """Astra P0-R2-1 & 文件级过期：
        (1) 定时平铺触发 fallback_full 递归全扫第二个根目录时被取消，随后旧 Hook 批绝不发布已移出目录的私人文件；
        (2) 手动全扫遇 502 中断前，健康目录 B 内的单个文件已被移走 → 恢复后的旧 Hook 批经 Tier 2 核实绝不复活该文件。"""
        from rapid_upload_fakes import DriveListLimitError

        self._add_node("800", "Private", True, "0")
        self._add_node("810", "PollRootA", True, "100")
        self._add_node("811", "SubS", True, "810")
        self._add_node("812", "A01.mkv", False, "811", size=100, sha1=SHA_A, pickcode="pc812")
        self._add_node("820", "PollRootB", True, "100")
        self._add_node("821", "B01.mkv", False, "820", size=200, sha1=SHA_B, pickcode="pc821")

        post = await self.svc.publisher.publish(
            GID, drive_id=1, parent_id="100",
            items=[
                {"id": "810", "name": "PollRootA", "is_dir": True, "parent_id": "100"},
                {"id": "820", "name": "PollRootB", "is_dir": True, "parent_id": "100"},
            ],
            title="PollFallbackCancel", is_series=True, auto_sync=True, poll_interval=3600,
        )
        pid_p = post["post_id"]
        self.put_calls.clear()

        with mock.patch.object(rapid_group_sync, "DEBOUNCE_SECONDS", 30.0):
            # 1) SubS 收到完整 Tier 1 上传事件，随后 SubS 被移入 Private(800)
            self._add_node("813", "PrivateSubFile.mkv", False, "811", size=999, sha1=self.sha_d, pickcode="pc813")
            await self.bus.emit("after_upload", {
                "drive_config_id": 1, "remote_path": "/Media/PollRootA/SubS/PrivateSubFile.mkv",
                "filename": "PrivateSubFile.mkv", "file_size": 999,
                "result_file_id": "813", "result_parent_id": "811",
                "result_content_hash": self.sha_d, "result_download_id": "pc813",
            })
            self.tree_nodes["811"].parent_id = "800"

            # 2) 定时平铺命中超限触发 fallback_full，在递归扫描 PollRootB(820) 时取消
            orig_flat = self.drive.list_files_flat
            orig_list = self.drive.list_files
            b_hit = asyncio.Event()
            b_gate = asyncio.Event()

            async def _limit_flat(folder_id="0", *, max_items=None):
                if str(folder_id) == "810":
                    raise DriveListLimitError("trigger fallback_full")
                return await orig_flat(folder_id, max_items=max_items)

            async def _cancel_on_b(parent_id="0"):
                if str(parent_id) == "820":
                    b_hit.set()
                    await b_gate.wait()
                return await orig_list(parent_id)

            self.drive.list_files_flat = _limit_flat
            self.drive.list_files = _cancel_on_b
            try:
                poll_task = asyncio.create_task(self.svc.sync.run_poll(GID, pid_p))
                await self._wait(b_hit)
                poll_task.cancel()
                with self.assertRaises(asyncio.CancelledError):
                    await poll_task
            finally:
                self.drive.list_files_flat = orig_flat
                self.drive.list_files = orig_list

            # 3) 旧 Hook 批恢复执行 → 必须已降级，绝不把 PrivateSubFile.mkv 写入 manifest/Relay/seed
            await self.svc.sync.run_sync(GID, pid_p, auto=True)

        paths = {i["path"] for i in self.svc.gstore.load_post_file(GID, "manifests", pid_p)["manifest"]["items"]}
        self.assertNotIn("PollRootA/SubS/PrivateSubFile.mkv", paths)
        self.assertEqual(paths, {"PollRootB/B01.mkv"})
        # 同时核实所有已提交给 Relay 的加密清单，绝无中间错误 revision 含 PrivateSubFile.mkv
        import rapid_group_crypto as gc
        enc_key, _ = self.svc.keys(GID).post_keys(GID, pid_p)
        for payload in self.put_calls:
            dec_m = gc.open_sealed(
                "manifest", enc_key,
                gc.aad_manifest(GID, pid_p, "M0wNer123456", payload["revision"]),
                payload["encrypted_manifest"],
            )
            self.assertNotIn("PollRootA/SubS/PrivateSubFile.mkv", {i["path"] for i in dec_m["items"]})
        seed_pcs = {e["pickcode"] for e in self.svc.seed.get(GID, pid_p)["items"].values()}
        self.assertNotIn("pc813", seed_pcs)

        # (2) 单文件移出健康目录 PollRootB(820) + 手动全扫 502 中断 → 恢复的旧 Hook 批经 Tier 2 核实绝不复活该文件
        self.put_calls.clear()
        with mock.patch.object(rapid_group_sync, "DEBOUNCE_SECONDS", 30.0):
            self._add_node("822", "MovedSolo.mkv", False, "820", size=555, sha1=self.sha_c, pickcode="pc822")
            await self.bus.emit("after_upload", {
                "drive_config_id": 1, "remote_path": "/Media/PollRootB/MovedSolo.mkv",
                "filename": "MovedSolo.mkv", "file_size": 555,
                "result_file_id": "822", "result_parent_id": "820",
                "result_content_hash": self.sha_c, "result_download_id": "pc822",
            })
            # 文件本身移入 Private(800)，PollRootB 仍在原处
            self.tree_nodes["822"].parent_id = "800"
            orig_scan = self.svc.publisher._scan
            self.svc.publisher._scan = mock.AsyncMock(side_effect=UserError("502 mid scan", 502))
            with self.assertRaises(UserError):
                await self.svc.sync.sync_now(GID, pid_p)
            self.svc.publisher._scan = orig_scan

            await self.svc.sync.run_sync(GID, pid_p, auto=True)

        self.assertEqual(self.put_calls, [])
        paths2 = {i["path"] for i in self.svc.gstore.load_post_file(GID, "manifests", pid_p)["manifest"]["items"]}
        self.assertNotIn("PollRootB/MovedSolo.mkv", paths2)
        seed_pcs2 = {e["pickcode"] for e in self.svc.seed.get(GID, pid_p)["items"].values()}
        self.assertNotIn("pc822", seed_pcs2)

    async def test_astra_r2_p0_2_publish_buffer_never_resurrects_moved_deleted_or_replaced_file(self):
        """Astra P0-R2-2：首次发布过渡缓冲重放必须降级至 Tier 2 实时列举，严禁凭扫描前/窗口内历史事件回灌：
        (A) 扫描 A 期间 B 收到 F 上传随后 F 移入私人目录（B 仍健康），扫描 B 排除 F → 重放绝不复活 F；
        (B) Relay 等待期间收到子目录上传随后整个子目录移出 → 重放绝不越界发布；
        (C) Relay 等待期间上传的文件被删除或被同名新文件替换 → 最终清单与保种坐标严格匹配最新目录内容。"""
        from devrt.stubs import ListDetailResult

        self._add_node("800", "Private", True, "0")

        async def _detail(parent_id="0"):
            files = await self._list_files(parent_id)
            anc = [] if str(parent_id) == "0" else await self._get_ancestors(parent_id)
            return ListDetailResult(files=files, ancestors=anc)

        async def _flat_detail(folder_id="0", *, max_items=None):
            files = await self._list_files_flat(folder_id, max_items=max_items)
            anc = [] if str(folder_id) == "0" else await self._get_ancestors(folder_id)
            return ListDetailResult(files=files, ancestors=anc)

        self.drive.list_files_detail = _detail
        self.drive.list_files_flat_detail = _flat_detail

        # 场景 A：扫描 A(830) 期间 B(840) 收到 F(842) 上传，随后 F 移入 Private(800)，扫描 B 时已无 F
        self._add_node("830", "PubA", True, "100")
        self._add_node("831", "A1.mkv", False, "830", size=100, sha1=SHA_A, pickcode="pc831")
        self._add_node("840", "PubB", True, "100")
        self._add_node("841", "B1.mkv", False, "840", size=110, sha1=SHA_B, pickcode="pc841")
        a_scanned = asyncio.Event()
        resume_b = asyncio.Event()

        async def _gated_flat_a(folder_id="0", *, max_items=None):
            res = await _flat_detail(folder_id, max_items=max_items)
            if str(folder_id) == "830":
                a_scanned.set()
                await self._wait(resume_b)
            return res

        self.drive.list_files_flat_detail = _gated_flat_a
        pub_a_task = asyncio.create_task(self.svc.publisher.publish(
            GID, drive_id=1, parent_id="100",
            items=[
                {"id": "830", "name": "PubA", "is_dir": True, "parent_id": "100"},
                {"id": "840", "name": "PubB", "is_dir": True, "parent_id": "100"},
            ],
            title="PubBufferMove", is_series=True, auto_sync=True, poll_interval=0,
        ))
        await self._wait(a_scanned)
        # 在 B 被扫描之前：F 上传到 B 触发事件，随后立刻被移走
        self._add_node("842", "SecretF.mkv", False, "840", size=999, sha1=self.sha_d, pickcode="pc842")
        await self.bus.emit("after_upload", {
            "drive_config_id": 1, "remote_path": "/Media/PubB/SecretF.mkv", "filename": "SecretF.mkv",
            "file_size": 999, "result_file_id": "842", "result_parent_id": "840",
            "result_content_hash": self.sha_d, "result_download_id": "pc842",
        })
        self.tree_nodes["842"].parent_id = "800"
        resume_b.set()
        pid_a = (await pub_a_task)["post_id"]
        self.drive.list_files_flat_detail = _flat_detail
        self.put_calls.clear()
        await self._drain_pending(pid_a)
        self.assertEqual(self.put_calls, [])
        paths_a = {i["path"] for i in self.svc.gstore.load_post_file(GID, "manifests", pid_a)["manifest"]["items"]}
        self.assertEqual(paths_a, {"PubA/A1.mkv", "PubB/B1.mkv"})
        self.assertNotIn("pc842", {e["pickcode"] for e in self.svc.seed.get(GID, pid_a)["items"].values()})

        # 场景 B：Relay 等待期间 S01(851) 收到上传，随后整个 S01 移入 Private(800)
        orig_create = self._fake_create_post
        self._add_node("850", "PubSubMove", True, "100")
        self._add_node("851", "S01", True, "850")
        self._add_node("852", "E01.mkv", False, "851", size=120, sha1=SHA_A, pickcode="pc852")
        self._add_node("853", "S02", True, "850")
        self._add_node("854", "E02.mkv", False, "853", size=130, sha1=SHA_B, pickcode="pc854")
        ent_b, rel_b = asyncio.Event(), asyncio.Event()

        async def _gated_create_b(gid, payload):
            ent_b.set()
            await self._wait(rel_b)
            return await orig_create(gid, payload)

        self.svc.client = mock.AsyncMock(return_value=types.SimpleNamespace(
            create_post=_gated_create_b, update_post=self._fake_update_post, get_post=self._fake_get_post,
        ))
        pub_b_task = asyncio.create_task(self.svc.publisher.publish(
            GID, drive_id=1, parent_id="100",
            items=[{"id": "850", "name": "PubSubMove", "is_dir": True, "parent_id": "100"}],
            title="PubSubMove", is_series=True, auto_sync=True, poll_interval=0,
        ))
        await self._wait(ent_b)
        self._add_node("855", "MovedSubNew.mkv", False, "851", size=777, sha1=self.sha_d, pickcode="pc855")
        await self.bus.emit("after_upload", {
            "drive_config_id": 1, "remote_path": "/Media/PubSubMove/S01/MovedSubNew.mkv",
            "filename": "MovedSubNew.mkv", "file_size": 777,
            "result_file_id": "855", "result_parent_id": "851",
            "result_content_hash": self.sha_d, "result_download_id": "pc855",
        })
        self.tree_nodes["851"].parent_id = "800"
        rel_b.set()
        pid_b = (await pub_b_task)["post_id"]
        await self._drain_pending(pid_b)
        paths_b = {i["path"] for i in self.svc.gstore.load_post_file(GID, "manifests", pid_b)["manifest"]["items"]}
        self.assertEqual(paths_b, {"PubSubMove/S02/E02.mkv"})
        self.assertNotIn("pc855", {e["pickcode"] for e in self.svc.seed.get(GID, pid_b)["items"].values()})

        # 场景 C：Relay 等待期间上传 Del.mkv 后删除，上传 Rep.mkv 后被同名新版本替换
        self._add_node("860", "PubDelRep", True, "100")
        self._add_node("861", "Keep.mkv", False, "860", size=100, sha1=SHA_A, pickcode="pc861")
        ent_c, rel_c = asyncio.Event(), asyncio.Event()

        async def _gated_create_c(gid, payload):
            ent_c.set()
            await self._wait(rel_c)
            return await orig_create(gid, payload)

        self.svc.client = mock.AsyncMock(return_value=types.SimpleNamespace(
            create_post=_gated_create_c, update_post=self._fake_update_post, get_post=self._fake_get_post,
        ))
        pub_c_task = asyncio.create_task(self.svc.publisher.publish(
            GID, drive_id=1, parent_id="100",
            items=[{"id": "860", "name": "PubDelRep", "is_dir": True, "parent_id": "100"}],
            title="PubDelRep", is_series=True, auto_sync=True, poll_interval=0,
        ))
        await self._wait(ent_c)
        sha_new = "f" * 40
        # 上传后立刻删除 Del.mkv
        self._add_node("862", "Del.mkv", False, "860", size=200, sha1=SHA_B, pickcode="pc862_del")
        await self.bus.emit("after_upload", {
            "drive_config_id": 1, "remote_path": "/Media/PubDelRep/Del.mkv", "filename": "Del.mkv",
            "file_size": 200, "result_file_id": "862", "result_parent_id": "860",
            "result_content_hash": SHA_B, "result_download_id": "pc862_del",
        })
        self.tree_nodes.pop("862")
        # 上传旧 Rep.mkv 后被同名新文件替换
        self._add_node("863", "Rep.mkv", False, "860", size=300, sha1=self.sha_c, pickcode="pc863_old")
        await self.bus.emit("after_upload", {
            "drive_config_id": 1, "remote_path": "/Media/PubDelRep/Rep.mkv", "filename": "Rep.mkv",
            "file_size": 300, "result_file_id": "863", "result_parent_id": "860",
            "result_content_hash": self.sha_c, "result_download_id": "pc863_old",
        })
        self.tree_nodes.pop("863")
        self._add_node("864", "Rep.mkv", False, "860", size=333, sha1=sha_new, pickcode="pc864_new")
        rel_c.set()
        pid_c = (await pub_c_task)["post_id"]
        await self._drain_pending(pid_c)
        items_c = {i["path"]: i for i in self.svc.gstore.load_post_file(GID, "manifests", pid_c)["manifest"]["items"]}
        self.assertEqual(set(items_c.keys()), {"PubDelRep/Keep.mkv", "PubDelRep/Rep.mkv"})
        self.assertEqual(items_c["PubDelRep/Rep.mkv"]["sha1"], sha_new)
        self.assertEqual(items_c["PubDelRep/Rep.mkv"]["size"], 333)
        seed_c = self.svc.seed.get(GID, pid_c)["items"]
        self.assertEqual(seed_c[items_c["PubDelRep/Rep.mkv"]["id"]]["pickcode"], "pc864_new")
        self.assertNotIn("pc862_del", {e["pickcode"] for e in seed_c.values()})
        self.assertNotIn("pc863_old", {e["pickcode"] for e in seed_c.values()})

    async def test_astra_r2_p1_4_and_p2_3_multi_parent_publish_rename_and_unrelated_event_filtering(self):
        """Astra P1-R2-4 & P2-R2-3：
        (1) 跨父目录多选（/DirA/Show1 + /DirB/Show2，默认父目录为 DirA，仅开 Hook 关闭定时）：
            发布窗口内非默认根 Show2 原地改名且事件缺 result_parent_id → 必须刷新监听并补偿扫描；
        (2) 根级目录发布（cached_path=''）窗口内出现根盘松散文件或已知非监听兄弟目录事件 → 0 额外刷新与扫描。"""
        from devrt.stubs import ListDetailResult

        async def _detail(parent_id="0"):
            files = await self._list_files(parent_id)
            anc = [] if str(parent_id) == "0" else await self._get_ancestors(parent_id)
            return ListDetailResult(files=files, ancestors=anc)

        async def _flat_detail(folder_id="0", *, max_items=None):
            files = await self._list_files_flat(folder_id, max_items=max_items)
            anc = [] if str(folder_id) == "0" else await self._get_ancestors(folder_id)
            return ListDetailResult(files=files, ancestors=anc)

        self.drive.list_files_detail = _detail
        self.drive.list_files_flat_detail = _flat_detail
        orig_create = self._fake_create_post

        # (1) P1-R2-4：跨父目录多选，非默认父目录 DirB 下 Show2 改名且事件无 result_parent_id
        self._add_node("870", "DirA", True, "0")
        self._add_node("871", "Show1", True, "870")
        self._add_node("872", "A1.mkv", False, "871", size=100, sha1=SHA_A, pickcode="pc872")
        self._add_node("880", "DirB", True, "0")
        self._add_node("881", "Show2", True, "880")
        self._add_node("882", "B1.mkv", False, "881", size=110, sha1=SHA_B, pickcode="pc882")

        ent_mp, rel_mp = asyncio.Event(), asyncio.Event()

        async def _gated_create_mp(gid, payload):
            ent_mp.set()
            await self._wait(rel_mp)
            return await orig_create(gid, payload)

        self.svc.client = mock.AsyncMock(return_value=types.SimpleNamespace(
            create_post=_gated_create_mp, update_post=self._fake_update_post, get_post=self._fake_get_post,
        ))
        pub_mp = asyncio.create_task(self.svc.publisher.publish(
            GID, drive_id=1, parent_id="870",
            items=[
                {"id": "871", "name": "Show1", "is_dir": True, "parent_id": "870"},
                {"id": "881", "name": "Show2", "is_dir": True, "parent_id": "880"},
            ],
            title="MultiParentWin", is_series=True, auto_sync=True, poll_interval=0,
        ))
        await self._wait(ent_mp)
        self.tree_nodes["881"].name = "Show2Renamed"
        self._add_node("883", "B2.mkv", False, "881", size=220, sha1=self.sha_c, pickcode="pc883")
        await self.bus.emit("after_upload", {
            "drive_config_id": 1, "remote_path": "/DirB/Show2Renamed/B2.mkv", "filename": "B2.mkv",
            "file_size": 220,
        })
        rel_mp.set()
        pid_mp = (await pub_mp)["post_id"]
        await self._drain_pending(pid_mp)
        local_mp = self.svc.gstore.load_post_file(GID, "series", pid_mp)
        self.assertEqual(sorted(w["path"] for w in local_mp["watch_paths"]), ["DirA/Show1", "DirB/Show2Renamed"])
        self.assertFalse(local_mp.get("watch_dirty"))
        self.assertFalse(local_mp.get("needs_resync"))
        paths_mp = {i["path"] for i in self.svc.gstore.load_post_file(GID, "manifests", pid_mp)["manifest"]["items"]}
        self.assertEqual(paths_mp, {"Show1/A1.mkv", "Show2Renamed/B1.mkv", "Show2Renamed/B2.mkv"})

        # (2) P2-R2-3：根级目录发布（cached_path=""）期间收到根盘松散文件与无关兄弟目录事件（带独立 parent_id）→ 0 额外请求
        self._add_node("890", "RootShow", True, "0")
        self._add_node("891", "R1.mkv", False, "890", size=100, sha1=SHA_A, pickcode="pc891")
        ent_r, rel_r = asyncio.Event(), asyncio.Event()
        detail_count = [0]
        flat_detail_count = [0]

        async def _count_detail(parent_id="0"):
            detail_count[0] += 1
            return await _detail(parent_id)

        async def _count_flat_detail(folder_id="0", *, max_items=None):
            flat_detail_count[0] += 1
            return await _flat_detail(folder_id, max_items=max_items)

        self.drive.list_files_detail = _count_detail
        self.drive.list_files_flat_detail = _count_flat_detail

        async def _gated_create_r(gid, payload):
            ent_r.set()
            await self._wait(rel_r)
            return await orig_create(gid, payload)

        self.svc.client = mock.AsyncMock(return_value=types.SimpleNamespace(
            create_post=_gated_create_r, update_post=self._fake_update_post, get_post=self._fake_get_post,
        ))
        self.put_calls.clear()
        prep_spy = mock.AsyncMock(wraps=self.svc.sync.prepare)
        with mock.patch.object(self.svc.sync, "prepare", prep_spy):
            pub_r = asyncio.create_task(self.svc.publisher.publish(
                GID, drive_id=1, parent_id="0",
                items=[{"id": "890", "name": "RootShow", "is_dir": True, "parent_id": "0"}],
                title="RootWinFilter", is_series=True, auto_sync=True, poll_interval=0,
            ))
            await self._wait(ent_r)
            # 记录扫描完成后、进入等待 Relay 期间的请求基线，证明无关事件绝不产生额外网盘列举
            base_detail = detail_count[0]
            base_flat = flat_detail_count[0]
            base_list = len(self.list_calls)
            base_anc = len(self.ancestor_calls)
            # 根盘松散文件 + 无关兄弟目录文件（parent_id="999" != "890"）
            await self.bus.emit("after_upload", {
                "drive_config_id": 1, "remote_path": "/loose.mkv", "filename": "loose.mkv",
                "file_size": 50, "result_file_id": "991", "result_parent_id": "0",
            })
            await self.bus.emit("after_upload", {
                "drive_config_id": 1, "remote_path": "/UnrelatedOther/movie.mkv", "filename": "movie.mkv",
                "file_size": 60, "result_file_id": "992", "result_parent_id": "999",
            })
            rel_r.set()
            pid_r = (await pub_r)["post_id"]
            await self._drain_pending(pid_r)
            prep_spy.assert_not_awaited()

        local_r = self.svc.gstore.load_post_file(GID, "series", pid_r)
        self.assertFalse(local_r.get("watch_dirty"))
        self.assertFalse(local_r.get("needs_resync"))
        self.assertEqual(self.put_calls, [])
        self.assertEqual(detail_count[0], base_detail)
        self.assertEqual(flat_detail_count[0], base_flat)
        self.assertEqual(len(self.list_calls), base_list)
        self.assertEqual(len(self.ancestor_calls), base_anc)

    async def test_astra_r3_p0_1_successful_poll_fallback_and_refresh_replay_never_resurrect_moved_file(self):
        """Astra P0-R3-1：
        (A) 定时扫描成功无变化（scanned==current）后，跨越该次扫描的旧 Hook 批已降级，绝不复活移出健康目录的文件；
        (B) 定时扫描触发 fallback_full 并成功后，同样绝不复活已移出文件；
        (C) 换源刷新窗口内同时出现已移走文件 F_gone 与真实保留文件 F_real，重放经 Tier 2 只入库 F_real。"""
        from rapid_upload_fakes import DriveListLimitError

        self._add_node("800", "Private", True, "0")
        self._add_node("900", "PollOkA", True, "100")
        self._add_node("901", "A1.mkv", False, "900", size=100, sha1=SHA_A, pickcode="pc901")
        self._add_node("910", "PollOkB", True, "100")
        self._add_node("911", "B1.mkv", False, "910", size=110, sha1=SHA_B, pickcode="pc911")

        post = await self.svc.publisher.publish(
            GID, drive_id=1, parent_id="100",
            items=[
                {"id": "900", "name": "PollOkA", "is_dir": True, "parent_id": "100"},
                {"id": "910", "name": "PollOkB", "is_dir": True, "parent_id": "100"},
            ],
            title="PollSuccessDemote", is_series=True, auto_sync=True, poll_interval=3600,
        )
        pid_ok = post["post_id"]
        self.put_calls.clear()

        # 路径 A1：定时扫描成功无变化（scanned == current）
        with mock.patch.object(rapid_group_sync, "DEBOUNCE_SECONDS", 30.0):
            self._add_node("912", "MovedBeforePoll.mkv", False, "910", size=999, sha1=self.sha_d, pickcode="pc912")
            await self.bus.emit("after_upload", {
                "drive_config_id": 1, "remote_path": "/Media/PollOkB/MovedBeforePoll.mkv",
                "filename": "MovedBeforePoll.mkv", "file_size": 999,
                "result_file_id": "912", "result_parent_id": "910",
                "result_content_hash": self.sha_d, "result_download_id": "pc912",
            })
            # F 移入 Private(800)，PollOkB(910) 自身与 CID 均不变
            self.tree_nodes["912"].parent_id = "800"
            r_poll = await self.svc.sync.run_poll(GID, pid_ok)
            self.assertFalse(r_poll["changed"])
            # 随后防抖到期跑旧 Hook 批 → 必须经 Tier 2 实盘核验，0 PUT，绝不复活 MovedBeforePoll.mkv
            await self.svc.sync.run_sync(GID, pid_ok, auto=True)

        self.assertEqual(self.put_calls, [])
        paths_a1 = {i["path"] for i in self.svc.gstore.load_post_file(GID, "manifests", pid_ok)["manifest"]["items"]}
        self.assertEqual(paths_a1, {"PollOkA/A1.mkv", "PollOkB/B1.mkv"})
        self.assertNotIn("pc912", {e["pickcode"] for e in self.svc.seed.get(GID, pid_ok)["items"].values()})

        # 路径 A2：定时扫描触发 fallback_full 并成功返回
        orig_flat = self.drive.list_files_flat

        async def _force_fallback(folder_id="0", *, max_items=None):
            if str(folder_id) == "900":
                raise DriveListLimitError("force fallback_full")
            return await orig_flat(folder_id, max_items=max_items)

        with mock.patch.object(rapid_group_sync, "DEBOUNCE_SECONDS", 30.0):
            self._add_node("913", "MovedBeforeFallback.mkv", False, "910", size=888, sha1=self.sha_c, pickcode="pc913")
            await self.bus.emit("after_upload", {
                "drive_config_id": 1, "remote_path": "/Media/PollOkB/MovedBeforeFallback.mkv",
                "filename": "MovedBeforeFallback.mkv", "file_size": 888,
                "result_file_id": "913", "result_parent_id": "910",
                "result_content_hash": self.sha_c, "result_download_id": "pc913",
            })
            self.tree_nodes["913"].parent_id = "800"
            self.drive.list_files_flat = _force_fallback
            try:
                r_fb = await self.svc.sync.run_poll(GID, pid_ok)
                self.assertFalse(r_fb["changed"])
            finally:
                self.drive.list_files_flat = orig_flat
            await self.svc.sync.run_sync(GID, pid_ok, auto=True)

        self.assertEqual(self.put_calls, [])
        paths_a2 = {i["path"] for i in self.svc.gstore.load_post_file(GID, "manifests", pid_ok)["manifest"]["items"]}
        self.assertEqual(paths_a2, {"PollOkA/A1.mkv", "PollOkB/B1.mkv"})
        self.assertNotIn("pc913", {e["pickcode"] for e in self.svc.seed.get(GID, pid_ok)["items"].values()})

        # 路径 B：换源刷新窗口（end_source_refresh）内出现上传后立刻移走的 F_gone 与真实留存的 F_real
        self._add_node("920", "SwitchedSrc", True, "100")
        self._add_node("921", "S1.mkv", False, "920", size=120, sha1=SHA_A, pickcode="pc921")
        prep_entered, release_prep = asyncio.Event(), asyncio.Event()
        orig_prep = self.svc.sync.prepare

        async def _gated_prep(gid, pid, **kw):
            prep_entered.set()
            await self._wait(release_prep)
            return await orig_prep(gid, pid, **kw)

        self.svc.sync.prepare = _gated_prep
        repub_task = asyncio.create_task(self.svc.publisher.republish(
            GID, pid_ok, drive_id=1, parent_id="100",
            items=[{"id": "920", "name": "SwitchedSrc", "is_dir": True, "parent_id": "100"}],
            change_summary="换源测试刷新重放",
        ))
        await self._wait(prep_entered)
        # 刷新窗口内：F_gone 上传后立刻移走，F_real 留在 SwitchedSrc 中
        self._add_node("922", "F_gone.mkv", False, "920", size=777, sha1=self.sha_d, pickcode="pc922_gone")
        await self.bus.emit("after_upload", {
            "drive_config_id": 1, "remote_path": "/Media/SwitchedSrc/F_gone.mkv", "filename": "F_gone.mkv",
            "file_size": 777, "result_file_id": "922", "result_parent_id": "920",
            "result_content_hash": self.sha_d, "result_download_id": "pc922_gone",
        })
        self.tree_nodes["922"].parent_id = "800"
        self._add_node("923", "F_real.mkv", False, "920", size=234, sha1=SHA_B, pickcode="pc923_real")
        await self.bus.emit("after_upload", {
            "drive_config_id": 1, "remote_path": "/Media/SwitchedSrc/F_real.mkv", "filename": "F_real.mkv",
            "file_size": 234, "result_file_id": "923", "result_parent_id": "920",
            "result_content_hash": SHA_B, "result_download_id": "pc923_real",
        })
        release_prep.set()
        await repub_task
        self.svc.sync.prepare = orig_prep
        await self._drain_pending(pid_ok)
        paths_b = {i["path"] for i in self.svc.gstore.load_post_file(GID, "manifests", pid_ok)["manifest"]["items"]}
        self.assertEqual(paths_b, {"SwitchedSrc/S1.mkv", "SwitchedSrc/F_real.mkv"})
        self.assertNotIn("pc922_gone", {e["pickcode"] for e in self.svc.seed.get(GID, pid_ok)["items"].values()})

    async def test_astra_r3_p1_1_tier2_uses_strict_detail_and_blocks_missing_data_short_page_cid_mismatch(self):
        """Astra P1-R3-1：新宿主 Tier 2 优先消费严格 list_files_detail()：
        遇缺失 data / 短页 / 条目 cid 矛盾时进入临时 502 重试，绝不提交缩减清单或修改已有保种；
        恢复健康后单次 list_files_detail 完成更新（0 次独立 list_files / get_ancestors）。"""
        from devrt.stubs import ListDetailResult

        class DriveListError(RuntimeError):
            pass

        def _inline_anc(fid):
            chain = []
            cur = self.tree_nodes.get(str(fid))
            while cur is not None:
                chain.append({"id": cur.id, "name": cur.name})
                cur = self.tree_nodes.get(cur.parent_id) if cur.parent_id != "0" else None
            return list(reversed(chain))

        mode = ["missing_data"]
        detail_calls = []

        async def _strict_detail(parent_id="0"):
            detail_calls.append(str(parent_id))
            if str(parent_id) == "201":
                if mode[0] == "missing_data":
                    raise DriveListError("115 目录列举响应缺少 data 字段")
                if mode[0] == "short_page":
                    raise DriveListError("115 目录列举返回记录数不完整")
                if mode[0] == "cid_mismatch":
                    raise DriveListError("115 目录列举条目归属目录与请求目录不符")
            files = [n for n in self.tree_nodes.values() if n.parent_id == str(parent_id)]
            anc = [] if str(parent_id) == "0" else _inline_anc(parent_id)
            return ListDetailResult(files=files, ancestors=anc)

        self.drive.list_files_detail = _strict_detail
        self.put_calls.clear()
        orig_paths = {i["path"] for i in self._manifest()["items"]}
        orig_seed = dict(self._seeding()["items"])

        # 对 S01(201) 依次模拟缺 data、短页、条目 cid 矛盾的严格拒收 → 绝不缩减清单、不改保种，走临时 502 重试
        for err_mode in ("missing_data", "short_page", "cid_mismatch"):
            mode[0] = err_mode
            batch = rapid_group_sync._Batch(self._local()["source_epoch"])
            batch.add_dir("Show/S01", ("200", "Show", "201"))
            self.svc.sync._batches[(GID, self.pid)] = batch
            res = await self.svc.sync.run_sync(GID, self.pid, auto=True)
            self.assertTrue(res.get("retry_scheduled"), err_mode)
            self.assertFalse(res.get("stopped"), err_mode)
            self.assertEqual(self.put_calls, [], err_mode)
            self.assertEqual({i["path"] for i in self._manifest()["items"]}, orig_paths, err_mode)
            self.assertEqual(self._seeding()["items"], orig_seed, err_mode)
            self.svc.sync._clear_retries((GID, self.pid))
            self.svc.sync._dirty.discard((GID, self.pid))

        # 恢复正常并新增 E02.mkv → 单次 list_files_detail("201") 完成 Tier 2（0 次独立 list_files / get_ancestors）
        mode[0] = "ok"
        self._add_node("399", "E02.mkv", False, "201", size=420, sha1=self.sha_d, pickcode="pc399")
        detail_calls.clear()
        self.list_calls.clear()
        self.ancestor_calls.clear()
        batch_ok = rapid_group_sync._Batch(self._local()["source_epoch"])
        batch_ok.add_dir("Show/S01", ("200", "Show", "201"))
        self.svc.sync._batches[(GID, self.pid)] = batch_ok
        res_ok = await self.svc.sync.run_sync(GID, self.pid, auto=True)
        self.assertTrue(res_ok["changed"])
        self.assertEqual(detail_calls, ["201"])
        self.assertEqual(self.list_calls, [])
        self.assertEqual(self.ancestor_calls, [])
        self.assertIn("Show/S01/E02.mkv", {i["path"] for i in self._manifest()["items"]})


if __name__ == "__main__":
    unittest.main()
