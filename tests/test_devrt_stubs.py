"""DevRT 存根与宿主阶段 1 契约对齐：能力探测、DriveProxy、吊销、事件总线、MockDrive / MockHost 行为。"""
import asyncio
import json
import logging
import os
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
from devrt import stubs  # noqa: E402
from devrt.mock_drive import MockDrive  # noqa: E402

DRIVES = [{"id": 1, "name": "A", "drive_type": "google", "is_active": True},
          {"id": 2, "name": "B", "drive_type": "google", "is_active": True},
          {"id": 3, "name": "C", "drive_type": "google", "is_active": True},
          {"id": 4, "name": "D", "drive_type": "115", "is_active": True}]


def _literal(path, name):
    """从宿主源码里取出 `NAME: ... = {...}` 字面量（不 import 宿主）。"""
    import ast

    tree = ast.parse(path.read_text(encoding="utf-8"))
    for node in ast.walk(tree):
        target = getattr(node, "target", None) or (getattr(node, "targets", None) or [None])[0]
        if isinstance(node, (ast.Assign, ast.AnnAssign)) and getattr(target, "id", None) == name:
            return ast.literal_eval(node.value)
    raise AssertionError(f"{name} not found in {path}")


def make_ctx(permissions, tmp):
    return stubs.PluginContext("p1", permissions, None, tmp, logging.getLogger("t"), MockDrive(),
                               drives=[dict(d) for d in DRIVES])


class StubContractTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)

    async def test_capabilities_and_permission_sets_match_host(self):
        ctx = make_ctx([], self.tmp.name)
        self.assertEqual(ctx.api_version, 3)
        self.assertIn("events", ctx.capabilities)
        self.assertIn("uninstall_purges_data", ctx.capabilities)
        self.assertIn("events.plugin_emit", ctx.capabilities)
        self.assertIn("drive.list_files_flat", ctx.capabilities)
        self.assertIn("drive.list_files_detail", ctx.capabilities)
        self.assertEqual(len(stubs.HOST_CAPABILITIES), 26)
        for perm in ("drive.move", "drive.status.read", "log.read", "task.read", "task.cancel", "task.retry",
                     "transfer.create", "sync.run", "watcher.toggle", "scheduler.control",
                     "plugin.read", "plugin.call", "plugin.manage"):
            self.assertIn(perm, stubs.KNOWN_PERMISSIONS)
        backend = os.environ.get("DRIVECAT_BACKEND")
        host_base = Path(backend) / "app" / "plugin" / "permissions.py" if backend else None
        if host_base is not None and host_base.exists():  # 指定了宿主代码时逐项比对
            ns = {}
            src = host_base.read_text(encoding="utf-8")
            start = src.index("KNOWN_PERMISSIONS = frozenset")
            end = src.index("def json_safe")
            exec(src[start:end], ns)
            self.assertEqual(ns["KNOWN_PERMISSIONS"], stubs.KNOWN_PERMISSIONS)
            self.assertEqual(ns["HOST_CAPABILITIES"], stubs.HOST_CAPABILITIES)
            self.assertEqual(ns["HOST_API_VERSION"], stubs.HOST_API_VERSION)
            self.assertEqual(_literal(host_base.with_name("base.py"), "PERMISSION_MAP"),
                             stubs.DriveProxy.PERMISSION_MAP)
            events = host_base.with_name("events.py")
            for name in ("EVENT_PERMISSIONS", "EMIT_BURST", "EMIT_REFILL_SECONDS", "EMIT_LEVELS", "EMIT_SUMMARY_LIMIT"):
                self.assertEqual(_literal(events, name), getattr(stubs, name), name)

    async def test_drive_proxy_permissions_and_revocation(self):
        ctx = make_ctx(["drive.list", "drive.move", "drive.config.list"], self.tmp.name)
        drive = await ctx.get_drive(1)
        page = await drive.list_files_page("0", None, 2, "name", "asc")
        self.assertEqual(len(page.files), 2)
        self.assertEqual(page.next_page_token, "2")
        self.assertEqual(await drive.get_ancestors("d1"), [{"id": "d1", "name": "动漫"}])
        self.assertEqual(await drive.get_ancestors("0"), [])
        flat = await drive.list_files_flat("d1")
        self.assertEqual(len(flat), 6)
        self.assertTrue(all(not f.is_dir and f.parent_id == "d1" for f in flat))
        detail = await drive.list_files_detail("d1")
        self.assertEqual(len(detail.files), 6)
        self.assertEqual(detail.ancestors, [{"id": "d1", "name": "动漫"}])
        flat_detail = await drive.list_files_flat_detail("d1")
        self.assertEqual(len(flat_detail.files), 6)
        self.assertEqual(flat_detail.ancestors, [{"id": "d1", "name": "动漫"}])
        with self.assertRaises(ValueError):
            await drive.list_files_flat("")
        self.assertTrue(await drive.move("f10", "d1"))
        with self.assertRaises(PermissionError):
            await drive.delete("f1")
        with self.assertRaises(PermissionError):
            await drive.ensure_dir("0", "x")
        with self.assertRaises(ValueError):
            await ctx.get_drive(99)
        with self.assertRaises(PermissionError):
            await ctx.get_drives_health()  # 没声明 drive.status.read
        ctx.revoke()
        self.assertTrue(ctx.revoked)
        with self.assertRaises(PermissionError):
            await drive.list_files("0")
        with self.assertRaises(PermissionError):
            ctx.list_drives()
        with self.assertRaises(PermissionError):
            ctx.events.subscribe("on_error", lambda e: None)

    async def test_each_drive_has_its_own_files(self):
        ctx = make_ctx(["drive.list", "drive.rename", "drive.delete", "transfer.create"], self.tmp.name)
        one, two = await ctx.get_drive(1), await ctx.get_drive(2)
        self.assertTrue(await one.rename("f10", "改名.txt"))
        self.assertEqual(ctx.drive_fs(1).get_file("f10").name, "改名.txt")
        self.assertEqual(ctx.drive_fs(2).get_file("f10").name, "README.txt")  # 另一个盘不受影响
        self.assertIs(ctx.drive_fs(1), ctx._mock_drive)  # 第一个盘仍是传入的 mock_drive
        self.assertIs(ctx.drive_fs(2), ctx.drive_fs(2))
        self.assertIsNot(ctx.drive_fs(2), ctx.drive_fs(3))
        # 转存按源盘的文件判断
        self.assertTrue(await two.delete("f11"))
        with self.assertRaises(LookupError):
            await ctx.create_transfer(2, 1, "/notes.md", "/")
        res = await ctx.create_transfer(4, 1, "/notes.md", "/")
        self.assertEqual(res["filename"], "notes.md")
        # 显式指定某个盘的文件
        custom = MockDrive(files=[])
        ctx2 = stubs.PluginContext("p2", ["drive.list"], None, self.tmp.name, logging.getLogger("t"), MockDrive(),
                                   drives=[dict(d) for d in DRIVES], mock_drives={3: custom})
        self.assertEqual(await (await ctx2.get_drive(3)).list_files("0"), [])

    async def test_mock_drive_semantics(self):
        d = MockDrive()
        self.assertFalse(await d.move("d1", "d1"))
        sub = await d.ensure_dir("d1", "子目录")
        self.assertEqual(await d.ensure_dir("d1", "子目录"), sub)
        self.assertFalse(await d.move("d1", sub))  # 不能移进自己的子目录
        self.assertEqual([a["name"] for a in await d.get_ancestors(sub)], ["动漫", "子目录"])
        with self.assertRaises(ValueError):
            await d.ensure_dir("0", "a/b")
        found = await d.search_files("盗梦")
        self.assertEqual((found[0].id, found[0].location), ("f8", "电影"))
        self.assertTrue(await d.delete("d1"))
        self.assertIsNone(d.get_file("f1"))
        self.assertIsNone(d.get_file(sub))
        self.assertIsInstance(await d.mkdir("0", "新目录"), str)
        listed = await d.list_files("0")
        listed[0].name = "改了副本"
        self.assertNotEqual(d.get_file(listed[0].id).name, "改了副本")

    async def test_host_methods_follow_exception_conventions(self):
        perms = ["drive.status.read", "log.read", "task.read", "task.cancel", "task.retry", "transfer.create",
                 "sync.run", "watcher.toggle", "scheduler.control"]
        ctx = make_ctx(perms, self.tmp.name)
        health = await ctx.get_drives_health()
        self.assertEqual(health["3"]["status"], "auth_expired")
        quota = await ctx.get_daily_quota_usage()
        self.assertIsNone(quota["4"]["limit_bytes"])
        self.assertIsNone(quota["4"]["remaining_bytes"])
        with self.assertRaises(ValueError):
            await ctx.query_logs(start_time="yesterday")
        with self.assertRaises(ValueError):
            await ctx.list_activity(type="batch")
        with self.assertRaises(LookupError):
            await ctx.list_batch_items("batch-404")
        with self.assertRaises(ValueError):
            await ctx.list_batch_items("bogus")
        with self.assertRaises(ValueError):
            await ctx.retry_task("batch-3")
        with self.assertRaises(ValueError):
            await ctx.cancel_task("upload-7")  # 已失败，不能取消
        with self.assertRaises(LookupError):
            await ctx.trigger_sync(99)
        with self.assertRaises(ValueError):
            await ctx.trigger_sync(3)
        self.assertEqual((await ctx.trigger_sync(3, allow_disabled=True))["status"], "started")
        with self.assertRaises(PermissionError):
            await ctx.trigger_job("sync_1")
        with self.assertRaises(ValueError):
            await ctx.trigger_job("custom_cleanup")  # 已暂停
        with self.assertRaises(LookupError):
            await ctx.set_watch_rule_enabled(9, True)
        with self.assertRaises(ValueError):
            await ctx.create_transfer(4, 4, "/a", "/")
        with self.assertRaises(ValueError):
            await ctx.create_transfer(4, 1, "relative/path", "/")
        res = await ctx.create_transfer(4, 1, "/notes.md", "/备份")
        self.assertEqual(res["filename"], "notes.md")
        self.assertEqual(res["origin_label"], "插件:p1")


    async def test_mock_host_details_follow_host(self):
        perms = ["log.read", "task.read", "task.retry", "sync.run"]
        ctx = make_ctx(perms, self.tmp.name)
        # 同一规则同时只跑一轮：再触发得到 already_running 和正在跑的那一轮
        first = await ctx.trigger_sync(1)
        again = await ctx.trigger_sync(1)
        self.assertEqual((again["status"], again["batch_id"]), ("already_running", first["batch_id"]))
        # type=upload 只要上传；transfer 含批次；计数按类型
        uploads = await ctx.list_activity(type="upload")
        self.assertEqual({i["task_type"] for i in uploads["items"]}, {"upload"})
        self.assertEqual(sum(uploads["status_counts"].values()), 2)
        transfers = await ctx.list_activity(type="transfer")
        self.assertEqual({i["task_type"] for i in transfers["items"]}, {"transfer", "batch"})
        # 搜索也匹配来源路径
        found = await ctx.list_activity(keyword="/downloads")
        self.assertEqual(sorted(i["id"] for i in found["items"]), ["upload-7", "upload-8"])
        # 重试：清掉重试次数 / 完成时间 / 旧错误
        await ctx.retry_task("upload-7")
        item = next(i for i in (await ctx.list_activity(type="upload"))["items"] if i["id"] == "upload-7")
        self.assertEqual((item["status"], item["retry_count"], item["completed_at"]), ("quota_pending", 0, None))
        self.assertNotEqual(item["error_message"], "网络超时")
        # 日志：逗号分隔多个级别；起止时间反了报错
        both = await ctx.query_logs(level="ERROR,WARNING", limit=200)
        self.assertEqual({i["level"] for i in both["items"]}, {"ERROR", "WARNING"})
        with self.assertRaises(ValueError):
            await ctx.query_logs(start_time="2026-12-12 10:00:00", end_time="2026-12-12 09:00:00")
        # 目录名带空字符拒绝
        with self.assertRaises(ValueError):
            await MockDrive().ensure_dir("0", "a\x00b")
        # 重试：同一文件已有进行中的任务时拒绝；批次里的计入 skipped，非失败的子任务不算
        ctx.host.activity.append(dict(ctx.host._find_item("transfer-12"), id="transfer-99", status="running",
                                      target="我的 GDrive B:"))
        with self.assertRaises(ValueError) as caught:
            await ctx.retry_task("transfer-12")
        self.assertIn("同一文件已有进行中的任务 transfer-99", str(caught.exception))
        dup = dict(ctx.host.batch_items[3][2], id="transfer-98", status="pending")
        ctx.host.batch_items[3].append(dup)
        res = await ctx.retry_batch_failed("batch-3")
        self.assertEqual((res["retried_count"], res["skipped_count"]), (0, 1))
        self.assertIn("transfer-98", res["skipped"][0]["reason"])


    async def test_other_plugins_follow_host_conventions(self):
        ctx = make_ctx(["plugin.read", "plugin.call", "plugin.manage"], self.tmp.name)
        plugins = {p["name"]: p for p in await ctx.list_plugins()}
        active, stopped = plugins["示例下载器"], plugins["示例通知"]
        self.assertEqual(set(active), {"plugin_id", "name", "version", "author", "description", "source",
                                       "is_enabled", "is_loaded", "is_self", "route_count"})
        self.assertEqual([p["is_self"] for p in plugins.values()].count(True), 1)
        pid = active["plugin_id"]
        brief = await ctx.list_plugin_routes(pid)
        self.assertEqual((len(brief), set(brief[0])), (active["route_count"], {"method", "path", "summary"}))
        create = next(r for r in await ctx.list_plugin_routes(pid, path="/tasks") if r["method"] == "POST")
        self.assertEqual(create["body_schema"]["required"], ["url"])

        got = await ctx.call_plugin_api(pid, "post", "/tasks", body={"url": "u"})
        self.assertEqual((got["method"], got["status_code"], got["ok"], got["data"]), ("POST", 200, True, {"id": 2, "url": "u"}))
        gone = await ctx.call_plugin_api(pid, "DELETE", "/tasks/7")
        self.assertEqual((gone["status_code"], gone["ok"], gone["data"]), (204, True, None))
        ctx.host.plugin_routes[pid][0]["reply"] = (404, {"detail": "没有任务"})
        self.assertEqual((await ctx.call_plugin_api(pid, "GET", "/tasks"))["ok"], False)
        for args, error in (((pid, "GET", "/nope"), LookupError), ((pid, "PUT", "/tasks"), ValueError),
                            ((pid, "HEAD", "/tasks"), ValueError), ((pid, "GET", "/tasks?x=1"), ValueError),
                            ((pid, "GET", "/tasks/7/log"), NotImplementedError), (("0" * 16, "GET", "/tasks"), LookupError),
                            ((stopped["plugin_id"], "GET", "/x"), ValueError), ((ctx.plugin_id, "GET", "/x"), PermissionError)):
            with self.assertRaises(error, msg=args):
                await ctx.call_plugin_api(*args)
        with self.assertRaises(LookupError):  # %2F 解码后是 /，{task_id} 不能含 /，同宿主
            await ctx.call_plugin_api(pid, "DELETE", "/tasks/1%2F2")
        ctx.host.plugin_routes[pid].append(ctx.host._route("GET", "/files/{name:path}", "", (200, {"rows": [1]})))
        for _ in range(2):  # {x:path} 可以含 /；改返回值不影响下一次
            reply = await ctx.call_plugin_api(pid, "GET", "/files/a/b%2Fc")
            self.assertEqual(reply["data"], {"rows": [1]})
            reply["data"]["rows"].append(2)
        for bad in ({"query": {"a": {"b": 1}}}, {"body": {"n": float("nan")}}, {"timeout": 0}):
            with self.assertRaises(ValueError, msg=bad):
                await ctx.call_plugin_api(pid, "POST", "/tasks", **bad)

        self.assertEqual(await ctx.set_plugin_enabled(pid, False),
                         {"plugin_id": pid, "is_enabled": False, "is_loaded": False, "changed": True})
        self.assertFalse((await ctx.set_plugin_enabled(pid, False))["changed"])
        with self.assertRaises(PermissionError):
            await ctx.set_plugin_enabled(ctx.plugin_id, False)
        self.assertFalse((await ctx.set_plugin_enabled(ctx.plugin_id, True))["changed"])
        with self.assertRaises(LookupError):
            await ctx.set_plugin_enabled("0" * 16, True)
        for call in (lambda c: c.list_plugins(), lambda c: c.list_plugin_routes(pid),
                     lambda c: c.call_plugin_api(pid, "GET", "/tasks"), lambda c: c.set_plugin_enabled(pid, True)):
            with self.assertRaises(PermissionError):
                await call(make_ctx([], self.tmp.name))


class EventBusTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)

    async def test_envelope_permissions_and_unsubscribe(self):
        ctx = make_ctx([], self.tmp.name)
        got = []

        async def handler(event):
            got.append(event)

        with self.assertRaises(PermissionError):
            ctx.events.subscribe("after_sync", handler)
        with self.assertRaises(ValueError):
            ctx.events.subscribe("before_upload", handler)
        with self.assertRaises(TypeError):
            ctx.events.subscribe("on_error", "not callable")
        unsub = ctx.events.subscribe("on_error", handler)
        data = {"source": "sync", "nested": {"a": 1}}
        await ctx.event_bus.emit("on_error", data)
        data["nested"]["a"] = 2
        self.assertEqual(len(got), 1)
        ev = got[0]
        self.assertEqual(set(ev), {"name", "ts", "seq", "dropped", "data"})
        self.assertEqual((ev["name"], ev["dropped"], ev["data"]["nested"]["a"]), ("on_error", 0, 1))
        unsub()
        await ctx.event_bus.emit("on_error", {})
        self.assertEqual(len(got), 1)
        self.assertEqual(ctx.events.supported_events, sorted(stubs.EVENT_PERMISSIONS))
        ok = make_ctx(["task.read"], self.tmp.name)
        ok.events.subscribe("after_sync", handler)  # task.read 也能订阅 after_sync

    async def test_emit_reports_to_other_plugins_only(self):
        bus = stubs.DevEventBus()
        make = lambda pid, perms, name="": stubs.PluginContext(  # noqa: E731
            pid, perms, None, self.tmp.name, logging.getLogger("t"), MockDrive(), event_bus=bus, plugin_name=name)
        sender, reader = make("p1", ["plugin.read"], "下载器"), make("p2", ["plugin.read"])
        mine, got = [], []
        sender.events.subscribe("plugin_event", mine.append)
        reader.events.subscribe("plugin_event", got.append)
        with self.assertRaises(PermissionError):
            make("p3", ["task.read"]).events.subscribe("plugin_event", got.append)
        self.assertTrue(sender.events.emit("job.failed", "第一行\n第二行", data={"id": 1}, level="error"))
        self.assertTrue(sender.events.emit("job.done", "完成"))
        await bus.drain()
        self.assertEqual(mine, [])  # 不发回给自己
        self.assertEqual(got[0]["data"], {"plugin_id": "p1", "plugin_name": "下载器", "kind": "job.failed",
                                          "summary": "第一行 第二行", "level": "error", "wake": True, "data": {"id": 1}})
        self.assertFalse(got[1]["data"]["wake"])
        for args, kwargs in ((("a b", "s"), {}), (("k", " "), {}), (("k", "s"), {"level": "debug"}), (("k", "s"), {"wake": 1}),
                             (("k", "s"), {"data": {"x": float("nan")}}), (("k", "s"), {"data": {"x": "a" * 9000}})):
            with self.assertRaises(ValueError):
                sender.events.emit(*args, **kwargs)
        self.assertEqual([sender.events.emit("k", "s") for _ in range(10)], [True] * 8 + [False] * 2)
        sender.revoke()
        with self.assertRaises(PermissionError):
            sender.events.emit("k", "s")

    async def test_event_consumer_does_not_inherit_publisher_contextvars(self):
        import contextvars

        probe = contextvars.ContextVar("devrt_probe", default="clean")
        bus = stubs.DevEventBus()
        ctx = make_ctx(["plugin.read"], self.tmp.name)
        ctx.event_bus = bus
        seen = []

        async def handler(event):
            seen.append(probe.get())

        ctx.events.subscribe("on_error", handler)
        token = probe.set("leaked")
        try:
            await bus.emit("on_error", {"x": 1})
        finally:
            probe.reset(token)
        self.assertEqual(seen, ["clean"])

    async def test_sync_handler_runs_off_loop_and_queue_overflow_counts_dropped(self):
        ctx = make_ctx([], self.tmp.name)
        ctx.event_bus.queue_size = 3
        ctx.event_bus.handler_timeout = 2
        seen = []
        loop_thread = threading.get_ident()

        def handler(event):
            seen.append((event["data"]["i"], event["dropped"], threading.get_ident() != loop_thread))

        ctx.events.subscribe("on_error", handler)
        for i in range(6):
            ctx.event_bus.publish("on_error", {"i": i})
        await ctx.event_bus.drain()
        self.assertTrue(all(off for _, _, off in seen))
        self.assertEqual(seen[-1][0], 5)
        self.assertGreater(seen[-1][1], 0)  # 队列满丢过事件
        self.assertLess(len(seen), 6)

    async def test_stuck_sync_handlers_use_daemon_threads_and_are_capped(self):
        ctx = make_ctx([], self.tmp.name)
        ctx.event_bus.handler_timeout = 0.05
        release = threading.Event()
        threads = []

        def stuck(event):
            threads.append(threading.current_thread())
            release.wait(5)

        ctx.events.subscribe("on_error", stuck)
        for i in range(4):
            await ctx.event_bus.emit("on_error", {"i": i})
        self.assertEqual(len(threads), stubs.MAX_STUCK_THREADS)  # 之后的事件被跳过
        self.assertTrue(all(t.daemon and t.is_alive() for t in threads))
        self.assertEqual(ctx.event_bus.live_sync_threads(ctx.plugin_id), stubs.MAX_STUCK_THREADS)
        release.set()
        for t in threads:
            t.join(2)
        self.assertEqual(ctx.event_bus.live_sync_threads(ctx.plugin_id), 0)
        await ctx.event_bus.emit("on_error", {"i": 9})  # 名额释放后又能处理
        self.assertEqual(len(threads), stubs.MAX_STUCK_THREADS + 1)

    async def test_thread_start_failure_skips_the_event_and_returns_the_slot(self):
        ctx = make_ctx([], self.tmp.name)
        seen = []
        ctx.events.subscribe("on_error", lambda event: seen.append(event["data"]))
        original = threading.Thread.start

        def refuse(self):
            raise RuntimeError("can't start new thread")

        threading.Thread.start = refuse
        try:
            await ctx.event_bus.emit("on_error", {"i": 1})
        finally:
            threading.Thread.start = original
        self.assertEqual((seen, ctx.event_bus.live_sync_threads(ctx.plugin_id)), ([], 0))
        await ctx.event_bus.emit("on_error", {"i": 2})
        self.assertEqual(seen, [{"i": 2}])

    async def test_bound_bus_accepts_subscriptions_from_a_worker_thread(self):
        bus = stubs.DevEventBus()
        bus.bind_loop(asyncio.get_running_loop())
        seen = []

        async def handler(event):
            seen.append(event["name"])

        await asyncio.to_thread(bus.subscribe, "p", [], "on_error", handler)
        await bus.emit("on_error")
        self.assertEqual(seen, ["on_error"])

    async def test_first_subscribe_must_be_in_loop(self):
        bus = stubs.DevEventBus()
        result = {}

        def outside():
            try:
                bus.subscribe("p", [], "on_error", lambda e: None)
            except RuntimeError as exc:
                result["err"] = str(exc)

        t = threading.Thread(target=outside)
        t.start()
        t.join()
        self.assertIn("event loop", result["err"])
        bus.subscribe("p", [], "on_error", lambda e: None)  # 在循环里可以

    async def test_subscribe_from_a_temporary_loop_keeps_the_main_loop(self):
        bus = stubs.DevEventBus()
        seen = []

        async def handler(event):
            seen.append(event["name"])

        bus.subscribe("p", [], "on_error", handler)

        async def subscribe_elsewhere():
            bus.subscribe("p", [], "on_startup", handler)

        await asyncio.to_thread(asyncio.run, subscribe_elsewhere())  # 临时循环，跑完即关
        await bus.emit("on_error")
        await bus.emit("on_startup")
        self.assertEqual(seen, ["on_error", "on_startup"])

    async def test_publish_from_other_thread(self):
        ctx = make_ctx([], self.tmp.name)
        got = asyncio.Event()

        async def handler(event):
            got.set()

        ctx.events.subscribe("on_startup", handler)
        threading.Thread(target=ctx.event_bus.publish, args=("on_startup", {"version": "x"})).start()
        await asyncio.wait_for(got.wait(), 2)

    async def test_mock_host_simulated_events(self):
        ctx = make_ctx(["sync.run", "task.read"], self.tmp.name)
        ctx.host.simulate_events = True
        got = asyncio.Event()
        payload = {}

        async def handler(event):
            payload.update(event["data"])
            got.set()

        ctx.events.subscribe("after_sync", handler)
        started = await ctx.trigger_sync(1)
        await asyncio.wait_for(got.wait(), 3)
        self.assertEqual(f"batch-{payload['batch_id']}", started["batch_id"])
        self.assertEqual(payload["sync_rule_id"], 1)


# 在 on_load、on_load 创建的后台任务、on_unload 里各停用一次 DevRT 的示例插件
TOGGLER = """
import asyncio
from app.plugin.base import PluginInterface

results = {}


class Plugin(PluginInterface):
    def get_meta(self):
        return None

    async def toggle(self, when):
        try:
            results[when] = (await self.context.set_plugin_enabled("a1b2c3d4e5f60718", False))["changed"]
        except RuntimeError as exc:
            results[when] = str(exc)

    async def on_load(self, context):
        self.context = context
        await self.toggle("load")
        self.task = asyncio.create_task(self.later())

    async def later(self):
        await asyncio.sleep(0.02)
        await self.toggle("later")

    async def on_unload(self):
        await self.toggle("unload")
"""


class DevrtServerTests(unittest.TestCase):
    def test_event_endpoint_and_lifecycle(self):
        import devrt.server as server
        from fastapi.testclient import TestClient

        with tempfile.TemporaryDirectory() as tmp:
            old = server.DATA_DIR
            server.DATA_DIR = Path(tmp)
            try:
                app = server.create_app(ROOT / "plugins" / "mcp-bridge")
            finally:
                server.DATA_DIR = old
            pid = "f0b216002557b0a1"
            with TestClient(app) as client:
                r = client.post("/devrt/events/on_error", json={"source": "sync", "message": "x"})
                self.assertEqual(r.json(), {"ok": True, "event": "on_error", "delivered": True})
                self.assertEqual(client.post("/devrt/events/nope", json={}).status_code, 400)
                self.assertEqual(client.post("/devrt/events/on_error", json=[1]).status_code, 400)
                events = client.get(f"/api/plugins/{pid}/admin/events").json()["events"]
                # 示例网盘各自一份文件：DevRT 的文件接口按 drive_id 取
                names = lambda d: {f["name"] for f in client.get(f"/api/drives/{d}/files").json()["files"]}  # noqa: E731
                self.assertIn("README.txt", names(1))
                self.assertEqual(names(1), names(2))
                self.assertEqual([e["name"] for e in events], ["on_startup", "on_error"])
                self.assertEqual(events[0]["data"], {"version": "devrt"})

    def test_lifecycle_hooks_cannot_toggle_plugins(self):
        import devrt.server as server
        from fastapi.testclient import TestClient

        with tempfile.TemporaryDirectory() as tmp:
            plugin_dir = Path(tmp) / "toggler"
            plugin_dir.mkdir()
            (plugin_dir / "manifest.json").write_text(json.dumps({"name": "t", "permissions": ["plugin.manage"]}))
            (plugin_dir / "main.py").write_text(TOGGLER, encoding="utf-8")
            with mock.patch.object(server, "DATA_DIR", Path(tmp) / "data"):
                app = server.create_app(plugin_dir)
            self.addCleanup(sys.path.remove, str(plugin_dir))
            results = sys.modules["_devrt_plugin_toggler"].results
            with TestClient(app):
                for _ in range(200):
                    if "later" in results:
                        break
                    time.sleep(0.01)
        refused = "on_load / on_unload 执行期间不能启停插件，请等它结束后再操作"
        self.assertEqual(results, {"load": refused, "later": True, "unload": refused})


if __name__ == "__main__":
    unittest.main()
