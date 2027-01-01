"""健壮性：Relay 响应分段到达、本地 JSON 损坏 / 写失败、插件卸载异常安全、接收任务归属与并发取消、
清单解密不阻塞事件循环、逐级建目录不递归。"""

import asyncio
import json
import os
import tempfile
import threading
import types
import unittest
from pathlib import Path
from unittest import mock

from aiohttp import web
from rapid_upload_fakes import Harness, sha1_hex, stubs, wait_for

import rapid_receive
import rapid_relay
import rapid_share
import rapid_store
from rapid_store import JsonStore

SID = "aB3k9Xm2Qp7Z"


# ── Relay 响应体必须读到 EOF ──


class RelayBodyTests(unittest.IsolatedAsyncioTestCase):
    """aiohttp 的 StreamReader.read(n) 有数据就返回；多段到达的响应（TLS 上的任何大清单）不能被截断。"""

    async def asyncSetUp(self):
        self.body = json.dumps({"share_id": SID, "encrypted_manifest": "A" * 300_000,
                                "online": True}).encode()
        self.declare_length = False
        app = web.Application()
        app.router.add_get("/v1/shares/{sid}", self.slow_body)
        self.runner = web.AppRunner(app)
        await self.runner.setup()
        site = web.TCPSite(self.runner, "127.0.0.1", 0)
        await site.start()
        port = site._server.sockets[0].getsockname()[1]
        self.sessions = rapid_relay.RelaySessions()
        self.client = rapid_relay.RelayClient(self.sessions.get(True), f"http://127.0.0.1:{port}")

    async def asyncTearDown(self):
        await self.sessions.close()
        await self.runner.cleanup()

    async def slow_body(self, request):
        resp = web.StreamResponse(headers={"Content-Type": "application/json"})
        if self.declare_length:
            resp.content_length = len(self.body)
        await resp.prepare(request)
        step = len(self.body) // 6 + 1
        try:
            for i in range(0, len(self.body), step):
                await resp.write(self.body[i:i + step])     # write() 内部会 drain
                await asyncio.sleep(0.03)                    # 让客户端先看到前面几段
            await resp.write_eof()
        except ConnectionResetError:
            pass                                             # 客户端因超限主动断开
        return resp

    async def test_multi_chunk_body_is_read_to_eof(self):
        for declare in (False, True):                        # chunked 传输 / 带 Content-Length
            self.declare_length = declare
            data = await self.client.fetch_manifest(SID, "t" * 64)
            self.assertEqual(len(data["encrypted_manifest"]), 300_000, declare)

    async def test_oversized_body_is_aborted(self):
        for declare in (False, True):
            self.declare_length = declare
            with mock.patch.object(rapid_relay, "MAX_RESPONSE_BYTES", 100_000):
                with self.assertRaises(rapid_relay.RelayError) as cm:
                    await self.client.fetch_manifest(SID, "t" * 64)
            self.assertEqual((cm.exception.code, cm.exception.message), ("bad_response", "响应过大"))
        # 中止后会话仍可继续使用
        self.declare_length = False
        self.assertEqual(len((await self.client.fetch_manifest(SID, "t" * 64))["encrypted_manifest"]), 300_000)


# ── JsonStore：损坏文件隔离、fsync ──


class StoreTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.store = JsonStore(stubs.FileProxy(Path(self.temp.name), True, True))
        self.root = Path(self.temp.name)

    def corrupt_files(self, name):
        return sorted(p.name for p in self.root.iterdir() if p.name.startswith(name + ".corrupt-"))

    def test_corrupt_files_are_quarantined_not_reused(self):
        cases = {"empty.json": b"", "half.json": b'{"a": 1', "bin.json": b"\xff\xfe{}",
                 "list.json": b"[1, 2]"}
        for name, raw in cases.items():
            (self.root / name).write_bytes(raw)
            with self.assertLogs("rapid-upload.store", "WARNING"):
                self.assertEqual(self.store.read(name, {"d": 1}, expect=dict), {"d": 1}, name)
            self.assertFalse((self.root / name).exists(), name)
            [kept] = self.corrupt_files(name)
            self.assertEqual((self.root / kept).read_bytes(), raw, name)
        # 不存在的文件：直接返回默认值，不留档
        self.assertEqual(self.store.read("missing.json", []), [])
        # 同一秒内再次损坏也不会覆盖之前的留档
        (self.root / "half.json").write_bytes(b"{")
        with self.assertLogs("rapid-upload.store", "WARNING"):
            self.store.read("half.json", {})
        self.assertEqual(len(self.corrupt_files("half.json")), 2)

    @unittest.skipIf(hasattr(os, "geteuid") and os.geteuid() == 0, "root 无视文件权限")
    def test_unreadable_file_raises_instead_of_returning_default(self):
        path = self.root / "locked.json"
        path.write_text("{}")
        path.chmod(0)
        self.addCleanup(path.chmod, 0o600)
        with self.assertRaises(PermissionError):
            self.store.read("locked.json", {})

    def test_write_fsyncs_before_replace(self):
        events = []
        real_fsync, real_replace = os.fsync, os.replace
        with mock.patch.object(rapid_store.os, "fsync", side_effect=lambda fd: events.append("fsync") or real_fsync(fd)), \
                mock.patch.object(rapid_store.os, "replace",
                                  side_effect=lambda a, b: events.append("replace") or real_replace(a, b)):
            self.store.write("x/y.json", {"k": "值"})
        self.assertEqual(events[:2], ["fsync", "replace"])
        self.assertEqual(self.store.read("x/y.json", None), {"k": "值"})
        self.assertEqual([p.name for p in (self.root / "x").iterdir()], ["y.json"])   # 没有残留临时文件

    def test_corrupt_settings_fall_back_to_defaults(self):
        (self.root / "settings.json").write_text('{"relay_url": "https://r.example"')
        with self.assertLogs("rapid-upload.store", "WARNING"):
            self.assertEqual(self.store.load_settings(), rapid_store.DEFAULT_SETTINGS)
        self.assertEqual(len(self.corrupt_files("settings.json")), 1)


# ── 插件级：卸载、接收任务 ──


class PluginRobustnessTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.h = Harness(self.temp.name)
        await self.h.start()
        self.addAsyncCleanup(self.h.close)

    @property
    def receiver(self):
        return self.h.plugins["b"].receiver

    def legacy(self, name, size=10_000, challenge=None):
        data = os.urandom(size)
        digest = self.h.cloud.add(data)
        self.h.drive_b.policies[digest] = challenge or []
        return f"115://{name}|{size}|{sha1_hex(data)}"

    async def new_task(self, text, **extra):
        body = {"text": text, "drive_id": 2, "parent_id": "0", **extra}
        return await self.h.call("b", "POST", "/receive/tasks", body)

    async def test_unload_is_exception_safe(self):
        a = self.h.drive_a
        movie = a.add_file("0", "movie.mkv", os.urandom(20_000))
        share = await self.h.call("a", "POST", "/shares", {"drive_id": 1, "items": [{"id": movie.id}]})
        await wait_for(lambda: self.h.relay.online(share["share_id"]))
        await self.h.clients.pop("a").aclose()
        plugin = self.h.plugins.pop("a")
        real_close = plugin.receiver.close
        hub = plugin.shares.hub
        with mock.patch.object(plugin.receiver, "close", side_effect=RuntimeError("disk full")):
            with self.assertRaisesRegex(RuntimeError, "disk full"):
                await plugin.on_unload()
        # receiver.close() 抛错后其余步骤照样执行：连接断开、hub 关闭、维护循环停止、会话关闭
        self.assertTrue(hub.closed)
        self.assertEqual(hub.connections, {})
        self.assertIsNone(plugin.shares._maint_task)
        self.assertIsNone(plugin.sessions._trusted)
        self.assertIsNone(plugin.context)
        await wait_for(lambda: not self.h.relay.online(share["share_id"]))
        # 卸载后迟到的 reconcile 不会复活连接
        await hub.reconcile()
        self.assertEqual(hub.connections, {})
        await real_close()

    async def test_disk_write_failures_do_not_strand_tasks(self):
        store = self.h.plugins["b"].store
        text = self.legacy("a.bin")
        with mock.patch.object(store, "write", side_effect=OSError(28, "No space left on device")), \
                self.assertLogs("test.rapid.plugin-b", "WARNING"):
            task = await self.new_task(text)                 # 以前：500，且任务永远停在 queued
            done = await self.h.wait_task(task["id"])
            self.assertEqual((done["status"], done["counts"]["success"]), ("done", 1))
            self.assertIn(task["id"], self.receiver._dirty)  # 写失败保留脏标记
        detail = f"receive_tasks/{task['id']}.json"
        self.assertIsNone(store.read(detail, None))
        # 磁盘恢复后，_saver 下一轮把结果（明细 + 索引）全部写下去
        await wait_for(lambda: store.read(detail, None) and task["id"] not in self.receiver._dirty and not self.receiver._index_dirty, timeout=5)
        self.assertEqual(store.read(detail, None)["items"][0]["status"], "success")
        index = store.read("receive_tasks.json", {})
        self.assertEqual([t["status"] for t in index["tasks"]], ["done"])
        self.assertNotIn(task["id"], self.receiver._dirty)

    async def test_task_setup_error_marks_failed_instead_of_stuck(self):
        text = self.legacy("a.bin")
        with mock.patch.object(self.receiver, "_items_of", side_effect=RuntimeError("bad detail")):
            task = await self.new_task(text)
            await wait_for(
                lambda: self.receiver.public_task(self.receiver.tasks[task["id"]], include_items=False)["status"]
                not in ("queued", "running")
            )
        rec = self.receiver.tasks[task["id"]]
        self.assertEqual(rec["status"], "failed")
        self.assertIn("bad detail", rec["message"])
        await self.h.call("b", "DELETE", f"/receive/tasks/{task['id']}", expect=204)

    async def test_corrupt_or_missing_task_detail_is_not_reported_done(self):
        # 随机区间校验 + 旧分享码 → failed，可以「重试」
        texts = [self.legacy("x.bin", 200_000, [(5000, 9999)]), self.legacy("y.bin", 200_000, [(5000, 9999)])]
        ids = []
        for text in texts:
            task = await self.new_task(text)
            done = await self.h.wait_task(task["id"])
            self.assertEqual(done["counts"]["failed"], 1)
            ids.append(task["id"])
        await self.h.unload("b")
        root = Path(self.h.contexts["b"].get_fs().root)
        (root / f"receive_tasks/{ids[0]}.json").write_text('{"items": [{"id": "1", "pa')   # 半截
        (root / f"receive_tasks/{ids[1]}.json").unlink()                                   # 丢失
        await self.h.load("b", {2: self.h.drive_b})
        for task_id in ids:
            resp = await self.h.call("b", "POST", f"/receive/tasks/{task_id}/retry", expect=400)
            self.assertIn("明细文件丢失或损坏", resp["detail"])
            self.assertEqual(self.receiver.tasks[task_id]["status"], "done")   # 状态没被改成"排队"
        self.assertEqual(len(list((root / "receive_tasks").glob(f"{ids[0]}.json.corrupt-*"))), 1)
        await self.h.call("b", "DELETE", f"/receive/tasks/{ids[0]}", expect=204)

    async def test_failing_worker_cancels_siblings(self):
        a = self.h.drive_a
        slow = a.add_file("0", "slow.bin", os.urandom(200_000))
        boom = a.add_file("0", "boom.bin", os.urandom(10_000))
        self.h.drive_b.policies[slow.content_hash] = [(5000, 9999)]       # 需要 A 在线应答
        self.h.drive_b.policies[boom.content_hash] = []
        share = await self.h.call("a", "POST", "/shares", {
            "drive_id": 1, "items": [{"id": slow.id}, {"id": boom.id}]})
        await wait_for(lambda: self.h.relay.online(share["share_id"]))
        self.h.set_settings("b", receiver_concurrency=2)
        self.h.drive_a.hash_delay = 0.6
        original = rapid_receive._Engine.process

        async def process(engine, item):
            if item["path"] == "boom.bin":
                await wait_for(lambda: self.h.drive_a.hash_calls)    # 兄弟 worker 正在等 A 算哈希
                raise RuntimeError("boom")
            return await original(engine, item)

        with mock.patch.object(rapid_receive._Engine, "process", process):
            task = await self.new_task(share["link"])
            done = await self.h.wait_task(task["id"])
        self.assertEqual(done["status"], "failed")
        self.assertIn("boom", done["message"])
        await asyncio.sleep(1.0)                                         # 比哈希延迟更久
        after = await self.h.call("b", "GET", f"/receive/tasks/{task['id']}")
        self.assertEqual({i["path"]: i["status"] for i in after["items"]}["slow.bin"], "pending")
        self.assertEqual(after["status"], "failed")
        self.assertFalse([c for c in self.h.drive_b.calls if c[4]])     # 没有带 sign_key 的第二轮秒传

    async def test_manifest_crypto_runs_off_the_event_loop(self):
        loop_thread = threading.get_ident()
        seen = {}

        def spy(module, name):
            real = getattr(module, name)

            def wrapper(*args, **kwargs):
                seen[name] = threading.get_ident()
                return real(*args, **kwargs)
            return mock.patch.object(module, name, wrapper)

        movie = self.h.drive_a.add_file("0", "movie.mkv", os.urandom(20_000))
        with spy(rapid_share, "encrypt_manifest"), spy(rapid_receive, "decrypt_manifest"):
            share = await self.h.call("a", "POST", "/shares", {"drive_id": 1, "items": [{"id": movie.id}]})
            preview = await self.h.call("b", "POST", "/receive/preview", {"text": share["link"]})
        self.assertEqual(preview["file_count"], 1)
        self.assertEqual(set(seen), {"encrypt_manifest", "decrypt_manifest"})
        for name, ident in seen.items():
            self.assertNotEqual(ident, loop_thread, name)


class EnsurePathTests(unittest.IsolatedAsyncioTestCase):
    def engine(self, ensure_dir):
        svc = types.SimpleNamespace(get_settings=lambda: {})
        task = {"id": "t", "target": {"parent_id": "root"}}
        return rapid_receive._Engine(svc, task, {"items": [], "empty_dirs": []}, None, ensure_dir, None, None)

    async def test_iterative_and_shared_between_concurrent_callers(self):
        calls = []

        async def ensure_dir(parent, name):
            calls.append((parent, name))
            await asyncio.sleep(0)
            return f"{parent}/{name}"

        engine = self.engine(ensure_dir)
        entered = []
        real = engine.ensure_path

        async def counting(rel):
            entered.append(rel)
            return await real(rel)

        engine.ensure_path = counting                  # 递归实现会经由 self.ensure_path 再次进入
        deep = "/".join(f"d{i}" for i in range(32))
        self.assertEqual(await engine.ensure_path(deep), "root/" + deep)
        self.assertEqual(entered, [deep])
        self.assertEqual(len(calls), 32)
        calls.clear()
        got = await asyncio.gather(engine.ensure_path("a/b/c"), engine.ensure_path("a/b/d"),
                                   engine.ensure_path("a/b"))
        self.assertEqual(got, ["root/a/b/c", "root/a/b/d", "root/a/b"])
        self.assertEqual(sorted(calls), [("root", "a"), ("root/a", "b"), ("root/a/b", "c"), ("root/a/b", "d")])

    async def test_failure_is_cached_and_reported_for_descendants(self):
        async def ensure_dir(parent, name):
            if name == "bad":
                raise ValueError("quota")
            return f"{parent}/{name}"

        engine = self.engine(ensure_dir)
        for rel in ("x/bad/y", "x/bad"):
            with self.assertRaisesRegex(rapid_receive._DirError, "创建目录 x/bad 失败：quota"):
                await engine.ensure_path(rel)
        self.assertEqual(await engine.ensure_path("x/ok"), "root/x/ok")


if __name__ == "__main__":
    unittest.main()
