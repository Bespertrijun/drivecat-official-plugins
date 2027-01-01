"""大清单扩容改造专项测试：
1. 上限放开到 100_000（空目录保持 5000）与旧格式解析错误截断
2. P0-1 部分保种超 5000 段 / 超 58 KiB 字节上限安全降级与单帖隔离，以及 WS 分帧 UTF-8 字节上限
3. A2 / P0-4 / P0-5 接收任务异步 journal 落盘、崩溃回放（含尾行截断）、删除墓碑不复活、
   skipped_sha1s 外置、O(1) 计数、GET /receive/tasks/{id} 过滤与截断、warnings 封顶 20
4. A3-1 / A3-2 / manifests 2 小时 TTL 清理：group_saved.json 拆侧车与旧格式迁移、
   series 轮询 (mtime_ns, size) 缓存零重复读盘、manifests 过期清理
"""

import asyncio
import json
import logging
import os
import tempfile
import threading
import time
import types
import unittest
from pathlib import Path
from unittest import mock

from rapid_upload_fakes import Harness

import rapid_codec
import rapid_common
import rapid_crypto as rc
import rapid_group_crypto as gc
import rapid_group_seed
import rapid_group_store
import rapid_group_sync
import rapid_groups
import rapid_provider
import rapid_receive
from rapid_common import UserError
from rapid_store import JsonStore

GID = "Gr0up1Abc2De"
PID1 = "P0st1Xyz2Abc"
PID2 = "P0st2Xyz2Abc"
RELAY = "https://relay.example.com"
LOG = "rapid-large-manifest-test"


def _js(root: Path) -> JsonStore:
    return JsonStore(types.SimpleNamespace(root=root), logging.getLogger(LOG))


class LimitsAndCodecTests(unittest.TestCase):
    def test_constants(self):
        self.assertEqual(rc.MAX_ITEMS, 100_000)
        self.assertEqual(rc.MAX_EMPTY_DIRS, 5000)
        self.assertEqual(gc.MAX_RANGE_SEGMENTS, 5000)
        self.assertEqual(rapid_common.HOST_FLAT_MAX_ITEMS, 100_000)

    def test_parse_codes_caps_errors_and_truncates_long_raw_lines(self):
        bad_lines = [f"bad-line-{i}-" + ("x" * 500) for i in range(rapid_codec.MAX_PARSE_ERRORS + 35)]
        items, errors = rapid_codec.parse_codes("\n".join(bad_lines))
        self.assertEqual(items, [])
        self.assertEqual(len(errors), rapid_codec.MAX_PARSE_ERRORS + 1)
        self.assertLessEqual(len(errors[0]["raw"]), rapid_codec.MAX_ERROR_RAW_CHARS + 1)
        self.assertTrue(errors[0]["raw"].endswith("…"))
        self.assertIn("另有 35 条错误已省略", errors[-1]["message"])
        # P2-1：parse_codes_detailed 返回真实错误总数（而非被截断后的 201）
        items2, errors2, total_errors = rapid_codec.parse_codes_detailed("\n".join(bad_lines))
        self.assertEqual(items2, [])
        self.assertEqual(len(errors2), rapid_codec.MAX_PARSE_ERRORS + 1)
        self.assertEqual(total_errors, rapid_codec.MAX_PARSE_ERRORS + 35)


class PartialSeedingDegradationTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.store = rapid_group_store.GroupStore(_js(Path(self.temp.name)), logging.getLogger(LOG))
        self.alerts = []
        self._dedup_keys = set()

    def _make_seed_mgr(self, groups, hub):
        def add_alert(gid, kind, text, **kw):
            dk = kw.get("dedup_key")
            if dk and dk in self._dedup_keys:
                return
            if dk:
                self._dedup_keys.add(dk)
            self.alerts.append((gid, kind, text, kw))

        svc = types.SimpleNamespace(
            gstore=self.store,
            groups=groups,
            hub=hub,
            log=logging.getLogger(LOG),
            add_alert=add_alert,
        )
        return rapid_group_seed.SeedManager(svc)

    def test_encode_ranges_bounded_over_5000_segments_keeps_largest_spans(self):
        # 5100 个单文件孤立段 + 一个 500 文件的连续大段，不得谎报 "all"
        ids = [2 * i + 1 for i in range(5100)] + list(range(100_000, 100_500))
        encoded, truncated = gc.encode_ranges_bounded(ids)
        self.assertTrue(truncated)
        self.assertNotEqual(encoded, "all")
        segs = gc.decode_ranges(encoded)
        self.assertFalse(segs.all)
        self.assertLessEqual(len(segs.spans), gc.MAX_RANGE_SEGMENTS)
        self.assertIn((100_000, 100_499), segs.spans)

    def test_encode_ranges_bounded_respects_max_chars_for_long_ids(self):
        # 10 位大 ID，按 200 字符上限截断
        ids = [1_000_000_000 + 2 * i for i in range(50)]
        encoded, truncated = gc.encode_ranges_bounded(ids, max_chars=200)
        self.assertTrue(truncated)
        self.assertLessEqual(len(encoded), 200)
        segs = gc.decode_ranges(encoded)
        self.assertFalse(segs.all)
        self.assertGreater(len(segs.spans), 0)

    async def test_seed_manager_degrades_and_isolates_siblings_in_flush_and_register(self):
        groups = {GID: {"group_id": GID, "relay": RELAY, "status": "active", "seed_enabled": True}}

        class _Hub:
            def __init__(self):
                self.registered = []
                self.unregistered = []

            async def group_register(self, relay, entries):
                self.registered.append((relay, entries))
                return 1

            async def group_unregister(self, relay, gid, post_ids=None):
                self.unregistered.append((relay, gid, post_ids))

        hub = _Hub()
        mgr = self._make_seed_mgr(groups, hub)
        # PID1：超过 5000 个分散段（部分保种，总数 20000）
        sparse_items = {str(2 * i + 1): {"drive_id": 1, "pickcode": f"pc{i}", "size": 10, "sha1": "a" * 40}
                        for i in range(5050)}
        mgr._put(GID, PID1, {"revision": 1, "item_count": 20000, "paused": False, "items": sparse_items})
        # PID2：正常全量保种
        mgr._put(GID, PID2, {"revision": 1, "item_count": 2, "paused": False,
                             "items": {"1": {"drive_id": 1, "pickcode": "p1", "size": 10, "sha1": "a" * 40},
                                       "2": {"drive_id": 1, "pickcode": "p2", "size": 10, "sha1": "b" * 40}}})
        # PID3：制造异常（非数字 item_id），确保不会连坐 PID1 / PID2
        pid3 = "P0st3Bad2Abc"
        mgr._cache[(GID, pid3)] = {
            "revision": 1, "item_count": 5, "paused": False,
            "items": {"not-a-number": {"drive_id": 1, "pickcode": "px", "size": 10, "sha1": "c" * 40}},
        }
        mgr.mark_register(GID, PID1)
        mgr.mark_register(GID, PID2)
        mgr.mark_register(GID, pid3)
        await mgr.flush()

        self.assertEqual(len(hub.registered), 1)
        sent = {p["post_id"]: p["items"] for _gid, posts in hub.registered[0][1] for p in posts}
        self.assertIn(PID1, sent)
        self.assertNotEqual(sent[PID1], "all")
        self.assertLessEqual(len(gc.decode_ranges(sent[PID1]).spans), gc.MAX_RANGE_SEGMENTS)
        self.assertEqual(sent[PID2], "all")
        self.assertNotIn(pid3, sent)
        # 截断告警 + 编码异常告警均已触发且去重
        trunc_alerts = [a for a in self.alerts if a[1] == "seed_ranges_truncated"]
        err_alerts = [a for a in self.alerts if a[1] == "seed_register_failed"]
        self.assertEqual(len(trunc_alerts), 1)
        self.assertEqual(len(err_alerts), 1)

        # 重连再注册同样逐帖隔离，且不重复刷屏
        await mgr.register_groups(RELAY, [GID])
        self.assertEqual(len(hub.registered), 2)
        sent2 = {p["post_id"]: p["items"] for _gid, posts in hub.registered[1][1] for p in posts}
        self.assertEqual(sent2[PID2], "all")
        self.assertIn(PID1, sent2)
        self.assertNotIn(pid3, sent2)
        self.assertEqual(len([a for a in self.alerts if a[1] == "seed_ranges_truncated"]), 1)

    def test_chunk_group_register_utf8_bytes_and_skips_oversized_single_post(self):
        huge1 = ",".join(str(1_000_000_000 + 2 * i) for i in range(4500))  # ~49.5 KB
        huge2 = ",".join(str(1_000_000_000 + 2 * i) for i in range(4500))  # ~49.5 KB（两帖合计 > 60 KiB 必须拆帧）
        too_big = ",".join(str(1_000_000_000 + 2 * i) for i in range(6000))  # ~66 KB > 60 KiB（单帖超限直接跳过）
        frames = rapid_provider.chunk_group_register([
            (GID, [
                {"post_id": PID1, "revision": 1, "items": huge1},
                {"post_id": PID2, "revision": 1, "items": huge2},
                {"post_id": "P0stBig00000", "revision": 1, "items": too_big},
            ])
        ], max_bytes=60 * 1024)
        self.assertEqual(len(frames), 2)
        for frame in frames:
            self.assertLessEqual(len(json.dumps(frame, ensure_ascii=False, separators=(",", ":")).encode("utf-8")), 60 * 1024)
        pids = [p["post_id"] for f in frames for g in f["groups"] for p in g["posts"]]
        self.assertEqual(sorted(pids), sorted([PID1, PID2]))

    def test_chunk_group_register_exact_utf8_multibyte_boundary(self):
        # 使用多字节 UTF-8 字段验证按实际 UTF-8 字节预算切分（非 len(str)）
        gid_utf8 = "群组测试_UTF8"
        posts = [{"post_id": f"P0stUtf8{i:04d}", "revision": 1, "items": "1-100"} for i in range(10)]
        single_frame = rapid_provider.chunk_group_register([(gid_utf8, [posts[0]])], max_bytes=60 * 1024)[0]
        exact_bytes = len(json.dumps(single_frame, ensure_ascii=False, separators=(",", ":")).encode("utf-8"))
        # 恰好等于单帧字节数时可发送；少 1 字节时安全跳过不发超限帧
        exact_frames = rapid_provider.chunk_group_register([(gid_utf8, [posts[0]])], max_bytes=exact_bytes)
        self.assertEqual(len(exact_frames), 1)
        too_tight = rapid_provider.chunk_group_register([(gid_utf8, [posts[0]])], max_bytes=exact_bytes - 1)
        self.assertEqual(too_tight, [])

    async def test_seed_manager_isolates_read_alert_and_network_errors(self):
        # P1-1：单帖读盘异常、add_alert 抛错、网络发送失败都不连坐其他帖子，未发出项保留待重试
        groups = {GID: {"group_id": GID, "relay": RELAY, "status": "active", "seed_enabled": True}}

        class _Hub:
            def __init__(self):
                self.registered = []
                self.fail_next = False

            async def group_register(self, relay, entries):
                if self.fail_next:
                    self.fail_next = False
                    raise RuntimeError("ws disconnected")
                self.registered.append((relay, entries))
                return 1

            async def group_unregister(self, relay, gid, post_ids=None):
                pass

        hub = _Hub()
        mgr = self._make_seed_mgr(groups, hub)
        pid_ok = PID2
        pid_bad_io = "P0stIoErr001"
        self.store.save_post_file(GID, "seeding", pid_ok, {
            "revision": 1, "item_count": 1, "paused": False,
            "items": {"1": {"drive_id": 1, "pickcode": "pc1", "size": 10, "sha1": "a" * 40}},
        })
        self.store.save_post_file(GID, "seeding", pid_bad_io, {
            "revision": 1, "item_count": 1, "paused": False,
            "items": {"1": {"drive_id": 1, "pickcode": "pc2", "size": 10, "sha1": "b" * 40}},
        })
        orig_load = self.store.load_post_file

        def flaky_load(gid, kind, pid):
            if kind == "seeding" and pid == pid_bad_io:
                raise OSError("disk read fail")
            return orig_load(gid, kind, pid)

        def broken_alert(*args, **kwargs):
            raise OSError("alert disk full")

        mgr.svc.add_alert = broken_alert
        with mock.patch.object(self.store, "load_post_file", side_effect=flaky_load):
            await mgr.register_groups(RELAY, [GID])
        self.assertEqual(len(hub.registered), 1)
        sent = [p["post_id"] for _g, ps in hub.registered[0][1] for p in ps]
        self.assertEqual(sent, [pid_ok])

        # flush 时网络异常：未发送的 (GID, pid_ok) 保留回 _to_register，下次 flush 可成功发送
        mgr.mark_register(GID, pid_ok)
        hub.fail_next = True
        with self.assertRaises(RuntimeError):
            await mgr.flush()
        self.assertIn((GID, pid_ok), mgr._to_register)
        await mgr.flush()
        self.assertEqual(len(hub.registered), 2)
        self.assertEqual(mgr._to_register, set())


class ReceiveJournalAndPaginationTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.h = Harness(self.temp.name)
        await self.h.start()
        self.addAsyncCleanup(self.h.close)

    async def test_journal_replay_ignores_truncated_tail_and_preserves_counts(self):
        # 构造一个已落盘基础清单 + 带半截损坏尾行的 journal，验证重启后精确回放
        root = Path(self.temp.name) / "replay_b"
        root.mkdir(parents=True, exist_ok=True)
        store = _js(root)
        tid = "t_replay_01"
        base_items = [
            {"id": str(i), "path": f"f{i}.mkv", "size": 100, "sha1": f"{i:040x}", "status": "pending",
             "message": "", "file_id": "", "pickcode": "", "parent_id": ""}
            for i in range(1, 6)
        ]
        store.write(f"receive_tasks/{tid}.json", {"items": base_items, "empty_dirs": ["empty_a"]})
        store.write(f"receive_tasks/{tid}.skipped.json", {"skipped_sha1s": ["f" * 40]})
        store.write("receive_tasks.json", {
            "tasks": [
                {
                    "id": tid, "title": "Replay", "kind": "group", "status": "running",
                    "message": "", "created_at": 1, "started_at": 1, "finished_at": None,
                    "target": {"drive_id": 2, "drive_name": "我的115", "parent_id": "0", "label": "/"},
                    "source": {"kind": "group", "group_id": GID, "post_id": PID1, "revision": 1,
                               "skipped_sha1s_external": True},
                    "total": 5, "current": [], "warnings": [], "counts": {"pending": 5},
                    "empty_dirs_count": 1,
                }
            ]
        })
        # 写入两条合法 journal + 一条模拟断电的截断尾行
        jlines = (
            json.dumps({"idx": 0, "id": "1", "status": "success", "message": "",
                        "file_id": "fid1", "pickcode": "pc1", "parent_id": "0"}) + "\n"
            + json.dumps({"idx": 1, "id": "2", "status": "skipped", "message": "已存在",
                          "file_id": "fid2", "pickcode": "pc2", "parent_id": "0"}) + "\n"
            + '{"idx": 2, "id": "3", "status": "suc'
        ).encode("utf-8")
        store.append_bytes(f"receive_tasks/{tid}.journal.jsonl", jlines)

        plugin_b = self.h.plugins["b"]
        svc = rapid_receive.ReceiveService(
            self.h.contexts["b"], store, plugin_b.sessions, lambda: plugin_b.settings, logging.getLogger(LOG)
        )
        await svc.start()
        try:
            t = svc.tasks[tid]
            self.assertEqual(t["status"], "interrupted")
            self.assertEqual(t["counts"]["success"], 1)
            self.assertEqual(t["counts"]["skipped"], 1)
            self.assertEqual(t["counts"]["pending"], 3)
            self.assertEqual(t["source"]["skipped_sha1s"], ["f" * 40])
            # 详情回放结果精确
            detail = svc.public_task(t)
            self.assertEqual(detail["items"][0]["status"], "success")
            self.assertEqual(detail["items"][1]["status"], "skipped")
            self.assertEqual(detail["items"][2]["status"], "pending")
            # 索引文件不含 skipped_sha1s 明文列表
            raw_index = store.read("receive_tasks.json", {})
            raw_t = next(x for x in raw_index["tasks"] if x["id"] == tid)
            self.assertNotIn("skipped_sha1s", raw_t["source"])
            self.assertTrue(raw_t["source"]["skipped_sha1s_external"])
        finally:
            await svc.close()
        # close() 压实后，journal 文件已删除，主文件已含最新状态
        self.assertFalse((root / "receive_tasks" / f"{tid}.journal.jsonl").exists())
        compacted = store.read(f"receive_tasks/{tid}.json", {})
        self.assertEqual(compacted["items"][0]["status"], "success")
        self.assertEqual(compacted["items"][1]["status"], "skipped")

    async def test_delete_tombstone_prevents_async_writer_resurrection(self):
        """P0-3：真实在途后台写盘线程已拍下包含任务 A 的旧索引快照并阻塞，期间 DELETE 任务 A，
        释放后台线程后重启服务，A 不得在磁盘索引或明细目录中复活。"""
        root = Path(self.temp.name) / "race_delete"
        root.mkdir(parents=True, exist_ok=True)
        store = _js(root)
        plugin_b = self.h.plugins["b"]
        svc = rapid_receive.ReceiveService(
            self.h.contexts["b"], store, plugin_b.sessions, lambda: plugin_b.settings, logging.getLogger(LOG)
        )
        await svc.start()
        try:
            a = self.h.drive_a
            f1 = a.add_file("0", "race_a.bin", b"a" * 100)
            share = await self.h.call("a", "POST", "/shares", {"drive_id": 1, "items": [{"id": f1.id}]})
            created = await svc.create_task(text=share["link"], password="", drive_id=2, parent_id="0")
            tid = created["id"]
            # 等待任务执行完成
            for _ in range(100):
                if svc.tasks[tid]["status"] not in rapid_receive.ACTIVE_TASK_STATES and tid not in svc._finalizing:
                    break
                await asyncio.sleep(0.02)
            await svc._flush_async(compact=True)

            # 安排一次异步写盘：在后台线程进入 _io_batch 刚写明细（尚未写 INDEX_FILE）时卡住，
            # 此时线程手里握着包含 tid 的旧索引快照
            entered = threading.Event()
            release = threading.Event()
            orig_write = store.write

            def slow_write(rel, payload):
                if rel == f"receive_tasks/{tid}.json" and not entered.is_set():
                    entered.set()
                    release.wait(timeout=5)
                return orig_write(rel, payload)

            svc._touch(svc.tasks[tid], now=False, full=True)
            with mock.patch.object(store, "write", side_effect=slow_write):
                flush_coro = asyncio.create_task(svc._flush_async(compact=False))
                await asyncio.to_thread(entered.wait, 5)
                # 后台线程此刻正持有包含 tid 的旧索引快照！发起异步删除并放行后台线程
                del_coro = asyncio.create_task(svc.delete_async(tid))
                await asyncio.sleep(0.02)
                release.set()
                await asyncio.gather(flush_coro, del_coro)

            self.assertNotIn(tid, svc.tasks)
            self.assertFalse((root / "receive_tasks" / f"{tid}.json").exists())
            self.assertFalse((root / "receive_tasks" / f"{tid}.journal.jsonl").exists())
            self.assertFalse((root / "receive_tasks" / f"{tid}.skipped.json").exists())
        finally:
            await svc.close()

        # 重启新实例从磁盘加载：任务绝不复活
        svc2 = rapid_receive.ReceiveService(
            self.h.contexts["b"], store, plugin_b.sessions, lambda: plugin_b.settings, logging.getLogger(LOG)
        )
        await svc2.start()
        try:
            self.assertNotIn(tid, svc2.tasks)
            raw_idx = store.read("receive_tasks.json", {})
            self.assertEqual([t["id"] for t in raw_idx.get("tasks", [])], [])
        finally:
            await svc2.close()

    async def test_p0_1_six_concurrent_new_tasks_never_evicted_before_first_flush_and_lost_never_persisted(self):
        """P0-1：阻塞首次后台写盘，连续创建 6 个新任务（> CACHED_ITEM_SETS=4），全部明细均不得被淘汰；
        且丢失明细的 lost 占位对象绝不被写成合法空明细。"""
        root = Path(self.temp.name) / "p0_1_evict"
        root.mkdir(parents=True, exist_ok=True)
        store = _js(root)
        plugin_b = self.h.plugins["b"]
        svc = rapid_receive.ReceiveService(
            self.h.contexts["b"], store, plugin_b.sessions, lambda: plugin_b.settings, logging.getLogger(LOG)
        )
        await svc.start()
        # 暂停 worker 消费，专注验证 6 个新任务的首次落盘不被 LRU 淘汰
        svc._worker_task.cancel()
        await asyncio.gather(svc._worker_task, return_exceptions=True)
        svc._worker_task = None
        created_ids = []
        try:
            entered = threading.Event()
            release = threading.Event()
            orig_write = store.write

            def block_first(rel, payload):
                if rel.startswith("receive_tasks/") and rel.endswith(".json") and not entered.is_set():
                    entered.set()
                    release.wait(timeout=5)
                return orig_write(rel, payload)

            with mock.patch.object(store, "write", side_effect=block_first):
                makers = [
                    asyncio.create_task(svc.create_task(
                        text=f"115://file_{i}.bin|100|{i + 1:040x}", password="", drive_id=2, parent_id="0",
                    ))
                    for i in range(6)
                ]
                await asyncio.to_thread(entered.wait, 5)
                await asyncio.sleep(0.05)
                release.set()
                res = await asyncio.gather(*makers)
                created_ids = [r["id"] for r in res]
        finally:
            await svc.close()

        # 重启验证 6 个任务明细全部完整存在
        svc2 = rapid_receive.ReceiveService(
            self.h.contexts["b"], store, plugin_b.sessions, lambda: plugin_b.settings, logging.getLogger(LOG)
        )
        await svc2.start()
        try:
            self.assertEqual(len(created_ids), 6)
            for tid in created_ids:
                self.assertIn(tid, svc2.tasks)
                detail = svc2.public_task(svc2.tasks[tid], include_items=True)
                self.assertFalse(detail.get("lost"))
                self.assertEqual(len(detail["items"]), 1)
            # 删除其中一个明细文件模拟丢失：运行该任务应报错且绝不把 lost 占位写回磁盘成为空明细
            lost_tid = created_ids[0]
            svc2._items.pop(lost_tid, None)
            (root / "receive_tasks" / f"{lost_tid}.json").unlink()
            await svc2._run_task(svc2.tasks[lost_tid])
            self.assertEqual(svc2.tasks[lost_tid]["status"], "failed")
            self.assertIn("丢失或损坏", svc2.tasks[lost_tid]["message"])
            self.assertFalse((root / "receive_tasks" / f"{lost_tid}.json").exists())
        finally:
            await svc2.close()

    async def test_p0_2_legacy_inline_skipped_sha1s_survives_two_restarts_and_corrupt_sidecar_blocks(self):
        """P0-2：旧版内嵌 source.skipped_sha1s 连续重启两次不丢失；旁路损坏/缺失时阻断追更并拒绝重试。"""
        root = Path(self.temp.name) / "p0_2_legacy_skip"
        root.mkdir(parents=True, exist_ok=True)
        store = _js(root)
        tid = "t_legacy_skip_1"
        sha_a, sha_c = "a" * 40, "c" * 40
        store.write(f"receive_tasks/{tid}.json", {
            "items": [{"id": "1", "path": "e1.mkv", "size": 100, "sha1": sha_a, "status": "pending",
                       "message": "", "file_id": "", "pickcode": "", "parent_id": ""}],
            "empty_dirs": [],
        })
        store.write("receive_tasks.json", {
            "tasks": [{
                "id": tid, "title": "LegacySkip", "kind": "group", "status": "running",
                "message": "", "created_at": 1, "started_at": 1, "finished_at": None,
                "target": {"drive_id": 2, "drive_name": "115", "parent_id": "0", "label": "/"},
                "source": {
                    "kind": "group", "group_id": GID, "post_id": PID1, "revision": 2,
                    "enable_auto_follow": True, "skipped_sha1s": [sha_c],
                },
                "total": 1, "current": [], "warnings": [], "counts": {"pending": 1},
            }]
        })
        plugin_b = self.h.plugins["b"]
        # 第一次启动：迁移内嵌 skipped_sha1s → 旁路文件，索引瘦身
        svc1 = rapid_receive.ReceiveService(
            self.h.contexts["b"], store, plugin_b.sessions, lambda: plugin_b.settings, logging.getLogger(LOG)
        )
        await svc1.start()
        try:
            self.assertEqual(svc1.tasks[tid]["status"], "interrupted")
            self.assertEqual(svc1.tasks[tid]["source"]["skipped_sha1s"], [sha_c])
            self.assertTrue((root / "receive_tasks" / f"{tid}.skipped.json").exists())
            raw_idx = store.read("receive_tasks.json", {})
            self.assertNotIn("skipped_sha1s", raw_idx["tasks"][0]["source"])
            self.assertTrue(raw_idx["tasks"][0]["source"]["skipped_sha1s_external"])
        finally:
            await svc1.close()

        # 第二次启动：从旁路文件完整恢复 skipped_sha1s
        svc2 = rapid_receive.ReceiveService(
            self.h.contexts["b"], store, plugin_b.sessions, lambda: plugin_b.settings, logging.getLogger(LOG)
        )
        await svc2.start()
        try:
            self.assertEqual(svc2.tasks[tid]["source"]["skipped_sha1s"], [sha_c])
        finally:
            await svc2.close()

        # 旁路丢失时再次启动：打 skipped_sha1s_lost，阻塞自动追更且拒绝 retry
        (root / "receive_tasks" / f"{tid}.skipped.json").unlink()
        svc3 = rapid_receive.ReceiveService(
            self.h.contexts["b"], store, plugin_b.sessions, lambda: plugin_b.settings, logging.getLogger(LOG)
        )
        gstore = rapid_group_store.GroupStore(store, logging.getLogger(LOG))
        alerts = []
        fake_groups = types.SimpleNamespace(
            gstore=gstore,
            groups={GID: {"group_id": GID, "status": "active"}},
            matches_identity=lambda s: True,
            ledger=types.SimpleNamespace(clear_gen=lambda g, p: 0),
            receiver=svc3,
            log=logging.getLogger(LOG),
            add_alert=lambda gid, kind, msg, **kw: alerts.append((gid, kind, msg)),
            ctx=types.SimpleNamespace(events=None, capabilities=set()),
            get_settings=lambda: {},
            clock=time.time,
        )
        sync = rapid_group_sync.SyncManager(fake_groups)
        svc3.groups = fake_groups
        await svc3.start()
        try:
            self.assertTrue(svc3.tasks[tid]["source"].get("skipped_sha1s_lost"))
            self.assertTrue(sync.is_blocking_recoverable_manual_save(svc3.tasks[tid], gid=GID, pid=PID1))
            with self.assertRaises(UserError):
                await svc3.retry(tid)
        finally:
            await svc3.close()

    async def test_p0_4_fault_injection_detail_fail_crash_between_compact_and_index_and_torn_journal(self):
        """P0-4：故障注入覆盖 ① 仅明细写失败时不发布新终态索引；② 压实与索引之间崩溃重启按 commit_gen 对齐；
        ③ journal 追加半截抛错后下轮强制全量原子压实，后续更新均可恢复。"""
        root = Path(self.temp.name) / "p0_4_faults"
        root.mkdir(parents=True, exist_ok=True)
        store = _js(root)
        plugin_b = self.h.plugins["b"]
        svc = rapid_receive.ReceiveService(
            self.h.contexts["b"], store, plugin_b.sessions, lambda: plugin_b.settings, logging.getLogger(LOG)
        )
        await svc.start()
        svc._worker_task.cancel()
        await asyncio.gather(svc._worker_task, return_exceptions=True)
        svc._worker_task = None
        try:
            t1 = await svc.create_task(text=f"115://a.bin|100|{'1' * 40}\n115://b.bin|100|{'2' * 40}",
                                       password="", drive_id=2, parent_id="0")
            t2 = await svc.create_task(text=f"115://c.bin|100|{'3' * 40}", password="", drive_id=2, parent_id="0")
            tid1, tid2 = t1["id"], t2["id"]
            # ① 让 tid1 的明细写失败，同时 tid2 触发索引写入 → receive_tasks.json 中 tid1 保持旧 pending 摘要
            svc.tasks[tid1]["status"] = "done"
            svc.tasks[tid1]["counts"] = {"pending": 0, "success": 2, "skipped": 0, "unavailable": 0,
                                         "share_offline": 0, "failed": 0, "auth_expired": 0}
            svc._items[tid1]["items"][0]["status"] = "success"
            svc._items[tid1]["items"][1]["status"] = "success"
            svc._touch(svc.tasks[tid1], now=False, full=True)
            svc._touch(svc.tasks[tid2], now=False, full=True)
            orig_write = store.write

            def fail_t1_detail(rel, payload):
                if rel == f"receive_tasks/{tid1}.json":
                    raise OSError("disk full on detail")
                return orig_write(rel, payload)

            with mock.patch.object(store, "write", side_effect=fail_t1_detail):
                with self.assertRaises(OSError):
                    await svc._flush_async(compact=False)
            raw_idx = {x["id"]: x for x in store.read("receive_tasks.json", {})["tasks"]}
            self.assertEqual(raw_idx[tid1]["status"], "queued")
            self.assertEqual(raw_idx[tid1]["counts"]["pending"], 2)

            # 恢复写盘后正常落盘
            await svc._flush_async(compact=True)
            raw_idx2 = {x["id"]: x for x in store.read("receive_tasks.json", {})["tasks"]}
            self.assertEqual(raw_idx2[tid1]["status"], "done")
            self.assertEqual(raw_idx2[tid1]["counts"]["success"], 2)

            # ③ journal 半截写入抛错：先往磁盘写一条不完整 JSON 再抛 OSError，下轮 flush 强制全量压实覆盖
            item0 = svc._items[tid2]["items"][0]
            item0["status"] = "success"
            svc._record_item_update(svc.tasks[tid2], item0, 0, "pending", "success")
            orig_append = store.append_bytes

            def torn_append(rel, data):
                orig_append(rel, b'{"idx":0,"id":"1","status":"torn')
                raise OSError("power glitch mid append")

            with mock.patch.object(store, "append_bytes", side_effect=torn_append):
                with self.assertRaises(OSError):
                    await svc._flush_async(compact=False)
            self.assertTrue((root / "receive_tasks" / f"{tid2}.journal.jsonl").exists())
            self.assertGreater(svc._full_req_gen.get(tid2, 0), 0)
            # 下一轮 flush 必须走全量原子压实并删除损坏 journal
            await svc._flush_async(compact=False)
            self.assertFalse((root / "receive_tasks" / f"{tid2}.journal.jsonl").exists())
            self.assertEqual(store.read(f"receive_tasks/{tid2}.json", {})["items"][0]["status"], "success")
        finally:
            await svc.close()

        # ② 模拟压实完成（detail commit_gen=99 且全部 success，journal 已删）但在写 INDEX_FILE 前崩溃
        idx_on_disk = store.read("receive_tasks.json", {})
        for entry in idx_on_disk["tasks"]:
            if entry["id"] == tid2:
                entry["persist_gen"] = 1
                entry["counts"] = {"pending": 1, "success": 0, "skipped": 0, "unavailable": 0,
                                   "share_offline": 0, "failed": 0, "auth_expired": 0}
        store.write("receive_tasks.json", idx_on_disk)
        d2 = store.read(f"receive_tasks/{tid2}.json", {})
        store.write(f"receive_tasks/{tid2}.json", {
            "commit_gen": 99, "items": d2["items"], "empty_dirs": d2["empty_dirs"],
        })
        svc_re = rapid_receive.ReceiveService(
            self.h.contexts["b"], store, plugin_b.sessions, lambda: plugin_b.settings, logging.getLogger(LOG)
        )
        await svc_re.start()
        try:
            self.assertEqual(svc_re.tasks[tid2]["counts"]["success"], 1)
            self.assertEqual(svc_re.tasks[tid2]["counts"]["pending"], 0)
            self.assertEqual(svc_re.tasks[tid2]["persist_gen"], 99)
        finally:
            await svc_re.close()

    async def test_p0_5a_finalizing_blocks_delete_retry_and_follow_until_record_saved(self):
        """P0-5A：终态写盘 await 期间任务处于 _finalizing，阻断删除、重试与同帖自动追更，直至 record_saved 完成。"""
        root = Path(self.temp.name) / "p0_5a_final"
        root.mkdir(parents=True, exist_ok=True)
        store = _js(root)
        plugin_b = self.h.plugins["b"]
        svc = rapid_receive.ReceiveService(
            self.h.contexts["b"], store, plugin_b.sessions, lambda: plugin_b.settings, logging.getLogger(LOG)
        )
        recorded = []
        fake_groups = types.SimpleNamespace(
            groups={GID: {"group_id": GID, "status": "active"}},
            matches_identity=lambda src: True,
            record_saved=lambda task, items: recorded.append((task["status"], [i["status"] for i in items])),
        )
        sync = rapid_group_sync.SyncManager(types.SimpleNamespace(
            gstore=rapid_group_store.GroupStore(store, logging.getLogger(LOG)),
            groups=fake_groups.groups,
            ctx=types.SimpleNamespace(events=None, capabilities=set()),
            log=logging.getLogger(LOG),
            get_settings=lambda: {},
            clock=time.time,
            receiver=svc,
        ))
        svc.groups = fake_groups
        await svc.start()
        svc._worker_task.cancel()
        await asyncio.gather(svc._worker_task, return_exceptions=True)
        svc._worker_task = None
        try:
            tid = "t_fin_01"
            svc.tasks[tid] = {
                "id": tid, "kind": "group", "title": "Fin", "status": "queued", "message": "",
                "created_at": 1, "updated_at": 1, "started_at": None, "finished_at": None,
                "target": {"drive_id": 2, "drive_name": "115", "parent_id": "0", "label": "/"},
                "source": {"kind": "group", "group_id": GID, "post_id": PID1, "revision": 1},
                "total": 1, "total_size": 100, "current": [], "warnings": [], "auto_follow": False,
                "counts": {k: (1 if k == "pending" else 0) for k in rapid_receive.COUNT_KEYS},
            }
            svc._items[tid] = {
                "items": [{"id": "1", "path": "a.bin", "size": 100, "sha1": "a" * 40, "preid": "",
                           "status": "pending", "message": "", "file_id": ""}],
                "empty_dirs": [],
            }
            svc._base_written.add(tid)

            class _FakeEngine:
                auth_failed = False

                async def run(self):
                    svc._items[tid]["items"][0]["status"] = "success"

            svc._build_engine = mock.AsyncMock(return_value=_FakeEngine())
            entered = asyncio.Event()
            release = asyncio.Event()
            orig_commit = svc._commit_task

            async def gated_commit(task, *, full=True):
                if full and task["status"] == "done":
                    entered.set()
                    await release.wait()
                return await orig_commit(task, full=full)

            with mock.patch.object(svc, "_commit_task", side_effect=gated_commit):
                runner = asyncio.create_task(svc._run_task(svc.tasks[tid]))
                await asyncio.wait_for(entered.wait(), 2)
                # 终态提交期间：对外仍见 running，delete / retry 均被拒，自动追更视作仍有在途手动保存
                self.assertEqual(svc.public_task(svc.tasks[tid], include_items=False)["status"], "running")
                with self.assertRaises(UserError):
                    await svc.delete_async(tid)
                with self.assertRaises(UserError):
                    await svc.retry(tid)
                self.assertTrue(sync._has_active_manual_save(svc, GID, PID1))
                release.set()
                await runner
            self.assertEqual(recorded, [("done", ["success"])])
            self.assertNotIn(tid, svc._finalizing)
            self.assertFalse(sync._has_active_manual_save(svc, GID, PID1))
        finally:
            await svc.close()

    async def test_p1_2_p1_3_engine_precaches_multi_child_parent_and_caches_list_errors(self):
        """P1-2/P1-3：多个同级非空子目录时预热父目录 O(1) 复用已有目录（0 次 ensure_dir）；
        目录列举报错在单次任务内缓存，同目录 10 个文件仅触发 1 次 list_files。"""
        root = Path(self.temp.name) / "p1_2_3_engine"
        root.mkdir(parents=True, exist_ok=True)
        store = _js(root)
        plugin_b = self.h.plugins["b"]
        svc = rapid_receive.ReceiveService(
            self.h.contexts["b"], store, plugin_b.sessions, lambda: plugin_b.settings, logging.getLogger(LOG)
        )
        # P1-2：5 个已有子目录，根目录本身无直接文件
        existing_dirs = [types.SimpleNamespace(id=f"d{i}", name=f"sub{i}", is_dir=True, content_hash="", pick_code="")
                         for i in range(5)]
        list_calls = []

        async def fake_list(dir_id):
            list_calls.append(dir_id)
            if dir_id == "0":
                return existing_dirs
            return []

        ensure_calls = []

        async def fake_ensure(parent_id, name):
            ensure_calls.append((parent_id, name))
            return f"new_{name}"

        async def fake_upload(name, size, sha1, dir_id, *, sign_key="", sign_value=""):
            return types.SimpleNamespace(status="success", file_id="fid", message="")

        items = [{"id": str(i + 1), "path": f"sub{i}/f.bin", "size": 10, "sha1": f"{i + 1:040x}",
                  "preid": "", "status": "pending", "message": "", "file_id": ""} for i in range(5)]
        task = {"id": "t_p12", "target": {"drive_id": 2, "parent_id": "0"}, "total": 5,
                "counts": {k: (5 if k == "pending" else 0) for k in rapid_receive.COUNT_KEYS},
                "current": [], "warnings": []}
        eng = rapid_receive._Engine(svc, task, {"items": items, "empty_dirs": []}, fake_upload, fake_ensure, fake_list, None)
        await eng.run()
        self.assertEqual(ensure_calls, [])           # 全部 5 个子目录从预热缓存 O(1) 复用
        self.assertEqual(list_calls.count("0"), 1)   # 父目录只列举 1 次

        # P1-3：目标目录 list_files 报错 → 同目录 10 个文件只触发 1 次 list_files
        broken_calls = []

        async def broken_list(dir_id):
            broken_calls.append(dir_id)
            raise RuntimeError("list limit exceeded")

        items2 = [{"id": str(i + 1), "path": f"f{i}.bin", "size": 10, "sha1": f"{i + 1:040x}",
                   "preid": "", "status": "pending", "message": "", "file_id": ""} for i in range(10)]
        task2 = {"id": "t_p13", "target": {"drive_id": 2, "parent_id": "999"}, "total": 10,
                 "counts": {k: (10 if k == "pending" else 0) for k in rapid_receive.COUNT_KEYS},
                 "current": [], "warnings": []}
        eng2 = rapid_receive._Engine(svc, task2, {"items": items2, "empty_dirs": []}, fake_upload, fake_ensure, broken_list, None)
        await eng2.run()
        self.assertEqual(broken_calls, ["999"])
        self.assertTrue(all(it["status"] == "failed" and "list limit exceeded" in it["message"] for it in items2))

    async def test_get_task_query_filters_and_warnings_cap(self):
        a = self.h.drive_a
        d = a.add_dir("0", "batch")
        for i in range(12):
            # 前 4 个文件在 115 云端存在 → success；后 8 个不存在 → unavailable
            a.add_file(d, f"f{i:02d}.bin", f"payload-{i}".encode() * 20, in_cloud=(i < 4))
        share = await self.h.call("a", "POST", "/shares", {"drive_id": 1, "items": [{"id": d}]})
        task = await self.h.call("b", "POST", "/receive/tasks", {
            "text": share["link"], "drive_id": 2, "parent_id": "0"
        })
        done = await self.h.wait_task(task["id"])
        self.assertEqual(done["counts"]["success"], 4)
        self.assertEqual(done["counts"]["unavailable"], 8)

        # include_items=0：只返回摘要，不返回 items 列表
        slim = await self.h.call("b", "GET", f"/receive/tasks/{task['id']}?include_items=0")
        self.assertNotIn("items", slim)
        self.assertEqual(slim["counts"]["success"], 4)
        self.assertEqual(slim["counts"]["unavailable"], 8)

        # exclude_status=success&items_limit=3：过滤掉 4 条成功，只返回前 3 条异常并标记截断
        filtered = await self.h.call("b", "GET", f"/receive/tasks/{task['id']}?exclude_status=success&items_limit=3")
        self.assertEqual(len(filtered["items"]), 3)
        self.assertTrue(all(it["status"] != "success" for it in filtered["items"]))
        self.assertTrue(filtered["items_truncated"])

        # warnings 封顶 20 条
        receiver_b = self.h.plugins["b"].receiver
        t_obj = receiver_b.tasks[task["id"]]
        for i in range(30):
            receiver_b._add_warning(t_obj, f"w-{i}")
        self.assertEqual(len(t_obj["warnings"]), rapid_receive.MAX_TASK_WARNINGS)
        self.assertEqual(t_obj["warnings_omitted"], 10)


class GroupSavedSplitAndCacheTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.store = rapid_group_store.GroupStore(_js(self.root), logging.getLogger(LOG))

    def test_saved_split_sidecar_and_legacy_migration(self):
        # 1. 新写入拆成精简摘要 + 内容寻址侧车（带 sidecar_file + sidecar_digest）
        full_entry = {
            "group_id": GID, "post_id": PID1, "revision": 2, "saved_at": 100,
            "target": {"drive_id": 1, "parent_id": "0", "label": "/"},
            "saved_sha1s": ["a" * 40, "b" * 40],
            "skipped_sha1s": ["c" * 40],
            "saved_count": 2, "total_items": 3, "exact": True,
        }
        self.store.save_saved_entry(GID, PID1, full_entry)
        raw = self.store.store.read(rapid_group_store.SAVED_FILE, {})
        key = f"{GID}:{PID1}"
        self.assertIn(key, raw)
        self.assertNotIn("saved_sha1s", raw[key])
        self.assertNotIn("skipped_sha1s", raw[key])
        self.assertEqual(raw[key]["saved_count"], 2)
        sidecar_name = raw[key]["sidecar_file"]
        self.assertTrue(sidecar_name.startswith(f"{PID1}.") and sidecar_name.endswith(".json"))
        self.assertEqual(len(raw[key]["sidecar_digest"]), 64)
        sidecar_path = self.root / "groups" / GID / "saved" / sidecar_name
        self.assertTrue(sidecar_path.exists())

        loaded = self.store.load_saved_entry(GID, PID1, include_sha1s=True)
        self.assertEqual(loaded["saved_sha1s"], ["a" * 40, "b" * 40])
        self.assertEqual(loaded["skipped_sha1s"], ["c" * 40])

        # 2. P0-5B：写新版本侧车成功但 group_saved.json 写盘失败 → 重载仍保持完整一致的旧版本 v1
        v2_entry = {**full_entry, "revision": 3, "saved_sha1s": ["a" * 40, "b" * 40, "d" * 40]}
        orig_write = self.store.store.write

        def fail_saved_index(rel, payload):
            if rel == rapid_group_store.SAVED_FILE:
                raise OSError("group_saved.json write failed")
            return orig_write(rel, payload)

        with mock.patch.object(self.store.store, "write", side_effect=fail_saved_index):
            with self.assertRaises(OSError):
                self.store.save_saved_entry(GID, PID1, v2_entry)
        reloaded = rapid_group_store.GroupStore(_js(self.root), logging.getLogger(LOG))
        recovered = reloaded.load_saved_entry(GID, PID1, include_sha1s=True)
        self.assertEqual(recovered["revision"], 2)
        self.assertEqual(recovered["saved_sha1s"], ["a" * 40, "b" * 40])
        self.assertFalse(recovered.get("sidecar_corrupt"))

        # 3. P0-5B：篡改侧车内容触发摘要不匹配 → 标记 sidecar_corrupt=True，绝不静默返回空数组
        sidecar_path.write_text('{"saved_sha1s":[]}', encoding="utf-8")
        tampered = reloaded.load_saved_entry(GID, PID1, include_sha1s=True)
        self.assertTrue(tampered.get("sidecar_corrupt"))

        # 4. P1-6：旧格式内嵌 saved_sha1s / skipped_sha1s 启动自动迁移（无需显式再调 save）
        legacy_key = f"{GID}:{PID2}"
        self.store.store.write(rapid_group_store.SAVED_FILE, {
            legacy_key: {
                "group_id": GID, "post_id": PID2, "revision": 1, "saved_at": 50,
                "saved_sha1s": ["d" * 40], "skipped_sha1s": ["e" * 40],
            }
        })
        fresh_store = rapid_group_store.GroupStore(_js(self.root), logging.getLogger(LOG))
        count_migrated = fresh_store.migrate_saved_if_needed()
        self.assertEqual(count_migrated, 1)
        raw2 = fresh_store.store.read(rapid_group_store.SAVED_FILE, {})
        self.assertNotIn("saved_sha1s", raw2[legacy_key])
        self.assertTrue((self.root / "groups" / GID / "saved" / raw2[legacy_key]["sidecar_file"]).exists())
        loaded2 = fresh_store.load_saved_entry(GID, PID2, include_sha1s=True)
        self.assertEqual(loaded2["saved_sha1s"], ["d" * 40])
        self.assertEqual(loaded2["skipped_sha1s"], ["e" * 40])

    async def test_p0_5b_corrupt_sidecar_pauses_auto_follow_and_p1_7_ttl_expiry_no_false_complete(self):
        """P0-5B & P1-7：台账侧车损坏时暂停自动追更并发告警；manifest 2h TTL 过期后不把累计 SHA1 估算误判为“已全部保存”。"""
        sha_a, sha_b, sha_c, sha_d = "a" * 40, "b" * 40, "c" * 40, "d" * 40
        hub = types.SimpleNamespace(attach_groups=lambda s: None, reconcile=mock.AsyncMock(),
                                    group_register=mock.AsyncMock(), group_unregister=mock.AsyncMock())
        svc = rapid_groups.GroupService(None, _js(self.root), None, lambda: {}, logging.getLogger(LOG), hub)
        svc.groups[GID] = {
            "group_id": GID, "relay": RELAY, "member_id": "Memb3rMid567", "member_secret": "s",
            "key_b64u": "EBESExQVFhcYGRobHB0eHw", "role": "member", "status": "active", "auto_seed": False,
        }
        try:
            # P1-7：r1 保存 {A, B}；r2 替换为 {C, D}，用户仅保存 C → 累计去重 SHA1=3，当前文件数=2
            m_r2 = {"items": [
                {"id": "3", "path": "c.mkv", "size": 100, "sha1": sha_c},
                {"id": "4", "path": "d.mkv", "size": 100, "sha1": sha_d},
            ], "empty_dirs": []}
            svc.cache(GID)["posts"][PID1] = {"post_id": PID1, "revision": 2, "card": {"title": "剧", "file_count": 2}}
            svc.gstore.save_post_file(GID, "manifests", PID1, {"revision": 2, "manifest": m_r2})
            svc.gstore.save_saved_entry(GID, PID1, {
                "saved_revision": 1, "saved_sha1s": [sha_a, sha_b], "total_items": 2,
                "drive_id": 7, "parent_id": "0", "target_label": "/", "auto_follow": False,
            })
            task_r2 = {
                "id": "t_r2", "kind": "group", "status": "done",
                "target": {"drive_id": 7, "drive_name": "115", "parent_id": "0", "label": "/"},
                "source": {"kind": "group", "group_id": GID, "post_id": PID1, "revision": 2,
                           "total_items": 2, "member_id": "Memb3rMid567"},
            }
            svc.record_saved(task_r2, [{"id": "3", "path": "c.mkv", "size": 100, "sha1": sha_c, "status": "success"}])
            # 模拟 2h TTL 过期删除 manifest 缓存：持久化 exact_revision=2 仍精确返回 partial (1/2)
            svc.gstore.delete_post_file(GID, "manifests", PID1)
            st = svc.ledger.state(GID, PID1)
            self.assertEqual((st["saved_count"], st["total"], st["complete"], st["status"], st["count_exact"]),
                             (1, 2, False, "partial", True))
            # 再模拟旧数据无 exact_revision 且无 manifest 缓存：估算为约 2/2 但绝不判 complete=True
            ent_no_exact = svc.gstore.load_saved_entry(GID, PID1, include_sha1s=True)
            ent_no_exact.pop("exact_revision", None)
            ent_no_exact.pop("exact_saved_count", None)
            ent_no_exact.pop("exact_total_items", None)
            svc.gstore.save_saved_entry(GID, PID1, ent_no_exact)
            st_approx = svc.ledger.state(GID, PID1)
            self.assertFalse(st_approx["complete"])
            self.assertFalse(st_approx["count_exact"])

            # P0-5B：破坏侧车文件后触发 _follow() → 必须暂停追更并写告警，绝不创建接收任务
            svc.gstore.save_saved_entry(GID, PID2, {
                "saved_revision": 1, "saved_sha1s": [sha_a], "skipped_sha1s": [sha_b], "total_items": 2,
                "drive_id": 7, "parent_id": "0", "target_label": "/", "auto_follow": True,
            })
            svc.cache(GID)["posts"][PID2] = {"post_id": PID2, "revision": 2, "card": {"title": "剧2", "file_count": 3}}
            raw_p2 = svc.gstore.load_saved_summaries()[f"{GID}:{PID2}"]
            (self.root / "groups" / GID / "saved" / raw_p2["sidecar_file"]).unlink()
            create_mock = mock.AsyncMock()
            svc.receiver = types.SimpleNamespace(tasks={}, create_group_task=create_mock)
            svc.load_manifest = mock.AsyncMock()
            res = await svc.sync._follow(GID, PID2)
            self.assertIsNone(res)
            create_mock.assert_not_called()
            svc.load_manifest.assert_not_called()
            self.assertTrue(any(a.get("type") == "saved_sidecar_corrupt" for a in svc.cache(GID)["alerts"]))
        finally:
            await svc.close()

    def test_prune_expired_manifests_ttl_only(self):
        self.store.save_post_file(GID, "manifests", PID1, {"revision": 1, "manifest": {"items": []}})
        self.store.save_post_file(GID, "manifests", PID2, {"revision": 1, "manifest": {"items": []}})
        pid_keep = "P0stKeep0000"
        self.store.save_post_file(GID, "manifests", pid_keep, {"revision": 1, "manifest": {"items": []}})

        p1 = self.root / "groups" / GID / "manifests" / f"{PID1}.json"
        p2 = self.root / "groups" / GID / "manifests" / f"{PID2}.json"
        pk = self.root / "groups" / GID / "manifests" / f"{pid_keep}.json"
        now = 1_800_000_000.0
        os.utime(p1, (now - 8000, now - 8000))      # 超过 2 小时 -> 清理
        os.utime(p2, (now - 3600, now - 3600))      # 1 小时内 -> 保留
        os.utime(pk, (now - 9000, now - 9000))      # 虽超时但在 keep 中 -> 保留

        removed = self.store.prune_expired_manifests(rapid_groups.MANIFEST_CACHE_TTL, now=now, keep={(GID, pid_keep)})
        self.assertEqual(removed, 1)
        self.assertFalse(p1.exists())
        self.assertTrue(p2.exists())
        self.assertTrue(pk.exists())

    async def test_series_poll_tick_uses_stat_cache_and_invalidates_on_modify_or_delete(self):
        """真实可轮询 series（含 is_series / drive_id / selection / poll_interval / last_poll_at）：
        文件未变更时零重复读盘；修改 poll_interval 使其到期时缓存失效并触发真实 run_poll；删除后清理缓存。"""
        now_ts = [1_800_000_000.0]
        intervals = sorted(v for v in rapid_common.POLL_INTERVALS if v > 0)
        long_iv, short_iv = intervals[-1], intervals[0]
        self.store.save_post_file(GID, "series", PID1, {
            "post_id": PID1, "is_series": True, "drive_id": 7, "next_item_id": 2,
            "selection": [{"id": "d1", "name": "剧", "is_dir": True}],
            "poll_interval": long_iv, "last_poll_at": int(now_ts[0]),
            "items": {"1": {"sha1": "a" * 40}},
        })
        groups = {GID: {"group_id": GID, "status": "active"}}
        svc = types.SimpleNamespace(
            gstore=self.store,
            groups=groups,
            ctx=types.SimpleNamespace(events=None, capabilities=set()),
            log=logging.getLogger(LOG),
            get_settings=lambda: {},
            clock=lambda: now_ts[0],
        )
        sync_mgr = rapid_group_sync.SyncManager(svc)
        sync_mgr.poll_supported = True
        polled = []

        async def fake_run_poll(gid, pid):
            polled.append((gid, pid))

        sync_mgr.run_poll = fake_run_poll
        with mock.patch.object(self.store, "load_post_file", wraps=self.store.load_post_file) as spy:
            await sync_mgr._poll_tick()
            self.assertEqual(spy.call_count, 1)
            self.assertTrue(sync_mgr._poll_meta_cache[(GID, PID1)][2]["pollable"])
            self.assertEqual(polled, [])
            # 未到期且文件未变 → 零重复读盘
            await sync_mgr._poll_tick()
            await sync_mgr._poll_tick()
            self.assertEqual(spy.call_count, 1)

            # 修改 series 文件（缩短 poll_interval 且已过上次轮询时间）→ stat 缓存立即失效，重读并触发 run_poll
            self.store.save_post_file(GID, "series", PID1, {
                "post_id": PID1, "is_series": True, "drive_id": 7, "next_item_id": 3,
                "selection": [{"id": "d1", "name": "剧", "is_dir": True}],
                "poll_interval": short_iv, "last_poll_at": int(now_ts[0]) - short_iv - 60,
                "items": {"1": {"sha1": "a" * 40}, "2": {"sha1": "b" * 40}},
            })
            await sync_mgr._poll_tick()
            self.assertEqual(spy.call_count, 2)
            self.assertEqual(polled, [(GID, PID1)])

            # 删除 series 文件 → 缓存自动清理，不再残留幽灵项
            self.store.delete_post_file(GID, "series", PID1)
            await sync_mgr._poll_tick()
            self.assertNotIn((GID, PID1), sync_mgr._poll_meta_cache)


class Round2RegressionTests(unittest.IsolatedAsyncioTestCase):
    """Astra 第二轮合入复审 §6 全部 P0/P1 回归测试。"""

    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)

    def _fake_ctx(self, *, upload_fn=None, list_fn=None, ensure_fn=None):
        async def _default_upload(name, size, sha1, dir_id, *, sign_key="", sign_value=""):
            return types.SimpleNamespace(status="success", file_id=f"fid_{name}", pick_code="pc1", message="")

        async def _default_list(dir_id):
            return []

        async def _default_ensure(parent_id, name):
            return f"dir_{name}"

        drive = types.SimpleNamespace(
            rapid_upload=upload_fn or _default_upload,
            list_files=list_fn or _default_list,
            ensure_dir=ensure_fn or _default_ensure,
        )

        async def get_drive(did):
            return drive

        drives = [
            {"id": 2, "name": "115网盘", "drive_type": "115", "is_active": True},
            {"id": 7, "name": "115主盘", "drive_type": "115", "is_active": True},
            {"id": 9, "name": "115新盘", "drive_type": "115", "is_active": True},
        ]
        return types.SimpleNamespace(
            list_drives=lambda: list(drives),
            get_drive=get_drive,
            events=None,
            capabilities=set(),
        )

    def _make_group_svc(self, root: Path, *, hub=None):
        if hub is None:
            hub = types.SimpleNamespace(
                attach_groups=lambda s: None,
                reconcile=mock.AsyncMock(),
                group_register=mock.AsyncMock(return_value=1),
                group_unregister=mock.AsyncMock(return_value=True),
                pop_unsent_group_posts=lambda r: set(),
            )
        store = _js(root)
        gsvc = rapid_groups.GroupService(None, store, None, lambda: {}, logging.getLogger(LOG), hub)
        gsvc.groups[GID] = {
            "group_id": GID, "relay": RELAY, "member_id": "Memb3rMid567", "member_secret": "sec",
            "key_b64u": "EBESExQVFhcYGRobHB0eHw", "role": "member", "status": "active",
            "auto_seed": False, "identity_epoch": 0, "identity_id": "ident-001",
        }
        gsvc.gstore.save_index(gsvc.groups)
        return store, gsvc

    def test_p0_r1_corrupt_or_missing_saved_index_preserves_all_sidecars(self):
        """P0-R1：group_saved.json 损坏或缺失后启动迁移，原有旁路必须全部保留；仅可信主表下才清理版本化孤立旁路。"""
        root = self.root / "p0_r1"
        root.mkdir()
        gstore = rapid_group_store.GroupStore(_js(root), logging.getLogger(LOG))
        gstore.save_saved_entry(GID, PID1, {"saved_revision": 1, "saved_sha1s": ["a" * 40], "skipped_sha1s": []})
        gstore.save_saved_entry(GID, PID2, {"saved_revision": 1, "saved_sha1s": ["b" * 40], "skipped_sha1s": []})
        saved_dir = root / "groups" / GID / "saved"
        raw = gstore.store.read(rapid_group_store.SAVED_FILE, {})
        sc1 = saved_dir / raw[f"{GID}:{PID1}"]["sidecar_file"]
        sc2 = saved_dir / raw[f"{GID}:{PID2}"]["sidecar_file"]
        self.assertTrue(sc1.exists() and sc2.exists())

        # 1. 主表 JSON 损坏
        saved_file = root / rapid_group_store.SAVED_FILE
        backup_text = saved_file.read_text(encoding="utf-8")
        saved_file.write_text("{corrupt-json", encoding="utf-8")
        gstore_corrupt = rapid_group_store.GroupStore(_js(root), logging.getLogger(LOG))
        self.assertEqual(gstore_corrupt.migrate_saved_if_needed(), 0)
        self.assertTrue(sc1.exists() and sc2.exists())

        # 2. 主表缺失
        saved_file.unlink()
        gstore_missing = rapid_group_store.GroupStore(_js(root), logging.getLogger(LOG))
        self.assertEqual(gstore_missing.migrate_saved_if_needed(), 0)
        self.assertTrue(sc1.exists() and sc2.exists())

        # 3. 恢复可信主表（仅含 PID1）并写入非版本化文件 + 孤立版本化旁路：只清孤立版本化旁路
        only_p1 = {f"{GID}:{PID1}": raw[f"{GID}:{PID1}"]}
        saved_file.write_text(json.dumps(only_p1), encoding="utf-8")
        # 清理之前的 .corrupt-* 隔离文件以模拟干净恢复后的可信主表
        for p in root.glob("group_saved.json.corrupt-*"):
            p.unlink()
        non_versioned = saved_dir / "custom_backup.json"
        non_versioned.write_text('{"keep":true}', encoding="utf-8")
        orphan_ver = saved_dir / f"{PID2}.0123456789abcdef.json"
        orphan_ver.write_text('{"saved_sha1s":[]}', encoding="utf-8")
        gstore_ok = rapid_group_store.GroupStore(_js(root), logging.getLogger(LOG))
        gstore_ok.migrate_saved_if_needed()
        self.assertTrue(sc1.exists())
        self.assertTrue(non_versioned.exists())
        self.assertFalse(sc2.exists())
        self.assertFalse(orphan_ver.exists())

    async def test_p0_r2_detail_write_failure_during_concurrent_delete_does_not_publish_false_done(self):
        """P0-R2：A 明细写失败同时删除 B（在途删除 + 后续删除），重启后 A 不得出现虚假 done 或错误计数。"""
        root = self.root / "p0_r2"
        root.mkdir()
        store = _js(root)
        ctx = self._fake_ctx()
        svc = rapid_receive.ReceiveService(ctx, store, None, lambda: {}, logging.getLogger(LOG))
        svc._worker_task = asyncio.create_task(asyncio.sleep(3600))
        svc._saver_task = asyncio.create_task(svc._saver())
        try:
            ta = await svc.create_task(text=f"115://a.mkv|100|{'a'*40}", password="", drive_id=2, parent_id="0")
            tb = await svc.create_task(text=f"115://b.mkv|100|{'b'*40}", password="", drive_id=2, parent_id="0")
            tid_a, tid_b = ta["id"], tb["id"]
            # B 处于已结束可删状态；把 A 改为内存 done，但阻断 A 明细写盘，同时在 A 写盘线程进入期间触发 B 删除
            svc.tasks[tid_b]["status"] = "done"
            svc.tasks[tid_a]["status"] = "done"
            svc.tasks[tid_a]["counts"] = {k: (1 if k == "success" else 0) for k in rapid_receive.COUNT_KEYS}
            svc._items[tid_a]["items"][0]["status"] = "success"
            svc._touch(svc.tasks[tid_a], now=False, full=True)

            orig_write = store.write
            fail_a = [True]
            triggered_b = [False]
            loop = asyncio.get_running_loop()

            def flaky_write(rel, payload):
                if fail_a[0] and rel == svc._detail_rel(tid_a):
                    if not triggered_b[0]:
                        triggered_b[0] = True
                        loop.call_soon_threadsafe(svc._prepare_delete, tid_b)
                    raise OSError("simulated disk error on A detail")
                return orig_write(rel, payload)

            with mock.patch.object(store, "write", side_effect=flaky_write):
                with self.assertRaises(OSError):
                    await svc._flush_async(compact=False)
                # 即使再显式调用一次 flush，A 仍不得以虚假 done 写入索引
                with self.assertRaises(OSError):
                    await svc._flush_async(compact=False)
        finally:
            if svc._worker_task:
                svc._worker_task.cancel()
                await asyncio.gather(svc._worker_task, return_exceptions=True)
                svc._worker_task = None
            svc._saver_stop.set()
            svc._saver_wake.set()
            if svc._saver_task:
                await asyncio.gather(svc._saver_task, return_exceptions=True)
                svc._saver_task = None

        # 模拟重启：B 已删，A 仍保持旧的未完成持久化状态，绝无虚假 done/success=1
        svc2 = rapid_receive.ReceiveService(ctx, _js(root), None, lambda: {}, logging.getLogger(LOG))
        await svc2.start()
        try:
            self.assertNotIn(tid_b, svc2.tasks)
            self.assertIn(tid_a, svc2.tasks)
            self.assertNotEqual(svc2.tasks[tid_a]["status"], "done")
            self.assertEqual(svc2.tasks[tid_a]["counts"]["success"], 0)
            self.assertEqual(svc2.tasks[tid_a]["counts"]["pending"], 1)
        finally:
            await svc2.close()

    async def test_p0_r3a_close_during_terminal_commit_completes_group_ledger_and_replays_after_crash(self):
        """P0-R3A：终态写盘阻塞期间调用 close() 不取消收尾，完整落账；模拟崩溃后重启优先重放待落账再追更。"""
        root = self.root / "p0_r3a"
        root.mkdir()
        store, gsvc = self._make_group_svc(root)
        ctx = self._fake_ctx()
        svc = rapid_receive.ReceiveService(ctx, store, None, lambda: {}, logging.getLogger(LOG))
        svc.groups = gsvc
        gsvc.receiver = svc
        sha_a, sha_b, sha_c = "a" * 40, "b" * 40, "c" * 40
        manifest = {"items": [
            {"id": "1", "path": "a.mkv", "size": 100, "sha1": sha_a, "preid": ""},
            {"id": "2", "path": "b.mkv", "size": 100, "sha1": sha_b, "preid": ""},
        ], "empty_dirs": []}
        info = {"post_id": PID1, "revision": 1, "card": {"title": "剧"}}
        gsvc.cache(GID)["posts"][PID1] = {"post_id": PID1, "revision": 1, "card": {"title": "剧", "file_count": 2}}

        entered = asyncio.Event()
        release = asyncio.Event()
        orig_commit = svc._commit_task

        async def gated_commit(task, *, full=True):
            if task.get("status") == "done" and full:
                entered.set()
                await release.wait()
            return await orig_commit(task, full=full)

        await svc.start()
        try:
            with mock.patch.object(svc, "_commit_task", side_effect=gated_commit):
                created = await svc.create_group_task(
                    group_id=GID, post_id=PID1, drive_id=7, parent_id="0", target_label="/",
                    selected_item_ids=["1"], preloaded=(info, manifest), enable_auto_follow=True,
                )
                tid = created["id"]
                await asyncio.wait_for(entered.wait(), 3)
                # 终态提交期间调用 close()：绝不取消 _current，等收尾与 record_saved() 完成
                close_task = asyncio.create_task(svc.close())
                await asyncio.sleep(0.05)
                self.assertFalse(close_task.done())
                self.assertIn(tid, svc._finalizing)
                release.set()
                await asyncio.wait_for(close_task, 3)
            ent = gsvc.gstore.load_saved_entry(GID, PID1, include_sha1s=True)
            self.assertIsNotNone(ent)
            self.assertIn(sha_a, ent["saved_sha1s"])
            self.assertIn(sha_b, ent["skipped_sha1s"])
            self.assertFalse(svc.tasks[tid].get("group_commit_pending"))
        finally:
            await gsvc.close()

        # 场景 2：模拟强杀崩溃——磁盘上已有 done + group_commit_pending=True，但台账尚未记录 sha_c 跳过
        root2 = self.root / "p0_r3a_crash"
        root2.mkdir()
        store2, gsvc2 = self._make_group_svc(root2)
        gsvc2.gstore.save_saved_entry(GID, PID1, {
            "saved_revision": 1, "saved_sha1s": [sha_a], "skipped_sha1s": [],
            "drive_id": 7, "parent_id": "0", "target_label": "/", "auto_follow": True, "pending_revision": 3,
        })
        tid_crash = "t_crash_pending"
        sk_list = [sha_b]
        store2.write(f"{rapid_receive.TASK_DIR}/{tid_crash}.json", {
            "commit_gen": 2,
            "items": [{"id": "1", "path": "a.mkv", "size": 100, "sha1": sha_a, "status": "success", "message": "", "file_id": "f1"}],
            "empty_dirs": [],
        })
        store2.write(f"{rapid_receive.TASK_DIR}/{tid_crash}.skipped.json", {"skipped_sha1s": sk_list})
        store2.write(rapid_receive.INDEX_FILE, {"tasks": [{
            "id": tid_crash, "kind": "group", "status": "done", "total": 1, "total_size": 100,
            "created_at": 10, "updated_at": 20, "finished_at": 20, "persist_gen": 2,
            "group_commit_pending": True,
            "counts": {k: (1 if k == "success" else 0) for k in rapid_receive.COUNT_KEYS},
            "target": {"drive_id": 7, "drive_name": "115", "parent_id": "0", "label": "/"},
            "source": {
                "kind": "group", "group_id": GID, "post_id": PID1, "revision": 2, "total_items": 2,
                "enable_auto_follow": True, "identity_epoch": 0, "identity_id": "ident-001",
                "skipped_sha1s_external": True, "skipped_sha1s_count": 1,
                "skipped_sha1s_digest": rapid_receive.ReceiveService._skipped_digest(sk_list),
            },
        }]})
        svc2 = rapid_receive.ReceiveService(ctx, store2, None, lambda: {}, logging.getLogger(LOG))
        svc2.groups = gsvc2
        gsvc2.receiver = svc2
        # 未 start() 重放前：group_commit_pending 必须阻断自动追更
        svc2.tasks = {tid_crash: store2.read(rapid_receive.INDEX_FILE, {})["tasks"][0]}
        self.assertTrue(gsvc2.sync._has_active_manual_save(svc2, GID, PID1))
        svc2.tasks = {}
        manifest_r3 = {"items": [
            {"id": "1", "path": "a.mkv", "size": 100, "sha1": sha_a, "preid": ""},
            {"id": "2", "path": "b.mkv", "size": 100, "sha1": sha_b, "preid": ""},
            {"id": "3", "path": "c.mkv", "size": 100, "sha1": sha_c, "preid": ""},
        ], "empty_dirs": []}
        info_r3 = {"post_id": PID1, "revision": 3, "card": {"title": "剧"}}
        gsvc2.cache(GID)["posts"][PID1] = {"post_id": PID1, "revision": 3, "card": {"title": "剧", "file_count": 3}}
        gsvc2.load_manifest = mock.AsyncMock(return_value=(info_r3, manifest_r3))
        await svc2.start()
        try:
            await gsvc2.start()
            await asyncio.sleep(0.05)
            ent2 = gsvc2.gstore.load_saved_entry(GID, PID1, include_sha1s=True)
            self.assertIn(sha_b, ent2["skipped_sha1s"])
            self.assertFalse(svc2.tasks[tid_crash].get("group_commit_pending"))
            # 恢复触发的自动追更绝不能补存被手动跳过的 sha_b，只追新增的 sha_c（强制断言追更任务确实创建）
            follow_tasks = [t for t in svc2.tasks.values() if t.get("auto_follow")]
            self.assertEqual(len(follow_tasks), 1)
            ft_items = svc2._items_of(follow_tasks[0]["id"])["items"]
            self.assertEqual([it["sha1"] for it in ft_items], [sha_c])
        finally:
            await gsvc2.close()
            await svc2.close()

    async def test_p0_r3b_ledger_write_failure_suppresses_listeners_and_replays_after_recovery(self):
        """P0-R3B：手动部分保存落账失败且已有待追更版本时，绝不触发 listener 补追，持续阻断追更直到恢复重放成功。"""
        root = self.root / "p0_r3b"
        root.mkdir()
        store, gsvc = self._make_group_svc(root)
        ctx = self._fake_ctx()
        svc = rapid_receive.ReceiveService(ctx, store, None, lambda: {}, logging.getLogger(LOG))
        svc.groups = gsvc
        gsvc.receiver = svc
        sha_a, sha_b, sha_c = "a" * 40, "b" * 40, "c" * 40
        gsvc.gstore.save_saved_entry(GID, PID1, {
            "saved_revision": 1, "saved_sha1s": [sha_a], "skipped_sha1s": [],
            "drive_id": 7, "parent_id": "0", "target_label": "/", "auto_follow": True, "pending_revision": 3,
        })
        gsvc.cache(GID)["posts"][PID1] = {"post_id": PID1, "revision": 2, "card": {"title": "剧", "file_count": 3}}
        manifest_r2 = {"items": [
            {"id": "1", "path": "a.mkv", "size": 100, "sha1": sha_a, "preid": ""},
            {"id": "2", "path": "b.mkv", "size": 100, "sha1": sha_b, "preid": ""},
            {"id": "3", "path": "c.mkv", "size": 100, "sha1": sha_c, "preid": ""},
        ], "empty_dirs": []}
        info_r2 = {"post_id": PID1, "revision": 2, "card": {"title": "剧"}}

        listener_hits = []
        gsvc.task_listeners.append(lambda t, its: listener_hits.append(t["id"]))
        await svc.start()
        try:
            with mock.patch.object(gsvc.gstore, "save_saved_entry", side_effect=OSError("readonly ledger")):
                created = await svc.create_group_task(
                    group_id=GID, post_id=PID1, drive_id=7, parent_id="0", target_label="/",
                    selected_item_ids=["2"], preloaded=(info_r2, manifest_r2), enable_auto_follow=True,
                )
                tid = created["id"]
                for _ in range(100):
                    if svc.tasks[tid]["status"] == "done" and tid not in svc._finalizing:
                        break
                    await asyncio.sleep(0.02)
                self.assertEqual(svc.tasks[tid]["status"], "done")
                self.assertTrue(svc.tasks[tid].get("group_commit_pending"))
                self.assertEqual(listener_hits, [])  # 落账失败时绝不触发 task_listeners
                self.assertTrue(gsvc.sync._has_active_manual_save(svc, GID, PID1))
                # 尝试自动追更 r3 必须被阻断
                gsvc.load_manifest = mock.AsyncMock()
                self.assertIsNone(await gsvc.sync._follow(GID, PID1))
                gsvc.load_manifest.assert_not_called()

            # 磁盘恢复后重放：写入 sha_c 跳过名单、清除 pending 并触发 listener，且随后补追 r3 绝不下载 sha_c
            manifest_r3 = {"items": [
                {"id": "1", "path": "a.mkv", "size": 100, "sha1": sha_a, "preid": ""},
                {"id": "2", "path": "b.mkv", "size": 100, "sha1": sha_b, "preid": ""},
                {"id": "3", "path": "c.mkv", "size": 100, "sha1": sha_c, "preid": ""},
                {"id": "4", "path": "d.mkv", "size": 100, "sha1": "d" * 40, "preid": ""},
            ], "empty_dirs": []}
            info_r3 = {"post_id": PID1, "revision": 3, "card": {"title": "剧"}}
            gsvc.load_manifest = mock.AsyncMock(return_value=(info_r3, manifest_r3))
            self.assertEqual(svc.replay_pending_group_commits(), 1)
            await asyncio.sleep(0.05)
            self.assertFalse(svc.tasks[tid].get("group_commit_pending"))
            self.assertEqual(listener_hits[0], tid)
            ent = gsvc.gstore.load_saved_entry(GID, PID1, include_sha1s=True)
            self.assertIn(sha_b, ent["saved_sha1s"])
            self.assertIn(sha_c, ent["skipped_sha1s"])
            follow_tasks = [t for t in svc.tasks.values() if t.get("auto_follow")]
            self.assertEqual(len(follow_tasks), 1)
            ft_items = svc._items_of(follow_tasks[0]["id"])["items"]
            self.assertEqual([it["sha1"] for it in ft_items], ["d" * 40])
        finally:
            await gsvc.close()
            await svc.close()

    async def test_p0_r4a_corrupt_valid_json_skipped_sidecar_blocks_retry_and_auto_follow(self):
        """P0-R4A：跳过名单旁路被篡改为合法 JSON（空数组/非法元素/截断子集/同长篡改）均必须拦截 retry 与自动追更。"""
        sha_b, sha_c, sha_f = "b" * 40, "c" * 40, "f" * 40
        corrupt_payloads = [
            ("empty_list", []),
            ("bad_elements", ["not-a-sha1", 123]),
            ("truncated_subset", [sha_b]),
            ("tampered_same_len", [sha_b, sha_f]),
        ]
        for label, bad_payload in corrupt_payloads:
            with self.subTest(case=label):
                root = self.root / f"p0_r4a_{label}"
                root.mkdir()
                store, gsvc = self._make_group_svc(root)
                ctx = self._fake_ctx()
                tid = "t_skip_check"
                orig_sk = [sha_b, sha_c]
                store.write(f"{rapid_receive.TASK_DIR}/{tid}.json", {
                    "commit_gen": 1,
                    "items": [{"id": "1", "path": "a.mkv", "size": 100, "sha1": "a" * 40, "status": "pending", "message": "", "file_id": ""}],
                    "empty_dirs": [],
                })
                store.write(f"{rapid_receive.TASK_DIR}/{tid}.skipped.json", {"skipped_sha1s": bad_payload})
                store.write(rapid_receive.INDEX_FILE, {"tasks": [{
                    "id": tid, "kind": "group", "status": "interrupted", "total": 1, "total_size": 100,
                    "created_at": 1, "updated_at": 1, "persist_gen": 1,
                    "counts": {k: (1 if k == "pending" else 0) for k in rapid_receive.COUNT_KEYS},
                    "target": {"drive_id": 7, "drive_name": "115", "parent_id": "0", "label": "/"},
                    "source": {
                        "kind": "group", "group_id": GID, "post_id": PID1, "revision": 1, "total_items": 3,
                        "enable_auto_follow": True, "identity_epoch": 0, "identity_id": "ident-001",
                        "skipped_sha1s_external": True,
                        "skipped_sha1s_count": len(orig_sk),
                        "skipped_sha1s_digest": rapid_receive.ReceiveService._skipped_digest(orig_sk),
                    },
                }]})
                svc = rapid_receive.ReceiveService(ctx, store, None, lambda: {}, logging.getLogger(LOG))
                svc.groups = gsvc
                gsvc.receiver = svc
                await svc.start()
                try:
                    task = svc.tasks[tid]
                    self.assertTrue(task["source"].get("skipped_sha1s_lost"))
                    self.assertNotIn("skipped_sha1s", task["source"])
                    with self.assertRaises(UserError):
                        await svc.retry(tid)
                    self.assertTrue(gsvc.sync.is_blocking_recoverable_manual_save(task, gid=GID, pid=PID1))
                finally:
                    await svc.close()
                    await gsvc.close()

    async def test_p0_r4b_mark_rejects_corrupt_sidecar_and_same_process_full_save_heals(self):
        """P0-R4B & P0-5B：损坏台账执行 ledger.mark 必须报错拒绝覆盖；同进程内篡改旁路后重存相同名单必须真正重写自愈。"""
        root = self.root / "p0_r4b"
        root.mkdir()
        _store, gsvc = self._make_group_svc(root)
        sha_a, sha_b = "a" * 40, "b" * 40
        gsvc.cache(GID)["posts"][PID1] = {"post_id": PID1, "revision": 2, "card": {"title": "剧", "file_count": 2}}
        gsvc.gstore.save_saved_entry(GID, PID1, {
            "saved_revision": 1, "saved_sha1s": [sha_a], "skipped_sha1s": [sha_b],
            "drive_id": 7, "parent_id": "0", "target_label": "/", "auto_follow": True,
        })
        raw = gsvc.gstore.load_saved_summaries()[f"{GID}:{PID1}"]
        sc_path = root / "groups" / GID / "saved" / raw["sidecar_file"]
        sc_path.write_text('{"saved_sha1s":[]}', encoding="utf-8")

        # 1. ledger.mark() 拒绝覆盖损坏台账
        with self.assertRaises(UserError):
            gsvc.ledger.mark(GID, PID1)
        still_bad = gsvc.gstore.load_saved_entry(GID, PID1, include_sha1s=True)
        self.assertTrue(still_bad.get("sidecar_corrupt"))

        # 2. 同进程内重新保存相同 SHA1 集合必须重写损坏文件并恢复完整性
        gsvc.gstore.save_saved_entry(GID, PID1, {
            "saved_revision": 2, "saved_sha1s": [sha_a], "skipped_sha1s": [sha_b],
            "drive_id": 7, "parent_id": "0", "target_label": "/", "auto_follow": True,
        })
        healed = gsvc.gstore.load_saved_entry(GID, PID1, include_sha1s=True)
        self.assertFalse(healed.get("sidecar_corrupt"))
        self.assertEqual(healed["saved_sha1s"], [sha_a])
        self.assertEqual(healed["skipped_sha1s"], [sha_b])
        await gsvc.close()

    async def test_p0_r5_follow_rechecks_and_recomputes_after_delete_async_yield(self):
        """P0-R5：delete_async(old_tid) 让出期间发生手动保存或目标/跳过变更，_follow 必须重新检查并重算选择与目标。"""
        root = self.root / "p0_r5"
        root.mkdir()
        store, gsvc = self._make_group_svc(root)
        ctx = self._fake_ctx()
        svc = rapid_receive.ReceiveService(ctx, store, None, lambda: {}, logging.getLogger(LOG))
        svc.groups = gsvc
        gsvc.receiver = svc
        sha_a, sha_b, sha_c = "a" * 40, "b" * 40, "c" * 40
        manifest_r2 = {"items": [
            {"id": "1", "path": "a.mkv", "size": 100, "sha1": sha_a, "preid": ""},
            {"id": "2", "path": "b.mkv", "size": 100, "sha1": sha_b, "preid": ""},
            {"id": "3", "path": "c.mkv", "size": 100, "sha1": sha_c, "preid": ""},
        ], "empty_dirs": []}
        info_r2 = {"post_id": PID1, "revision": 2, "card": {"title": "剧"}}
        gsvc.cache(GID)["posts"][PID1] = {"post_id": PID1, "revision": 2, "card": {"title": "剧", "file_count": 3}}
        gsvc.load_manifest = mock.AsyncMock(return_value=(info_r2, manifest_r2))

        await svc.start()
        try:
            # 场景 1：delete_async 阻塞期间用户发起手动保存 → _follow 必须放弃建任务并记 pending_revision=2
            svc.tasks["old_f1"] = {
                "id": "old_f1", "kind": "group", "auto_follow": True, "status": "done", "total": 1,
                "created_at": 1, "counts": {k: (1 if k == "success" else 0) for k in rapid_receive.COUNT_KEYS},
                "source": {"kind": "group", "group_id": GID, "post_id": PID1, "revision": 1},
            }
            gsvc.gstore.save_saved_entry(GID, PID1, {
                "saved_revision": 1, "saved_sha1s": [sha_a], "skipped_sha1s": [],
                "drive_id": 7, "parent_id": "0", "target_label": "/Old",
                "auto_follow": True, "follow_task_id": "old_f1", "follow_revision": 1,
            })
            orig_del = svc.delete_async

            async def del_with_manual(tid):
                await orig_del(tid)
                svc._inflight_manual_saves[(GID, PID1)] = 1

            with mock.patch.object(svc, "delete_async", side_effect=del_with_manual):
                res1 = await gsvc.sync._follow(GID, PID1)
            self.assertIsNone(res1)
            self.assertEqual([t for t in svc.tasks.values() if t.get("auto_follow")], [])
            self.assertEqual(gsvc.gstore.load_saved_entry(GID, PID1, include_sha1s=False).get("pending_revision"), 2)
            svc._inflight_manual_saves.clear()

            # 场景 2：delete_async 阻塞期间台账更新了新目标目录并新增 sha_b 跳过 → 按最新目标与最新 new_ids=[3] 建任务
            svc.tasks["old_f2"] = {
                "id": "old_f2", "kind": "group", "auto_follow": True, "status": "done", "total": 1,
                "created_at": 2, "counts": {k: (1 if k == "success" else 0) for k in rapid_receive.COUNT_KEYS},
                "source": {"kind": "group", "group_id": GID, "post_id": PID1, "revision": 1},
            }
            gsvc.gstore.save_saved_entry(GID, PID1, {
                "saved_revision": 1, "saved_sha1s": [sha_a], "skipped_sha1s": [], "skipped_gen": 1,
                "drive_id": 7, "parent_id": "0", "target_label": "/Old",
                "auto_follow": True, "follow_task_id": "old_f2", "follow_revision": 1,
            })

            async def del_with_target_and_skip_change(tid):
                await orig_del(tid)
                gsvc.gstore.save_saved_entry(GID, PID1, {
                    "saved_revision": 1, "saved_sha1s": [sha_a], "skipped_sha1s": [sha_b], "skipped_gen": 2,
                    "drive_id": 9, "parent_id": "99", "target_label": "/New",
                    "auto_follow": True, "follow_revision": 1,
                })

            captured = []
            orig_create = svc.create_group_task

            async def spy_create(**kw):
                captured.append(kw)
                return await orig_create(**kw)

            with mock.patch.object(svc, "delete_async", side_effect=del_with_target_and_skip_change), \
                 mock.patch.object(svc, "create_group_task", side_effect=spy_create):
                res2 = await gsvc.sync._follow(GID, PID1)
            self.assertEqual(res2, 2)
            self.assertEqual(len(captured), 1)
            self.assertEqual(captured[0]["drive_id"], 9)
            self.assertEqual(captured[0]["parent_id"], "99")
            self.assertEqual(captured[0]["target_label"], "/New")
            self.assertEqual(captured[0]["selected_item_ids"], ["3"])
        finally:
            await svc.close()
            await gsvc.close()

    async def test_p1_r1_cancelled_create_or_retry_never_strands_queued_task(self):
        """P1-R1：create_task 与 retry 在等待 _commit_task() 期间调用方被取消，queued 任务仍必须入队绝不滞留。"""
        root = self.root / "p1_r1"
        root.mkdir()
        store = _js(root)
        ctx = self._fake_ctx()
        svc = rapid_receive.ReceiveService(ctx, store, None, lambda: {}, logging.getLogger(LOG))
        svc._saver_task = asyncio.create_task(svc._saver())
        try:
            entered = asyncio.Event()
            never = asyncio.Event()

            async def hanging_commit(task, *, full=True):
                entered.set()
                await never.wait()

            # 1. create_task 被取消
            with mock.patch.object(svc, "_commit_task", side_effect=hanging_commit):
                t_create = asyncio.create_task(
                    svc.create_task(text=f"115://a.mkv|100|{'a'*40}", password="", drive_id=2, parent_id="0")
                )
                await asyncio.wait_for(entered.wait(), 2)
                t_create.cancel()
                with self.assertRaises(asyncio.CancelledError):
                    await t_create
            self.assertEqual(len(svc.tasks), 1)
            tid = next(iter(svc.tasks))
            self.assertIn(tid, svc._enqueued)
            self.assertEqual(svc._queue.get_nowait(), tid)
            svc._enqueued.discard(tid)

            # 2. retry 被取消
            svc.tasks[tid]["status"] = "failed"
            svc._items[tid]["items"][0]["status"] = "failed"
            entered.clear()
            with mock.patch.object(svc, "_commit_task", side_effect=hanging_commit):
                t_retry = asyncio.create_task(svc.retry(tid))
                await asyncio.wait_for(entered.wait(), 2)
                t_retry.cancel()
                with self.assertRaises(asyncio.CancelledError):
                    await t_retry
            self.assertEqual(svc.tasks[tid]["status"], "queued")
            self.assertIn(tid, svc._enqueued)
            self.assertEqual(svc._queue.get_nowait(), tid)
        finally:
            await svc.close()

    async def test_p1_r2_retry_under_cache_pressure_retains_reset_pending_items(self):
        """P1-R2：4 个不可淘汰脏任务占满缓存时重试历史第 5 个失败任务，重置后的 pending 项绝不丢失并实际重新执行。"""
        root = self.root / "p1_r2"
        root.mkdir()
        store = _js(root)
        fail_first = [True]

        async def upload_fn(name, size, sha1, dir_id, *, sign_key="", sign_value=""):
            if fail_first[0]:
                return types.SimpleNamespace(status="failed", file_id="", message="temp fail")
            return types.SimpleNamespace(status="success", file_id="fid_ok", message="")

        ctx = self._fake_ctx(upload_fn=upload_fn)
        svc = rapid_receive.ReceiveService(ctx, store, None, lambda: {}, logging.getLogger(LOG))
        await svc.start()
        try:
            # 1. 创建历史失败任务 T5 并确保其从内存缓存淘汰（仅存磁盘）
            t5 = await svc.create_task(text=f"115://hist.mkv|100|{'5'*40}", password="", drive_id=2, parent_id="0")
            tid5 = t5["id"]
            for _ in range(100):
                if svc.tasks[tid5]["status"] == "done" and tid5 not in svc._finalizing:
                    break
                await asyncio.sleep(0.02)
            self.assertEqual(svc.tasks[tid5]["counts"]["failed"], 1)
            await svc._flush_async(compact=True)
            svc._items.pop(tid5, None)

            # 2. 放入 4 个不可淘汰脏任务占满 CACHED_ITEM_SETS=4
            for i in range(rapid_receive.CACHED_ITEM_SETS):
                dtid = f"dirty_{i}"
                svc.tasks[dtid] = {
                    "id": dtid, "kind": "legacy", "status": "interrupted", "total": 1, "created_at": i,
                    "counts": {k: (1 if k == "pending" else 0) for k in rapid_receive.COUNT_KEYS},
                }
                svc._items[dtid] = {"items": [{"id": "1", "path": f"d{i}.mkv", "size": 1, "sha1": f"{i:040x}",
                                               "status": "pending", "message": "", "file_id": ""}], "empty_dirs": []}
                svc._dirty.add(dtid)

            # 3. 在缓存压力下重试 T5：修改的 pending 项保留在缓存、成功落盘并被 worker 实际重新执行成功
            fail_first[0] = False
            await svc.retry(tid5)
            for _ in range(100):
                if svc.tasks[tid5]["status"] == "done" and svc.tasks[tid5]["counts"]["success"] == 1 and tid5 not in svc._finalizing:
                    break
                await asyncio.sleep(0.02)
            self.assertEqual(svc.tasks[tid5]["counts"]["success"], 1)
            self.assertEqual(svc.tasks[tid5]["counts"]["failed"], 0)
        finally:
            await svc.close()

    async def test_p1_r3_stale_journal_with_older_gen_does_not_override_newer_detail(self):
        """P1-R3：新主文件 commit_gen=20 已替换、旧 journal(gen=10) 未删时重启，旧代次绝不覆盖新状态，新代次正常回放。"""
        root = self.root / "p1_r3"
        root.mkdir()
        store = _js(root)
        ctx = self._fake_ctx()
        tid = "t_stale_j"
        store.write(f"{rapid_receive.TASK_DIR}/{tid}.json", {
            "commit_gen": 20,
            "items": [
                {"id": "1", "path": "a.mkv", "size": 100, "sha1": "a" * 40, "status": "pending", "message": "", "file_id": ""},
                {"id": "2", "path": "b.mkv", "size": 100, "sha1": "b" * 40, "status": "pending", "message": "", "file_id": ""},
            ],
            "empty_dirs": [],
        })
        stale_and_fresh = (
            json.dumps({"idx": 0, "id": "1", "status": "failed", "message": "stale err", "gen": 10}) + "\n"
            + json.dumps({"idx": 1, "id": "2", "status": "success", "file_id": "fid2", "gen": 25}) + "\n"
        ).encode("utf-8")
        store.append_bytes(f"{rapid_receive.TASK_DIR}/{tid}.journal.jsonl", stale_and_fresh)
        store.write(rapid_receive.INDEX_FILE, {"tasks": [{
            "id": tid, "kind": "legacy", "status": "interrupted", "total": 2, "total_size": 200,
            "created_at": 1, "updated_at": 1, "persist_gen": 20,
            "counts": {k: (2 if k == "pending" else 0) for k in rapid_receive.COUNT_KEYS},
            "target": {"drive_id": 2, "drive_name": "115", "parent_id": "0", "label": "/"},
        }]})
        svc = rapid_receive.ReceiveService(ctx, store, None, lambda: {}, logging.getLogger(LOG))
        await svc.start()
        try:
            items = svc._items_of(tid)["items"]
            self.assertEqual(items[0]["status"], "pending")   # gen=10 <= 20 必须被跳过
            self.assertEqual(items[1]["status"], "success")   # gen=25 > 20 正常回放
            self.assertEqual(svc.tasks[tid]["counts"]["pending"], 1)
            self.assertEqual(svc.tasks[tid]["counts"]["success"], 1)
            self.assertEqual(svc.tasks[tid]["counts"]["failed"], 0)
        finally:
            await svc.close()

    async def test_p1_r4_expired_manifest_detects_missing_or_tampered_sidecar(self):
        """P1-R4：manifest TTL 过期删除后，若台账旁路被删或篡改，ledger.state() 绝不得误判 complete=True。"""
        root = self.root / "p1_r4"
        root.mkdir()
        _store, gsvc = self._make_group_svc(root)
        sha_a, sha_b = "a" * 40, "b" * 40
        gsvc.cache(GID)["posts"][PID1] = {"post_id": PID1, "revision": 2, "card": {"title": "剧", "file_count": 2}}
        gsvc.gstore.save_saved_entry(GID, PID1, {
            "saved_revision": 2, "saved_sha1s": [sha_a, sha_b], "skipped_sha1s": [],
            "total_items": 2, "exact_revision": 2, "exact_saved_count": 2, "exact_total_items": 2,
            "drive_id": 7, "parent_id": "0", "target_label": "/", "auto_follow": False,
        })
        # manifest 缓存不存在（模拟 2h TTL 过期）
        st_ok = gsvc.ledger.state(GID, PID1)
        self.assertTrue(st_ok["complete"])
        self.assertFalse(st_ok.get("sidecar_corrupt"))

        raw = gsvc.gstore.load_saved_summaries()[f"{GID}:{PID1}"]
        sc_path = root / "groups" / GID / "saved" / raw["sidecar_file"]
        backup = sc_path.read_bytes()

        # 1. 篡改旁路内容
        sc_path.write_text('{"saved_sha1s":[]}', encoding="utf-8")
        st_tampered = gsvc.ledger.state(GID, PID1)
        self.assertFalse(st_tampered["complete"])
        self.assertTrue(st_tampered.get("sidecar_corrupt"))

        # 2. 删除旁路文件
        sc_path.unlink()
        st_missing = gsvc.ledger.state(GID, PID1)
        self.assertFalse(st_missing["complete"])
        self.assertTrue(st_missing.get("sidecar_corrupt"))

        # 3. 恢复原旁路后重新识别完整
        sc_path.write_bytes(backup)
        st_restored = gsvc.ledger.state(GID, PID1)
        self.assertTrue(st_restored["complete"])
        self.assertFalse(st_restored.get("sidecar_corrupt"))
        await gsvc.close()

    async def test_p1_r5_real_provider_send_false_or_cancel_requeues_unsent_posts(self):
        """P1-R5：真实 ProviderHub/RelayConnection 发送返回 False 或发送中被取消时，未发出声明可靠回填 _to_register。"""
        root = self.root / "p1_r5"
        root.mkdir()
        gstore = rapid_group_store.GroupStore(_js(root), logging.getLogger(LOG))
        hub = rapid_provider.ProviderHub(lambda: None, lambda: {}, mock.AsyncMock(), lambda *a: None, logging.getLogger(LOG))
        conn = rapid_provider.RelayConnection(RELAY, lambda: None, lambda: [], mock.AsyncMock(), lambda *a: None, logging.getLogger(LOG))
        conn.connected = True
        conn.group_accepted[GID] = {"group_id": GID}
        hub.connections[RELAY] = conn

        sent_frames = []
        fail_on_call = [2]   # 第 2 帧抛出 ConnectionError → send() 吞异常返回 False
        cancel_gate = [None]

        class _FakeWS:
            closed = False

            async def send_str(self, raw):
                if cancel_gate[0] is not None:
                    evt, hold = cancel_gate[0]
                    evt.set()
                    await hold.wait()
                call_no = len(sent_frames) + 1
                if fail_on_call[0] is not None and call_no == fail_on_call[0]:
                    raise ConnectionError("ws broken mid-batch")
                sent_frames.append(json.loads(raw))

        conn._ws = _FakeWS()
        svc = types.SimpleNamespace(
            gstore=gstore,
            groups={GID: {"group_id": GID, "relay": RELAY, "status": "active"}},
            hub=hub,
            log=logging.getLogger(LOG),
            add_alert=lambda *a, **kw: None,
        )
        mgr = rapid_group_seed.SeedManager(svc)
        mgr.upsert(GID, PID1, 1, 1, {"1": {"drive_id": 1, "pickcode": "p1", "size": 10, "sha1": "a" * 40, "path": "a"}})
        mgr.upsert(GID, PID2, 1, 1, {"1": {"drive_id": 1, "pickcode": "p2", "size": 10, "sha1": "b" * 40, "path": "b"}})

        # 1. 强制每帖单独一帧：第 1 帧成功，第 2 帧 send() 返回 False → 未发出的 PID2 必须回到 _to_register
        orig_chunk = rapid_provider.chunk_group_register
        one_len = len(json.dumps(orig_chunk([(GID, [mgr.entry(GID, PID1)])])[0], separators=(",", ":")).encode("utf-8"))
        with mock.patch.object(rapid_provider, "chunk_group_register", side_effect=lambda e: orig_chunk(e, max_bytes=one_len + 5)):
            await mgr.flush()
        self.assertEqual(len(sent_frames), 1)
        self.assertEqual(mgr._to_register, {(GID, PID2)})

        # 2. 网络恢复后再次 flush：PID2 发出并清空 _to_register
        fail_on_call[0] = None
        await mgr.flush()
        self.assertEqual(len(sent_frames), 2)
        self.assertEqual(mgr._to_register, set())

        # 3. 注销路径 send() 返回 False：待注销帖子回到 _to_register
        mgr.remove(GID, PID1)
        fail_on_call[0] = 3
        await mgr.flush()
        self.assertIn((GID, PID1), mgr._to_register)

        # 4. 发送中途被 CancelledError 取消：未发出项保留回 _to_register
        fail_on_call[0] = None
        mgr._to_register = {(GID, PID1)}
        evt, hold = asyncio.Event(), asyncio.Event()
        cancel_gate[0] = (evt, hold)
        t_flush = asyncio.create_task(mgr.flush())
        await asyncio.wait_for(evt.wait(), 2)
        t_flush.cancel()
        with self.assertRaises(asyncio.CancelledError):
            await t_flush
        self.assertIn((GID, PID1), mgr._to_register)

    async def test_p1_r6_engine_listing_retries_transient_error_before_caching(self):
        """P1-R6：_Engine.listing() 对瞬时网络错误做有界重试后恢复成功，对确定性错误立即缓存不重复请求。"""
        root = self.root / "p1_r6"
        root.mkdir()
        svc = rapid_receive.ReceiveService(self._fake_ctx(), _js(root), None, lambda: {}, logging.getLogger(LOG))

        calls = []

        async def flaky_list(dir_id):
            calls.append(dir_id)
            if len(calls) <= 2:
                raise ConnectionError("transient reset")
            return []

        async def ok_upload(name, size, sha1, dir_id, *, sign_key="", sign_value=""):
            return types.SimpleNamespace(status="success", file_id="fid", message="")

        items = [{"id": str(i + 1), "path": f"f{i}.bin", "size": 10, "sha1": f"{i + 1:040x}",
                  "preid": "", "status": "pending", "message": "", "file_id": ""} for i in range(4)]
        task = {"id": "t_r6_ok", "target": {"drive_id": 2, "parent_id": "0"}, "total": 4,
                "counts": {k: (4 if k == "pending" else 0) for k in rapid_receive.COUNT_KEYS},
                "current": [], "warnings": []}
        eng = rapid_receive._Engine(svc, task, {"items": items, "empty_dirs": []}, ok_upload, mock.AsyncMock(), flaky_list, None)
        with mock.patch("rapid_receive.asyncio.sleep", new=mock.AsyncMock()):
            await eng.run()
        self.assertEqual(len(calls), 3)
        self.assertTrue(all(it["status"] == "success" for it in items))


class Round3RegressionTests(unittest.IsolatedAsyncioTestCase):
    """Astra 第三轮终审全部 P0/P1/P2 及边界回归测试。"""

    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)

    def _fake_ctx(self, *, upload_fn=None, list_fn=None, ensure_fn=None):
        async def _default_upload(name, size, sha1, dir_id, *, sign_key="", sign_value=""):
            return types.SimpleNamespace(status="success", file_id=f"fid_{name}", pick_code="pc1", message="")

        async def _default_list(dir_id):
            return []

        async def _default_ensure(parent_id, name):
            return f"dir_{name}"

        drive = types.SimpleNamespace(
            rapid_upload=upload_fn or _default_upload,
            list_files=list_fn or _default_list,
            ensure_dir=ensure_fn or _default_ensure,
        )

        async def get_drive(did):
            return drive

        drives = [
            {"id": 2, "name": "115网盘", "drive_type": "115", "is_active": True},
            {"id": 7, "name": "115主盘", "drive_type": "115", "is_active": True},
            {"id": 9, "name": "115新盘", "drive_type": "115", "is_active": True},
        ]
        return types.SimpleNamespace(
            list_drives=lambda: list(drives),
            get_drive=get_drive,
            events=None,
            capabilities=set(),
        )

    def _make_hub(self):
        return types.SimpleNamespace(
            attach_groups=lambda s: None,
            reconcile=mock.AsyncMock(),
            group_register=mock.AsyncMock(return_value=1),
            group_unregister=mock.AsyncMock(return_value=True),
            pop_unsent_group_posts=lambda r: set(),
        )

    async def test_p0_1_real_production_startup_order_preserves_pending_until_groups_loaded(self):
        """P0-1：真实 main.py 启动顺序——全新空 GroupService 注入 ReceiveService 后先 receiver.start()、
        后 groups.start()：加载群索引前绝不误清 group_commit_pending，加载后重放并强制验证补追任务仅追新文件。"""
        root = self.root / "p0_1_prod_order"
        root.mkdir()
        store = _js(root)
        sha_a, sha_b, sha_c = "a" * 40, "b" * 40, "c" * 40

        # 预置磁盘状态：groups_index.json、r1 台账（含 pending_revision=3）与崩溃前待落账任务（跳过 sha_b）
        seed_gstore = rapid_group_store.GroupStore(store, logging.getLogger(LOG))
        seed_gstore.save_index({
            GID: {
                "group_id": GID, "relay": RELAY, "member_id": "Memb3rMid567", "member_secret": "sec",
                "key_b64u": "EBESExQVFhcYGRobHB0eHw", "role": "member", "status": "active",
                "auto_seed": False, "identity_epoch": 0, "identity_id": "ident-prod-1",
            }
        })
        seed_gstore.save_saved_entry(GID, PID1, {
            "saved_revision": 1, "saved_sha1s": [sha_a], "skipped_sha1s": [],
            "drive_id": 7, "parent_id": "0", "target_label": "/", "auto_follow": True, "pending_revision": 3,
        })
        tid_crash = "t_prod_crash"
        sk_list = [sha_b]
        store.write(f"{rapid_receive.TASK_DIR}/{tid_crash}.json", {
            "commit_gen": 2,
            "items": [{"id": "1", "path": "a.mkv", "size": 100, "sha1": sha_a, "status": "success", "message": "", "file_id": "f1"}],
            "empty_dirs": [],
        })
        store.write(f"{rapid_receive.TASK_DIR}/{tid_crash}.skipped.json", {"skipped_sha1s": sk_list})
        store.write(rapid_receive.INDEX_FILE, {"tasks": [{
            "id": tid_crash, "kind": "group", "status": "done", "total": 1, "total_size": 100,
            "created_at": 10, "updated_at": 20, "finished_at": 20, "persist_gen": 2,
            "group_commit_pending": True,
            "counts": {k: (1 if k == "success" else 0) for k in rapid_receive.COUNT_KEYS},
            "target": {"drive_id": 7, "drive_name": "115主盘", "parent_id": "0", "label": "/"},
            "source": {
                "kind": "group", "group_id": GID, "post_id": PID1, "revision": 2, "total_items": 2,
                "enable_auto_follow": True, "identity_epoch": 0, "identity_id": "ident-prod-1",
                "skipped_sha1s_external": True, "skipped_sha1s_count": 1,
                "skipped_sha1s_digest": rapid_receive.ReceiveService._skipped_digest(sk_list),
            },
        }]})

        # 严格按 main.py 顺序：新建未预填 groups 的 GroupService + ReceiveService，先 receiver.start()
        ctx = self._fake_ctx()
        fresh_store = _js(root)
        receiver = rapid_receive.ReceiveService(ctx, fresh_store, None, lambda: {}, logging.getLogger(LOG))
        gsvc = rapid_groups.GroupService(ctx, fresh_store, None, lambda: {}, logging.getLogger(LOG), self._make_hub())
        self.assertEqual(gsvc.groups, {})
        self.assertFalse(gsvc.is_ready_for_commits())
        receiver.groups = gsvc
        gsvc.receiver = receiver

        manifest_r3 = {"items": [
            {"id": "1", "path": "a.mkv", "size": 100, "sha1": sha_a, "preid": ""},
            {"id": "2", "path": "b.mkv", "size": 100, "sha1": sha_b, "preid": ""},
            {"id": "3", "path": "c.mkv", "size": 100, "sha1": sha_c, "preid": ""},
        ], "empty_dirs": []}
        info_r3 = {"post_id": PID1, "revision": 3, "card": {"title": "剧"}}
        gsvc.load_manifest = mock.AsyncMock(return_value=(info_r3, manifest_r3))

        await receiver.start()
        try:
            # 1. receiver.start() 之后、gsvc.start() 之前：pending 绝不能被提前误清，即使 _saver 唤醒也一样
            self.assertTrue(receiver.tasks[tid_crash].get("group_commit_pending"))
            self.assertEqual(receiver.replay_pending_group_commits(), 0)
            receiver._saver_wake.set()
            await asyncio.sleep(0.05)
            self.assertTrue(receiver.tasks[tid_crash].get("group_commit_pending"))
            self.assertFalse(gsvc.record_saved(receiver.tasks[tid_crash], []))

            # 2. 现在执行 gsvc.start()：加载 groups_index.json → 重放 pending 写入 sha_b 跳过 → 恢复追更 r3
            await gsvc.start()
            for _ in range(100):
                follow_tasks = [t for t in receiver.tasks.values() if t.get("auto_follow")]
                if follow_tasks:
                    break
                await asyncio.sleep(0.02)
            self.assertFalse(receiver.tasks[tid_crash].get("group_commit_pending"))
            ent = gsvc.gstore.load_saved_entry(GID, PID1, include_sha1s=True)
            self.assertIn(sha_b, ent["skipped_sha1s"])
            # 强制断言补追任务确实创建，且只包含应追的新文件 sha_c（不含被跳过的 sha_b）
            follow_tasks = [t for t in receiver.tasks.values() if t.get("auto_follow")]
            self.assertEqual(len(follow_tasks), 1)
            ft_items = receiver._items_of(follow_tasks[0]["id"])["items"]
            self.assertEqual([it["sha1"] for it in ft_items], [sha_c])
        finally:
            await gsvc.close()
            await receiver.close()

    def test_p0_2_untrusted_saved_index_corrupt_backup_and_strict_sidecar_cleanup(self):
        """P0-2：非法台账键/空对象/错误旁路指针、存在 .corrupt-* 备份时的非空重建主表、以及同前缀备份文件 {pid}.backup.json 均绝不误删。"""
        root = self.root / "p0_2_strict"
        root.mkdir()
        gstore = rapid_group_store.GroupStore(_js(root), logging.getLogger(LOG))
        gstore.save_saved_entry(GID, PID1, {"saved_revision": 1, "saved_sha1s": ["a" * 40], "skipped_sha1s": []})
        gstore.save_saved_entry(GID, PID2, {"saved_revision": 1, "saved_sha1s": ["b" * 40], "skipped_sha1s": []})
        saved_dir = root / "groups" / GID / "saved"
        raw = gstore.store.read(rapid_group_store.SAVED_FILE, {})
        sc1 = saved_dir / raw[f"{GID}:{PID1}"]["sidecar_file"]
        sc2 = saved_dir / raw[f"{GID}:{PID2}"]["sidecar_file"]
        same_prefix_backup = saved_dir / f"{PID1}.backup.json"
        same_prefix_backup.write_text('{"manual":"backup"}', encoding="utf-8")
        saved_file = root / rapid_group_store.SAVED_FILE

        # 1. 非法键 {"malformed-key": {}} / 空值 / 非法 sidecar_file → 全部视为不可信，不删任何旁路
        for bad_doc in (
            {"malformed-key": {}},
            {f"{GID}:{PID1}": {}},
            {f"{GID}:{PID1}": {"saved_revision": 1, "sha1s_external": True, "sidecar_file": "../escape.json"}},
            {f"{GID}:{PID1}": {"saved_revision": 1, "sha1s_external": True, "sidecar_digest": "short"}},
        ):
            saved_file.write_text(json.dumps(bad_doc), encoding="utf-8")
            fresh = rapid_group_store.GroupStore(_js(root), logging.getLogger(LOG))
            self.assertEqual(fresh.migrate_saved_if_needed(), 0)
            self.assertTrue(sc1.exists() and sc2.exists() and same_prefix_backup.exists())

        # 2. 存在 .corrupt-* 隔离文件且用户已重建非空主表（仅含 PID1）→ 绝不清理原 PID2 的历史旁路
        corrupt_bak = root / f"{rapid_group_store.SAVED_FILE}.corrupt-20270101-120000"
        corrupt_bak.write_text("{broken", encoding="utf-8")
        saved_file.write_text(json.dumps({f"{GID}:{PID1}": raw[f"{GID}:{PID1}"]}), encoding="utf-8")
        fresh2 = rapid_group_store.GroupStore(_js(root), logging.getLogger(LOG))
        fresh2.migrate_saved_if_needed()
        self.assertTrue(sc1.exists() and sc2.exists() and same_prefix_backup.exists())

        # 3. 人工清掉 .corrupt-* 后执行迁移、单帖保存、单帖删除、整群删除 → {PID1}.backup.json 全程保留
        corrupt_bak.unlink()
        fresh3 = rapid_group_store.GroupStore(_js(root), logging.getLogger(LOG))
        fresh3.save_saved_entry(GID, PID1, {"saved_revision": 2, "saved_sha1s": ["a" * 40, "c" * 40], "skipped_sha1s": []})
        self.assertTrue(same_prefix_backup.exists())
        fresh3.delete_saved_entry(GID, PID1)
        self.assertTrue(same_prefix_backup.exists())
        fresh3.save_saved_entry(GID, PID1, {"saved_revision": 2, "saved_sha1s": ["a" * 40]})
        fresh3.delete_saved_group(GID)
        self.assertTrue(same_prefix_backup.exists())

    async def test_p1_1_delete_async_distinguishes_own_commit_failure_from_unrelated_task_error(self):
        """P1-1：delete_async 在无关任务写盘失败时仍成功落盘，但在自身文件删除失败或索引写盘失败时必须报错。"""
        root = self.root / "p1_1_del"
        root.mkdir()
        store = _js(root)
        ctx = self._fake_ctx()
        svc = rapid_receive.ReceiveService(ctx, store, None, lambda: {}, logging.getLogger(LOG))
        svc._worker_task = asyncio.create_task(asyncio.sleep(3600))
        svc._saver_task = asyncio.create_task(svc._saver())
        try:
            ta = await svc.create_task(text=f"115://a.mkv|100|{'a'*40}", password="", drive_id=2, parent_id="0")
            tb = await svc.create_task(text=f"115://b.mkv|100|{'b'*40}", password="", drive_id=2, parent_id="0")
            tc = await svc.create_task(text=f"115://c.mkv|100|{'c'*40}", password="", drive_id=2, parent_id="0")
            td = await svc.create_task(text=f"115://d.mkv|100|{'d'*40}", password="", drive_id=2, parent_id="0")
            for t in (ta, tb, tc, td):
                svc.tasks[t["id"]]["status"] = "done"

            # 1. 无关任务 A 明细写失败，但 B 删文件与写索引均成功 → delete_async(B) 应成功
            svc._touch(svc.tasks[ta["id"]], now=False, full=True)
            orig_write = store.write

            def fail_only_a(rel, payload):
                if rel == svc._detail_rel(ta["id"]):
                    raise OSError("A detail write fail")
                return orig_write(rel, payload)

            with mock.patch.object(store, "write", side_effect=fail_only_a):
                await svc.delete_async(tb["id"])
            # P2-1：确认落盘后墓碑即时释放，_deleted 不随历史删除无限增长
            self.assertNotIn(tb["id"], svc._deleted)

            # 2. C 的文件删除自身失败 → delete_async(C) 必须抛 UserError(500)
            orig_del = store.delete

            def fail_c_delete(rel):
                if rel == svc._detail_rel(tc["id"]):
                    raise OSError("C detail unlink fail")
                return orig_del(rel)

            with mock.patch.object(store, "delete", side_effect=fail_c_delete):
                with self.assertRaises(UserError) as cm:
                    await svc.delete_async(tc["id"])
                self.assertEqual(cm.exception.status, 500)

            # 3. 索引写盘失败 → delete_async(D) 必须抛 UserError(500)
            def fail_index(rel, payload):
                if rel == rapid_receive.INDEX_FILE:
                    raise OSError("index write fail")
                return orig_write(rel, payload)

            with mock.patch.object(store, "write", side_effect=fail_index):
                with self.assertRaises(UserError) as cm2:
                    await svc.delete_async(td["id"])
                self.assertEqual(cm2.exception.status, 500)
            self.assertIn(td["id"], svc._deleted)
        finally:
            svc._worker_task.cancel()
            await asyncio.gather(svc._worker_task, return_exceptions=True)
            svc._worker_task = None
            svc._saver_stop.set()
            svc._saver_wake.set()
            await asyncio.gather(svc._saver_task, return_exceptions=True)
            svc._saver_task = None

    async def test_p1_2_cancelled_follow_disk_failure_retains_pending_and_replays(self):
        """P1-2：取消自动追更任务持久化 cancelled_follow_revision 写盘失败时必须保留 group_commit_pending，
        磁盘恢复重放后落盘，即使删除历史任务后也不再重拉已取消版本。"""
        root = self.root / "p1_2_cancel"
        root.mkdir()
        store = _js(root)
        ctx = self._fake_ctx()
        gsvc = rapid_groups.GroupService(ctx, store, None, lambda: {}, logging.getLogger(LOG), self._make_hub())
        gsvc.groups[GID] = {
            "group_id": GID, "relay": RELAY, "member_id": "Memb3rMid567", "member_secret": "sec",
            "key_b64u": "EBESExQVFhcYGRobHB0eHw", "role": "member", "status": "active",
            "auto_seed": False, "identity_epoch": 0, "identity_id": "ident-c1",
        }
        gsvc._started = True
        svc = rapid_receive.ReceiveService(ctx, store, None, lambda: {}, logging.getLogger(LOG))
        svc.groups = gsvc
        gsvc.receiver = svc
        svc._saver_task = asyncio.create_task(svc._saver())
        try:
            ft_id = "t_follow_r2"
            svc.tasks[ft_id] = {
                "id": ft_id, "kind": "group", "auto_follow": True, "status": "queued", "total": 1,
                "created_at": 1, "counts": {k: (1 if k == "pending" else 0) for k in rapid_receive.COUNT_KEYS},
                "source": {"kind": "group", "group_id": GID, "post_id": PID1, "revision": 2,
                           "identity_epoch": 0, "identity_id": "ident-c1"},
            }
            svc._items[ft_id] = {"items": [{"id": "2", "path": "b.mkv", "size": 100, "sha1": "b" * 40,
                                            "status": "pending", "message": "", "file_id": ""}], "empty_dirs": []}
            gsvc.gstore.save_saved_entry(GID, PID1, {
                "saved_revision": 1, "saved_sha1s": ["a" * 40], "auto_follow": True,
                "drive_id": 7, "parent_id": "0", "target_label": "/",
                "follow_task_id": ft_id, "follow_revision": 2, "pending_revision": 2,
            })
            with mock.patch.object(gsvc.gstore, "save_saved_entry", side_effect=OSError("disk readonly")):
                await svc.cancel(ft_id)
            self.assertEqual(svc.tasks[ft_id]["status"], "cancelled")
            self.assertTrue(svc.tasks[ft_id].get("group_commit_pending"))
            self.assertNotIn(ft_id, svc._cancel_notified)

            # 磁盘恢复后重放：写入 cancelled_follow_revision=2 并清除 pending_revision 与 group_commit_pending
            self.assertEqual(svc.replay_pending_group_commits(), 1)
            self.assertFalse(svc.tasks[ft_id].get("group_commit_pending"))
            ent = gsvc.gstore.load_saved_entry(GID, PID1, include_sha1s=False)
            self.assertEqual(ent.get("cancelled_follow_revision"), 2)
            self.assertNotIn("pending_revision", ent)

            # 即使历史任务被删掉，recover_pending_follows 也不得再拉起 r2
            await svc.delete_async(ft_id)
            gsvc.load_manifest = mock.AsyncMock()
            await gsvc.sync.recover_pending_follows()
            gsvc.load_manifest.assert_not_called()
        finally:
            await gsvc.close()
            await svc.close()

    async def test_p1_3_corrupt_sidecar_blocks_incremental_and_remote_save(self):
        """P1-3：损坏台账旁路必须阻断 save_incremental 与 remote_save，不得退化为全选覆盖跳过名单。"""
        root = self.root / "p1_3_corrupt"
        root.mkdir()
        store = _js(root)
        ctx = self._fake_ctx()
        gsvc = rapid_groups.GroupService(ctx, store, None, lambda: {}, logging.getLogger(LOG), self._make_hub())
        gsvc.groups[GID] = {
            "group_id": GID, "relay": RELAY, "member_id": "Memb3rMid567", "member_secret": "sec",
            "key_b64u": "EBESExQVFhcYGRobHB0eHw", "role": "member", "status": "active",
            "auto_seed": False, "identity_epoch": 0, "identity_id": "ident-p13",
            "remote_save_enabled": True, "default_drive_id": 7, "default_parent_id": "0", "default_target_label": "/",
        }
        gsvc._started = True
        sha_a, sha_b = "a" * 40, "b" * 40
        gsvc.cache(GID)["posts"][PID1] = {"post_id": PID1, "revision": 2, "card": {"title": "剧", "file_count": 2}}
        gsvc.load_manifest = mock.AsyncMock(return_value=(
            {"post_id": PID1, "revision": 2, "card": {"title": "剧"}},
            {"title": "剧", "items": [
                {"id": "1", "path": "a.mkv", "size": 100, "sha1": sha_a},
                {"id": "2", "path": "b.mkv", "size": 100, "sha1": sha_b},
            ], "empty_dirs": []},
        ))
        create_mock = mock.AsyncMock()
        gsvc.receiver = types.SimpleNamespace(tasks={}, create_group_task=create_mock)
        gsvc.gstore.save_saved_entry(GID, PID1, {
            "saved_revision": 1, "saved_sha1s": [sha_a], "skipped_sha1s": [sha_b],
            "drive_id": 7, "parent_id": "0", "target_label": "/", "auto_follow": True,
        })
        raw = gsvc.gstore.load_saved_summaries()[f"{GID}:{PID1}"]
        (root / "groups" / GID / "saved" / raw["sidecar_file"]).write_text('{"saved_sha1s":[]}', encoding="utf-8")

        # 1. save_incremental 拒绝 409
        with self.assertRaises(UserError) as cm:
            await gsvc.ledger.save_incremental(GID, PID1)
        self.assertEqual(cm.exception.status, 409)
        create_mock.assert_not_called()

        # 2. remote_save 返回 error 且不建任务、不覆盖台账
        code, msg = await gsvc.ledger.remote_save(GID, PID1, {})
        self.assertEqual(code, "error")
        self.assertIn("损坏", msg)
        create_mock.assert_not_called()
        await gsvc.close()

    async def test_p1_4_ack_queued_resend_failure_requeues_and_actual_sent_frames_count(self):
        """P1-4 / P2-2：ACK 触发的 _flush_queued_group_posts 发送失败自动回填 _to_register；
        整帧被取消跳过时 group_register 维持已处理帧数契约（返回 1），实际发送帧数 _last_sent_frames 为 0；
        注册路径被取消同样回填 _to_register。"""
        root = self.root / "p1_4_ack"
        root.mkdir()
        gstore = rapid_group_store.GroupStore(_js(root), logging.getLogger(LOG))
        hub = rapid_provider.ProviderHub(lambda: None, lambda: {}, mock.AsyncMock(), lambda *a: None, logging.getLogger(LOG))
        conn = rapid_provider.RelayConnection(RELAY, lambda: None, lambda: [], mock.AsyncMock(), lambda *a: None, logging.getLogger(LOG))
        conn.connected = True
        conn.group_accepted[GID] = {"group_id": GID}
        hub.connections[RELAY] = conn

        sent_frames = []
        fail_next = [False]
        gate_reg = [None]

        class _WS:
            closed = False

            async def send_str(self, raw):
                if gate_reg[0] is not None:
                    ev, hold = gate_reg[0]
                    ev.set()
                    await hold.wait()
                if fail_next[0]:
                    raise ConnectionError("ack resend broken")
                sent_frames.append(json.loads(raw))

        conn._ws = _WS()
        svc = types.SimpleNamespace(
            gstore=gstore,
            groups={GID: {"group_id": GID, "relay": RELAY, "status": "active"}},
            hub=hub,
            log=logging.getLogger(LOG),
            add_alert=lambda *a, **kw: None,
        )
        mgr = rapid_group_seed.SeedManager(svc)
        svc.seed = mgr
        conn._groups = svc

        # 1. r1 在途，r2 入 _queued_group_posts；收到 r1 ACK 后补发 r2 失败 → 立即回填 mgr._to_register
        mgr.upsert(GID, PID1, 1, 1, {"1": {"drive_id": 1, "pickcode": "p1", "size": 10, "sha1": "a" * 40, "path": "a"}})
        n1 = await conn.group_register([(GID, [{"post_id": PID1, "revision": 1, "items": "all"}])])
        self.assertEqual(n1, 1)
        mgr.upsert(GID, PID1, 2, 1, {"1": {"drive_id": 1, "pickcode": "p1", "size": 10, "sha1": "a" * 40, "path": "a"}})
        mgr._to_register.clear()
        await conn.group_register([(GID, [{"post_id": PID1, "revision": 2, "items": "all"}])])
        self.assertIn((GID, PID1), conn._queued_group_posts)

        fail_next[0] = True
        conn._dispatch(json.dumps({"type": "group_register_ack", "accepted": [{"group_id": GID, "post_id": PID1}], "rejected": []}))
        if conn._handlers:
            await asyncio.gather(*list(conn._handlers), return_exceptions=True)
        self.assertIn((GID, PID1), mgr._to_register)

        # 网络恢复，即使没有新事件，下次 flush() 直接补发 r2 成功
        fail_next[0] = False
        await mgr.flush()
        self.assertEqual(mgr._to_register, set())
        self.assertEqual(sent_frames[-1]["groups"][0]["posts"][0]["revision"], 2)

        # 2. 整帧在发送前被取消：已处理帧数为 1，但实际发送帧数 _last_sent_frames 为 0 且未发任何 WS 帧
        conn._pending_group_posts.clear()
        before_cnt = len(sent_frames)
        orig_take = conn._bucket.take
        in_bucket = asyncio.Event()
        resume_bucket = asyncio.Event()

        async def paused_take():
            in_bucket.set()
            await resume_bucket.wait()
            return await orig_take()

        with mock.patch.object(conn._bucket, "take", side_effect=paused_take):
            t_reg = asyncio.create_task(conn.group_register([(GID, [{"post_id": PID2, "revision": 1, "items": "all"}])]))
            await asyncio.wait_for(in_bucket.wait(), 2)
            conn._reserved_group_posts.pop((GID, PID2), None)
            resume_bucket.set()
            processed_frames = await t_reg
        self.assertEqual(processed_frames, 1)
        self.assertEqual(conn._last_sent_frames, 0)
        self.assertEqual(len(sent_frames), before_cnt)

        # 3. 明确走 group_register 注册路径被 CancelledError 取消：未发出的项回填 _to_register
        conn._pending_group_posts.clear()
        mgr.upsert(GID, PID2, 1, 1, {"1": {"drive_id": 1, "pickcode": "p2", "size": 10, "sha1": "b" * 40, "path": "b"}})
        ev, hold = asyncio.Event(), asyncio.Event()
        gate_reg[0] = (ev, hold)
        t_fl = asyncio.create_task(mgr.flush())
        await asyncio.wait_for(ev.wait(), 2)
        t_fl.cancel()
        with self.assertRaises(asyncio.CancelledError):
            await t_fl
        self.assertIn((GID, PID2), mgr._to_register)

    async def test_p1_5_same_revision_save_after_manifest_ttl_invalidates_stale_exact_count(self):
        """P1-5：manifest TTL 过期后，同 revision 再次保存新增文件无法重证精确交集时，必须使旧 exact_saved_count 失效。"""
        root = self.root / "p1_5_exact"
        root.mkdir()
        store = _js(root)
        gsvc = rapid_groups.GroupService(None, store, None, lambda: {}, logging.getLogger(LOG), self._make_hub())
        gsvc.groups[GID] = {
            "group_id": GID, "relay": RELAY, "member_id": "Memb3rMid567", "member_secret": "sec",
            "key_b64u": "EBESExQVFhcYGRobHB0eHw", "role": "member", "status": "active",
            "auto_seed": False, "identity_epoch": 0, "identity_id": "ident-p15",
        }
        gsvc._started = True
        shas = [f"{i:040x}" for i in range(1, 5)]
        m_r2 = {"items": [{"id": str(i + 1), "path": f"f{i}.mkv", "size": 100, "sha1": s} for i, s in enumerate(shas)], "empty_dirs": []}
        gsvc.cache(GID)["posts"][PID1] = {"post_id": PID1, "revision": 2, "card": {"title": "剧", "file_count": 4}}
        gsvc.gstore.save_post_file(GID, "manifests", PID1, {"revision": 2, "manifest": m_r2})

        # 第一次保存 1/4（manifest 在缓存内 → exact_saved_count=1, count_exact=True）
        t1 = {
            "id": "t1", "kind": "group", "status": "done",
            "target": {"drive_id": 7, "drive_name": "115", "parent_id": "0", "label": "/"},
            "source": {"kind": "group", "group_id": GID, "post_id": PID1, "revision": 2,
                       "total_items": 4, "identity_epoch": 0, "identity_id": "ident-p15"},
        }
        gsvc.record_saved(t1, [{"id": "1", "path": "f0.mkv", "size": 100, "sha1": shas[0], "status": "success"}])
        st1 = gsvc.ledger.state(GID, PID1)
        self.assertEqual((st1["saved_count"], st1["total"], st1["count_exact"]), (1, 4, True))

        # 2h 后 manifest 缓存过期被删，用户同版本再保存其余 3 个文件（非 full_selection）
        gsvc.gstore.delete_post_file(GID, "manifests", PID1)
        t2 = {
            "id": "t2", "kind": "group", "status": "done",
            "target": {"drive_id": 7, "drive_name": "115", "parent_id": "0", "label": "/"},
            "source": {"kind": "group", "group_id": GID, "post_id": PID1, "revision": 2,
                       "total_items": 4, "identity_epoch": 0, "identity_id": "ident-p15"},
        }
        gsvc.record_saved(t2, [
            {"id": str(i + 1), "path": f"f{i}.mkv", "size": 100, "sha1": shas[i], "status": "success"}
            for i in range(1, 4)
        ])
        st2 = gsvc.ledger.state(GID, PID1)
        self.assertFalse(st2["count_exact"])
        self.assertEqual(st2["saved_count"], 4)
        self.assertFalse(st2["complete"])
        await gsvc.close()

    async def test_p2_and_boundary_coverage(self):
        """P2-1/P2-2 及 §5 补充边界：100000/100001 清单边界、_view_cache 真 LRU、view_gen 同秒刷新、
        delete_saved_group 单趟 iterdir、create_group_task 取消入队、journal 相等/非法 gen、P2-2 HTTP 404 不重试 / 429 & 503 重试、
        以及 create_group_task 返回后的撤销窗口。"""
        import aiohttp

        # 1. 恰好 100000 项清单通过校验，100001 项拒绝
        valid_100k = {
            "v": 1, "title": "100k", "created_at": 1, "empty_dirs": [],
            "items": [{"id": str(i), "path": f"f{i}.bin", "size": 1, "sha1": "a" * 40} for i in range(1, 100_001)],
        }
        self.assertEqual(len(rc.validate_manifest(valid_100k)["items"]), 100_000)
        self.assertEqual(len(gc.validate_group_manifest(valid_100k)["items"]), 100_000)
        valid_100k["items"].append({"id": "100001", "path": "f100001.bin", "size": 1, "sha1": "a" * 40})
        with self.assertRaises(rc.ManifestError):
            rc.validate_manifest(valid_100k)
        with self.assertRaises(rc.ManifestError):
            gc.validate_group_manifest(valid_100k)

        # 2. _view_cache 真 LRU + view_gen 同秒变化
        root = self.root / "p2_edges"
        root.mkdir()
        store = _js(root)
        ctx = self._fake_ctx()
        svc = rapid_receive.ReceiveService(ctx, store, None, lambda: {}, logging.getLogger(LOG))
        for i in range(rapid_receive.VIEW_CACHE_MAX + 1):
            tid = f"t_lru_{i}"
            svc.tasks[tid] = {
                "id": tid, "kind": "legacy", "status": "done", "total": 1, "created_at": i, "updated_at": 1000,
                "counts": {k: (1 if k == "failed" else 0) for k in rapid_receive.COUNT_KEYS},
                "target": {"drive_id": 2, "drive_name": "115", "parent_id": "0", "label": "/"},
            }
            svc._items[tid] = {"items": [{"id": "1", "path": f"x{i}.bin", "size": 1, "sha1": "a" * 40,
                                          "status": "failed", "message": "err1", "file_id": ""}], "empty_dirs": []}
            svc._dirty_gen[tid] = 1
        # 填满 0..MAX-1，命中 0（提升为最新），再插入 MAX → 应淘汰 1，保留 0
        for i in range(rapid_receive.VIEW_CACHE_MAX):
            svc.public_task(svc.tasks[f"t_lru_{i}"], include_items=True, exclude_status="success", items_limit=10)
        svc.public_task(svc.tasks["t_lru_0"], include_items=True, exclude_status="success", items_limit=10)
        svc.public_task(svc.tasks[f"t_lru_{rapid_receive.VIEW_CACHE_MAX}"], include_items=True, exclude_status="success", items_limit=10)
        cached_tids = [k[0] for k in svc._view_cache]
        self.assertIn("t_lru_0", cached_tids)
        self.assertNotIn("t_lru_1", cached_tids)

        # 同秒相同 counts 重试 → view_gen 必须变化，供前端刷新明细
        with mock.patch("rapid_receive.time.time", return_value=1700000000.0):
            v1 = svc.public_task(svc.tasks["t_lru_0"], include_items=False)["view_gen"]
            svc._touch(svc.tasks["t_lru_0"], now=False, full=False)
            v2 = svc.public_task(svc.tasks["t_lru_0"], include_items=False)["view_gen"]
        self.assertGreater(v2, v1)

        # 3. P2-1：delete_saved_group 大群仅做单趟 iterdir（1 次而不是 20 次）
        gstore = rapid_group_store.GroupStore(_js(self.root / "p2_batch_del"), logging.getLogger(LOG))
        (self.root / "p2_batch_del").mkdir()
        for i in range(20):
            pid = f"P0stBatch{i:03d}"
            gstore.save_saved_entry(GID, pid, {"saved_revision": 1, "saved_sha1s": [f"{i+1:040x}"]})
        iterdir_calls = [0]
        orig_iterdir = Path.iterdir

        def counting_iterdir(p_self):
            if p_self.name == rapid_group_store.SAVED_KIND:
                iterdir_calls[0] += 1
            return orig_iterdir(p_self)

        with mock.patch.object(Path, "iterdir", counting_iterdir):
            removed = gstore.delete_saved_group(GID)
        self.assertEqual(removed, 20)
        self.assertEqual(iterdir_calls[0], 1)

        # 4. P1-R3 补充：journal 相等 gen == commit_gen 及非法 gen（None / "bad"）均必须跳过
        root_j = self.root / "p1_r3_eq"
        root_j.mkdir()
        store_j = _js(root_j)
        tid_j = "t_eq_gen"
        store_j.write(f"{rapid_receive.TASK_DIR}/{tid_j}.json", {
            "commit_gen": 20,
            "items": [
                {"id": "1", "path": "a.mkv", "size": 100, "sha1": "a" * 40, "status": "pending", "message": "", "file_id": ""},
                {"id": "2", "path": "b.mkv", "size": 100, "sha1": "b" * 40, "status": "pending", "message": "", "file_id": ""},
                {"id": "3", "path": "c.mkv", "size": 100, "sha1": "c" * 40, "status": "pending", "message": "", "file_id": ""},
            ],
            "empty_dirs": [],
        })
        store_j.append_bytes(
            f"{rapid_receive.TASK_DIR}/{tid_j}.journal.jsonl",
            (
                json.dumps({"idx": 0, "id": "1", "status": "failed", "gen": 20}) + "\n"
                + json.dumps({"idx": 1, "id": "2", "status": "failed", "gen": "bad"}) + "\n"
                + json.dumps({"idx": 2, "id": "3", "status": "failed"}) + "\n"
            ).encode("utf-8"),
        )
        store_j.write(rapid_receive.INDEX_FILE, {"tasks": [{
            "id": tid_j, "kind": "legacy", "status": "interrupted", "total": 3, "total_size": 300,
            "created_at": 1, "updated_at": 1, "persist_gen": 20,
            "counts": {k: (3 if k == "pending" else 0) for k in rapid_receive.COUNT_KEYS},
            "target": {"drive_id": 2, "drive_name": "115", "parent_id": "0", "label": "/"},
        }]})
        svc_j = rapid_receive.ReceiveService(ctx, store_j, None, lambda: {}, logging.getLogger(LOG))
        await svc_j.start()
        try:
            self.assertTrue(all(it["status"] == "pending" for it in svc_j._items_of(tid_j)["items"]))
        finally:
            await svc_j.close()

        # 5. P2-2：_Engine.listing() 对 HTTP 404 不重试（1 次），对 HTTP 429 & 503 重试 2 次耗尽后缓存（3 次）
        req_info = mock.MagicMock()
        for status, expected_calls in ((404, 1), (429, 3), (503, 3)):
            calls_http = []

            async def err_list(dir_id, _st=status, _c=calls_http):
                _c.append(dir_id)
                raise aiohttp.ClientResponseError(req_info, (), status=_st, message=f"HTTP {_st}")

            its = [{"id": str(i + 1), "path": f"h{i}.bin", "size": 10, "sha1": f"{i + 1:040x}",
                    "preid": "", "status": "pending", "message": "", "file_id": ""} for i in range(4)]
            tk = {"id": f"t_http_{status}", "target": {"drive_id": 2, "parent_id": "0"}, "total": 4,
                  "counts": {k: (4 if k == "pending" else 0) for k in rapid_receive.COUNT_KEYS},
                  "current": [], "warnings": []}
            eng = rapid_receive._Engine(svc, tk, {"items": its, "empty_dirs": []}, mock.AsyncMock(), mock.AsyncMock(), err_list, None)
            with mock.patch("rapid_receive.asyncio.sleep", new=mock.AsyncMock()):
                await eng.run()
            self.assertEqual(len(calls_http), expected_calls, f"status={status}")
            self.assertTrue(all(it["status"] == "failed" for it in its))

        # 6. P1-R1 补充 create_group_task 取消入队 + P0-R5 create_group_task 返回后撤销窗口
        root_g = self.root / "p1_r1_group_and_r5_post"
        root_g.mkdir()
        store_g = _js(root_g)
        gsvc = rapid_groups.GroupService(ctx, store_g, None, lambda: {}, logging.getLogger(LOG), self._make_hub())
        gsvc.groups[GID] = {
            "group_id": GID, "relay": RELAY, "member_id": "Memb3rMid567", "member_secret": "sec",
            "key_b64u": "EBESExQVFhcYGRobHB0eHw", "role": "member", "status": "active",
            "auto_seed": False, "identity_epoch": 0, "identity_id": "ident-g1",
        }
        gsvc._started = True
        svc_g = rapid_receive.ReceiveService(ctx, store_g, None, lambda: {}, logging.getLogger(LOG))
        svc_g.groups = gsvc
        gsvc.receiver = svc_g
        svc_g._saver_task = asyncio.create_task(svc_g._saver())
        try:
            info1 = {"post_id": PID1, "revision": 1, "card": {"title": "剧"}}
            m1 = {"items": [{"id": "1", "path": "a.mkv", "size": 100, "sha1": "a" * 40, "preid": ""}], "empty_dirs": []}
            entered = asyncio.Event()
            never = asyncio.Event()

            async def hang_commit(task, *, full=True):
                entered.set()
                await never.wait()

            with mock.patch.object(svc_g, "_commit_task", side_effect=hang_commit):
                tcg = asyncio.create_task(svc_g.create_group_task(
                    group_id=GID, post_id=PID1, drive_id=7, parent_id="0", target_label="/", preloaded=(info1, m1),
                ))
                await asyncio.wait_for(entered.wait(), 2)
                tcg.cancel()
                with self.assertRaises(asyncio.CancelledError):
                    await tcg
            self.assertEqual(len(svc_g.tasks), 1)
            gtid = next(iter(svc_g.tasks))
            self.assertIn(gtid, svc_g._enqueued)
            self.assertEqual(svc_g._queue.get_nowait(), gtid)
            svc_g._enqueued.discard(gtid)
            svc_g.tasks[gtid]["status"] = "done"

            # P0-R5 补充：create_group_task 执行期间目标目录/跳过代次变更 → 返回后立刻撤销并登记 pending_revision
            gsvc.gstore.save_saved_entry(GID, PID2, {
                "saved_revision": 1, "saved_sha1s": ["a" * 40], "skipped_sha1s": [], "skipped_gen": 1,
                "drive_id": 7, "parent_id": "0", "target_label": "/Old", "auto_follow": True,
            })
            info2 = {"post_id": PID2, "revision": 2, "card": {"title": "剧2"}}
            m2 = {"items": [
                {"id": "1", "path": "a.mkv", "size": 100, "sha1": "a" * 40, "preid": ""},
                {"id": "2", "path": "b.mkv", "size": 100, "sha1": "b" * 40, "preid": ""},
            ], "empty_dirs": []}
            gsvc.cache(GID)["posts"][PID2] = {"post_id": PID2, "revision": 2, "card": {"title": "剧2", "file_count": 2}}
            gsvc.load_manifest = mock.AsyncMock(return_value=(info2, m2))
            orig_cgt = svc_g.create_group_task

            async def mutating_cgt(**kw):
                res = await orig_cgt(**kw)
                gsvc.gstore.save_saved_entry(GID, PID2, {
                    "saved_revision": 1, "saved_sha1s": ["a" * 40], "skipped_sha1s": ["b" * 40], "skipped_gen": 2,
                    "drive_id": 9, "parent_id": "99", "target_label": "/New", "auto_follow": True,
                })
                return res

            with mock.patch.object(svc_g, "create_group_task", side_effect=mutating_cgt):
                follow_res = await gsvc.sync._follow(GID, PID2)
            self.assertIsNone(follow_res)
            follow_after = [t for t in svc_g.tasks.values() if t.get("auto_follow")]
            self.assertEqual(len(follow_after), 1)
            self.assertEqual(follow_after[0]["status"], "cancelled")
            self.assertEqual(gsvc.gstore.load_saved_entry(GID, PID2, include_sha1s=False).get("pending_revision"), 2)
        finally:
            await gsvc.close()
            await svc_g.close()

    def test_r4_p0_1_mismatched_pointer_digest_and_partial_fields_preserve_sidecars(self):
        """R4-P0-1：版本化文件名与完整摘要不一致、新格式缺单字段、非十六进制摘要或引用悬空时，启动迁移绝不误删正确旁路。"""
        root = self.root / "r4_p0_1"
        root.mkdir()
        gstore = rapid_group_store.GroupStore(_js(root), logging.getLogger(LOG))
        gstore.save_saved_entry(GID, PID1, {"saved_revision": 1, "saved_sha1s": ["a" * 40], "skipped_sha1s": ["b" * 40]})
        saved_dir = root / "groups" / GID / "saved"
        raw = gstore.store.read(rapid_group_store.SAVED_FILE, {})
        orig_entry = dict(raw[f"{GID}:{PID1}"])
        real_sidecar = saved_dir / orig_entry["sidecar_file"]
        real_digest = orig_entry["sidecar_digest"]
        self.assertTrue(real_sidecar.exists())
        saved_file = root / rapid_group_store.SAVED_FILE

        # 构造与真实摘要仅 1 位十六进制不同的合法格式文件名
        flipped = ("0" if real_digest[0] != "0" else "1") + real_digest[1:16]
        mismatched_file = f"{PID1}.{flipped}.json"
        other_valid_digest = ("0" if real_digest[0] != "0" else "1") + real_digest[1:]

        cases = [
            ("file_digest_mismatch", {**orig_entry, "sidecar_file": mismatched_file}),
            ("missing_sidecar_file", {k: v for k, v in orig_entry.items() if k != "sidecar_file"}),
            ("missing_sidecar_digest", {k: v for k, v in orig_entry.items() if k != "sidecar_digest"}),
            ("non_hex_digest", {**orig_entry, "sidecar_digest": "g" * 64, "sidecar_file": f"{PID1}.{'0' * 16}.json"}),
            # 文件名与摘要语法一致但磁盘悬空：必须保留磁盘上现有的正确历史旁路
            ("dangling_pointer", {**orig_entry, "sidecar_digest": other_valid_digest, "sidecar_file": f"{PID1}.{other_valid_digest[:16]}.json"}),
            # R5-P0-1：sha1s_external 缺失、变为 False 或非布尔值，但仍带旁路指针或外置计数 → 绝不误删正确旁路
            ("missing_external_flag", {k: v for k, v in orig_entry.items() if k != "sha1s_external"}),
            ("false_external_flag", {**orig_entry, "sha1s_external": False}),
            ("missing_flag_and_pointers_with_count", {"saved_revision": 1, "saved_count": 1}),
        ]
        for label, mutated in cases:
            with self.subTest(case=label):
                saved_file.write_text(json.dumps({f"{GID}:{PID1}": mutated}), encoding="utf-8")
                fresh = rapid_group_store.GroupStore(_js(root), logging.getLogger(LOG))
                fresh.migrate_saved_if_needed()
                self.assertTrue(real_sidecar.exists(), f"{label} unexpectedly deleted real sidecar")

    async def test_r4_p1_1_deleting_pending_cancelled_follow_rejected_while_ledger_unwritable(self):
        """R4-P1-1：取消追更落账持续失败期间直接删除该历史任务必须报错拒绝（409），恢复后删除自动落账且不再重拉。"""
        root = self.root / "r4_p1_1"
        root.mkdir()
        store = _js(root)
        ctx = self._fake_ctx()
        gsvc = rapid_groups.GroupService(ctx, store, None, lambda: {}, logging.getLogger(LOG), self._make_hub())
        gsvc.groups[GID] = {
            "group_id": GID, "relay": RELAY, "member_id": "Memb3rMid567", "member_secret": "sec",
            "key_b64u": "EBESExQVFhcYGRobHB0eHw", "role": "member", "status": "active",
            "auto_seed": False, "identity_epoch": 0, "identity_id": "ident-r4p11",
        }
        gsvc._started = True
        svc = rapid_receive.ReceiveService(ctx, store, None, lambda: {}, logging.getLogger(LOG))
        svc.groups = gsvc
        gsvc.receiver = svc
        svc._saver_task = asyncio.create_task(svc._saver())
        try:
            ft_id = "t_cancel_del_guard"
            svc.tasks[ft_id] = {
                "id": ft_id, "kind": "group", "auto_follow": True, "status": "queued", "total": 1,
                "created_at": 1, "counts": {k: (1 if k == "pending" else 0) for k in rapid_receive.COUNT_KEYS},
                "source": {"kind": "group", "group_id": GID, "post_id": PID1, "revision": 2,
                           "identity_epoch": 0, "identity_id": "ident-r4p11"},
            }
            svc._items[ft_id] = {"items": [{"id": "2", "path": "b.mkv", "size": 100, "sha1": "b" * 40,
                                            "status": "pending", "message": "", "file_id": ""}], "empty_dirs": []}
            gsvc.gstore.save_saved_entry(GID, PID1, {
                "saved_revision": 1, "saved_sha1s": ["a" * 40], "auto_follow": True,
                "drive_id": 7, "parent_id": "0", "target_label": "/",
                "follow_task_id": ft_id, "follow_revision": 2, "pending_revision": 2,
            })
            # 台账持续不可写：取消后保留 pending，且直接删除任务必须被 409 拒绝
            with mock.patch.object(gsvc.gstore, "save_saved_entry", side_effect=OSError("ledger unwritable")):
                await svc.cancel(ft_id)
                self.assertTrue(svc.tasks[ft_id].get("group_commit_pending"))
                with self.assertRaises(UserError) as cm:
                    await svc.delete_async(ft_id)
                self.assertEqual(cm.exception.status, 409)
                self.assertIn(ft_id, svc.tasks)
                self.assertTrue(svc.tasks[ft_id].get("group_commit_pending"))

            # 磁盘恢复后删除：自动先落账 cancelled_follow_revision=2 再删任务，随后 recover 不再重拉 r2
            await svc.delete_async(ft_id)
            self.assertNotIn(ft_id, svc.tasks)
            self.assertEqual(svc._deleted, set())
            ent = gsvc.gstore.load_saved_entry(GID, PID1, include_sha1s=False)
            self.assertEqual(ent.get("cancelled_follow_revision"), 2)
            gsvc.load_manifest = mock.AsyncMock()
            await gsvc.sync.recover_pending_follows()
            gsvc.load_manifest.assert_not_called()
        finally:
            await gsvc.close()
            await svc.close()

    async def test_r4_p1_2_explicit_reenable_auto_follow_wins_over_late_cancelled_replay(self):
        """R4-P1-2：取消落账失败后用户先关闭再显式重开追更，随后旧取消任务重放不得覆写取消拦截并必须触发补追 r2。"""
        root = self.root / "r4_p1_2"
        root.mkdir()
        store = _js(root)
        ctx = self._fake_ctx()
        gsvc = rapid_groups.GroupService(ctx, store, None, lambda: {}, logging.getLogger(LOG), self._make_hub())
        gsvc.groups[GID] = {
            "group_id": GID, "relay": RELAY, "member_id": "Memb3rMid567", "member_secret": "sec",
            "key_b64u": "EBESExQVFhcYGRobHB0eHw", "role": "member", "status": "active",
            "auto_seed": False, "identity_epoch": 0, "identity_id": "ident-r4p12",
        }
        gsvc._started = True
        svc = rapid_receive.ReceiveService(ctx, store, None, lambda: {}, logging.getLogger(LOG))
        svc.groups = gsvc
        gsvc.receiver = svc
        sha_a, sha_b = "a" * 40, "b" * 40
        gsvc.cache(GID)["posts"][PID1] = {"post_id": PID1, "revision": 2, "card": {"title": "剧", "file_count": 2}}
        gsvc.load_manifest = mock.AsyncMock(return_value=(
            {"post_id": PID1, "revision": 2, "card": {"title": "剧"}},
            {"items": [
                {"id": "1", "path": "a.mkv", "size": 100, "sha1": sha_a, "preid": ""},
                {"id": "2", "path": "b.mkv", "size": 100, "sha1": sha_b, "preid": ""},
            ], "empty_dirs": []},
        ))
        await svc.start()
        try:
            ft_id = "t_old_cancel_r2"
            svc.tasks[ft_id] = {
                "id": ft_id, "kind": "group", "auto_follow": True, "status": "queued", "total": 1,
                "created_at": 1, "counts": {k: (1 if k == "pending" else 0) for k in rapid_receive.COUNT_KEYS},
                "source": {"kind": "group", "group_id": GID, "post_id": PID1, "revision": 2,
                           "identity_epoch": 0, "identity_id": "ident-r4p12"},
            }
            svc._items[ft_id] = {"items": [{"id": "2", "path": "b.mkv", "size": 100, "sha1": sha_b,
                                            "status": "pending", "message": "", "file_id": ""}], "empty_dirs": []}
            gsvc.gstore.save_saved_entry(GID, PID1, {
                "saved_revision": 1, "saved_sha1s": [sha_a], "auto_follow": True,
                "drive_id": 7, "parent_id": "0", "target_label": "/",
                "follow_task_id": ft_id, "follow_revision": 2, "pending_revision": 2,
            })

            # 1. 取消 r2 时台账写失败，任务保留 pending
            with mock.patch.object(gsvc.gstore, "save_saved_entry", side_effect=OSError("temp fail")):
                await svc.cancel(ft_id)
            self.assertTrue(svc.tasks[ft_id].get("group_commit_pending"))

            # 2. 写盘恢复后，用户显式关闭再重新开启追更（设置 ignore_cancelled_task=ft_id）
            gsvc.sync.set_auto_follow(GID, PID1, False)
            gsvc.sync.set_auto_follow(GID, PID1, True)
            ent_mid = gsvc.gstore.load_saved_entry(GID, PID1, include_sha1s=False)
            self.assertEqual(ent_mid.get("ignore_cancelled_task"), ft_id)
            self.assertIsNone(ent_mid.get("cancelled_follow_revision"))

            # 3. 后台重放旧取消任务：不得覆写 cancelled_follow_revision，解除 pending 并触发补追 r2
            self.assertEqual(svc.replay_pending_group_commits(), 1)
            for _ in range(100):
                new_follows = [t for tid, t in svc.tasks.items() if t.get("auto_follow") and tid != ft_id]
                if new_follows:
                    break
                await asyncio.sleep(0.02)
            ent_after = gsvc.gstore.load_saved_entry(GID, PID1, include_sha1s=False)
            self.assertIsNone(ent_after.get("cancelled_follow_revision"))
            self.assertEqual(len(new_follows), 1)
            self.assertEqual(new_follows[0]["source"]["revision"], 2)
        finally:
            await gsvc.close()
            await svc.close()

    async def test_r4_p1_3_pending_replay_io_error_isolated_keeps_saver_and_close_alive(self):
        """R4-P1-3：pending 任务读取明细/跳过名单抛出 OSError 时，按任务隔离保留 pending，
        其余 pending 正常重放、_saver 协程不退出且 close() 正常完成最终压实。"""
        root = self.root / "r4_p1_3"
        root.mkdir()
        store = _js(root)
        ctx = self._fake_ctx()
        gsvc = rapid_groups.GroupService(ctx, store, None, lambda: {}, logging.getLogger(LOG), self._make_hub())
        gsvc.groups[GID] = {
            "group_id": GID, "relay": RELAY, "member_id": "Memb3rMid567", "member_secret": "sec",
            "key_b64u": "EBESExQVFhcYGRobHB0eHw", "role": "member", "status": "active",
            "auto_seed": False, "identity_epoch": 0, "identity_id": "ident-r4p13",
        }
        gsvc._started = True
        svc = rapid_receive.ReceiveService(ctx, store, None, lambda: {}, logging.getLogger(LOG))
        svc.groups = gsvc
        gsvc.receiver = svc
        sha_a, sha_b = "a" * 40, "b" * 40
        tid_bad, tid_good = "t_io_bad", "t_io_good"
        store.write(f"{rapid_receive.TASK_DIR}/{tid_bad}.json", {
            "commit_gen": 1,
            "items": [{"id": "1", "path": "a.mkv", "size": 100, "sha1": sha_a, "status": "success", "message": "", "file_id": "f1"}],
            "empty_dirs": [],
        })
        store.write(f"{rapid_receive.TASK_DIR}/{tid_good}.json", {
            "commit_gen": 1,
            "items": [{"id": "1", "path": "b.mkv", "size": 100, "sha1": sha_b, "status": "success", "message": "", "file_id": "f2"}],
            "empty_dirs": [],
        })
        store.write(rapid_receive.INDEX_FILE, {"tasks": [
            {
                "id": tid_bad, "kind": "group", "status": "done", "total": 1, "total_size": 100,
                "created_at": 1, "updated_at": 1, "persist_gen": 1, "group_commit_pending": True,
                "counts": {k: (1 if k == "success" else 0) for k in rapid_receive.COUNT_KEYS},
                "target": {"drive_id": 7, "drive_name": "115", "parent_id": "0", "label": "/"},
                "source": {"kind": "group", "group_id": GID, "post_id": PID1, "revision": 1,
                           "total_items": 1, "identity_epoch": 0, "identity_id": "ident-r4p13"},
            },
            {
                "id": tid_good, "kind": "group", "status": "done", "total": 1, "total_size": 100,
                "created_at": 2, "updated_at": 2, "persist_gen": 1, "group_commit_pending": True,
                "counts": {k: (1 if k == "success" else 0) for k in rapid_receive.COUNT_KEYS},
                "target": {"drive_id": 7, "drive_name": "115", "parent_id": "0", "label": "/"},
                "source": {"kind": "group", "group_id": GID, "post_id": PID2, "revision": 1,
                           "total_items": 1, "identity_epoch": 0, "identity_id": "ident-r4p13"},
            },
        ]})

        orig_read = store.read

        def flaky_read(rel, default, *args, **kwargs):
            if rel == svc._detail_rel(tid_bad):
                raise PermissionError("EACCES reading bad task detail")
            return orig_read(rel, default, *args, **kwargs)

        with mock.patch.object(store, "read", side_effect=flaky_read):
            await svc.start()
            try:
                # 1. t_good 已重放成功，t_bad 保留 pending，且后台 _saver 依然存活
                self.assertTrue(svc.tasks[tid_bad].get("group_commit_pending"))
                self.assertFalse(svc.tasks[tid_good].get("group_commit_pending"))
                ent_good = gsvc.gstore.load_saved_entry(GID, PID2, include_sha1s=True)
                self.assertIsNotNone(ent_good)
                self.assertIn(sha_b, ent_good["saved_sha1s"])
                svc._saver_wake.set()
                await asyncio.sleep(0.05)
                self.assertIsNotNone(svc._saver_task)
                self.assertFalse(svc._saver_task.done())
                # 2. 仍处于读盘异常状态调用 close()：绝不抛错且正常完成最终压实落盘
                await svc.close()
            finally:
                await gsvc.close()
        # 确认 close() 已把 t_good 清除后的索引写回磁盘
        disk_idx = {t["id"]: t for t in store.read(rapid_receive.INDEX_FILE, {}).get("tasks", [])}
        self.assertTrue(disk_idx[tid_bad].get("group_commit_pending"))
        self.assertFalse(disk_idx[tid_good].get("group_commit_pending"))

    async def test_r5_p1_1_startup_read_errors_on_skipped_or_detail_head_isolated(self):
        """R5-P1-1：start() 阶段外置跳过名单读取抛出 PermissionError 或明细 read_head() 抛出 PermissionError 时，
        单任务异常隔离保留原任务与 pending，后续正常任务照常加载重放且后台协程正常启动。"""
        sha_a, sha_b, sha_c = "a" * 40, "b" * 40, "c" * 40
        for mode in ("skipped_read_error", "detail_read_head_error"):
            with self.subTest(mode=mode):
                root = self.root / f"r5_p1_1_{mode}"
                root.mkdir()
                store = _js(root)
                ctx = self._fake_ctx()
                gsvc = rapid_groups.GroupService(ctx, store, None, lambda: {}, logging.getLogger(LOG), self._make_hub())
                gsvc.groups[GID] = {
                    "group_id": GID, "relay": RELAY, "member_id": "Memb3rMid567", "member_secret": "sec",
                    "key_b64u": "EBESExQVFhcYGRobHB0eHw", "role": "member", "status": "active",
                    "auto_seed": False, "identity_epoch": 0, "identity_id": "ident-r5p11",
                }
                gsvc._started = True
                svc = rapid_receive.ReceiveService(ctx, store, None, lambda: {}, logging.getLogger(LOG))
                svc.groups = gsvc
                gsvc.receiver = svc
                tid_bad, tid_good = "t_start_bad", "t_start_good"
                sk_list = [sha_c]
                store.write(f"{rapid_receive.TASK_DIR}/{tid_bad}.json", {
                    "commit_gen": 1,
                    "items": [{"id": "1", "path": "a.mkv", "size": 100, "sha1": sha_a, "status": "success", "message": "", "file_id": "f1"}],
                    "empty_dirs": [],
                })
                store.write(f"{rapid_receive.TASK_DIR}/{tid_bad}.skipped.json", {"skipped_sha1s": sk_list})
                store.write(f"{rapid_receive.TASK_DIR}/{tid_good}.json", {
                    "commit_gen": 1,
                    "items": [{"id": "1", "path": "b.mkv", "size": 100, "sha1": sha_b, "status": "success", "message": "", "file_id": "f2"}],
                    "empty_dirs": [],
                })
                store.write(rapid_receive.INDEX_FILE, {"tasks": [
                    {
                        "id": tid_bad, "kind": "group", "status": "done", "total": 1, "total_size": 100,
                        "created_at": 1, "updated_at": 1, "persist_gen": 1, "group_commit_pending": True,
                        "counts": {k: (1 if k == "success" else 0) for k in rapid_receive.COUNT_KEYS},
                        "target": {"drive_id": 7, "drive_name": "115", "parent_id": "0", "label": "/"},
                        "source": {
                            "kind": "group", "group_id": GID, "post_id": PID1, "revision": 1,
                            "total_items": 2, "enable_auto_follow": True,
                            "identity_epoch": 0, "identity_id": "ident-r5p11",
                            "skipped_sha1s_external": True, "skipped_sha1s_count": 1,
                            "skipped_sha1s_digest": rapid_receive.ReceiveService._skipped_digest(sk_list),
                        },
                    },
                    {
                        "id": tid_good, "kind": "group", "status": "done", "total": 1, "total_size": 100,
                        "created_at": 2, "updated_at": 2, "persist_gen": 1, "group_commit_pending": True,
                        "counts": {k: (1 if k == "success" else 0) for k in rapid_receive.COUNT_KEYS},
                        "target": {"drive_id": 7, "drive_name": "115", "parent_id": "0", "label": "/"},
                        "source": {"kind": "group", "group_id": GID, "post_id": PID2, "revision": 1,
                                   "total_items": 1, "identity_epoch": 0, "identity_id": "ident-r5p11"},
                    },
                ]})

                orig_read = store.read
                orig_read_head = store.read_head

                def bad_read(rel, default, *args, **kwargs):
                    if mode == "skipped_read_error" and rel == svc._skipped_rel(tid_bad):
                        raise PermissionError("EACCES reading skipped sidecar")
                    return orig_read(rel, default, *args, **kwargs)

                def bad_read_head(rel, n=128):
                    if mode == "detail_read_head_error" and rel == svc._detail_rel(tid_bad):
                        raise PermissionError("EACCES reading detail head")
                    return orig_read_head(rel, n)

                with mock.patch.object(store, "read", side_effect=bad_read), \
                     mock.patch.object(store, "read_head", side_effect=bad_read_head):
                    await svc.start()
                    try:
                        # 后续正常任务必须已加载并完成重放，后台 worker/saver 均已正常启动
                        self.assertIn(tid_bad, svc.tasks)
                        self.assertIn(tid_good, svc.tasks)
                        self.assertIsNotNone(svc._worker_task)
                        self.assertIsNotNone(svc._saver_task)
                        self.assertFalse(svc._saver_task.done())
                        self.assertFalse(svc.tasks[tid_good].get("group_commit_pending"))
                        ent_good = gsvc.gstore.load_saved_entry(GID, PID2, include_sha1s=True)
                        self.assertIsNotNone(ent_good)
                        self.assertIn(sha_b, ent_good["saved_sha1s"])
                        if mode == "skipped_read_error":
                            self.assertTrue(svc.tasks[tid_bad].get("group_commit_pending"))
                        # 确认原任务明细未被空数据覆盖
                        self.assertEqual(svc.tasks[tid_bad]["counts"]["success"], 1)
                    finally:
                        await svc.close()
                        await gsvc.close()
