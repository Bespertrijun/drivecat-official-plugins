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
CHAIN = [{"id": "100", "name": "Show"}, {"id": "101", "name": "Season 1"}]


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
        self.scan = mock.AsyncMock(return_value=([dict(FILE_A)], [], []))
        self.republish = mock.AsyncMock(return_value={"revision": 2, "added": 1, "removed": 0})
        self.svc.publisher._scan = self.scan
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
        self.republish.assert_awaited_once_with(GID, PID, change_summary="自动同步：新增 1 个文件")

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


if __name__ == "__main__":
    unittest.main()
