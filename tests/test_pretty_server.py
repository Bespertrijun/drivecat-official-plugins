"""PrettyServer plugin tests against local aiohttp fakes of Plex / Emby / Jellyfin (no real servers).

Run with the DriveCat backend venv (fastapi, pydantic, aiohttp, apscheduler, PyYAML):
    /path/to/DriveCat/backend/.venv/bin/python -m unittest tests/test_pretty_server.py
"""

import asyncio
import base64
import json
import logging
import os
import stat
import sys
import tempfile
import unittest
from datetime import datetime
from pathlib import Path

from aiohttp import web

PLUGIN = Path(__file__).resolve().parents[1] / "plugins/pretty-server"
sys.path.insert(0, str(PLUGIN))
sys.path.insert(0, str(Path(__file__).resolve().parent))

import ps_config
import ps_cron
import ps_import
import ps_text
from pretty_server_fakes import (
    EXTRA_PEOPLE,
    PLEX_TOKEN,
    TMDB_KEY,
    FakeWorld,
)
from ps_client import (
    EmbyClient,
    JellyfinClient,
    MediaError,
    PlexClient,
    test_server,
)
from ps_config import Config, ConfigError, Server
from ps_manager import Runtime
from ps_scheduler import Scheduler
from ps_state import State

SECRET = "super-secret-token-value"
logging.getLogger("aiohttp.server").setLevel(logging.CRITICAL)  # cancelled requests are expected here


def server(**overrides):
    data = {"id": "a" * 12, "name": "emby1", "type": "emby", "url": "http://127.0.0.1:1",
            "token": "", "username": "admin", "password": "pw"}
    data.update(overrides)
    return Server.model_validate(data)


class FakeMedia:
    """One aiohttp app emulating the endpoints the plugin uses on all three server types."""

    def __init__(self):
        self.requests = []
        self.emby_tokens = {"emby-access"}
        self.fail_next_401 = False
        self.redirect = False
        self.rotate = False  # every login revokes the previous token (Jellyfin-style per-device tokens)
        self.logins = 0
        app = web.Application()
        app.router.add_route("*", "/{tail:.*}", self.handle)
        self.app = app

    async def start(self):
        self.runner = web.AppRunner(self.app)
        await self.runner.setup()
        site = web.TCPSite(self.runner, "127.0.0.1", 0)
        await site.start()
        self.port = site._server.sockets[0].getsockname()[1]
        self.url = f"http://127.0.0.1:{self.port}"

    async def stop(self):
        await self.runner.cleanup()

    async def handle(self, request):
        body = await request.text()
        self.requests.append((request.method, request.path, dict(request.query), dict(request.headers), body))
        path = request.path
        if self.redirect:
            raise web.HTTPFound("https://elsewhere.example/")
        if path == "/html":
            return web.Response(text="<html>landing page</html>", content_type="text/html")
        if path == "/list":
            return web.json_response([1, 2])
        # Plex
        if path == "/" or path.startswith("/library/sections"):
            if request.headers.get("X-Plex-Token") != "plex-token":
                return web.Response(status=401)
            if path == "/":
                return web.json_response({"MediaContainer": {"friendlyName": "MyPlex", "version": "1.40"}})
            return web.json_response({"MediaContainer": {"Directory": [
                {"key": "1", "title": "电影", "type": "movie"}, {"key": "2", "title": "新番", "type": "show"}]}})
        # Emby (prefix /emby) and Jellyfin (no prefix)
        flavor = "emby" if path.startswith("/emby/") else "jellyfin"
        sub = path[len("/emby"):] if flavor == "emby" else path
        if sub == "/Users/AuthenticateByName" and request.method == "POST":
            data = json.loads(body)
            if data.get("Username") == "admin" and data.get("Pw") == "pw":
                self.logins += 1
                token = "emby-access"
                if self.rotate:
                    token = f"emby-access-{self.logins}"
                    await asyncio.sleep(0.05)
                    self.emby_tokens = {token}
                return web.json_response({"AccessToken": token, "User": {"Id": "uid1"}})
            return web.Response(status=401)
        token = request.headers.get("X-Emby-Token")
        if flavor == "jellyfin":
            auth = request.headers.get("Authorization", "")
            token = auth.split('Token="', 1)[1].split('"', 1)[0] if 'Token="' in auth else None
        if self.fail_next_401:
            self.fail_next_401 = False
            return web.Response(status=401)
        if token not in self.emby_tokens:
            return web.Response(status=401)
        if sub == "/System/Info":
            return web.json_response({"ServerName": f"My{flavor}", "Version": "4.8"})
        if sub in ("/Users/uid1/Views", "/Library/MediaFolders"):
            return web.json_response({"Items": [{"Id": "lib-movie", "Name": "电影", "CollectionType": "movies"},
                                                {"Id": "lib-tv", "Name": "电视节目", "CollectionType": "tvshows"},
                                                {"Id": "lib-mix", "Name": "混合"}]})
        return web.Response(status=404)


class FakeMediaCase(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.fake = FakeMedia()
        await self.fake.start()

    async def asyncTearDown(self):
        await self.fake.stop()


# ── text ──

class TextTests(unittest.TestCase):
    def test_sort_values_matches_original_rules(self):
        phrases = {"九重天": "jct", "神藏": "sz"}
        self.assertEqual(ps_text.sort_values("九重天之神藏", phrases, "123"),
                         ("jctzsz", "jctzsz", "jctzsz,tmdbid=123,123"))
        self.assertEqual(ps_text.sort_values("2001太空漫游", {}, "62"),
                         ("2001tkmy-tkmy", "2", "2001tkmy,tkmy,2001tkmytkmy,tmdbid=62,62"))
        self.assertIsNone(ps_text.sort_values("!!!", {}))
        self.assertIsNone(ps_text.sort_values("", {}))

    def test_custom_phrases_are_isolated_per_call(self):
        self.assertEqual(ps_text.sort_values("神藏", {"神藏": "sz"})[0], "sz")
        # A draft table must not leak into a later call that does not use it (no pypinyin globals).
        self.assertEqual(ps_text.sort_values("神藏", {})[0], "sc")
        self.assertEqual(ps_text.sort_values("神藏", {"神": "x"})[0], "xc")

    def test_phrase_validation(self):
        self.assertEqual(ps_text.normalize_phrases({" 九重天 ": "JCT"}), {"九重天": "jct"})
        for bad in ({"": "a"}, {"a b": "x"}, {"九": "j-k"}, {"九": ""}):
            with self.assertRaises(ValueError):
                ps_text.normalize_phrases(bad)

    def test_opencc_111_reference_case(self):
        source = "曾經有一份真誠的愛情放在我面前，我沒有珍惜，等我失去的時候我才後悔莫及。"
        self.assertEqual(ps_text.to_simplified(source), "曾经有一份真诚的爱情放在我面前，我没有珍惜，等我失去的时候我才后悔莫及。")

    def test_alias_selection_requires_simplified_chinese(self):
        self.assertEqual(ps_text.pick_simplified_alias(["Andy Lau", "劉德華", "刘德华", "华仔"]), "刘德华")
        self.assertIsNone(ps_text.pick_simplified_alias(["劉德華", "Andy"]))
        self.assertEqual(ps_text.pick_simplified_alias(["克里斯·埃文斯"]), "克里斯·埃文斯")
        self.assertIsNone(ps_text.pick_simplified_alias([""]))

    def test_chinese_checks(self):
        self.assertTrue(ps_text.has_chinese_no_japanese("千与千寻"))
        self.assertFalse(ps_text.has_chinese_no_japanese("千と千尋の神隠し"))
        self.assertFalse(ps_text.has_chinese_no_japanese("Spirited Away"))


class CronTests(unittest.TestCase):
    def test_five_fields_only_and_monday_is_zero(self):
        for bad in ("@daily", "0 0 6 * * *", "61 * * * *", ""):
            with self.assertRaises(ValueError):
                ps_cron.normalize(bad)
        fire = ps_cron.next_fire("0 6 * * 0", count=1)[0]
        self.assertEqual(fire.weekday(), 0)

    def test_next_fire_is_strictly_after(self):
        first = ps_cron.next_fire("*/5 * * * *", count=1)[0]
        second = ps_cron.next_fire("*/5 * * * *", after=first, count=1)[0]
        self.assertEqual((second - first).total_seconds(), 300)
        self.assertEqual(len(ps_cron.next_fire("0 6 * * *", count=3)), 3)


# ── config ──

class ConfigTests(unittest.TestCase):
    def test_blank_secrets_reused_only_for_same_endpoint_type_and_user(self):
        existing = server(token=SECRET, url="http://10.0.0.2:8096")
        same = ps_config.merge_server(existing, {"url": "http://10.0.0.2:8096/emby", "username": "admin"})
        self.assertEqual((same.token, same.password), (SECRET, "pw"))
        with self.assertRaises(ConfigError) as ctx:
            ps_config.merge_server(existing, {"url": "http://evil.example:8096", "username": "admin"})
        self.assertNotIn(SECRET, str(ctx.exception))
        with self.assertRaises(ConfigError):
            ps_config.merge_server(existing, {"url": "https://10.0.0.2:8096", "username": "admin"})
        other_user = ps_config.merge_server(existing, {"username": "bob", "password": "new"})
        self.assertEqual((other_user.password, other_user.token), ("new", ""))  # R1: nothing follows a new user
        with self.assertRaises(ConfigError):  # changed user without password and no token reuse path
            ps_config.merge_server(server(url="http://10.0.0.2:8096"), {"username": "bob"})
        with self.assertRaises(ConfigError):  # login mode after a type change needs the password again
            ps_config.merge_server(existing, {"type": "jellyfin", "token": "jf"})
        jellyfin = ps_config.merge_server(existing, {"type": "jellyfin", "token": "jf", "username": ""})
        self.assertEqual((jellyfin.token, jellyfin.password), ("jf", ""))
        cleared = ps_config.merge_server(existing, {"clear_token": True})
        self.assertEqual(cleared.token, "")

    def test_plex_rules_and_unsupported_tasks(self):
        with self.assertRaises(ConfigError):
            ps_config.merge_server(None, {"name": "p", "type": "plex", "url": "http://x:32400"})
        plex = ps_config.merge_server(None, {"name": "p", "type": "plex", "url": "http://x:32400", "token": "t",
                                             "username": "ignored", "password": "ignored"})
        self.assertEqual((plex.username, plex.password), ("", ""))
        data = plex.model_dump()
        data["tasks"]["mergetask"]["enabled"] = True
        with self.assertRaises(ConfigError):
            ps_config.validate(Server, data)

    def test_url_validation(self):
        for bad in ("ftp://x", "http://u:p@x", "http://x/?a=1", "x:8096", "http://x:99999"):
            with self.assertRaises(ConfigError):
                ps_config.merge_server(None, {"name": "e", "type": "emby", "url": bad, "token": "t"})

    def test_validation_message_never_echoes_input(self):
        with self.assertRaises(ConfigError) as ctx:
            ps_config.merge_server(None, {"name": "e", "type": "emby", "url": "http://x", "token": SECRET * 30})
        self.assertNotIn(SECRET, str(ctx.exception))
        self.assertIn("Token", str(ctx.exception))

    def test_public_views_hide_secrets(self):
        s = server(token=SECRET)
        public = ps_config.public_server(s)
        self.assertNotIn(SECRET, json.dumps(public))
        self.assertTrue(public["token_set"] and public["password_set"])
        env = ps_config.Env(tmdb_api=SECRET, proxy={"enabled": True, "http": "http://u:hunter2@1.2.3.4:7890"})
        public_env = ps_config.public_env(env)
        self.assertNotIn(SECRET, json.dumps(public_env))
        self.assertEqual(public_env["proxy"]["http"], "http://u:******@1.2.3.4:7890")

    def test_env_merge_rules(self):
        env = ps_config.Env(tmdb_api=SECRET, proxy={"enabled": True, "http": "http://u:hunter2@1.2.3.4:7890"})
        kept = ps_config.merge_env(env, {"concurrent_num": 5, "proxy": {"enabled": True,
                                                                        "http": "http://u:******@1.2.3.4:7890"}})
        self.assertEqual((kept.tmdb_api, kept.proxy.http, kept.concurrent_num),
                         (SECRET, "http://u:hunter2@1.2.3.4:7890", 5))
        with self.assertRaises(ConfigError):  # masked password must not follow a new host
            ps_config.merge_env(env, {"proxy": {"enabled": True, "http": "http://u:******@6.6.6.6:7890"}})
        with self.assertRaises(ConfigError):  # API key must not follow a new TMDB base
            ps_config.merge_env(env, {"tmdb_api_base": "https://evil.example"})
        moved = ps_config.merge_env(env, {"tmdb_api_base": "https://tmdb.proxy.example", "tmdb_api": "k2"})
        self.assertEqual(moved.tmdb_api, "k2")
        self.assertEqual(ps_config.merge_env(env, {"clear_tmdb_api": True}).tmdb_api, "")
        with self.assertRaises(ConfigError):
            ps_config.merge_env(env, {"log_level": "TRACE"})

    def test_sync_task_validation(self):
        plex = server(id="b" * 12, name="plex", type="plex", token="t", username="", password="")
        jelly = server(id="c" * 12, name="jf", type="jellyfin", token="t", username="", password="")
        emby_token_only = server(id="d" * 12, name="e2", token="t", username="", password="")
        base = {"servers": [plex.model_dump(), jelly.model_dump(), emby_token_only.model_dump()]}
        with self.assertRaises(ConfigError):
            ps_config.validate(Config, {**base, "sync_tasks": [{"id": "1" * 12, "name": "s", "server_ids":
                                                                ["b" * 12, "c" * 12]}]})
        with self.assertRaises(ConfigError):
            ps_config.validate(Config, {**base, "sync_tasks": [{"id": "1" * 12, "name": "s", "enabled": True,
                                                                "server_ids": ["b" * 12, "d" * 12]}]})
        ok = ps_config.validate(Config, {**base, "sync_tasks": [{"id": "1" * 12, "name": "s", "enabled": False,
                                                                 "server_ids": ["b" * 12, "d" * 12]}]})
        self.assertEqual(len(ok.sync_tasks), 1)

    def test_save_is_atomic_private_and_broken_file_is_kept(self):
        with tempfile.TemporaryDirectory() as directory:
            config = Config(servers=[server(token=SECRET)])
            ps_config.save_config(directory, config)
            path = Path(directory) / "config.json"
            self.assertEqual(stat.S_IMODE(path.stat().st_mode), 0o600)
            self.assertEqual(stat.S_IMODE(Path(directory).stat().st_mode), 0o700)
            loaded, warning = ps_config.load_config(directory)
            self.assertIsNone(warning)
            self.assertEqual(loaded.servers[0].token, SECRET)
            self.assertFalse([p for p in os.listdir(directory) if p.endswith(".tmp")])
            path.write_text("{broken")
            loaded, warning = ps_config.load_config(directory)
            self.assertEqual(loaded.servers, [])
            self.assertIn("config.broken-", warning)
            self.assertTrue(any(p.startswith("config.broken-") for p in os.listdir(directory)))


# ── state ──

class StateTests(unittest.TestCase):
    def test_interrupted_runs_logs_cap_and_watermark_pair(self):
        import ps_state
        with tempfile.TemporaryDirectory() as directory:
            state = State(directory)
            run = state.start_run("server:x:sorttask", "sorttask", "x", "emby", "manual", now=100)
            state.mark_interrupted(now=200)
            self.assertEqual(state.task_states()["server:x:sorttask"]["status"], "interrupted")
            self.assertEqual(state.runs()["items"][0]["status"], "interrupted")
            state.finish_run(run, "server:x:sorttask", "success", "ok", {"changed": 1}, now=300)
            self.assertEqual(state.task_states()["server:x:sorttask"]["duration_ms"], 200_000)
            original = ps_state.LOG_MAX_ROWS
            ps_state.LOG_MAX_ROWS = 10
            try:
                rows = [(1000 + i, "INFO", "x", "emby", "k", "sorttask", f"m{i}") for i in range(25)]
                state.add_logs(rows, now=1100)
            finally:
                ps_state.LOG_MAX_ROWS = original
            logs = state.logs(limit=100)
            self.assertEqual(logs["total"], 10)
            self.assertEqual(logs["items"][0]["message"], "m24")
            state.add_logs([(1, "ERROR", "x", "emby", "k", "sorttask", "old")], now=10 * 86400)
            self.assertEqual(state.logs(level="ERROR")["total"], 0)  # older than 7 days is pruned on write
            state.save_watermark("s1", "a|b", {"s1_viewed": 5})
            self.assertEqual(state.watermark("s1", "a|b"), {"s1_viewed": 5})
            self.assertIsNone(state.watermark("s1", "a|c"))
            self.assertEqual(stat.S_IMODE(state.path.stat().st_mode), 0o600)


# ── clients ──

class ClientTests(FakeMediaCase):
    async def test_plex_emby_jellyfin_connection_summary(self):
        plex = server(type="plex", url=self.fake.url, token="plex-token", username="", password="")
        result = await test_server(plex)
        self.assertEqual((result["name"], result["libraries"]), ("MyPlex", 2))
        emby = server(url=self.fake.url)
        result = await test_server(emby)
        self.assertEqual((result["name"], result["libraries"], result["login"]), ("Myemby", 3, True))
        login = next(r for r in self.fake.requests if r[1].endswith("AuthenticateByName"))
        self.assertEqual(login[2], {})  # credentials in JSON body, never in the URL
        self.assertIn('"Pw": "pw"', login[4])
        jelly = server(type="jellyfin", url=self.fake.url, token="emby-access", username="", password="")
        result = await test_server(jelly)
        self.assertEqual(result["name"], "Myjellyfin")
        jf_request = next(r for r in self.fake.requests if r[1] == "/Library/MediaFolders")
        self.assertIn('Token="emby-access"', jf_request[3]["Authorization"])
        self.assertNotIn("X-Emby-Token", jf_request[3])

    async def test_libraries_and_relogin_on_401(self):
        client = EmbyClient(server(url=self.fake.url))
        try:
            libraries = await client.libraries()
            self.assertEqual([lib["type"] for lib in libraries], ["movies", "tvshows", "mixed"])
            self.fake.fail_next_401 = True
            await client.libraries()
            self.assertEqual(sum(1 for r in self.fake.requests if r[1].endswith("AuthenticateByName")), 2)
        finally:
            await client.close()

    async def test_errors_are_safe(self):
        client = PlexClient(server(type="plex", url=self.fake.url, token=SECRET, username="", password=""))
        try:
            with self.assertRaises(MediaError) as ctx:
                await client.libraries()
            self.assertIn("401", str(ctx.exception))
            self.assertNotIn(SECRET, str(ctx.exception))
            self.fake.redirect = True
            with self.assertRaises(MediaError) as ctx:
                await client.info()
            self.assertIn("重定向", str(ctx.exception))
        finally:
            await client.close()
        dead = JellyfinClient(server(type="jellyfin", url="http://127.0.0.1:9", token=SECRET, username="",
                                     password="", timeout_seconds=2))
        try:
            with self.assertRaises(MediaError) as ctx:
                await dead.libraries()
            self.assertNotIn(SECRET, str(ctx.exception))
        finally:
            await dead.close()

    async def test_wrong_password(self):
        with self.assertRaises(MediaError) as ctx:
            await test_server(server(url=self.fake.url, password="bad"))
        self.assertIn("用户名或密码错误", str(ctx.exception))
        logins = [r for r in self.fake.requests if r[1].endswith("AuthenticateByName")]
        self.assertEqual(len(logins), 1)  # no second login through the /System/Info/Public fallback

    async def test_concurrent_401_share_one_login(self):
        self.fake.rotate = True
        client = EmbyClient(server(url=self.fake.url))
        try:
            await client.libraries()
            self.fake.emby_tokens = set()  # token revoked server-side
            results = await asyncio.gather(*(client.libraries() for _ in range(20)), return_exceptions=True)
            self.assertFalse([r for r in results if isinstance(r, Exception)])
            self.assertEqual(self.fake.logins, 2)
        finally:
            await client.close()

    async def test_non_json_or_non_object_answers_are_media_errors(self):
        client = PlexClient(server(type="plex", url=self.fake.url, token="plex-token", username="", password=""))
        try:
            for path in ("/html", "/list"):
                with self.assertRaises(MediaError):
                    await client.request("GET", path)
        finally:
            await client.close()


# ── import ──

def ecc_ciphertext(password):
    from cryptography.hazmat.primitives import hashes, serialization
    from cryptography.hazmat.primitives.asymmetric import ec
    from cryptography.hazmat.primitives.ciphers.aead import AESGCM
    from cryptography.hazmat.primitives.kdf.hkdf import HKDF
    receiver = ec.generate_private_key(ec.SECP256R1())
    ephemeral = ec.generate_private_key(ec.SECP256R1())
    shared = ephemeral.exchange(ec.ECDH(), receiver.public_key())
    key = HKDF(algorithm=hashes.SHA256(), length=32, salt=None, info=b"password-encryption").derive(shared)
    cipher = AESGCM(key).encrypt(b"\x00" * 12, password.encode(), None)
    point = ephemeral.public_key().public_bytes(serialization.Encoding.X962,
                                                serialization.PublicFormat.UncompressedPoint)
    return base64.b64encode(point + cipher).decode()


class ImportTests(FakeMediaCase):
    def yaml(self):
        return f"""
Server:
  - name: plex1
    type: plex
    url: {self.fake.url}
    token: plex-token
    roletask: {{run: True, crontab: '0 6 * * *'}}
    scantask:
      run: True
      library:
        - 新番: '0 3 * * *'
        - 不存在: '0 3 * * *'
  - name: emby1
    type: emby
    url: {self.fake.url}/emby
    username: admin
    password: "{ecc_ciphertext('pw')}"
    titletask: {{run: True, crontab: '0 5 * * *'}}
    mergetask: {{run: True, crontab: '@daily'}}
    scantask:
      run: True
      library: {{lib-movie: {{name: 电影, crontab: '0 4 * * *'}}}}
  - name: jf
    type: jellyfin
    url: {self.fake.url}
    token: emby-access
    roletask: {{run: True, crontab: '0 6 * * *'}}
Synctask:
  - {{name: s1, run: True, isfirst: True, which: [plex1, emby1]}}
  - {{name: s2, run: True, isfirst: False, which: [plex1, jf]}}
  - {{name: s3, run: True, which: [plex1, ghost]}}
Env:
  tmdb_api: tmdbkey
  concurrent_num: 1000
  use_2fa: false
  users: [{{username: admin, password: admin}}]
  proxy: {{isproxy: true, http: "http://u:p@1.2.3.4:7890"}}
"""

    async def test_preview_and_apply(self):
        existing = Config(servers=[server(id="e" * 12, name="plex1", type="plex", url="http://old:32400",
                                          token="old", username="", password="")])
        result, private = await ps_import.preview(self.yaml(), existing)
        plex, emby, jf = result["servers"]
        self.assertTrue(plex["conflict"])
        self.assertEqual([(e["name"], e["status"], e["id"]) for e in plex["libraries"]],
                         [("新番", "ok", "2"), ("不存在", "unmatched", "")])
        self.assertEqual(emby["password_state"], "encrypted")
        self.assertTrue(any("Cron" in n for n in emby["notes"]))
        self.assertTrue(any("不支持" in n for n in jf["notes"]))
        statuses = {s["name"]: s["status"] for s in result["sync_tasks"]}
        self.assertEqual(statuses, {"s1": "ok", "s2": "skipped", "s3": "skipped"})
        self.assertIn("users", result["ignored"])
        self.assertTrue(any("1000" in n for n in result["env"]["notes"]))
        self.assertNotIn("tmdbkey", json.dumps(result))
        self.assertNotIn("plex-token", json.dumps(result))

        skipped, summary = ps_import.apply(existing, private, {"conflicts": {}})
        self.assertEqual(skipped.server("e" * 12).token, "old")
        self.assertEqual(summary["sync_tasks"], ["s1"])  # maps to the existing plex1 when skipped
        config, summary = ps_import.apply(existing, private, {"conflicts": {"server:plex1": "overwrite"}})
        plex_cfg = config.server("e" * 12)
        self.assertEqual((plex_cfg.url, plex_cfg.token), (self.fake.url, "plex-token"))
        self.assertTrue(plex_cfg.tasks.roletask.enabled)
        self.assertEqual(list(plex_cfg.tasks.scantask.libraries), ["2"])
        emby_cfg = next(s for s in config.servers if s.name == "emby1")
        self.assertEqual((emby_cfg.username, emby_cfg.password), ("admin", ""))
        self.assertTrue(emby_cfg.tasks.titletask.season_title)
        self.assertFalse(emby_cfg.tasks.titletask.movie_title)
        self.assertFalse(emby_cfg.tasks.mergetask.enabled)  # invalid cron disabled the task
        self.assertEqual(list(emby_cfg.tasks.scantask.libraries), ["lib-movie"])
        jf_cfg = next(s for s in config.servers if s.name == "jf")
        self.assertFalse(jf_cfg.tasks.roletask.enabled)
        # encrypted password, no token: tasks and the sync task stay off until the password is re-entered
        self.assertFalse(emby_cfg.tasks.titletask.enabled or emby_cfg.tasks.scantask.enabled)
        self.assertTrue(any("重新填写密码" in n for n in emby["notes"]))
        sync = config.sync_tasks[0]
        self.assertEqual((sync.name, sync.enabled, sync.is_first), ("s1", False, True))
        self.assertEqual(sync.server_ids, ["e" * 12, emby_cfg.id])
        self.assertEqual((config.env.tmdb_api, config.env.concurrent_num, config.env.proxy.enabled),
                         ("tmdbkey", 100, True))

    async def test_unreachable_server_leaves_libraries_unmatched(self):
        text = """
Server:
  - name: p
    type: plex
    url: http://127.0.0.1:9
    token: t
    scantask: {run: True, library: [{新番: '0 3 * * *'}]}
"""
        result, private = await ps_import.preview(text, Config())
        entry = result["servers"][0]["libraries"][0]
        self.assertEqual(entry["status"], "unmatched")
        self.assertIn("无法连接", entry["reason"])
        config, _ = ps_import.apply(Config(), private, {})
        self.assertFalse(config.servers[0].tasks.scantask.enabled)

    def test_ecc_detection_is_strict(self):
        self.assertTrue(ps_import.is_ecc_ciphertext(ecc_ciphertext("secret")))
        long_plain = base64.b64encode(b"\x05" + b"a" * 100).decode()
        self.assertFalse(ps_import.is_ecc_ciphertext(long_plain))
        self.assertFalse(ps_import.is_ecc_ciphertext(base64.b64encode(b"\x04" + b"a" * 100).decode()))
        self.assertFalse(ps_import.is_ecc_ciphertext("short"))

    def test_bad_yaml(self):
        for text in ("", "a: [", "- 1\n- 2", "x" * (1024 * 1024 + 1)):
            with self.assertRaises(ConfigError):
                asyncio.run(ps_import.preview(text, Config()))


# ── runtime + routes ──

class RouteTests(FakeMediaCase):
    async def asyncSetUp(self):
        await super().asyncSetUp()
        from fastapi import FastAPI
        from ps_routes import build_router
        self.temp = tempfile.TemporaryDirectory()
        self.runtime = Runtime(self.temp.name)
        await self.runtime.start()
        app = FastAPI()
        app.include_router(build_router(self.runtime), prefix="/pretty-server")
        import httpx
        self.client = httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://t")

    async def asyncTearDown(self):
        await self.client.aclose()
        self.temp.cleanup()
        await super().asyncTearDown()

    async def test_server_crud_test_and_masking(self):
        c = self.client
        r = await c.post("/pretty-server/servers", json={"name": "e", "type": "emby", "url": self.fake.url,
                                                         "username": "admin", "password": "pw"})
        self.assertEqual(r.status_code, 200, r.text)
        server_id = r.json()["server"]["id"]
        self.assertNotIn('"pw"', r.text)
        r = await c.post("/pretty-server/servers/test", json={"server_id": server_id})
        self.assertTrue(r.json()["ok"], r.text)
        listing = (await c.get("/pretty-server/servers")).json()
        self.assertTrue(listing["servers"][0]["health"]["ok"])
        self.assertTrue(listing["servers"][0]["password_set"])
        r = await c.put(f"/pretty-server/servers/{server_id}", json={"url": "http://evil.example:8096"})
        self.assertEqual(r.status_code, 422)
        self.assertIn("重新填写", r.json()["detail"])
        r = await c.post("/pretty-server/servers", json={"name": "e", "type": "emby", "url": self.fake.url,
                                                         "token": SECRET * 40})
        self.assertEqual(r.status_code, 422)
        self.assertNotIn(SECRET, r.text)
        r = await c.get(f"/pretty-server/servers/{server_id}/libraries")
        self.assertEqual(len(r.json()["libraries"]), 3)
        r = await c.get("/pretty-server/servers/nope/libraries")
        self.assertEqual(r.status_code, 404)
        r = await c.delete(f"/pretty-server/servers/{server_id}")
        self.assertEqual(r.json(), {"ok": True})
        saved = json.loads((Path(self.temp.name) / "config.json").read_text())
        self.assertEqual(saved["servers"], [])

    async def test_env_preview_cron_and_import(self):
        c = self.client
        r = await c.put("/pretty-server/env", json={"tmdb_api": SECRET, "custom_phrases": {"神藏": "sz"}})
        self.assertNotIn(SECRET, r.text)
        self.assertTrue(r.json()["env"]["tmdb_api_set"])
        r = await c.post("/pretty-server/env/pinyin-preview", json={"title": "神藏", "custom_phrases": {}})
        self.assertEqual(r.json()["initials"], "sc")
        r = await c.post("/pretty-server/env/pinyin-preview", json={"title": "神藏", "tmdbid": "9"})
        self.assertEqual(r.json()["search_title"], "sz,tmdbid=9,9")
        r = await c.post("/pretty-server/cron/preview", json={"crontab": "0 6 * * *"})
        self.assertEqual(len(r.json()["next"]), 3)
        self.assertFalse((await c.post("/pretty-server/cron/preview", json={"crontab": "x"})).json()["ok"])
        text = f"Server:\n  - {{name: p, type: plex, url: '{self.fake.url}', token: plex-token}}\n"
        preview = (await c.post("/pretty-server/import/preview", json={"yaml": text})).json()
        r = await c.post("/pretty-server/import/apply", json={"preview_id": preview["preview_id"]})
        self.assertEqual(r.json()["servers"], ["p"])
        r = await c.post("/pretty-server/import/apply", json={"preview_id": preview["preview_id"]})
        self.assertEqual(r.status_code, 422)
        overview = (await c.get("/pretty-server/overview")).json()
        self.assertEqual(overview["servers"], 1)



# ── phase 1 review regressions ──

class ReviewRegressionTests(FakeMediaCase):
    def test_cron_that_never_fires_is_rejected(self):
        for expr in ("0 0 31 2 *", "0 0 30 2 *"):
            with self.assertRaises(ValueError):
                ps_cron.normalize(expr)

    def test_proxy_userinfo_edge_cases(self):
        with self.assertRaises(ConfigError):  # unencoded "/" would push the password into the path
            ps_config.merge_env(ps_config.Env(), {"proxy": {"enabled": True, "http": "http://u:123/ss@host:1"}})
        env = ps_config.merge_env(ps_config.Env(), {"proxy": {"enabled": True, "http": "http://tok3n@1.2.3.4:7890"}})
        masked = ps_config.public_env(env)["proxy"]["http"]
        self.assertEqual(masked, "http://******@1.2.3.4:7890")
        kept = ps_config.merge_env(env, {"proxy": {"enabled": True, "http": masked}})
        self.assertEqual(kept.proxy.http, "http://tok3n@1.2.3.4:7890")
        with self.assertRaises(ConfigError):
            ps_config.merge_env(env, {"proxy": {"enabled": True, "http": "http://******@6.6.6.6:7890"}})

    def test_scan_library_ids_are_path_safe(self):
        data = server().model_dump()
        data["tasks"]["scantask"]["libraries"] = {"../x": {"name": "x", "crontab": "0 6 * * *"}}
        with self.assertRaises(ConfigError):
            ps_config.validate(Server, data)

    def test_sync_pair_key_follows_server_identity(self):
        plex = server(id="b" * 12, name="plex", type="plex", token="t", username="", password="")
        emby = server(id="c" * 12, name="e", url="http://10.0.0.2:8096")
        task = ps_config.SyncTask(id="1" * 12, name="s", server_ids=["b" * 12, "c" * 12])
        config = Config(servers=[plex, emby], sync_tasks=[task])
        moved = Config(servers=[plex, server(id="c" * 12, name="e", url="http://10.0.0.3:8096")], sync_tasks=[task])
        renamed = Config(servers=[plex, server(id="c" * 12, name="renamed", url="http://10.0.0.2:8096")],
                         sync_tasks=[task])
        key = ps_config.sync_pair_key(task, config)
        self.assertNotEqual(key, ps_config.sync_pair_key(task, moved))
        self.assertEqual(key, ps_config.sync_pair_key(task, renamed))

    async def test_import_bad_inputs_never_500(self):
        text = f"""
Server:
  - {{name: bad, type: emby, url: '{self.fake.url}', token: emby-access, password: p,
      scantask: {{run: true, library: [{{电影: '0 3 * * *'}}]}}}}
  - {{name: '{"长" * 60}', type: plex, url: '{self.fake.url}', token: plex-token}}
  - {{name: dup, type: plex, url: '{self.fake.url}', token: plex-token}}
  - {{name: dup, type: emby, url: '{self.fake.url}', token: emby-access}}
Synctask:
  - {{name: '{"同" * 60}', run: true, which: [bad, dup]}}
Env: {{tmdb_api: '{"k" * 300}', concurrent_num: .inf}}
"""
        result, private = await ps_import.preview(text, Config())
        bad, long_name, dup1, dup2 = result["servers"]
        self.assertFalse(bad["errors"])  # password without username is dropped, the token is used
        self.assertTrue(any("忽略密码" in n for n in bad["notes"]))
        self.assertEqual(bad["libraries"][0]["status"], "ok")
        self.assertTrue(long_name["errors"])
        self.assertFalse(dup1["errors"])
        self.assertTrue(dup2["errors"])
        self.assertEqual(result["sync_tasks"][0]["status"], "skipped")
        self.assertTrue(any("TMDB" in n for n in result["env"]["notes"]))
        self.assertTrue(any("并发数" in n for n in result["env"]["notes"]))
        self.assertNotIn("k" * 300, json.dumps(result))
        config, _ = ps_import.apply(Config(), private, {})
        self.assertEqual(sorted(s.name for s in config.servers), ["bad", "dup"])
        self.assertEqual(config.server(next(s.id for s in config.servers if s.name == "dup")).type, "plex")
        self.assertEqual(config.env.tmdb_api, "")
        with self.assertRaises(ConfigError):
            await ps_import.preview("Synctask: {a: 1}\n", Config())

    async def test_import_keeps_existing_proxy_and_rechecks_sync_types(self):
        existing = Config(
            servers=[server(id="e" * 12, name="e1", type="jellyfin", token="t", username="", password="")],
            env=ps_config.Env(proxy={"enabled": True, "http": "http://u:p@1.2.3.4:7890"}))
        text = f"""
Server:
  - {{name: p1, type: plex, url: '{self.fake.url}', token: plex-token}}
  - {{name: e1, type: emby, url: '{self.fake.url}', username: admin, password: pw}}
Synctask:
  - {{name: s, run: true, which: [p1, e1]}}
Env: {{concurrent_num: 4}}
"""
        result, private = await ps_import.preview(text, existing)
        self.assertEqual(result["env"]["proxy"], "keep")
        config, summary = ps_import.apply(existing, private, {"conflicts": {}})  # e1 skipped: stays Jellyfin
        self.assertEqual(config.env.proxy.http, "http://u:p@1.2.3.4:7890")
        self.assertEqual(config.env.concurrent_num, 4)
        self.assertEqual(config.sync_tasks, [])
        self.assertTrue(any("Jellyfin" in s for s in summary["skipped"]))
        config, summary = ps_import.apply(existing, private, {"conflicts": {"server:e1": "overwrite"}})
        self.assertEqual(summary["sync_tasks"], ["s"])
        self.assertTrue(config.sync_tasks[0].enabled)

    async def test_overwrites_keep_existing_sync_tasks_runnable(self):
        existing = Config(
            servers=[server(id="e" * 12, name="e1"), server(id="f" * 12, name="e2"),
                     server(id="c" * 12, name="p1", type="plex", token="t", username="", password="")],
            sync_tasks=[{"id": "1" * 12, "name": "old", "enabled": True, "server_ids": ["e" * 12, "c" * 12]},
                        {"id": "2" * 12, "name": "old2", "enabled": True, "server_ids": ["f" * 12, "c" * 12]}])
        text = f"""
Server:
  - {{name: e1, type: emby, url: '{self.fake.url}', username: admin, password: "{ecc_ciphertext('pw')}"}}
  - {{name: e2, type: jellyfin, url: '{self.fake.url}', token: emby-access}}
Synctask:
  - {{name: dup, run: true, which: [e1, p1]}}
  - {{name: dup, run: true, which: [e1, p1]}}
"""
        result, private = await ps_import.preview(text, existing)
        self.assertEqual([s["status"] for s in result["sync_tasks"]], ["ok", "skipped"])
        self.assertIn("重名", result["sync_tasks"][1]["reason"])
        config, summary = ps_import.apply(existing, private, {"conflicts": {"server:e1": "overwrite",
                                                                            "server:e2": "overwrite"}})
        # e1 now needs its password re-entered: the sync task using it is switched off, not left failing
        self.assertFalse(config.sync_task("1" * 12).enabled)
        self.assertTrue(any("old" in n and "停用" in n for n in summary["notes"]))
        # e2 as Jellyfin would break old2: that overwrite is skipped, old2 keeps running
        self.assertEqual(config.server("f" * 12).type, "emby")
        self.assertTrue(config.sync_task("2" * 12).enabled)
        self.assertTrue(any(s.startswith("e2（被同步任务「old2」") for s in summary["skipped"]))

    async def test_encrypted_password_with_token_falls_back_to_token(self):
        text = f"""
Server:
  - name: e
    type: emby
    url: {self.fake.url}
    token: emby-access
    username: admin
    password: "{ecc_ciphertext('pw')}"
    sorttask: {{run: true, crontab: '0 6 * * *'}}
"""
        result, private = await ps_import.preview(text, Config())
        self.assertEqual(result["servers"][0]["auth"], "token")
        config, _ = ps_import.apply(Config(), private, {})
        emby = config.servers[0]
        self.assertEqual((emby.username, emby.token, emby.tasks.sorttask.enabled), ("", "emby-access", True))

    async def test_state_is_dropped_when_a_server_is_repointed(self):
        with tempfile.TemporaryDirectory() as directory:
            runtime = Runtime(directory)
            await runtime.start()
            added = await runtime.add_server({"name": "e", "type": "emby", "url": self.fake.url,
                                              "username": "admin", "password": "pw"})
            await runtime.test({"server_id": added.id})
            self.assertIn(added.id, runtime.state.healths())
            await runtime.update_server(added.id, {"name": "renamed"})
            self.assertIn(added.id, runtime.state.healths())  # same endpoint: kept
            await runtime.update_server(added.id, {"url": "http://127.0.0.1:9", "password": "pw"})
            self.assertNotIn(added.id, runtime.state.healths())

    async def test_non_dict_bodies_are_not_echoed(self):
        import httpx
        from fastapi import FastAPI
        from ps_routes import build_router
        with tempfile.TemporaryDirectory() as directory:
            runtime = Runtime(directory)
            await runtime.start()
            app = FastAPI()
            app.include_router(build_router(runtime), prefix="/ps")
            async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://t") as c:
                r = await c.post("/ps/servers", json=[{"token": SECRET}])
                self.assertEqual(r.status_code, 422)
                self.assertNotIn(SECRET, r.text)


# ── tasks (phase 2) against a stateful fake ──

class WorldCase(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.world = FakeWorld()
        await self.world.start()
        self.temp = tempfile.TemporaryDirectory()
        self.runtime = Runtime(self.temp.name)
        await self.runtime.start()
        self.scheduler = Scheduler(self.runtime)
        w = self.world.url
        self.ids = {}
        servers = [
            {"name": "emby", "type": "emby", "url": f"{w}/emby", "username": "admin", "password": "pw"},
            {"name": "jf", "type": "jellyfin", "url": f"{w}/jf", "token": "tok"},
            {"name": "plex", "type": "plex", "url": f"{w}/plex", "token": PLEX_TOKEN},
        ]
        for body in servers:
            self.ids[body["name"]] = (await self.runtime.add_server(body)).id
        await self.set_env(log_level="DEBUG")

    async def asyncTearDown(self):
        await self.runtime.close()
        await self.world.stop()
        self.temp.cleanup()

    async def set_env(self, **changes):
        body = {"tmdb_api": TMDB_KEY, "tmdb_api_base": f"{self.world.url}/tmdb", "concurrent_num": 4}
        body.update(changes)
        await self.runtime.update_env(body)

    async def set_tasks(self, name, **tasks):
        current = self.runtime.config.server(self.ids[name]).tasks.model_dump()
        for key, value in tasks.items():
            current[key].update(value)
        await self.runtime.update_tasks(self.ids[name], {"tasks": current})

    async def run_task(self, name, task_type, library_id=None):
        keys = self.runtime.run_task(self.ids[name], task_type, library_id)
        await asyncio.gather(*(self.scheduler._running[k] for k in keys if k in self.scheduler._running),
                             return_exceptions=True)
        return self.runtime.state.runs(owner_id=self.ids[name], task_type=task_type, limit=1)["items"][0]

    def item(self, flavor, item_id):
        return self.world.store[flavor][item_id]

    def updates(self, flavor):
        return [w for w in self.world.writes if w[0] == flavor and w[1] == "update"]


class TaskTests(WorldCase):
    async def test_emby_roletask_renames_every_person_across_pages(self):
        run = await self.run_task("emby", "roletask")
        self.assertEqual(run["status"], "success", run)
        self.assertEqual(self.item("emby", "p1")["Name"], "汤姆·汉克斯")  # traditional alias skipped
        self.assertEqual(self.item("emby", "p1b")["Name"], "汤姆·汉克斯")
        self.assertEqual(self.item("emby", "p2")["Name"], "基努·里维斯")
        self.assertEqual(self.item("emby", "p4")["Name"], "No Id")
        self.assertEqual(self.item("emby", "p5")["Name"], "Ghost")
        # renamed people move to the end of the sorted listing; collecting first means none is skipped
        extras = [p for p in self.world.store["emby"].values() if p["Id"].startswith("x")]
        self.assertTrue(all(p["Name"] == "群演" for p in extras))
        self.assertEqual(run["counts"]["changed"], 3 + EXTRA_PEOPLE)
        self.assertEqual(self.world.tmdb_hits["/person/31"], 1)  # shared by two people, fetched once
        self.assertTrue(all("Genres" in body for *_, body in self.updates("emby")))  # full item posted

    async def test_plex_roletask_replaces_only_known_actors(self):
        run = await self.run_task("plex", "roletask")
        self.assertEqual(run["status"], "warning")  # 无ID has no TMDB id
        roles = self.world.plex["101"]["Role"]
        self.assertEqual([r["tag"] for r in roles], ["萨姆·沃辛顿", "张三", "Nobody Known"])
        self.assertEqual(roles[0]["thumb"], "http://img/1")
        self.assertEqual(self.world.plex["201"]["Role"][0]["tag"], "布莱恩·科兰斯顿")
        logs = self.runtime.state.logs(owner_id=self.ids["plex"], level="WARNING")["items"]
        self.assertTrue(any("无ID" in row["message"] for row in logs))

    async def test_emby_sorttask_writes_and_locks_then_is_idempotent(self):
        run = await self.run_task("emby", "sorttask")
        self.assertEqual(run["status"], "success", run)
        m1 = self.item("emby", "m1")
        self.assertEqual((m1["ForcedSortName"], m1["SortName"], m1["OriginalTitle"]),
                         ("afd", "afd", "afd,tmdbid=19995,19995"))
        self.assertEqual(m1["LockedFields"], ["Genres", "OriginalTitle", "SortName"])
        self.assertEqual(m1["Genres"], ["剧情"])
        self.assertEqual(self.item("emby", "s2")["ForcedSortName"], "jctzsz")  # default phrases
        self.assertIsNone(self.item("emby", "a1")["ForcedSortName"])  # music library untouched
        before = len(self.updates("emby"))
        again = await self.run_task("emby", "sorttask")
        self.assertEqual((again["counts"]["changed"], len(self.updates("emby"))), (0, before))

    async def test_jellyfin_sorttask_does_not_lock(self):
        run = await self.run_task("jf", "sorttask")
        self.assertEqual(run["status"], "success", run)
        m1 = self.item("jf", "m1")
        self.assertEqual((m1["ForcedSortName"], m1["OriginalTitle"], m1["LockedFields"]),
                         ("afd", "afd,tmdbid=19995,19995", ["Genres"]))
        # the API-key fetch asked for every field the update writes back (the fake honours Fields)
        self.assertEqual((m1["Overview"], m1["Tags"], m1["CustomRating"]), ("阿凡达 overview", ["收藏"], "PG"))

    async def test_plex_sorttask(self):
        await self.run_task("plex", "sorttask")
        sorts = {w[2]: w[3] for w in self.world.writes if w[1] == "titleSort"}
        self.assertEqual(sorts["101"]["titleSort.value"], "afd")
        self.assertEqual((sorts["201"]["titleSort.value"], sorts["201"]["type"]), ("jctzsz", "2"))
        self.assertEqual(sorts["101"]["titleSort.locked"], "1")
        before = len(self.world.writes)
        await self.run_task("plex", "sorttask")
        self.assertEqual(len(self.world.writes), before)

    async def test_scantask_per_library(self):
        await self.set_tasks("emby", scantask={"enabled": True, "libraries": {
            "lib-movie": {"name": "电影", "crontab": "0 3 * * *"}, "gone": {"name": "旧库", "crontab": "0 3 * * *"}}})
        run = await self.run_task("emby", "scantask", "lib-movie")
        self.assertEqual((run["status"], run["task_key"]), ("success", f"server:{self.ids['emby']}:scantask:lib-movie"))
        self.assertIn(("emby", "refresh", "lib-movie"), [w[:3] for w in self.world.writes])
        run = await self.run_task("emby", "scantask", "gone")
        self.assertEqual(run["status"], "warning")
        self.assertIn("不存在", run["summary"])
        with self.assertRaises(ConfigError):
            self.runtime.run_task(self.ids["emby"], "scantask", "lib-tv")

    async def test_mergetask_movies_only(self):
        run = await self.run_task("emby", "mergetask")
        self.assertEqual(run["status"], "warning")  # 无ID电影
        merges = [w[2] for w in self.world.writes if w[1] == "merge"]
        self.assertEqual(len(merges), 1)
        self.assertEqual(sorted(merges[0].split(",")), ["m1", "m2"])

    async def test_titletask_switches(self):
        with self.assertRaises(ConfigError):
            self.runtime.run_task(self.ids["emby"], "titletask")
        await self.set_tasks("emby", titletask={"movie_title": True, "show_title": True, "season_title": True})
        run = await self.run_task("emby", "titletask")
        self.assertEqual(run["status"], "warning", run)
        self.assertEqual(self.item("emby", "m3")["Name"], "黑客帝国")
        self.assertEqual(self.item("emby", "m1")["Name"], "阿凡达")
        self.assertEqual(self.item("emby", "s1")["Name"], "绝命毒师")
        self.assertEqual(self.item("emby", "se1")["Name"], "第 1 季")
        self.assertEqual(self.item("emby", "se2")["Name"], "Season 2")  # SG entry is not Chinese

    async def test_tmdb_problems_end_the_run_once(self):
        await self.set_env(tmdb_api="wrong")
        run = await self.run_task("emby", "roletask")
        self.assertEqual(run["status"], "failed")
        self.assertIn("API Key 无效", run["error"])
        self.assertFalse(self.updates("emby"))
        await self.runtime.update_env({"clear_tmdb_api": True})
        run = await self.run_task("emby", "roletask")
        self.assertIn("未设置 TMDB API Key", run["error"])

    async def test_tmdb_429_is_retried(self):
        self.world.throttle.add("/movie/603/alternative_titles")
        await self.set_tasks("emby", titletask={"movie_title": True})
        await self.run_task("emby", "titletask")
        self.assertEqual(self.item("emby", "m3")["Name"], "黑客帝国")
        self.assertEqual(self.world.tmdb_hits["/movie/603/alternative_titles"], 2)

    async def test_item_failure_is_partial_and_streak_aborts(self):
        self.world.fail_updates.add("m1")
        run = await self.run_task("emby", "sorttask")
        self.assertEqual(run["status"], "partial")
        self.assertEqual(run["counts"]["failed"], 1)
        self.assertEqual(self.item("emby", "m3")["ForcedSortName"], "The-Matrix")  # the others went through
        self.world.fail_all_updates = True
        run = await self.run_task("emby", "roletask")
        self.assertEqual(run["status"], "failed")
        self.assertIn("连续", run["error"])
        self.assertLess(run["counts"]["done"], run["counts"]["total"])

    async def test_log_level_filters_item_logs_but_not_runs(self):
        await self.set_env(log_level="WARNING")
        self.runtime.state.clear_logs()
        await self.run_task("emby", "sorttask")
        logs = self.runtime.state.logs(limit=200)["items"]
        self.assertTrue(all(row["level"] in ("WARNING", "ERROR") for row in logs))
        self.assertEqual(self.runtime.state.runs()["total"], 1)

    async def test_cancel_records_progress(self):
        self.world.update_delay = 0.05
        keys = self.runtime.run_task(self.ids["emby"], "roletask")
        task = self.scheduler._running[keys[0]]
        while self.scheduler.progress().get(keys[0], {}).get("done", 0) < 8:
            await asyncio.sleep(0.02)
        self.assertEqual(await self.runtime.cancel_task(self.ids["emby"], "roletask"), 1)
        self.assertTrue(task.done())
        run = self.runtime.state.runs(limit=1)["items"][0]
        self.assertEqual(run["status"], "cancelled")
        self.assertRegex(run["summary"], r"^已取消 \d+/\d+")
        self.assertNotIn(keys[0], self.scheduler.running_keys())


class SchedulerTests(WorldCase):
    async def test_dispatch_skip_and_no_catch_up(self):
        now = [datetime(2026, 12, 7, 10, 2, tzinfo=ps_cron.local_zone()).timestamp()]
        scheduler = Scheduler(self.runtime, clock=lambda: now[0])
        await self.set_tasks("emby", scantask={"enabled": True, "libraries": {
            "lib-movie": {"name": "电影", "crontab": "*/5 * * * *"}}})
        key = f"server:{self.ids['emby']}:scantask:lib-movie"
        due = scheduler.next_runs()[key]
        self.assertEqual(due - now[0], 180)
        now[0] = due - 1
        await scheduler.tick()
        self.assertFalse(scheduler.running_keys())
        now[0] = due
        blocker = asyncio.get_running_loop().create_future()
        scheduler._running[key] = blocker  # still running from before: this turn is skipped
        await scheduler.tick()
        self.assertIs(scheduler._running[key], blocker)
        self.assertEqual(scheduler.next_runs()[key], due + 300)
        del scheduler._running[key]
        now[0] = due + 3 * 3600  # three hours of downtime: one run, not 36
        await scheduler.tick()
        self.assertEqual(scheduler.running_keys(), {key})
        await asyncio.gather(*scheduler._running.values())
        self.assertEqual(len([w for w in self.world.writes if w[1] == "refresh"]), 1)
        self.assertGreater(scheduler.next_runs()[key], now[0])
        await self.set_tasks("emby", scantask={"enabled": False})
        scheduler.config_changed(None, self.runtime.config)
        self.assertNotIn(key, scheduler.next_runs())
        await scheduler.close()

    async def test_unsupported_and_running_guards(self):
        with self.assertRaises(ConfigError):
            self.runtime.run_task(self.ids["plex"], "mergetask")
        self.world.update_delay = 0.05
        self.runtime.run_task(self.ids["emby"], "sorttask")
        with self.assertRaises(ConfigError):
            self.runtime.run_task(self.ids["emby"], "sorttask")
        while not self.runtime.state.runs()["total"]:
            await asyncio.sleep(0.02)
        await self.runtime.close()  # unload cancels and waits
        self.assertFalse(self.scheduler.running_keys())
        self.assertEqual(self.runtime.state.runs(limit=1)["items"][0]["status"], "cancelled")

    async def test_cancel_while_the_run_row_is_written(self):
        keys = self.runtime.run_task(self.ids["emby"], "sorttask")
        await asyncio.sleep(0)  # the task is now waiting for the start_run thread
        await self.scheduler.cancel_owner(keys[0])
        runs = self.runtime.state.runs()["items"]
        self.assertEqual([r["status"] for r in runs], ["cancelled"])
        self.assertEqual(self.runtime.state.task_states()[keys[0]]["status"], "cancelled")

    async def test_routes(self):
        import httpx
        from fastapi import FastAPI
        from ps_routes import build_router
        app = FastAPI()
        app.include_router(build_router(self.runtime), prefix="/ps")
        sid = self.ids["emby"]
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://t") as c:
            tasks = self.runtime.config.server(sid).tasks.model_dump()
            tasks["sorttask"].update(enabled=True, crontab="0 4 * * *")
            r = await c.put(f"/ps/servers/{sid}/tasks", json={"tasks": tasks})
            self.assertEqual(r.status_code, 200, r.text)
            tasks["roletask"]["crontab"] = "0 0 31 2 *"
            r = await c.put(f"/ps/servers/{sid}/tasks", json={"tasks": tasks})
            self.assertEqual(r.status_code, 422)
            self.assertIn("演员中文化", r.json()["detail"])
            r = await c.post(f"/ps/servers/{sid}/tasks/sorttask/run", json={})
            self.assertEqual(r.json()["started"], [f"server:{sid}:sorttask"])
            await asyncio.gather(*self.scheduler._running.values())
            listing = (await c.get("/ps/servers")).json()["servers"]
            emby = next(s for s in listing if s["id"] == sid)
            self.assertEqual(emby["task_state"][f"server:{sid}:sorttask"]["status"], "success")
            self.assertIn(f"server:{sid}:sorttask", emby["next_runs"])
            runs = (await c.get("/ps/runs", params={"owner_id": sid})).json()
            self.assertEqual(runs["total"], 1)
            logs = (await c.get("/ps/logs", params={"level": "INFO", "limit": 500})).json()
            self.assertTrue(logs["items"])
            self.assertLessEqual(len(logs["items"]), 200)
            r = await c.post(f"/ps/servers/{sid}/tasks/sorttask/cancel")
            self.assertEqual(r.json(), {"ok": True, "cancelled": 0})
            r = await c.post(f"/ps/servers/{sid}/tasks/nope/run", json={})
            self.assertEqual(r.status_code, 404)
            r = await c.post("/ps/logs/clear")
            self.assertEqual((await c.get("/ps/logs")).json()["total"], 0)


if __name__ == "__main__":
    unittest.main()
