"""MCP 桥接插件：不依赖 HTTP 的单元测试（密钥、退避、脱敏、裁剪、事件分类与环形表、确认单）。"""
import asyncio
import json
import sys
import tempfile
import time
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest import mock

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
        self.assertEqual(view["tiers"], {**keys.DEFAULT_TIERS, "delete": True})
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
        self.assertEqual(updated["tiers"], {**keys.DEFAULT_TIERS, "control": True})
        self.assertEqual(updated["name"], "新名字")
        for i in range(keys.MAX_KEYS - 1):
            self.store.create(f"k{i}")
        with self.assertRaises(ValueError):
            self.store.create("one too many")

    def test_keys_from_before_the_plugin_tiers_get_them_switched_off(self):
        view, _ = self.store.create("a", {"read": True, "delete": True})
        saved = json.loads(self.fs.read_text(keys.KEYS_FILE))
        saved[0]["tiers"] = {"read": True, "organize": False, "control": False, "delete": True}
        self.fs.write_text(keys.KEYS_FILE, json.dumps(saved))
        self.assertEqual(keys.KeyStore(self.fs).get(view["id"])["tiers"],
                         {"read": True, "organize": False, "control": False, "delete": True,
                          "plugin_read": False, "plugin_control": False})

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

    def test_login_in_urls_is_redacted(self):
        for text, expected in [
            ("http://admin:hunter2@192.168.1.2:8080/api", "http://<redacted>@192.168.1.2:8080/api"),
            ("https://u:p@h/x?k=v 和 ftp://a:b@c", "https://<redacted>@h/x?<redacted> 和 ftp://<redacted>@c"),
            ("socks5://:pw@127.0.0.1:1080", "socks5://<redacted>@127.0.0.1:1080"),
            # 口令和用户名里都可能有 @，登录信息到最后一个 @ 为止
            ("http://admin:p@ssw0rd@10.0.0.2:7890", "http://<redacted>@10.0.0.2:7890"),
            ("https://me@mail.com:pw@dav.example.com/dav", "https://<redacted>@dav.example.com/dav"),
            ("http://u:p@h1,http://u:***@x@h2", "http://<redacted>@h1,http://<redacted>@h2"),
        ]:
            self.assertEqual(common.redact_text(text), expected)
            self.assertEqual(common.redact_text(expected), expected)
        for text in ("http://nas:8080/a@b", "ssh://git@github.com/x", "mail me@example.com:25", "a.b" * 50_000):
            self.assertEqual(common.redact_text(text), text)

    def test_masks_made_by_plugins_are_kept(self):
        # pretty-server、rapid-upload 自己打的码：写回去等于没改，换成 <redacted> 就写不回去了
        for text in ("http://user:******@10.0.0.2:7890", "https://h/***?key=***", "https://h/x?***",
                     "https://h/x?a=***&b=***", "ws://h/ws?access_token=***&x=1", "password=******",
                     '{"password": "***", "n": 1}', r'{\"token\": \"***\", \"n\": 1}', "UID=***; CID=***",
                     "cookies:\n  token: ***\n  need_password: true"):
            self.assertEqual(common.redact_text(text), text)
        for text in ("https://h/x?a=***&b=1", "https://h/x?<redacted>"):
            self.assertEqual(common.redact_text(text), "https://h/x?<redacted>")
        self.assertEqual(common.redact({"password": "******"}), {"password": "<redacted>"})  # 插件可能照字面存下星号

    def test_secret_names_in_text_match_the_field_rule(self):
        for text, expected in [
            ("QB_PASSWORD=hunter2\nBOT_TOKEN: 12:abc", "QB_PASSWORD=<redacted>\nBOT_TOKEN: <redacted>"),
            ("authtoken=a dbpassword = b", "authtoken=<redacted> dbpassword = <redacted>"),
            ("msg: tmdb_api_key=k botToken=t x-api-key: k", "msg: tmdb_api_key=<redacted> botToken=<redacted> x-api-key: <redacted>"),
            ('{"app_secret": "a b\\"c d", "name": "x"}', '{"app_secret": "<redacted>", "name": "x"}'),
            (r'{\"password\": \"a b\", \"name\": \"x\"}', r'{\"password\": \"<redacted>\", \"name\": \"x\"}'),
            ("{'pwd': 'a b', 'n': 1}", "{'pwd': '<redacted>', 'n': 1}"),
            ("Authorization: Basic dXNlcjpwYXNz ok", "Authorization: <redacted> ok"),
            ("authorization: Token abc\nnext", "authorization: <redacted>\nnext"),
            ("self.token = token\nreturn 1", "self.token = <redacted>\nreturn 1"),
            ("homepage-password=a page_access_token=b", "homepage-password=<redacted> page_access_token=<redacted>"),
            ("设置password=abc", "设置password=<redacted>"),
        ]:
            self.assertEqual(common.redact_text(text), expected)
            self.assertEqual(common.redact_text(expected), expected)
        for text in ("page_token=50 nextPageToken=100 token_count: 5 password_set: 1 max_tokens=9",
                     '{"need_password": true, "token": null, "secret": "", "cookies": [], "credentials": {"user": "u"}}'):
            self.assertEqual(common.redact_text(text), text)

    def test_secret_names_next_to_each_other(self):
        # 前一个名字不能把后一个名字当成自己的值，否则真正的密码就露出来了
        for text, expected in [
            ("credentials:\n  password: hunter2\n  user: bob", "credentials:\n  password: <redacted>\n  user: bob"),
            ("login failed, credentials: api_key = hunter2", "login failed, credentials: api_key = <redacted>"),
            ("credentials={password: hunter2}", "credentials={password: <redacted>}"),
            ('credentials: "password": "hunter2"', 'credentials: "password": "<redacted>"'),
            # 中间没有空格，分不清哪段是值：一起打码
            ("password=my-secret:123 ok", "password=<redacted> ok"),
            (r"secret: a\npassword: hunter2 ok", "secret: <redacted> ok"),
            ('secret=a，bot_token: "hunter2"', 'secret=<redacted>"'),
        ]:
            self.assertEqual(common.redact_text(text), expected)
            self.assertEqual(common.redact_text(expected), expected)

    def test_cjk_adjacent_urls_multi_cookies_and_share_fragments(self):
        for text, expected in [
            # 中文紧挨网址（\b 失效的场景）
            ("连接https://admin:MyPass123@nas.local/api?token=SECRET",
             "连接https://<redacted>@nas.local/api?<redacted>"),
            ("失败http://u:pw@10.0.0.1:8080/x", "失败http://<redacted>@10.0.0.1:8080/x"),
            ("通知bot123456:ABCDEFGHIJKLMNOPQRSTUVWXYZ/send", "通知bot<redacted>/send"),
            # 多段 Cookie 整串遮盖
            ("Cookie: theme=dark; session=SECRET1; auth=SECRET2 失败", "Cookie: <redacted> 失败"),
            ("Set-Cookie: sid=AAA; Path=/; HttpOnly", "Set-Cookie: <redacted>"),
            ("Cookie: null", "Cookie: null"),
            ("Cookie: ***", "Cookie: ***"),
            # 秒传分享链接 / 紧凑码 / 群邀请链接里的密钥统一打码（不误伤普通锚点）
            ("https://relay.invalid/s/123456789012#k=FAKEKEY123",
             "https://relay.invalid/s/123456789012#k=<redacted>"),
            ("分享https://relay.invalid/s/123456789012#k=FAKEKEY123",
             "分享https://relay.invalid/s/123456789012#k=<redacted>"),
            ("dc115://123456789012?r=https%3A%2F%2Frelay.invalid#FAKEKEY123",
             "dc115://123456789012?r=https%3A%2F%2Frelay.invalid#<redacted>"),
            ("dc115://123456789012#FAKEKEY123", "dc115://123456789012#<redacted>"),
            ("https://relay.invalid/g/123456#i=INVITE1&k=GROUPKEY1",
             "https://relay.invalid/g/123456#i=<redacted>&k=<redacted>"),
            ("dc115g://123456#i=INVITE1&k=GROUPKEY1",
             "dc115g://123456#i=<redacted>&k=<redacted>"),
            ("https://docs.example.com/guide#section-2", "https://docs.example.com/guide#section-2"),
            # 中文标点与 ASCII 句尾标点 / 闭合括号紧邻 URL 时保留正文
            ("参见（https://docs.invalid/help?q=1），然后继续。",
             "参见（https://docs.invalid/help?<redacted>），然后继续。"),
            ("请看「https://relay.invalid/s/123#k=SECRET」这个链接",
             "请看「https://relay.invalid/s/123#k=<redacted>」这个链接"),
            ("参见（dc115://123456789012?r=https://relay.invalid#FAKEKEY），继续",
             "参见（dc115://123456789012?r=https://relay.invalid#<redacted>），继续"),
            ("see (https://docs.invalid/help?q=1), then continue.",
             "see (https://docs.invalid/help?<redacted>), then continue."),
            ("[doc](https://docs.invalid/help?token=abc).", "[doc](https://docs.invalid/help?<redacted>)."),
            ("https://docs.invalid/help?q=***），继续", "https://docs.invalid/help?q=***），继续"),
            ("https://docs.invalid/help#section-2），继续", "https://docs.invalid/help#section-2），继续"),
        ]:
            self.assertEqual(common.redact_text(text), expected)
            self.assertEqual(common.redact_text(expected), expected)

    def test_redacting_json_strings_with_escaped_backslashes_keeps_valid_json(self):
        # 合法 JSON 字符串以 \\ 结尾时，不能把闭合引号误判为转义引号吞掉后续分隔符
        for payload in (
            {"password": "abc\\", "ok": 1},
            {"password": "\\", "ok": 1},
            {"password": 'a\\"b\\', "ok": 1},
            {"password": "a\\\\", "token": "b\\", "name": "keep"},
        ):
            raw = json.dumps(payload)
            out = common.redact_text(raw)
            parsed = json.loads(out)
            self.assertEqual(parsed["password"], "<redacted>")
            if "ok" in payload:
                self.assertEqual(parsed["ok"], 1)
            if "token" in payload:
                self.assertEqual(parsed["token"], "<redacted>")
                self.assertEqual(parsed["name"], "keep")
            # 二次 JSON 序列化（嵌套转义）脱敏后内外两层仍可解析
            nested = json.dumps({"msg": raw, "ok": True})
            nested_out = common.redact_text(nested)
            outer = json.loads(nested_out)
            self.assertTrue(outer["ok"])
            self.assertEqual(json.loads(outer["msg"])["password"], "<redacted>")

    def test_redaction_stays_linear_on_long_escaped_quotes(self):
        # 192 KB 连续转义反斜杠 / 引号，旧正则耗时 > 2.5s，线性扫描应在极短时间内完成
        for payload, expect_redacted in (
            ('token="' + '\\' * 192_000 + 'a', True),
            ('token=\\"x' + '\\\\\\"' * 48_000 + 'a\\"', True),
            ('token=\\"' + '\\"' * 64_000 + 'a', False),  # 开头就是空引号 \"\"
            ('token=' + '\\' * 96_000 + '"abc"', True),
            ("https://a.b/c?" + ")" * 50_000, False),
            ("https://a.b/c?x=1" + "," * 64_000, True),
        ):
            started = time.monotonic()
            out = common.redact_text(payload)
            elapsed = time.monotonic() - started
            self.assertLess(elapsed, 0.5, f"redaction took {elapsed:.3f}s")
            if expect_redacted:
                self.assertIn("<redacted>", out)

    def test_find_placeholder_does_not_amplify_memory(self):
        import tracemalloc

        payload = {"k" * 4000: ["x"] * 5000}
        tracemalloc.start()
        try:
            self.assertIsNone(common.find_placeholder(payload, "body"))
            _, peak = tracemalloc.get_traced_memory()
        finally:
            tracemalloc.stop()
        self.assertLess(peak, 512 * 1024, f"peak memory {peak} bytes")
        payload["k" * 4000][4999] = "<redacted>"
        self.assertEqual(common.find_placeholder(payload, "body"), f"body.{'k' * 4000}[4999]")

    def test_redacting_long_text_does_not_block(self):
        # 正则执行期间占着整个进程；平方级的规则处理下面任何一段都要几十秒
        started = time.monotonic()
        for text in ("http://a:" * 30_000, "http://h/a," * 25_000, "eyJ-" * 60_000, "a_" * 120_000, "token " * 40_000,
                     "token" + " " * 250_000, "token" + "\\" * 250_000, "http://h/x?" + "a=*&" * 60_000,
                     "token:" * 40_000 + ' "', "token: " * 40_000, "token:" + "a" * 250_000):
            common.redact_text(text)
        self.assertLess(time.monotonic() - started, 10)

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

    def test_fit_payload_of_huge_values_stays_within_the_limit(self):
        rounds = []
        largest = common._largest_list
        for value, keys in [
            ({"items": [{"id": i, "name": "名称" * 5} for i in range(20_000)]}, {"items", "truncated", "omitted_items"}),
            ({"log": "x" * 1_000_000}, {"log", "truncated", "omitted_items"}),
            ({str(i): [1, 2, 3] for i in range(20_000)}, {"truncated", "preview"}),  # 都是小列表，砍完也不够
            ({"q%d" % i: '"' * 300 for i in range(1000)}, {"truncated", "preview"}),  # 引号转义后会变长
        ]:
            rounds.clear()
            with mock.patch.object(common, "_largest_list", lambda v: rounds.append(1) or largest(v)):
                fitted = common.fit_payload(value, 20_000)
            self.assertLessEqual(len(common.dumps(fitted)), 20_000)
            self.assertGreater(len(common.dumps(fitted)), 3_000)  # 也不能砍得只剩一点
            self.assertEqual(set(fitted), keys)
            self.assertLessEqual(len(rounds), 5)  # 每一轮都要遍历整个结果，不能多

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

    def test_camel_case_keys_and_values_that_are_not_secrets(self):
        out = common.redact({"botToken": "t", "apiKey": "k", "X-Api-Key": "k", "secretKey": "k", "homepage_password": "p",
                             "nextPageToken": "50", "need_password": True, "has_token": False, "cookies": [],
                             "keyword": "k", "tokens": 5})
        self.assertEqual(out, {"botToken": "<redacted>", "apiKey": "<redacted>", "X-Api-Key": "<redacted>",
                               "secretKey": "<redacted>", "homepage_password": "<redacted>",
                               "nextPageToken": "50", "need_password": True, "has_token": False, "cookies": [],
                               "keyword": "k", "tokens": 5})

    def test_find_placeholder(self):
        clipped = common.clip("x" * 20, 5)
        for value, where in [({"a": [1, {"b": "<redacted>"}]}, "body.a[1].b"), ("Bearer <redacted>", "body"),
                             ({"u": "https://h/x?<redacted>"}, "body.u"), (["<jwt-redacted>"], "body[0]"),
                             ({"t": clipped}, "body.t"), ({"<redacted>": 1}, "body.<redacted>"),
                             ("<redacted-jwt>", "body")]:  # 宿主日志脱敏的写法
            self.assertEqual(common.find_placeholder(value, "body"), where)
        for value in (None, 5, True, {"a": ["redacted", "<b>"]}, {}, []):
            self.assertIsNone(common.find_placeholder(value, "body"))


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
            ("plugin_event", {"plugin_id": "p1", "plugin_name": "下载器", "kind": "x.y", "summary": "s", "wake": True},
             "plugin:p1:x.y", True),
            ("plugin_event", {"plugin_id": "p1", "kind": "x", "summary": "s", "wake": False}, "plugin:p1:x", False),
        ]
        for name, data, kind, wake in cases:
            got_kind, got_wake, summary = events.classify(name, data)
            self.assertEqual((got_kind, got_wake), (kind, wake), (name, data))
            self.assertTrue(summary)
        self.assertIn("电影库", events.classify("on_error", cases[4][1])[2])
        self.assertIn("顺延 2", events.classify("after_sync", cases[8][1])[2])
        self.assertEqual(events.classify("plugin_event", cases[-2][1])[2], "[下载器] s")
        self.assertEqual(events.classify("plugin_event", cases[-1][1])[2], "[p1] s")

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
        mark = ai.record("AI 又触发一次", batch_id=100, sync_rule_id=2)
        self.assertEqual(ai.match({"batch_id": 100}), "AI 又触发一次")
        ai.forget(mark)  # 只撤回这一次登记的
        self.assertEqual(ai.match({"batch_id": 100}), "AI 触发同步")
        self.assertIsNone(ai.match({"sync_rule_id": 2}))
        clock.t += 1800  # 30 分钟内算 AI 引起的
        self.assertEqual(ai.match({"batch_id": 100}), "AI 触发同步")
        clock.t += 1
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

    async def test_each_plugin_wakes_at_most_three_times_per_rolling_hour(self):
        self.store._max_rows = 100
        clock = FakeClock()
        self.hub = events.EventHub(self.store, events.AiActions(), clock=clock)

        async def wake_of(plugin_id, wake=True):
            await self.emit("plugin_event", {"plugin_id": plugin_id, "kind": "k", "summary": "s", "wake": wake})
            return self.store.latest(1)[0]["wake"]

        self.assertFalse(await wake_of("a", wake=False))  # 不唤醒的不占次数
        got = []
        for _ in range(4):  # 0、10、20 分钟时各唤醒一次，30 分钟时超出
            got.append(await wake_of("a"))
            clock.t += 600
        self.assertEqual(got, [True, True, True, False])
        self.assertEqual(self.store.bounds()[1], 5)  # 超出的照常记录
        self.assertTrue(await wake_of("b"))  # 各插件分开算
        clock.t += 1200  # 第 60 分钟：第一次唤醒刚满一小时
        self.assertEqual([await wake_of("a"), await wake_of("a")], [True, False])
        await self.emit("on_error", {"source": "sync"})  # 其他事件不受影响
        self.assertTrue(self.store.latest(1)[0]["wake"])

    async def test_wake_budget_survives_a_restart(self):
        self.store._max_rows = 100
        now = datetime.now(timezone.utc)
        for minutes, plugin_id, wake in ((61, "a", True), (59, "a", True), (30, "a", True), (20, "a", False),
                                         (10, "b", True), (-5, "b", True)):
            ts = (now - timedelta(minutes=minutes)).isoformat()
            self.store.insert({"name": "plugin_event", "ts": ts, "wake": wake, "data": {"plugin_id": plugin_id}})
        self.store.insert({"name": "plugin_event", "ts": None, "wake": True, "data": {"plugin_id": "a"}})
        clock = FakeClock()
        hub = events.EventHub(self.store, events.AiActions(), clock=clock)
        hub.restore_wakes()
        self.assertEqual([hub._allow_plugin_wake("a") for _ in range(2)], [True, False])  # 一小时内已有 2 次
        self.assertEqual([hub._allow_plugin_wake("b") for _ in range(3)], [True, True, False])
        clock.t += 120  # 59 分钟前的那次满一小时了
        self.assertEqual([hub._allow_plugin_wake("a") for _ in range(2)], [True, False])

    async def test_plugin_event_keeps_its_source_when_trimmed(self):
        source = {"plugin_id": "p1", "plugin_name": "名" * 100, "kind": "k" * 64, "summary": "摘" * 300,
                  "level": "error", "wake": True}
        for inner in ({f"k{i}": "v" * 300 for i in range(50)}, {"rows": ["v" * 300] * 100}):
            await self.emit("plugin_event", {**source, "data": inner})
            data = self.store.latest(1)[0]["data"]
            self.assertLessEqual(len(common.dumps(data)), events.MAX_EVENT_DATA_CHARS)
            self.assertTrue(data.pop("data")["truncated"])
            self.assertEqual(data, source)
        await self.emit("plugin_event", {**source, "data": None})
        self.assertEqual(self.store.latest(1)[0]["data"], {**source, "data": None})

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


def _load_bridge_main():
    """独立加载 mcp-bridge 的 main.py（不依赖其他测试文件预先注入 app 桩模块）。"""
    import importlib.util
    import types
    from devrt import stubs

    sys.modules.setdefault("app", types.ModuleType("app"))
    sys.modules.setdefault("app.plugin", types.ModuleType("app.plugin"))
    sys.modules.setdefault("app.plugin.base", stubs)
    name = "mcp_bridge_plugin_units"
    mod = sys.modules.get(name)
    if mod is None:
        spec = importlib.util.spec_from_file_location(name, PLUGIN_DIR / "main.py")
        mod = importlib.util.module_from_spec(spec)
        sys.modules[name] = mod
        spec.loader.exec_module(mod)
    return mod


class PluginLifecycleTests(unittest.IsolatedAsyncioTestCase):
    async def test_on_load_cancellation_during_restore_closes_store_without_blocking_loop(self):
        import threading
        bridge_main = _load_bridge_main()

        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        fs = FileProxy(Path(tmp.name), True, True)
        entered = threading.Event()
        release = threading.Event()
        stores = []

        class SlowHub(events.EventHub):
            def restore_wakes(self):
                # 模拟工作线程持有 EventStore 锁 120ms，验证主事件循环不会被同步关库卡住
                with self.store._lock:
                    entered.set()
                    release.wait(timeout=5)

        orig_store = bridge_main.EventStore

        def make_store(*args, **kwargs):
            s = orig_store(*args, **kwargs)
            stores.append(s)
            return s

        class DummyEvents:
            def subscribe(self, *args, **kwargs):
                return lambda: None

        ctx = type("Ctx", (), {
            "plugin_id": "p1", "logger": None, "capabilities": frozenset({"events", "public_router"}),
            "events": DummyEvents(), "get_fs": lambda self: fs,
            "register_router": lambda self, *a, **k: None,
        })()
        plugin = bridge_main.McpBridgePlugin()
        ticks = 0

        async def ticker():
            nonlocal ticks
            while True:
                ticks += 1
                await asyncio.sleep(0.01)

        with mock.patch.object(bridge_main, "EventStore", side_effect=make_store), \
                mock.patch.object(bridge_main, "EventHub", SlowHub):
            task = asyncio.create_task(plugin.on_load(ctx))
            await asyncio.to_thread(entered.wait, 2)
            bg = asyncio.create_task(ticker())
            task.cancel()
            await asyncio.sleep(0.08)
            ticks_while_locked = ticks
            release.set()
            with self.assertRaises(asyncio.CancelledError):
                await task
            bg.cancel()
            try:
                await bg
            except asyncio.CancelledError:
                pass
        self.assertGreaterEqual(ticks_while_locked, 3, "main event loop was blocked while closing EventStore")
        self.assertEqual(len(stores), 1)
        self.assertFalse(stores[0].is_open)
        self.assertIsNone(plugin.store)
        self.assertFalse(plugin.events_available)
        self.assertFalse(plugin.public_enabled)
        # close() 在 open() 之前调用时，延迟执行的 open() 也不得重新打开连接
        closed_early = events.EventStore(Path(tmp.name) / "early.db")
        closed_early.close()
        closed_early.open()
        self.assertFalse(closed_early.is_open)

    async def test_cancellation_while_closing_after_event_init_error_aborts_load(self):
        import threading
        bridge_main = _load_bridge_main()

        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        fs = FileProxy(Path(tmp.name), True, True)
        closing = threading.Event()
        release = threading.Event()
        registered = []
        stores = []

        class SlowCloseStore(bridge_main.EventStore):
            def close(self):
                closing.set()
                release.wait(timeout=5)
                super().close()

        def make_store(*args, **kwargs):
            s = SlowCloseStore(*args, **kwargs)
            stores.append(s)
            return s

        ctx = type("Ctx", (), {
            "plugin_id": "p1", "logger": None, "capabilities": frozenset({"events", "public_router"}),
            "events": object(), "get_fs": lambda self: fs,
            "register_router": lambda self, *a, **k: registered.append(a),
        })()
        plugin = bridge_main.McpBridgePlugin()
        with mock.patch.object(bridge_main, "EventStore", side_effect=make_store), \
                mock.patch.object(bridge_main.EventHub, "restore_wakes", side_effect=RuntimeError("corrupt")):
            task = asyncio.create_task(plugin.on_load(ctx))
            await asyncio.to_thread(closing.wait, 2)
            task.cancel()
            with self.assertRaises(asyncio.CancelledError):
                await task
            release.set()
            if plugin._closing_tasks:
                await asyncio.gather(*list(plugin._closing_tasks))
        self.assertEqual(registered, [])
        self.assertEqual(len(stores), 1)
        self.assertFalse(stores[0].is_open)

    async def test_reenable_resets_stale_capability_flags(self):
        bridge_main = _load_bridge_main()

        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        fs = FileProxy(Path(tmp.name), True, True)

        class DummyEvents:
            def subscribe(self, *args, **kwargs):
                return lambda: None

        def make_ctx(caps):
            return type("Ctx", (), {
                "plugin_id": "p1", "logger": None, "capabilities": frozenset(caps),
                "events": DummyEvents() if "events" in caps else None, "get_fs": lambda self: fs,
                "register_router": lambda self, *a, **k: None,
            })()

        plugin = bridge_main.McpBridgePlugin()
        await plugin.on_load(make_ctx({"events", "public_router"}))
        self.assertTrue(plugin.events_available and plugin.public_enabled)
        await plugin.on_unload()
        self.assertFalse(plugin.events_available or plugin.public_enabled)

        # 复用实例再次启用，SQLite 打开失败且缺少 public_router：不得残留上次的 True
        with mock.patch.object(bridge_main.EventStore, "open", side_effect=RuntimeError("db locked")):
            await plugin.on_load(make_ctx({"events"}))
        self.assertFalse(plugin.events_available)
        self.assertIn("db locked", plugin.events_error or "")
        self.assertFalse(plugin.public_enabled)
        self.assertIsNotNone(plugin.public_error)


if __name__ == "__main__":
    unittest.main()
