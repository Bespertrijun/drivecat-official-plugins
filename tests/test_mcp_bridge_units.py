"""MCP 桥接插件：不依赖 HTTP 的单元测试（密钥、退避、脱敏、裁剪、事件分类与环形表、确认单）。"""
import asyncio
import json
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
PLUGIN_DIR = ROOT / "plugins" / "mcp-bridge"
sys.path.insert(0, str(ROOT))
if str(PLUGIN_DIR) not in sys.path:
    sys.path.insert(0, str(PLUGIN_DIR))

from devrt.stubs import FileProxy  # noqa: E402
import mcpbridge_common as common  # noqa: E402
import mcpbridge_events as events  # noqa: E402
import mcpbridge_keys as keys  # noqa: E402
import mcpbridge_tools as tools  # noqa: E402


class FakeClock:
    def __init__(self, t=1000.0):
        self.t = t

    def __call__(self):
        return self.t


class KeyStoreTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.fs = FileProxy(Path(self.tmp.name), True, True)
        self.store = keys.KeyStore(self.fs)

    def test_secret_shown_once_and_only_digest_persisted(self):
        view, secret = self.store.create("Paseo", {"read": True, "delete": True}, events=False)
        self.assertRegex(secret, r"^dcb_[A-Za-z0-9_-]{43}$")
        self.assertEqual(view["prefix"], secret[:10])
        self.assertNotIn("digest", view)
        self.assertEqual(view["tiers"], {"read": True, "organize": False, "control": False, "delete": True})
        self.assertFalse(view["events"])
        raw = self.fs.read_text(keys.KEYS_FILE)
        self.assertNotIn(secret, raw)
        self.assertIn(keys._digest(secret), raw)
        # 重新加载后仍能校验
        again = keys.KeyStore(self.fs)
        self.assertEqual(again.verify(secret)["id"], view["id"])

    def test_verify_rejects_wrong_disabled_and_malformed(self):
        view, secret = self.store.create("a")
        self.assertIsNone(self.store.verify(secret + "x"))
        self.assertIsNone(self.store.verify("not-a-key"))
        self.assertIsNone(self.store.verify(""))
        self.assertIsNone(self.store.verify(None))
        self.assertIsNone(self.store.verify("dcb_" + "a" * 300))
        self.store.update(view["id"], enabled=False)
        self.assertIsNone(self.store.verify(secret))
        self.store.update(view["id"], enabled=True)
        self.assertIsNotNone(self.store.verify(secret))
        self.store.delete(view["id"])
        self.assertIsNone(self.store.verify(secret))
        with self.assertRaises(LookupError):
            self.store.delete(view["id"])

    def test_defaults_update_and_limits(self):
        view, _ = self.store.create("  ")
        self.assertEqual(view["name"], "未命名")
        self.assertEqual(view["tiers"], keys.DEFAULT_TIERS)
        updated = self.store.update(view["id"], name="新名字", tiers={"control": True})
        self.assertEqual(updated["tiers"], {"read": True, "organize": False, "control": True, "delete": False})
        self.assertEqual(updated["name"], "新名字")
        for i in range(keys.MAX_KEYS - 1):
            self.store.create(f"k{i}")
        with self.assertRaises(ValueError):
            self.store.create("one too many")

    def test_touch_persists_at_most_once_a_minute_and_flush(self):
        view, secret = self.store.create("a")
        key = self.store.verify(secret)
        self.store.touch(key)  # 刚创建时已落盘：这次只记内存
        self.assertIsNone(json.loads(self.fs.read_text(keys.KEYS_FILE))[0]["last_used_at"])
        self.store.flush()
        self.assertIsNotNone(json.loads(self.fs.read_text(keys.KEYS_FILE))[0]["last_used_at"])

    def test_corrupt_file_is_treated_as_empty(self):
        self.fs.write_text(keys.KEYS_FILE, "{not json")
        self.assertEqual(keys.KeyStore(self.fs).list(), [])


class ThrottleTests(unittest.IsolatedAsyncioTestCase):
    async def test_per_ip_backoff_and_global_floor(self):
        clock = FakeClock()
        slept = []

        async def sleep(d):
            slept.append(d)

        t = keys.AuthThrottle(sleep=sleep, clock=clock)
        for _ in range(7):
            await t.failed("1.2.3.4")
        self.assertEqual(slept, [0.25, 0.5, 1.0, 2.0, 4.0, 4.0, 4.0])
        self.assertEqual(t.delay_for("5.6.7.8"), 0.25)  # 别的 IP 不受影响
        clock.t += 601  # 10 分钟窗口过后重新计
        self.assertEqual(t.delay_for("1.2.3.4"), 0.25)
        for i in range(120):
            t.delay_for(f"10.0.{i // 250}.{i % 250}")
        self.assertGreaterEqual(t.delay_for("9.9.9.9"), 2.0)  # 全局 1 分钟超过 100 次


class RedactAndFitTests(unittest.TestCase):
    def test_redaction_patterns(self):
        text = ("key dcb_abcdefghijklmnopqrstuvwxyz0123 url https://api.x.com/a?token=1&b=2 "
                "tg https://api.telegram.org/bot123456:ABCDEFGHIJKLMNOPQRSTUVWXYZ/send "
                "cookie UID=abc; CID=def SEID=ghi KID=jkl "
                "Authorization: Bearer abcdefghijkl jwt eyJhbGciOi.eyJzdWIiOi.c2lnbmF0dXJl "
                'json {"refresh_token": "rt-123", "password": "p@ss"} access_token=at1 api_key=k1')
        out = common.redact_text(text)
        for secret in ("abcdefghijklmnopqrstuvwxyz0123", "token=1", "ABCDEFGHIJKLMNOPQRSTUVWXYZ", "UID=abc",
                       "CID=def", "SEID=ghi", "KID=jkl", "abcdefghijkl", "eyJhbGciOi", "rt-123", "p@ss", "at1", "k1"):
            self.assertNotIn(secret, out, secret)
        self.assertIn("https://api.x.com/a?<redacted>", out)
        nested = common.redact({"a": ["password=x1"], "b": {"c": "Bearer zzzzzzzzzz"}, "n": 5})
        self.assertEqual(nested["n"], 5)
        self.assertNotIn("x1", json.dumps(nested))
        self.assertNotIn("zzzzzzzzzz", json.dumps(nested))

    def test_fit_payload_halves_largest_list_and_marks_truncated(self):
        small = {"a": 1}
        self.assertIs(common.fit_payload(small, 100), small)
        big = {"items": [{"name": "x" * 50, "i": i} for i in range(500)], "total": 500}
        fitted = common.fit_payload(big, 2000)
        self.assertLessEqual(len(common.dumps(fitted)), 2000)
        self.assertTrue(fitted["truncated"])
        self.assertEqual(fitted["total"], 500)
        self.assertEqual(len(fitted["items"]) + fitted["omitted_items"], 500)
        self.assertEqual(len(big["items"]), 500)  # 原对象不被修改
        long_str = common.fit_payload({"s": "y" * 5000}, 1000)
        self.assertIn("截断", long_str["s"])
        hopeless = common.fit_payload({"k%d" % i: "z" * 300 for i in range(50)}, 500)
        self.assertEqual(set(hopeless), {"truncated", "preview"})

    def test_map_exception_codes(self):
        class DriveAuthError(Exception):
            pass

        cases = [(DriveAuthError("x"), "auth_expired"), (PermissionError("x"), "forbidden"),
                 (LookupError("x"), "not_found"), (KeyError("x"), "not_found"),
                 (NotImplementedError(), "unsupported"), (TimeoutError(), "busy"), (ValueError("x"), "rejected"),
                 (RuntimeError("x"), "host_error"), (OSError("x"), "host_error")]
        for exc, code in cases:
            self.assertEqual(common.map_exception(exc).code, code, exc)
        err = common.map_exception(ValueError("bad https://h/x?token=abc"))
        self.assertNotIn("abc", err.message)
        self.assertEqual(common.HTTP_STATUS[err.code], 409)


class RedactKeyTests(unittest.TestCase):
    def test_secret_keys_are_masked_but_page_tokens_are_not(self):
        out = common.redact({"password": "hunter2", "api_key": "k", "Cookie": "c", "access_token": "t",
                             "page_token": "50", "next_page_token": "100", "name": "token 说明",
                             "nested": [{"client_secret": "s"}], "token": None})
        self.assertEqual(out, {"password": "<redacted>", "api_key": "<redacted>", "Cookie": "<redacted>",
                               "access_token": "<redacted>", "page_token": "50", "next_page_token": "100",
                               "name": "token 说明", "nested": [{"client_secret": "<redacted>"}], "token": None})


class ClassifyTests(unittest.TestCase):
    def test_wake_rules(self):
        cases = [
            ("on_error", {"source": "upload", "message": "m", "filename": "a"}, "upload", True),
            ("on_error", {"source": "transfer", "message": "m", "batch_id": 3}, "transfer", False),
            ("on_error", {"source": "transfer", "message": "m", "batch_id": None}, "transfer", True),
            ("on_error", {"source": "sync_run", "name": "电影", "message": "1 个文件失败"}, "sync_run", True),
            ("on_error", {"source": "sync", "rule_name": "电影库", "message": "扫描失败"}, "sync", True),
            ("on_error", {"source": "drive_auth", "drive_name": "115", "message": "过期"}, "drive_auth", True),
            ("on_error", {"source": "folder_transfer", "name": "x", "message": "m"}, "folder_transfer", True),
            ("on_error", {}, "unknown", True),
            ("after_sync", {"name": "电影", "success_count": 3, "deferred_count": 2}, "after_sync", True),
            ("after_folder_transfer", {"name": "x", "success_count": 1}, "after_folder_transfer", True),
            ("on_startup", {"version": "1.2.3"}, "on_startup", False),
            ("after_upload", {"filename": "a"}, "after_upload", False),
            ("after_transfer", {"filename": "a"}, "after_transfer", False),
            ("on_shutdown", {}, "on_shutdown", False),
        ]
        for name, data, kind, wake in cases:
            got_kind, got_wake, summary = events.classify(name, data)
            self.assertEqual((got_kind, got_wake), (kind, wake), (name, data))
            self.assertTrue(summary)
        self.assertIn("电影库", events.classify("on_error", cases[4][1])[2])
        self.assertIn("顺延 2", events.classify("after_sync", cases[8][1])[2])

    def test_ai_actions_match_normalizes_prefixes_and_expires(self):
        clock = FakeClock()
        ai = events.AiActions(clock=clock)
        ai.record("AI 触发同步", sync_rule_id=1, batch_id="batch-100")
        ai.record("AI 重试", task_id="transfer-12")
        self.assertEqual(ai.match({"batch_id": 100}), "AI 触发同步")
        self.assertEqual(ai.match({"sync_rule_id": 1}), "AI 触发同步")
        self.assertEqual(ai.match({"task_id": 12}), "AI 重试")
        self.assertIsNone(ai.match({"task_id": 13}))
        self.assertIsNone(ai.match({"batch_id": None}))
        clock.t += events.AI_WINDOW_SECONDS + 1
        self.assertIsNone(ai.match({"batch_id": 100}))


class EventStoreTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.store = events.EventStore(Path(self.tmp.name) / "e.db", max_rows=5)
        self.store.open()
        self.addCleanup(self.store.close)
        self.hub = events.EventHub(self.store, events.AiActions())

    async def emit(self, name, data=None, dropped=0):
        await self.hub.handle({"name": name, "ts": "t", "seq": 1, "dropped": dropped, "data": data or {}})

    async def test_ring_prunes_and_gap_is_reported(self):
        self.assertEqual(self.store.bounds(), (1, 0))
        for i in range(8):
            await self.emit("on_error", {"source": "sync", "message": str(i)})
        self.assertEqual(self.store.bounds(), (4, 8))
        res = await self.hub.poll(1, 0, 100)
        self.assertTrue(res["gap"])
        self.assertFalse(res["reset"])
        self.assertEqual([e["id"] for e in res["events"]], [4, 5, 6, 7, 8])
        res = await self.hub.poll(3, 0, 100)
        self.assertFalse(res["gap"])  # 4 正好接上
        res = await self.hub.poll(8, 0, 100)
        self.assertEqual((res["events"], res["next_after"], res["gap"]), ([], 8, False))

    async def test_gap_from_cursor_zero_when_oldest_was_pruned(self):
        res = await self.hub.poll(None, 0, 100)
        self.assertEqual(res["next_after"], 0)  # 空库订阅
        res = await self.hub.poll(0, 0, 100)
        self.assertFalse(res["gap"])  # 空库不算丢失
        for i in range(8):
            await self.emit("on_error", {"source": "sync", "message": str(i)})
        res = await self.hub.poll(0, 0, 100)
        self.assertEqual(([e["id"] for e in res["events"]], res["gap"]), ([4, 5, 6, 7, 8], True))
        res = await self.hub.poll(3, 0, 100)
        self.assertFalse(res["gap"])

    async def test_no_after_returns_latest_immediately(self):
        await self.emit("on_startup", {"version": "1"})
        res = await self.hub.poll(None, 25, 100)
        self.assertEqual((res["events"], res["next_after"], res["latest_id"]), ([], 1, 1))

    async def test_reset_when_cursor_is_ahead(self):
        await self.emit("on_startup")
        await self.emit("on_startup")
        res = await self.hub.poll(50, 25, 100)
        self.assertTrue(res["reset"])
        self.assertTrue(res["gap"])
        self.assertEqual([e["id"] for e in res["events"]], [1, 2])
        self.assertEqual(res["next_after"], 2)

    async def test_reset_with_empty_store_does_not_skip_a_concurrent_event(self):
        original = self.store.after

        def after_then_insert(after_id, limit):
            rows = original(after_id, limit)
            self.store.after = original
            # 查询之后、读 bounds 之前写进一条（模拟并发）
            self.store.insert({"name": "on_error", "ts": "t", "kind": "sync", "wake": True, "ai_note": None,
                               "summary": "s", "data": {}, "gap_before": False})
            return rows

        self.store.after = after_then_insert
        res = await self.hub.poll(50, 0, 100)
        self.assertEqual((res["events"], res["reset"], res["next_after"]), ([], True, 0))
        res = await self.hub.poll(res["next_after"], 0, 100)
        self.assertEqual([e["id"] for e in res["events"]], [1])

    async def test_dropped_counter_marks_gap_once(self):
        await self.emit("on_error", {"source": "sync"}, dropped=0)
        await self.emit("on_error", {"source": "sync"}, dropped=3)
        await self.emit("on_error", {"source": "sync"}, dropped=3)
        res = await self.hub.poll(2, 0, 100)
        self.assertFalse(res["gap"])
        res = await self.hub.poll(1, 0, 100)
        self.assertTrue(res["gap"])

    async def test_failed_write_keeps_the_loss_for_the_next_event(self):
        await self.emit("on_error", {"source": "sync"}, dropped=0)
        original = self.store.insert

        def broken(row):
            raise OSError("disk full")

        self.store.insert = broken
        await self.emit("on_error", {"source": "sync"}, dropped=3)  # 宿主丢过 3 条，这条又没写进去
        self.store.insert = original
        await self.emit("on_error", {"source": "sync"}, dropped=3)
        await self.emit("on_error", {"source": "sync"}, dropped=3)
        res = await self.hub.poll(1, 0, 100)
        self.assertEqual(([e["id"] for e in res["events"]], res["gap"]), ([2, 3], True))
        res = await self.hub.poll(2, 0, 100)
        self.assertFalse(res["gap"])  # 只标一次

    async def test_long_poll_wakes_on_new_event_and_close(self):
        waiter = asyncio.create_task(self.hub.poll(0, 5, 100))
        await asyncio.sleep(0.05)
        self.assertFalse(waiter.done())
        await self.emit("after_sync", {"name": "x", "success_count": 1})
        res = await asyncio.wait_for(waiter, 2)
        self.assertEqual(res["events"][0]["name"], "after_sync")
        self.assertTrue(res["events"][0]["wake"])
        self.assertNotIn("gap_before", res["events"][0])
        waiter = asyncio.create_task(self.hub.poll(res["next_after"], 10, 100))
        await asyncio.sleep(0.05)
        await self.hub.close()
        res = await asyncio.wait_for(waiter, 2)
        self.assertEqual(res["events"], [])
        await self.emit("on_error", {"source": "sync"})  # 关闭后不再记录
        self.assertEqual(self.store.bounds()[1], 1)

    async def test_data_is_redacted_and_bounded(self):
        await self.emit("on_error", {"source": "transfer", "message": "fail https://x/y?sig=SECRET",
                                     "huge": ["v" * 300] * 100})
        row = self.store.latest(1)[0]
        self.assertNotIn("SECRET", json.dumps(row, ensure_ascii=False))
        self.assertLessEqual(len(common.dumps(row["data"])), events.MAX_EVENT_DATA_CHARS)
        self.assertNotIn("SECRET", row["summary"])

    async def test_closed_store_returns_empty(self):
        self.store.close()
        self.assertEqual(self.store.bounds(), (0, 0))
        self.assertEqual(self.store.after(0, 10), [])
        with self.assertRaises(RuntimeError):
            self.store.insert({"name": "x"})


class ConfirmBookTests(unittest.IsolatedAsyncioTestCase):
    async def test_issue_take_rules(self):
        clock = FakeClock()
        book = tools.ConfirmBook(clock=clock)
        key_a, key_b = {"id": "a"}, {"id": "b"}

        async def run():
            return "ran"

        issued = book.issue(key_a, "delete", "delete_items", "删除  2 项：x、y", "风险", run)
        token = issued["confirm_token"]
        self.assertTrue(issued["needs_confirmation"])
        self.assertEqual(issued["expires_in"], 300)
        with self.assertRaises(common.ToolError) as cm:
            book.take(key_b, token, issued["description"])
        self.assertEqual(cm.exception.code, "forbidden")
        with self.assertRaises(common.ToolError) as cm:
            book.take(key_a, token, "删除 3 项")
        self.assertEqual(cm.exception.code, "invalid_params")
        entry = book.take(key_a, token, "删除 2 项：x、y")  # 空白差异容忍
        self.assertEqual(await entry["run"](), "ran")
        with self.assertRaises(common.ToolError) as cm:
            book.take(key_a, token, issued["description"])
        self.assertEqual(cm.exception.code, "not_found")
        issued = book.issue(key_a, "delete", "delete_items", "d", "r", run)
        clock.t += 301
        with self.assertRaises(common.ToolError):
            book.take(key_a, issued["confirm_token"], "d")


if __name__ == "__main__":
    unittest.main()
