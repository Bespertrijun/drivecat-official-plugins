"""PrettyServer 实时刷新 tests: paths, hook capture, windows / 补刷 timing, retries, rule validation and routes,
against the local aiohttp fakes in pretty_server_fakes (no real servers).

    /path/to/DriveCat/backend/.venv/bin/python -m unittest tests/test_pretty_server_refresh.py
"""

import asyncio
import importlib.util
import json
import logging
import sqlite3
import sys
import tempfile
import types
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
PLUGIN = ROOT / "plugins/pretty-server"
sys.path.insert(0, str(PLUGIN))
sys.path.insert(0, str(Path(__file__).resolve().parent))

import ps_client
import ps_paths
import ps_refresh
from pretty_server_fakes import PLEX_TOKEN, FakeWorld
from ps_config import ConfigError
from ps_manager import NotFound, Runtime
from ps_scheduler import Scheduler

logging.getLogger("aiohttp.server").setLevel(logging.CRITICAL)
T0 = 1_000_000.0


class PathTests(unittest.TestCase):
    def test_drive_paths(self):
        self.assertEqual(ps_paths.normalize_drive_path(" /影视//剧集/ "), "/影视/剧集")
        self.assertEqual(ps_paths.normalize_drive_path("/"), "/")
        for bad in ("影视", "/a/../b", "/a/./b", "/a\x00b", ""):
            with self.assertRaises(ValueError, msg=bad):
                ps_paths.normalize_drive_path(bad)

    def test_server_paths(self):
        cases = {
            "/mnt/media/tv/": "/mnt/media/tv",
            "d:/Media\\TV\\": "D:\\Media\\TV",
            "D:": "D:\\",
            "\\\\nas\\share\\TV": "\\\\nas\\share\\TV",
            "//nas/share": "\\\\nas\\share",
        }
        for raw, expected in cases.items():
            self.assertEqual(ps_paths.normalize_server_path(raw), expected, raw)
        for bad in ("", "media/tv", "\\\\nas", "/a/../b", "C:\\a\\..\\b", "/a\nb"):
            with self.assertRaises(ValueError, msg=bad):
                ps_paths.normalize_server_path(bad)

    def test_within_join_relative(self):
        self.assertTrue(ps_paths.within("/mnt/tv/Show", "/mnt/tv"))
        self.assertTrue(ps_paths.within("/mnt/tv", "/mnt/tv/"))
        self.assertFalse(ps_paths.within("/mnt/tv2", "/mnt/tv"))
        self.assertFalse(ps_paths.within("/Mnt/tv", "/mnt/tv"))  # POSIX is case-sensitive
        self.assertTrue(ps_paths.within("d:\\media\\tv\\Show", "D:\\Media\\TV"))  # Windows is not
        self.assertTrue(ps_paths.within("D:\\Media", "D:\\"))
        self.assertFalse(ps_paths.within("D:\\Media", "/Media"))
        self.assertTrue(ps_paths.within("/anything", "/"))
        self.assertTrue(ps_paths.overlaps("/mnt", "/mnt/tv"))
        self.assertEqual(ps_paths.relative("/影视", "/影视/剧/S01"), "剧/S01")
        self.assertEqual(ps_paths.relative("/", "/剧"), "剧")
        self.assertEqual(ps_paths.relative("/影视", "/影视"), "")
        self.assertIsNone(ps_paths.relative("/影视", "/影视2/剧"))
        self.assertEqual(ps_paths.join("/mnt/tv", "剧/S01"), "/mnt/tv/剧/S01")
        self.assertEqual(ps_paths.join("/", "剧"), "/剧")
        self.assertEqual(ps_paths.join("D:\\Media", "剧/S01"), "D:\\Media\\剧\\S01")
        self.assertEqual(ps_paths.join("D:\\", "剧"), "D:\\剧")
        self.assertEqual(ps_paths.join("\\\\nas\\share", "剧"), "\\\\nas\\share\\剧")

    def test_backslashes_in_posix_names(self):
        self.assertFalse(ps_paths.is_windows("/media/A\\B"))
        self.assertEqual(ps_paths.normalize_server_path("/media/A\\B/"), "/media/A\\B")
        self.assertTrue(ps_paths.within("/media/tv/A\\B", "/media/tv"))
        self.assertFalse(ps_paths.within("/media/TV/x", "/media/tv"))
        self.assertEqual(ps_paths.join("/media/tv", "A\\B"), "/media/tv/A\\B")

    def test_event_folders_from_the_host(self):
        self.assertEqual(ps_paths.event_folder("影视/剧集"), "/影视/剧集")  # host sync rules need no leading slash
        self.assertEqual(ps_paths.event_folder("/影视/某剧 "), "/影视/某剧 ")  # names are kept verbatim
        self.assertEqual(ps_paths.event_folder(""), "/")
        with self.assertRaises(ValueError):
            ps_paths.event_folder("/a/../b")


class CaptureTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.dir = Path(self.temp.name)
        rules = [{"id": "1" * 12, "enabled": True, "drive_id": 1, "drive_path": "/影视", "server_id": "a" * 12,
                  "server_path": "/mnt", "delay_minutes": 5},
                 {"id": "2" * 12, "enabled": False, "drive_id": 2, "drive_path": "/", "server_id": "a" * 12,
                  "server_path": "/mnt", "delay_minutes": 5}]
        (self.dir / "config.json").write_text(json.dumps({"refresh_rules": rules}), encoding="utf-8")

    def rows(self):
        with sqlite3.connect(self.dir / "state.sqlite3") as db:
            return db.execute("SELECT drive_id, path, name FROM refresh_inbox ORDER BY id").fetchall()

    def test_events_from_both_hooks(self):
        self.assertEqual(ps_refresh.event_from_hook("after_upload", {
            "drive_config_id": 1, "remote_path": "/影视/剧/S01/01.mkv", "filename": "01.mkv"}),
            (1, "/影视/剧/S01", "01.mkv"))
        self.assertEqual(ps_refresh.event_from_hook("after_transfer", {
            "target_drive_id": 3, "target_path": "/影视/剧/S01/", "filename": "02.mkv"}),
            (3, "/影视/剧/S01", "02.mkv"))
        self.assertEqual(ps_refresh.event_from_hook("after_transfer", {
            "target_drive_id": 3, "target_path": "影视/剧", "filename": "x.mkv"}), (3, "/影视/剧", "x.mkv"))
        self.assertEqual(ps_refresh.event_from_hook("after_upload", {
            "drive_config_id": 1, "remote_path": "01.mkv"}), (1, "/", "01.mkv"))
        for name, data in (("after_upload", {"drive_config_id": "1", "remote_path": "/a/b"}),
                           ("after_upload", {"drive_config_id": True, "remote_path": "/a/b"}),
                           ("after_transfer", {"target_drive_id": 1, "target_path": None}),
                           ("after_transfer", {"target_drive_id": 1, "target_path": "/a/../b"}),
                           ("on_error", {"target_drive_id": 1, "target_path": "/a"}),
                           ("after_upload", None)):
            self.assertIsNone(ps_refresh.event_from_hook(name, data), (name, data))

    def test_only_watched_folders_are_recorded_and_never_create_the_database(self):
        event = {"drive_config_id": 1, "remote_path": "/影视/剧/01.mkv", "filename": "01.mkv"}
        self.assertFalse(ps_refresh.capture(self.dir, "after_upload", event))  # plugin never loaded here
        self.assertFalse((self.dir / "state.sqlite3").exists())
        sqlite3.connect(self.dir / "state.sqlite3").close()
        self.assertTrue(ps_refresh.capture(self.dir, "after_upload", event, now=T0))
        self.assertFalse(ps_refresh.capture(self.dir, "after_upload", {**event, "remote_path": "/影视2/01.mkv"}))
        self.assertFalse(ps_refresh.capture(self.dir, "after_upload", {**event, "drive_config_id": 9}))
        self.assertFalse(ps_refresh.capture(self.dir, "after_upload", {**event, "drive_config_id": 2}))  # disabled
        self.assertEqual(self.rows(), [(1, "/影视/剧", "01.mkv")])
        (self.dir / "config.json").write_text("{broken", encoding="utf-8")
        self.assertFalse(ps_refresh.capture(self.dir, "after_upload", event))

    def test_capture_is_not_blocked_by_a_reader(self):
        from ps_state import State
        State(self.dir)  # the plugin creates the database (WAL) on load
        reader = sqlite3.connect(self.dir / "state.sqlite3")
        self.addCleanup(reader.close)
        self.assertEqual(reader.execute("PRAGMA journal_mode").fetchone()[0], "wal")
        reader.execute("BEGIN")
        reader.execute("SELECT COUNT(*) FROM run_logs").fetchone()  # holds a read transaction open
        event = {"drive_config_id": 1, "remote_path": "/影视/剧/01.mkv", "filename": "01.mkv"}
        self.assertTrue(ps_refresh.capture(self.dir, "after_upload", event, now=T0))
        reader.rollback()
        self.assertEqual(len(self.rows()), 1)


def load_main():
    """main.py against the DevRT SDK stubs, i.e. an older host whose HookContext has no logger. sys.modules is
    restored afterwards (main.py re-imports the ps_* modules on load)."""
    sys.path.insert(0, str(ROOT))
    from devrt import stubs
    with patch.dict(sys.modules):
        sys.modules.setdefault("app", types.ModuleType("app"))
        sys.modules.setdefault("app.plugin", types.ModuleType("app.plugin"))
        sys.modules["app.plugin.base"] = stubs
        spec = importlib.util.spec_from_file_location("pretty_server_main_under_test", PLUGIN / "main.py")
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
    return module, stubs


HOOK_EVENT = {"drive_config_id": 1, "remote_path": "/影视/剧/01.mkv", "filename": "01.mkv"}


class HookHandlerTests(unittest.TestCase):
    """on_drive_event: a capture that fails is reported, never raised (three hook failures disable the plugin)."""

    @classmethod
    def setUpClass(cls):
        cls.main, cls.stubs = load_main()

    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.dir = Path(self.temp.name)
        rule = {"id": "1" * 12, "enabled": True, "drive_id": 1, "drive_path": "/影视", "server_id": "a" * 12,
                "server_path": "/mnt", "delay_minutes": 5}
        (self.dir / "config.json").write_text(json.dumps({"refresh_rules": [rule]}), encoding="utf-8")
        (self.dir / "state.sqlite3").mkdir()  # exists, but cannot be opened: the insert fails

    def test_older_host_falls_back_to_stdlib_logging(self):
        ctx = self.stubs.HookContext(hook_name="after_upload", data=HOOK_EVENT)
        self.assertFalse(hasattr(ctx, "logger"))
        with self.assertLogs(self.main.__name__, "WARNING") as logs:
            self.assertIsNone(self.main.on_drive_event(str(self.dir), ctx))
        [line] = logs.output
        self.assertIn("[PrettyServer] 实时刷新：记录「01.mkv」失败（OperationalError: ", line)
        self.assertTrue(line.endswith("这个文件不会触发刷新"))

    def test_newer_host_reports_through_ctx_logger(self):
        lines = []
        ctx = SimpleNamespace(hook_name="after_transfer", logger=SimpleNamespace(warning=lines.append),
                              data={"target_drive_id": 1, "target_path": "/影视/剧", "filename": "02.mkv"})
        with self.assertNoLogs(self.main.__name__):
            self.main.on_drive_event(str(self.dir), ctx)
        self.assertEqual(len(lines), 1)
        self.assertIn("记录「02.mkv」失败（OperationalError", lines[0])

    def test_a_failing_logger_does_not_fail_the_hook(self):
        def broken(_message):
            raise RuntimeError("logger broke")

        ctx = SimpleNamespace(hook_name="after_upload", data=HOOK_EVENT, logger=SimpleNamespace(warning=broken))
        self.assertIsNone(self.main.on_drive_event(str(self.dir), ctx))


class RefreshCase(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.world = FakeWorld()
        await self.world.start()
        self.temp = tempfile.TemporaryDirectory()
        self.drives = [{"id": 1, "name": "115 主盘", "drive_type": "115", "is_active": True},
                       {"id": 2, "name": "备用", "drive_type": "local", "is_active": False}]
        self.runtime = Runtime(self.temp.name, drives=lambda: self.drives)
        await self.runtime.start()
        self.scheduler = Scheduler(self.runtime)
        self.now = T0
        self.runtime.refresher.clock = lambda: self.now
        w = self.world.url
        self.ids = {}
        for body in ({"name": "emby", "type": "emby", "url": f"{w}/emby", "username": "admin", "password": "pw"},
                     {"name": "jf", "type": "jellyfin", "url": f"{w}/jf", "token": "tok"},
                     {"name": "plex", "type": "plex", "url": f"{w}/plex", "token": PLEX_TOKEN}):
            self.ids[body["name"]] = (await self.runtime.add_server(body)).id
        await self.runtime.update_env({"log_level": "DEBUG"})

    async def asyncTearDown(self):
        await self.runtime.close()
        await self.world.stop()
        self.temp.cleanup()

    async def rule(self, server, server_path, drive_path="/影视", delay=5, **extra):
        rule, _warning = await self.runtime.add_refresh_rule({
            "drive_id": 1, "drive_path": drive_path, "server_id": self.ids[server], "server_path": server_path,
            "delay_minutes": delay, **extra})
        return rule

    def event(self, folder, name="01.mkv", at=None, drive=1, hook="after_transfer"):
        data = ({"target_drive_id": drive, "target_path": folder, "filename": name} if hook == "after_transfer" else
                {"drive_config_id": drive, "remote_path": f"{folder}/{name}", "filename": name})
        return ps_refresh.capture(self.runtime.directory, hook, data, now=at if at is not None else self.now)

    async def tick(self, at):
        self.now = at
        await self.runtime.refresher.run()

    def sent(self, flavor="emby"):
        if flavor == "plex":
            return [(w[2], w[3]["path"]) for w in self.world.writes if w[0] == "plex" and w[1] == "refresh"]
        return [w[3]["Updates"][0]["Path"] for w in self.world.writes if w[0] == flavor and w[1] == "media_updated"]

    def queue(self):
        return self.runtime.state.windows()["items"]

    def logs(self, level=None):
        items = self.runtime.state.logs(task_type="refresh", level=level, limit=200)["items"]
        return [(r["level"], r["message"]) for r in reversed(items)]


class WindowTests(RefreshCase):
    async def test_one_window_per_folder_then_a_second_refresh(self):
        await self.rule("emby", "/mnt/media/tv", delay=5)
        self.assertTrue(self.event("/影视/剧/S01", "01.mkv", at=T0, hook="after_upload"))
        self.assertTrue(self.event("/影视/剧/S01", "02.mkv", at=T0 + 100))
        self.assertTrue(self.event("/影视/剧/S02", "01.mkv", at=T0 + 120))
        await self.tick(T0 + 299)  # windows opened, nothing due yet
        self.assertEqual(self.sent(), [])
        rows = {r["path"]: r for r in self.queue()}
        self.assertEqual(rows["/mnt/media/tv/剧/S01"]["files"], 2)
        self.assertEqual(rows["/mnt/media/tv/剧/S01"]["due"], T0 + 300)
        self.assertEqual(rows["/mnt/media/tv/剧/S02"]["due"], T0 + 420)
        self.assertTrue(self.event("/影视/剧/S01", "03.mkv", at=T0 + 299.5))  # still inside the window
        await self.tick(T0 + 330)  # late tick: the file that arrived before the end joins this refresh
        self.assertEqual(self.sent(), ["/mnt/media/tv/剧/S01"])
        first = {r["path"]: r for r in self.queue()}["/mnt/media/tv/剧/S01"]
        self.assertEqual((first["phase"], first["files"], first["due"]), ("second", 3, T0 + 630))
        self.assertTrue(self.event("/影视/剧/S01", "04.mkv", at=T0 + 400))  # after the refresh: a new window
        await self.tick(T0 + 630)
        self.assertEqual(self.sent(), ["/mnt/media/tv/剧/S01", "/mnt/media/tv/剧/S02", "/mnt/media/tv/剧/S01"])
        rows = sorted((r["path"], r["phase"], r["due"]) for r in self.queue())
        self.assertEqual(rows, [("/mnt/media/tv/剧/S01", "first", T0 + 700),
                                ("/mnt/media/tv/剧/S02", "second", T0 + 930)])
        await self.tick(T0 + 1000)  # the new S01 window and the S02 补刷
        await self.tick(T0 + 1300)  # the new S01 window's 补刷
        self.assertEqual(self.queue(), [])
        self.assertEqual(self.sent()[3:], ["/mnt/media/tv/剧/S01", "/mnt/media/tv/剧/S02", "/mnt/media/tv/剧/S01"])
        infos = [m for level, m in self.logs() if level == "INFO"]
        self.assertIn("已通知剧集刷新 /mnt/media/tv/剧/S01（3 个文件）", infos)
        self.assertIn("已通知剧集补刷 /mnt/media/tv/剧/S01", infos)

    async def test_a_file_after_the_window_end_opens_a_new_window_even_before_the_tick(self):
        await self.rule("emby", "/mnt/media/tv", delay=5)
        self.event("/影视/剧", "01.mkv", at=T0)
        await self.tick(T0 + 10)
        self.event("/影视/剧", "02.mkv", at=T0 + 310)  # the window ended at T0+300, the tick comes at T0+330
        await self.tick(T0 + 330)
        rows = sorted((r["phase"], r["files"], r["first_at"], r["due"]) for r in self.queue())
        self.assertEqual(rows, [("first", 1, T0 + 310, T0 + 610), ("second", 1, T0, T0 + 630)])

    async def test_every_matching_server_gets_its_own_folder(self):
        await self.rule("emby", "/mnt/media/tv")
        await self.rule("emby", "/mnt/nas/tv", drive_path="/影视/剧集")  # longer drive path wins for emby
        await self.rule("jf", "d:/media/tv/")
        await self.rule("plex", "/data/tv")
        self.event("/影视/剧集/某剧/S01")
        await self.tick(T0 + 300)
        self.assertEqual(self.sent("emby"), ["/mnt/nas/tv/某剧/S01"])
        self.assertEqual(self.sent("jf"), ["D:\\media\\tv\\剧集\\某剧\\S01"])
        # Plex: every section whose folders contain the path (2 and 4 share /data/tv)
        self.assertEqual(sorted(self.sent("plex")), [("2", "/data/tv/剧集/某剧/S01"), ("4", "/data/tv/剧集/某剧/S01")])

    async def test_folders_outside_every_library_are_not_sent(self):
        await self.rule("emby", "/mnt/media")  # overlaps the libraries, but /mnt/media/其他 is in none
        await self.rule("plex", "/data")
        self.event("/影视/其他")
        await self.tick(T0 + 300)
        self.assertEqual((self.sent("emby"), self.sent("plex")), ([], []))
        self.assertEqual(self.queue(), [])
        warnings = [m for level, m in self.logs("WARNING")]
        self.assertEqual(len(warnings), 2)
        self.assertIn("/mnt/media/其他 不在任何媒体库的文件夹中", warnings[0] + warnings[1])

    async def test_without_admin_rights_emby_is_sent_unchecked(self):
        self.world.folders_status = 403
        _rule, warning = await self.runtime.add_refresh_rule({
            "drive_id": 1, "drive_path": "/影视", "server_id": self.ids["emby"], "server_path": "/anywhere"})
        self.assertIn("没有校验服务器路径", warning)
        self.event("/影视/剧")
        await self.tick(T0 + 300)
        self.assertEqual(self.sent(), ["/anywhere/剧"])

    async def test_rule_changes_and_server_changes_drop_waiting_windows(self):
        emby = await self.rule("emby", "/mnt/media/tv")
        plex = await self.rule("plex", "/data/tv")
        jf = await self.rule("jf", "D:\\Media\\TV")
        self.event("/影视/剧")
        await self.tick(T0 + 10)
        self.assertEqual(len(self.queue()), 3)
        await self.runtime.update_refresh_rule(emby.id, {"delay_minutes": 9})  # delay only: kept
        self.assertEqual(len(self.queue()), 3)
        await self.runtime.update_refresh_rule(emby.id, {"enabled": False})
        await self.runtime.update_refresh_rule(plex.id, {"server_path": "/data/tv2"})  # folders computed before
        self.assertEqual([r["server_id"] for r in self.queue()], [self.ids["jf"]])
        self.event("/影视/剧", "02.mkv")
        await self.tick(T0 + 20)
        self.assertEqual(sorted(r["path"] for r in self.queue()), ["/data/tv2/剧", "D:\\Media\\TV\\剧"])
        await self.runtime.delete_refresh_rule(plex.id)
        self.assertEqual([r["server_id"] for r in self.queue()], [self.ids["jf"]])
        await self.runtime.update_server(self.ids["jf"], {"url": f"{self.world.url}/jf/", "token": "tok"})
        self.assertEqual(len(self.queue()), 1)  # same endpoint
        await self.runtime.update_server(self.ids["jf"], {"url": f"{self.world.url}/emby", "token": "tok"})
        self.assertEqual(self.queue(), [])  # re-pointed
        self.assertIsNotNone(self.runtime.config.refresh_rule(jf.id))
        with self.assertRaisesRegex(ConfigError, "实时刷新规则"):
            await self.runtime.delete_server(self.ids["jf"])

    async def test_a_pass_does_not_send_paths_from_an_edited_rule_or_a_repointed_server(self):
        await self.rule("emby", "/mnt/media/tv")
        await self.rule("plex", "/data/tv")
        self.event("/影视/剧")
        await self.tick(T0 + 10)
        # as seen by a pass that runs between the config swap and _commit dropping the windows
        data = self.runtime.config.model_dump()
        data["refresh_rules"][0]["server_path"] = "/mnt/nas/tv"
        data["servers"][2]["url"] = self.world.url + "/plex2"
        self.runtime.config = type(self.runtime.config).model_validate(data)
        await self.tick(T0 + 300)
        self.assertEqual((self.sent(), self.sent("plex"), self.queue()), ([], [], []))

    async def test_backslash_in_a_drive_folder_name_on_a_posix_server(self):
        await self.rule("emby", "/mnt/media/tv")
        self.event("/影视/A\\B")
        await self.tick(T0 + 300)
        self.assertEqual(self.sent(), ["/mnt/media/tv/A\\B"])

    async def test_deleted_rule_windows_left_in_the_queue_are_dropped_when_due(self):
        rule = await self.rule("emby", "/mnt/media/tv")
        self.event("/影视/剧")
        await self.tick(T0 + 10)
        data = self.runtime.config.model_dump()
        data["refresh_rules"] = []
        self.runtime.config = type(self.runtime.config).model_validate(data)  # as if removed without _commit
        await self.tick(T0 + 300)
        self.assertEqual((self.sent(), self.queue()), ([], []))
        self.assertIsNone(self.runtime.config.refresh_rule(rule.id))


class RetryTests(RefreshCase):
    async def test_server_errors_retry_three_times_then_wait_for_the_user(self):
        await self.rule("emby", "/mnt/media/tv")
        self.event("/影视/剧/S01")
        self.event("/影视/剧/S02")
        self.world.refresh_status = 500
        await self.tick(T0 + 300)
        # one failing request per server per run: the other folder shares the failure
        self.assertEqual(len(self.sent()), 1)
        self.assertEqual([(r["status"], r["attempts"], r["due"]) for r in self.queue()],
                         [("retry", 1, T0 + 330), ("retry", 1, T0 + 330)])
        await self.tick(T0 + 330)
        self.assertEqual({(r["attempts"], r["due"]) for r in self.queue()}, {(2, T0 + 450)})
        await self.tick(T0 + 450)
        self.assertEqual({(r["attempts"], r["due"]) for r in self.queue()}, {(3, T0 + 1050)})
        await self.tick(T0 + 1050)
        rows = self.queue()
        self.assertEqual({(r["status"], r["attempts"]) for r in rows}, {("failed", 4)})
        self.assertIn("HTTP 500", rows[0]["error"])
        errors = [m for level, m in self.logs("ERROR")]
        self.assertEqual(len(errors), 2)
        await self.tick(T0 + 5000)  # failed rows wait for the user
        self.assertEqual(len(self.sent()), 4)
        self.world.refresh_status = None
        self.now = T0 + 6000
        await self.runtime.retry_window(rows[0]["id"])
        with self.assertRaises(NotFound):
            await self.runtime.retry_window(rows[0]["id"])  # no longer failed
        await self.tick(T0 + 6000)
        statuses = sorted((r["status"], r["phase"]) for r in self.queue())
        self.assertEqual(statuses, [("failed", "first"), ("waiting", "second")])
        await self.runtime.cancel_window(rows[1]["id"])
        with self.assertRaises(NotFound):
            await self.runtime.cancel_window(rows[1]["id"])

    async def test_429_is_retried(self):
        await self.rule("emby", "/mnt/media/tv")
        self.event("/影视/剧")
        self.world.refresh_status = 429
        await self.tick(T0 + 300)
        self.assertEqual([(r["status"], r["attempts"]) for r in self.queue()], [("retry", 1)])

    async def test_a_wrong_password_is_not_retried(self):
        await self.rule("emby", "/mnt/media/tv")
        self.event("/影视/剧")
        await self.runtime.update_server(self.ids["emby"], {"password": "wrong"})  # same endpoint: window kept
        await self.tick(T0 + 300)
        rows = self.queue()
        self.assertEqual([(r["status"], r["attempts"]) for r in rows], [("failed", 1)])
        self.assertIn("登录失败", rows[0]["error"])

    async def test_an_unexpected_error_fails_the_folder_and_the_other_servers_still_go(self):
        await self.rule("emby", "/mnt/media/tv")
        await self.rule("plex", "/data/tv")
        await self.rule("jf", "D:\\Media\\TV")
        self.event("/影视/剧")

        async def broken(client):
            raise AttributeError("'list' object has no attribute 'get'")
        original_plex = ps_client.PlexClient.library_locations
        ps_client.PlexClient.library_locations = broken
        self.addCleanup(setattr, ps_client.PlexClient, "library_locations", original_plex)
        state = self.runtime.state
        original_sent = state.window_sent

        def locked(window_id, phase, now=None):
            if next(r for r in state.windows()["items"] if r["id"] == window_id)["server_id"] == self.ids["emby"]:
                raise sqlite3.OperationalError("database is locked")
            return original_sent(window_id, phase, now)
        state.window_sent = locked
        await self.tick(T0 + 300)
        rows = {r["server_id"]: r for r in self.queue()}
        self.assertEqual((rows[self.ids["plex"]]["status"], rows[self.ids["plex"]]["attempts"]), ("failed", 1))
        self.assertIn("AttributeError", rows[self.ids["plex"]]["error"])
        self.assertEqual(rows[self.ids["jf"]]["phase"], "second")  # after the failing servers
        self.assertEqual(rows[self.ids["emby"]]["phase"], "first")  # its pass broke: still due, tried next tick

    async def test_client_errors_fail_at_once(self):
        await self.rule("plex", "/data/tv")
        self.event("/影视/剧")
        self.world.refresh_status = 400
        await self.tick(T0 + 300)
        self.assertEqual([(r["status"], r["attempts"]) for r in self.queue()], [("failed", 1)])

    async def test_failed_rows_are_pruned_after_a_week(self):
        await self.rule("plex", "/data/tv")
        self.event("/影视/剧")
        self.world.refresh_status = 401
        await self.tick(T0 + 300)
        self.assertEqual(len(self.queue()), 1)
        await self.tick(T0 + 300 + 7 * 86400 + 1)
        self.assertEqual(self.queue(), [])


class RuleTests(RefreshCase):
    async def test_rules_are_checked_against_library_folders(self):
        with self.assertRaisesRegex(ConfigError, "/mnt/media/movies"):
            await self.rule("emby", "/srv/elsewhere")
        await self.rule("emby", "/mnt")  # contains the library folders
        await self.rule("jf", "d:\\media\\tv\\剧集")  # inside, case-insensitive on Windows
        with self.assertRaisesRegex(ConfigError, "重复"):
            await self.rule("jf", "D:\\Media\\TV")
        with self.assertRaisesRegex(ConfigError, "网盘不存在"):
            await self.rule("plex", "/data/tv", drive_id=9)
        with self.assertRaisesRegex(ConfigError, "服务器路径"):
            await self.rule("plex", "data/tv")
        with self.assertRaisesRegex(ConfigError, "延迟"):
            await self.rule("plex", "/data/tv", delay=61)
        self.world.folders_status = 401  # an API key that is not accepted is an error, not "non-admin"
        with self.assertRaisesRegex(ConfigError, "401"):
            await self.rule("jf", "D:\\Media\\TV", drive_path="/其他")
        self.world.folders_status = None
        await self.world.stop()
        with self.assertRaisesRegex(ConfigError, "无法读取服务器的媒体库文件夹"):
            await self.rule("plex", "/data/tv")
        # editing only the delay / switch does not need the server
        rule = self.runtime.config.refresh_rules[0]
        await self.runtime.update_refresh_rule(rule.id, {"delay_minutes": 30, "enabled": False})
        self.assertEqual(self.runtime.config.refresh_rule(rule.id).delay_minutes, 30)

    async def test_routes(self):
        import httpx
        from fastapi import FastAPI
        from ps_routes import build_router
        app = FastAPI()
        app.include_router(build_router(self.runtime), prefix="/ps")
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://t") as c:
            r = await c.get("/ps/refresh/locations", params={"server_id": self.ids["plex"]})
            self.assertEqual(r.json()["libraries"][1]["paths"], ["/data/tv", "/data/tv2"])
            self.world.folders_status = 403
            r = await c.get("/ps/refresh/locations", params={"server_id": self.ids["emby"]})
            self.assertEqual(r.json(), {"readable": False, "libraries": []})
            self.world.folders_status = None
            body = {"drive_id": 1, "drive_path": "/影视", "server_id": self.ids["plex"], "server_path": "/nope"}
            r = await c.post("/ps/refresh/rules", json=body)
            self.assertEqual(r.status_code, 422)
            self.assertIn("/data/movies", r.json()["detail"])
            r = await c.post("/ps/refresh/rules", json={**body, "server_path": "/data/tv"})
            self.assertEqual(r.status_code, 200, r.text)
            self.assertIsNone(r.json()["warning"])
            rule_id = r.json()["rule"]["id"]
            r = await c.put(f"/ps/refresh/rules/{rule_id}", json={"server_path": "\x01"})
            self.assertEqual(r.status_code, 422)
            r = await c.post("/ps/refresh/test", json={"server_id": self.ids["plex"], "path": "/data/tv"})
            self.assertTrue(r.json()["ok"], r.text)
            self.assertEqual(sorted(self.sent("plex")), [("2", "/data/tv"), ("4", "/data/tv")])
            r = await c.post("/ps/refresh/test", json={"server_id": self.ids["plex"], "path": "/srv"})
            self.assertFalse(r.json()["ok"])
            r = await c.post("/ps/refresh/test", json={"server_id": self.ids["plex"], "path": "/data"})
            self.assertFalse(r.json()["ok"])
            self.assertIn("上级目录", r.json()["message"])
            self.assertIn("/data/movies", r.json()["message"])
            self.event("/影视/剧")
            view = (await c.get("/ps/refresh")).json()
            self.assertEqual(view["queue"]["inbox"], 1)
            self.assertEqual(view["rules"][0]["drive_name"], "115 主盘")
            self.assertTrue(view["drives"][0]["is_active"])
            await self.tick(T0 + 1)
            view = (await c.get("/ps/refresh")).json()
            window = view["queue"]["items"][0]
            self.assertEqual((window["server_name"], window["path"]), ("plex", "/data/tv/剧"))
            self.assertEqual((await c.post(f"/ps/refresh/windows/{window['id']}/retry")).status_code, 404)
            self.assertEqual((await c.delete(f"/ps/refresh/windows/{window['id']}")).status_code, 200)
            self.assertEqual((await c.delete(f"/ps/refresh/rules/{rule_id}")).status_code, 200)
            self.assertEqual((await c.delete(f"/ps/refresh/rules/{rule_id}")).status_code, 404)
            labels = (await c.get("/ps/servers")).json()["task_labels"]
            self.assertEqual(labels["refresh"], "实时刷新")

    async def test_drive_list_unavailable(self):
        warnings = []
        self.runtime.logger = type("L", (), {"warning": lambda _, m: warnings.append(m), "info": lambda _, m: None,
                                             "error": lambda _, m: None})()

        def broken():
            raise PermissionError("no")
        self.runtime.drives_provider = broken
        await self.rule("plex", "/data/tv", drive_id=42)  # cannot check the drive: saved
        view = await self.runtime.refresh_view()
        await self.runtime.refresh_view()
        self.assertEqual(len(warnings), 1)  # not once per UI poll
        self.assertIsNone(view["drives"])
        self.assertEqual(view["rules"][0]["drive_name"], "网盘 #42")
        self.assertFalse(view["rules"][0]["drive_missing"])


class SchedulerTests(RefreshCase):
    async def test_tick_runs_one_refresh_pass_at_a_time_and_close_cancels_it(self):
        await self.rule("emby", "/mnt/media/tv")
        self.event("/影视/剧", at=T0 - 600)
        gate = asyncio.Event()
        original = self.runtime.refresher.run

        async def slow():
            await gate.wait()
            await original()
        self.runtime.refresher.run = slow
        await self.scheduler.tick()
        first = self.scheduler._refresh_task
        await self.scheduler.tick()
        self.assertIs(self.scheduler._refresh_task, first)
        gate.set()
        await first
        self.assertEqual(self.sent(), ["/mnt/media/tv/剧"])
        gate.clear()
        await self.scheduler.tick()
        pending = self.scheduler._refresh_task
        await self.scheduler.close()
        self.assertTrue(pending.cancelled())
        await self.scheduler.tick()  # closing: no new pass
        self.assertIs(self.scheduler._refresh_task, pending)

    async def test_a_failing_pass_is_logged_and_the_next_tick_tries_again(self):
        messages = []
        self.runtime.logger = type("L", (), {"error": lambda _, m: messages.append(m),
                                             "info": lambda _, m: None, "warning": lambda _, m: None})()

        async def boom():
            raise sqlite3.OperationalError("locked")
        self.runtime.refresher.run = boom
        await self.scheduler.tick()
        await self.scheduler._refresh_task
        self.assertTrue(any("实时刷新异常：OperationalError" in m for m in messages))


if __name__ == "__main__":
    unittest.main()
