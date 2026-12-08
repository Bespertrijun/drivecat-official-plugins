"""PrettyServer watch-sync tests against stateful fake Plex / Emby servers (pretty_server_sync_fakes).

Run with the DriveCat backend venv:
    /path/to/DriveCat/backend/.venv/bin/python -m unittest tests/test_pretty_server_sync.py
"""

import asyncio
import logging
import sys
import tempfile
import unittest
from pathlib import Path

PLUGIN = Path(__file__).resolve().parents[1] / "plugins/pretty-server"
sys.path.insert(0, str(PLUGIN))
sys.path.insert(0, str(Path(__file__).resolve().parent))

import ps_sync
from pretty_server_sync_fakes import PLEX_TOKEN, START, SyncWorld, emby_iso
from ps_config import ConfigError
from ps_manager import Runtime
from ps_scheduler import Scheduler

logging.getLogger("aiohttp.server").setLevel(logging.CRITICAL)
MIN = 60_000


class HelperTests(unittest.TestCase):
    def test_ids_times_and_matching(self):
        self.assertAlmostEqual(ps_sync.emby_time(emby_iso(START + 0.25)), START + 0.25, places=5)
        self.assertAlmostEqual(ps_sync.emby_time("2023-11-14T22:13:20.1234567Z"), 1700000000.123456, places=5)
        self.assertEqual(ps_sync.emby_time("2023-11-15T06:13:20+08:00"), 1700000000.0)
        self.assertEqual(ps_sync.emby_time("garbage"), 0.0)
        meta = {"guid": "com.plexapp.agents.imdb://tt0133093?lang=en",
                "Guid": [{"id": "tmdb://603"}, {"id": "tvdb://x,1"}, {"id": "imdb://tt0133093"}]}
        self.assertEqual(ps_sync.plex_ids(meta), {"tmdb": "603", "imdb": "tt0133093"})
        self.assertEqual(ps_sync.clean_ids({"Tmdb": "1,tvdb.2", "Imdb": "tt1234567"}.items()), {"imdb": "tt1234567"})
        self.assertTrue(ps_sync.same_title({"tmdb": "1", "imdb": "tt0000001"}, {"imdb": "tt0000001"}))
        self.assertFalse(ps_sync.same_title({"tmdb": "1", "imdb": "tt0000001"}, {"tmdb": "2", "imdb": "tt0000001"}))
        self.assertFalse(ps_sync.same_title({"tvdb": "1"}, {"tmdb": "1"}))

    def test_advance_stops_before_unfinished_and_keeps_ties(self):
        def entry(key, at):
            return ps_sync.Media("movie", key, key, at=at, key=key)

        mark = {"t": 100.0, "keys": ["old"]}
        entries = [entry("c", 130.0), entry("b", 120.0), entry("b2", 120.0), entry("a", 100.0)]
        self.assertEqual(ps_sync.advance(mark, entries, {"a", "b", "b2", "c"}), {"t": 130.0, "keys": ["c"]})
        self.assertEqual(ps_sync.advance(mark, entries, {"a", "b", "c"}), {"t": 120.0, "keys": ["b"]})
        self.assertEqual(ps_sync.advance(mark, entries, {"b", "c"}), {"t": 100.0, "keys": ["old"]})
        self.assertEqual(ps_sync.advance(mark, [], set()), {"t": 100.0, "keys": ["old"]})
        self.assertTrue(ps_sync.is_new(entry("x", 100.0), mark))
        self.assertFalse(ps_sync.is_new(entry("old", 100.0), mark))
        self.assertFalse(ps_sync.is_new(entry("y", 99.0), mark))

    def test_decisions(self):
        def m(played=False, pos=0, last=0.0):
            return ps_sync.Media("movie", "x", "x", played=played, position=pos, last=last)

        self.assertIsNone(ps_sync.full_action(m(True), m(True)))
        self.assertEqual(ps_sync.full_action(m(True), m(pos=5 * MIN)), (1, "played"))
        self.assertEqual(ps_sync.full_action(m(pos=MIN), m(True)), (0, "played"))
        self.assertEqual(ps_sync.full_action(m(pos=MIN), m(pos=10 * MIN)), (0, 10 * MIN))
        self.assertIsNone(ps_sync.full_action(m(pos=MIN), m(pos=MIN + 4000)))
        self.assertIsNone(ps_sync.full_action(m(), m()))
        self.assertIsNone(ps_sync.push_skip_reason(m(True, last=10), m(pos=MIN, last=5)))
        self.assertEqual(ps_sync.push_skip_reason(m(True, last=10), m(pos=MIN, last=20)), "对端的记录更新")
        self.assertEqual(ps_sync.push_skip_reason(m(pos=MIN, last=10), m(True, last=5)), "对端已看")
        self.assertIsNone(ps_sync.push_skip_reason(m(pos=MIN, last=10), m(pos=10 * MIN, last=5)))  # newer wins


class SyncCase(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.world = SyncWorld()
        for kind, name in (("plex", "plexA"), ("emby", "embyA"), ("emby", "embyB"), ("plex", "plexB")):
            self.world.add(kind, name)
        await self.world.start()
        self.temp = tempfile.TemporaryDirectory()
        self.runtime = Runtime(self.temp.name)
        await self.runtime.start()
        self.scheduler = Scheduler(self.runtime)
        self.ids = {}
        for name, server in self.world.servers.items():
            body = {"name": name, "type": server.kind, "url": self.world.url_of(name)}
            body.update({"token": PLEX_TOKEN} if server.kind == "plex" else {"username": "admin", "password": "pw"})
            self.ids[name] = (await self.runtime.add_server(body)).id
        await self.runtime.update_env({"log_level": "DEBUG", "concurrent_num": 4})

    async def asyncTearDown(self):
        await self.runtime.close()
        await self.world.stop()
        self.temp.cleanup()

    def s(self, name):
        return self.world.servers[name]

    async def add_sync(self, a, b, **extra):
        body = {"name": f"{a}-{b}", "server_ids": [self.ids[a], self.ids[b]], "enabled": False, "is_first": False}
        body.update(extra)
        return (await self.runtime.add_sync(body)).id

    async def run_sync(self, task_id, full=False):
        self.runtime.run_sync(task_id, full)
        await asyncio.gather(*self.scheduler._running.values(), return_exceptions=True)
        return self.runtime.state.runs(owner_id=task_id, limit=1)["items"][0]

    def writes(self, since=0):
        return {(w[0], w[1], w[2], w[3]) for w in self.world.writes[since:]}

    def logs(self, level=None):
        return [r["message"] for r in self.runtime.state.logs(level=level, limit=500)["items"]]


class FullSyncTests(SyncCase):
    def seed(self):
        plex, emby = self.s("plexA"), self.s("embyA")
        before = START - 3600
        plex.movie("p1", "电影1", {"tmdb": "1"}, played=True, last=before)
        emby.movie("e1", "电影1", {"tmdb": "1"})
        plex.movie("p2", "电影2", {"tmdb": "2"})
        emby.movie("e2", "电影2", {"tmdb": "2"}, played=True, last=before)
        plex.movie("p3", "电影3", {"tmdb": "3"}, played=True, last=before)
        emby.movie("e3", "电影3", {"tmdb": "3"}, played=True, last=before)
        plex.movie("p4", "电影4", {"tmdb": "4"}, pos=10 * MIN, last=before)
        emby.movie("e4", "电影4", {"tmdb": "4"}, pos=MIN, last=before)
        plex.movie("p5", "电影5", {"tmdb": "5"}, pos=100_000, last=before)
        emby.movie("e5", "电影5", {"tmdb": "5"}, pos=103_000, last=before)
        plex.movie("p6", "电影6", {"imdb": "tt0000006"}, played=True, last=before)
        emby.movie("e6", "电影6", {"tmdb": "6", "imdb": "tt0000006"})
        plex.movie("p7", "无 ID", {}, played=True, last=before)
        plex.movie("p8", "电影8", {"tmdb": "8", "imdb": "tt0000008"}, played=True, last=before)
        emby.movie("e8", "另一部", {"tmdb": "80", "imdb": "tt0000008"})
        emby.show("ecollide", "同号剧集", {"tmdb": "1"})  # TMDB movie 1 and TV 1 are different titles
        emby.episode("ecollide-1", "ecollide", 1, 1)
        plex.show("ps", "剧集", {"tmdb": "1000", "tvdb": "100"})
        emby.show("es", "剧集", {"tvdb": "100"})
        plex.episode("ps-1", "ps", 1, 1, played=True, last=before)
        emby.episode("es-1", "es", 1, 1)
        plex.episode("ps-2", "ps", 1, 2)
        emby.episode("es-2", "es", 1, 2, pos=5 * MIN, last=before)
        plex.episode("ps-3", "ps", 1, 3)
        emby.episode("es-3", "es", 1, 3)
        plex.episode("ps-4", "ps", 2, 1, played=True, last=before)

    async def test_full_rules_plex_emby_then_incremental_echo_is_quiet(self):
        self.seed()
        task_id = await self.add_sync("plexA", "embyA", is_first=True)
        run = await self.run_sync(task_id)  # is_first: the first run is a full sync
        self.assertEqual(self.writes(), {
            ("embyA", "played", "e1", None),
            ("plexA", "played", "p2", None),
            ("embyA", "position", "e4", 10 * MIN),
            ("embyA", "played", "e6", None),
            ("embyA", "played", "es-1", None),  # episode watched on one side only (original bug)
            ("plexA", "position", "ps-2", 5 * MIN),  # episode progress went to the show (original bug)
        })
        self.assertEqual(run["status"], "warning")
        self.assertEqual(run["counts"]["warned"], 1)
        self.assertFalse(self.runtime.config.sync_task(task_id).is_first)
        self.assertTrue(any("无 ID" in m and "刮削 ID" in m for m in self.logs("WARNING")))
        # Our own writes now show up as fresh history / resume entries: they must all be skipped.
        count = len(self.world.writes)
        self.world.tick()
        run = await self.run_sync(task_id)
        self.assertEqual(len(self.world.writes), count, self.world.writes[count:])
        self.assertEqual(run["status"], "success")
        self.assertGreater(run["counts"]["total"], 0)
        self.assertEqual(run["counts"]["changed"], 0)

    async def test_emby_emby_and_plex_plex_full(self):
        self.s("embyA").movie("a", "片", {"tmdb": "9"}, pos=10 * MIN, last=START - 60)
        self.s("embyB").movie("b", "片", {"tmdb": "9"}, pos=2 * MIN, last=START - 30)
        self.s("plexA").movie("pa", "片", {"tmdb": "9"}, played=True, last=START - 60)
        self.s("plexB").movie("pb", "片", {"tmdb": "9"})
        emby_task = await self.add_sync("embyA", "embyB")
        plex_task = await self.add_sync("plexA", "plexB")
        await self.run_sync(emby_task, full=True)
        await self.run_sync(plex_task, full=True)
        self.assertEqual(self.writes(), {("embyB", "position", "b", 10 * MIN), ("plexB", "played", "pb", None)})

    async def test_cancel_keeps_is_first_and_saves_nothing(self):
        self.seed()
        task_id = await self.add_sync("plexA", "embyA", is_first=True)
        gate = self.world.hold = asyncio.Event()
        self.runtime.run_sync(task_id)
        while not self.world.requests:
            await asyncio.sleep(0.01)
        await self.runtime.cancel_sync(task_id)
        gate.set()
        run = self.runtime.state.runs(owner_id=task_id, limit=1)["items"][0]
        self.assertEqual(run["status"], "cancelled")
        self.assertTrue(self.runtime.config.sync_task(task_id).is_first)
        self.assertIsNone(self.runtime.state.watermark(task_id, ps_sync_pair(self.runtime, task_id)))


    async def test_copies_end_at_the_best_state_among_them(self):
        plex, emby = self.s("plexA"), self.s("embyA")
        plex.movie("p", "片", {"tmdb": "9"})
        emby.movie("e-hd", "片", {"tmdb": "9"}, pos=10 * MIN, last=START - 60)  # listed first
        emby.movie("e-4k", "片", {"tmdb": "9"}, pos=20 * MIN, last=START - 60)
        task_id = await self.add_sync("plexA", "embyA")
        await self.run_sync(task_id, full=True)
        self.assertEqual(self.writes(), {("plexA", "position", "p", 20 * MIN), ("embyA", "position", "e-hd", 20 * MIN)})

    async def test_first_round_after_a_large_full_sync_does_not_warn(self):
        plex, emby = self.s("plexA"), self.s("embyA")
        for n in range(ps_sync.CAP + 5):
            plex.movie(f"p{n}", f"片{n}", {"tmdb": str(n + 1)}, played=True, last=START - 3600)
            emby.movie(f"e{n}", f"片{n}", {"tmdb": str(n + 1)})
        task_id = await self.add_sync("plexA", "embyA", is_first=True)
        await self.run_sync(task_id)
        self.assertEqual(len(self.world.writes), ps_sync.CAP + 5)
        self.world.tick()
        run = await self.run_sync(task_id)  # re-reads the full sync's own writes
        self.assertEqual((run["counts"]["total"], run["counts"]["changed"]), (ps_sync.CAP, 0))
        self.assertFalse(any("超过" in m for m in self.logs("WARNING")))
        self.assertTrue(any("全量同步后" in m for m in self.logs("INFO")))

    async def test_repointing_a_server_cancels_its_running_sync(self):
        self.seed()
        task_id = await self.add_sync("plexA", "embyA", is_first=True)
        gate = self.world.hold = asyncio.Event()
        self.runtime.run_sync(task_id)
        while not self.world.requests:
            await asyncio.sleep(0.01)
        await self.runtime.update_server(self.ids["embyA"], {"url": self.world.url_of("embyB"), "password": "pw"})
        gate.set()
        await asyncio.gather(*self.scheduler._running.values(), return_exceptions=True)
        run = self.runtime.state.runs(owner_id=task_id, limit=1)["items"][0]
        self.assertEqual(run["status"], "cancelled")
        self.assertTrue(self.runtime.config.sync_task(task_id).is_first)  # the new endpoint still gets a full sync

    async def test_music_rows_do_not_reset_the_start_point(self):
        plex = self.s("plexA")
        for n in range(30):
            plex.movie(f"m{n}", f"片{n}", {"tmdb": str(n + 1)})
            plex.play(f"m{n}", at=START - 86400 + n)
        for n in range(ps_sync.PAGE + 5):  # the newest history page holds no movie or episode
            plex._add(f"t{n}", "track", f"歌{n}", 200_000)
            plex.play(f"t{n}", at=START - 600 + n)
        task_id = await self.add_sync("plexA", "embyA")
        await self.run_sync(task_id)  # baseline
        marks = self.runtime.state.watermark(task_id, ps_sync_pair(self.runtime, task_id))["marks"]
        self.assertEqual(marks["0:viewed"]["t"], START - 600 + ps_sync.PAGE + 4)
        self.world.tick()
        before = len(self.world.requests)
        run = await self.run_sync(task_id)
        self.assertEqual(run["summary"], ps_sync.QUIET_NOTE)
        self.assertEqual(self.world.writes, [])
        self.assertLess(len(self.world.requests) - before, 8)


def ps_sync_pair(runtime, task_id):
    import ps_config
    return ps_config.sync_pair_key(runtime.config.sync_task(task_id), runtime.config)


class IncrementalTests(SyncCase):
    async def asyncSetUp(self):
        await super().asyncSetUp()
        plex, emby = self.s("plexA"), self.s("embyA")
        for n in range(1, 6):
            plex.movie(f"p{n}", f"电影{n}", {"tmdb": str(n)})
            emby.movie(f"e{n}", f"电影{n}", {"tmdb": str(n)})
        plex.show("ps", "剧集", {"tvdb": "100"})
        emby.show("es", "剧集", {"tvdb": "100"})
        for n in (1, 2):
            plex.episode(f"ps-{n}", "ps", 1, n)
            emby.episode(f"es-{n}", "es", 1, n)
        plex.movie("old", "旧记录", {"tmdb": "77"}, played=True, last=START - 86400)  # before the start point
        plex.history.append((99, "old", int(START - 86400)))
        self.task = await self.add_sync("plexA", "embyA")
        run = await self.run_sync(self.task)
        self.assertEqual(run["summary"], ps_sync.FIRST_NOTE)
        self.assertEqual(self.world.writes, [])

    async def test_both_directions_newer_wins_and_no_echo(self):
        plex, emby = self.s("plexA"), self.s("embyA")
        self.world.tick()
        plex.play("p1")  # finished on Plex
        emby.play("e2", pos=20 * MIN)  # in progress on Emby
        plex.play("ps-2", pos=7 * MIN)  # episode in progress on Plex
        run = await self.run_sync(self.task)
        self.assertEqual(self.writes(), {("embyA", "played", "e1", None), ("plexA", "position", "p2", 20 * MIN),
                                         ("embyA", "position", "es-2", 7 * MIN)})
        self.assertEqual(run["counts"]["changed"], 3)
        count = len(self.world.writes)
        self.world.tick()
        run = await self.run_sync(self.task)  # the three writes come back as new entries: all skipped
        self.assertEqual(len(self.world.writes), count)
        self.assertEqual(run["counts"]["changed"], 0)
        self.world.tick()
        emby.play("e2", pos=5 * MIN)  # rewound on Emby: the newer state wins even though it is shorter
        run = await self.run_sync(self.task)
        self.assertEqual(self.writes(count), {("plexA", "position", "p2", 5 * MIN)})
        count = len(self.world.writes)
        self.world.tick()
        emby.play("e3")  # watched on Emby ...
        self.world.tick()
        plex.play("p3", pos=3 * MIN)  # ... then restarted on Plex: the newer Plex state is kept, and
        await self.run_sync(self.task)  # Emby is never un-watched
        self.assertEqual(self.writes(count), set())
        self.assertTrue(self.s("embyA").items["e3"]["played"])
        self.assertEqual(self.s("plexA").items["p3"]["pos"], 3 * MIN)

    async def test_positions_the_target_would_turn_into_watched_are_skipped(self):
        plex, emby = self.s("plexA"), self.s("embyA")
        plex.movie("p-nort", "无片长", {"tmdb": "90"})
        emby._add("e-nort", "movie", "无片长", 0, {"tmdb": "90"})  # no runtime yet (e.g. strm before first play)
        plex._add("p-short", "movie", "短片", 240_000, {"tmdb": "91"})
        emby._add("e-short", "movie", "短片", 240_000, {"tmdb": "91"})
        self.world.tick()
        plex.play("p-nort", pos=30 * MIN)
        plex.play("p-short", pos=MIN)
        plex.play("p1", pos=115 * MIN)  # 96 %
        plex.play("p4", pos=3 * MIN)  # 2.5 %: Emby would drop it
        emby.play("e3", pos=110 * MIN)  # 92 %: Plex would mark it watched
        emby.play("e2", pos=2 * MIN)  # Plex keeps short positions
        await self.run_sync(self.task)
        self.assertEqual(self.writes(), {("plexA", "position", "p2", 2 * MIN)})
        infos = "\n".join(self.logs("INFO"))
        for text in ("没有片长信息", "不足 5 分钟", "超过片长的 90%", "不足片长的 5%"):
            self.assertIn(text, infos)

    async def test_failed_entry_is_retried_then_given_up(self):
        plex = self.s("plexA")
        self.world.tick()
        plex.play("p1")
        plex.play("p2")
        self.world.fail_writes.add(("embyA", "e1"))
        run = await self.run_sync(self.task)
        self.assertEqual(run["status"], "partial")
        self.assertIn(("embyA", "played", "e2", None), self.writes())
        attempts = 1
        for _ in range(ps_sync.MAX_ATTEMPTS):
            self.world.tick()
            before = len([r for r in self.world.requests if r[2].endswith("/PlayedItems/e1")])
            await self.run_sync(self.task)
            tried = len([r for r in self.world.requests if r[2].endswith("/PlayedItems/e1")]) > before
            attempts += tried
        self.assertEqual(attempts, ps_sync.MAX_ATTEMPTS)  # retried until the cap, then dropped
        self.assertTrue(any("已放弃" in m for m in self.logs("ERROR")))
        self.assertEqual(len([w for w in self.world.writes if w[2] == "e2"]), 1)  # the success is not redone

    async def test_server_down_fails_without_moving_the_watermark(self):
        pair = ps_sync_pair(self.runtime, self.task)
        before = self.runtime.state.watermark(self.task, pair)
        self.world.tick()
        self.s("plexA").play("p1")
        self.world.down.add("embyA")
        run = await self.run_sync(self.task)
        self.assertEqual(run["status"], "failed")
        self.assertIn("503", run["error"])
        self.assertEqual(self.runtime.state.watermark(self.task, pair), before)
        self.world.down.clear()
        await self.run_sync(self.task)
        self.assertIn(("embyA", "played", "e1", None), self.writes())

    async def test_deleted_items_missing_titles_and_cap(self):
        plex, emby = self.s("plexA"), self.s("embyA")
        self.world.tick()
        plex.movie("gone", "已删除", {"tmdb": "5"})
        plex.play("gone")
        del plex.items["gone"]  # history row survives the item
        plex.movie("lonely", "只在 Plex", {"tmdb": "4242"})
        plex.play("lonely")
        for n in range(205):
            emby.movie(f"bulk{n}", f"批量{n}", {"tmdb": str(10_000 + n)})
            emby.play(f"bulk{n}", at=self.world.now + n / 10)
        run = await self.run_sync(self.task)
        self.assertEqual(run["status"], "success")
        warnings = self.logs("WARNING")
        self.assertTrue(any("超过 200 条" in m for m in warnings), warnings)
        infos = self.logs("INFO")
        self.assertTrue(any("已不在媒体库中" in m for m in infos))
        self.assertTrue(any("只在 Plex" in m and "未找到" in m for m in infos))
        self.assertEqual(self.world.writes, [])


class SchedulingTests(SyncCase):
    async def test_quiet_checks_stay_out_of_the_run_history(self):
        now = [START]
        scheduler = Scheduler(self.runtime, clock=lambda: now[0])
        self.s("plexA").movie("p1", "电影", {"tmdb": "1"})
        self.s("embyA").movie("e1", "电影", {"tmdb": "1"})
        task_id = await self.add_sync("plexA", "embyA", enabled=True, interval_minutes=2)
        key = f"sync:{task_id}"
        self.assertEqual(scheduler.next_runs()[key], START + 120)

        async def tick(at):
            now[0] = at
            await scheduler.tick()
            await asyncio.gather(*scheduler._running.values(), return_exceptions=True)

        await tick(START + 120)  # first check: records the start point (kept: worth showing once)
        self.assertEqual(self.runtime.state.runs(owner_id=task_id)["total"], 1)
        await tick(START + 240)  # nothing new: status line only
        self.assertEqual(self.runtime.state.runs(owner_id=task_id)["total"], 1)
        state = self.runtime.state.task_states()[key]
        self.assertEqual((state["status"], state["summary"]), ("success", ps_sync.QUIET_NOTE))
        self.world.now = START + 300
        self.s("plexA").play("p1")
        await tick(START + 360)
        runs = self.runtime.state.runs(owner_id=task_id)["items"]
        self.assertEqual(len(runs), 2)
        self.assertEqual(runs[0]["counts"]["changed"], 1)
        await scheduler.close()

    async def test_routes_and_validation(self):
        import httpx
        from fastapi import FastAPI
        from ps_routes import build_router
        app = FastAPI()
        app.include_router(build_router(self.runtime), prefix="/ps")
        plex, emby = self.ids["plexA"], self.ids["embyA"]
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://t") as c:
            r = await c.post("/ps/sync-tasks", json={"name": "家里", "server_ids": [plex, emby]})
            self.assertEqual(r.status_code, 200, r.text)
            task = r.json()["task"]
            self.assertTrue(task["enabled"] and task["is_first"])
            r = await c.post("/ps/sync-tasks", json={"name": "家里", "server_ids": [plex, emby]})
            self.assertEqual(r.status_code, 422)
            r = await c.post("/ps/sync-tasks", json={"name": "x", "server_ids": [plex, plex]})
            self.assertEqual(r.status_code, 422)
            r = await c.post("/ps/sync-tasks", json={"name": "x", "server_ids": [plex, emby], "interval_minutes": 0})
            self.assertEqual(r.status_code, 422)
            self.assertIn("同步间隔", r.json()["detail"])
            r = await c.post(f"/ps/sync-tasks/{task['id']}/run", json={"full": True})
            self.assertEqual(r.json()["started"], [f"sync:{task['id']}"])
            r = await c.post(f"/ps/sync-tasks/{task['id']}/run", json={})
            self.assertEqual(r.status_code, 422)  # still running
            await asyncio.gather(*self.scheduler._running.values())
            listing = (await c.get("/ps/sync-tasks")).json()
            item = listing["tasks"][0]
            self.assertEqual(item["state"]["status"], "success")
            self.assertFalse(item["is_first"])
            self.assertIsNotNone(item["watermark_at"])
            self.assertEqual([s["name"] for s in item["servers"]], ["plexA", "embyA"])
            self.assertEqual({s["name"]: s["sync_ok"] for s in listing["servers"]}["embyA"], True)
            # Changing the pair resets the watermarks.
            r = await c.put(f"/ps/sync-tasks/{task['id']}", json={"server_ids": [plex, self.ids["embyB"]]})
            self.assertEqual(r.status_code, 200, r.text)
            self.assertIsNone((await c.get("/ps/sync-tasks")).json()["tasks"][0]["watermark_at"])
            r = await c.delete(f"/ps/servers/{self.ids['embyB']}")
            self.assertEqual(r.status_code, 422)
            r = await c.post(f"/ps/sync-tasks/{task['id']}/cancel")
            self.assertEqual(r.json(), {"ok": True, "cancelled": 0})
            r = await c.delete(f"/ps/sync-tasks/{task['id']}")
            self.assertEqual(r.status_code, 200)
            self.assertIsNone(self.runtime.state.watermark_times().get(task["id"]))
            self.assertNotIn(f"sync:{task['id']}", self.runtime.state.task_states())
            r = await c.post(f"/ps/sync-tasks/{task['id']}/run", json={})
            self.assertEqual(r.status_code, 404)
            logs = (await c.get("/ps/servers")).json()["task_labels"]
            self.assertEqual(logs["synctask"], "观看同步")

    async def test_emby_without_login_cannot_sync(self):
        await self.runtime.update_server(self.ids["embyB"], {"name": "embyB", "type": "emby",
                                                             "url": self.world.url_of("embyB"), "token": "tok",
                                                             "username": ""})
        with self.assertRaises(ConfigError):
            await self.add_sync("plexA", "embyB", enabled=True)
        task_id = await self.add_sync("plexA", "embyB")
        with self.assertRaises(ConfigError) as caught:
            self.runtime.run_sync(task_id)
        self.assertIn("账号登录", str(caught.exception))
        view = await self.runtime.sync_view()
        self.assertTrue(view["tasks"][0]["problems"])


if __name__ == "__main__":
    unittest.main()
