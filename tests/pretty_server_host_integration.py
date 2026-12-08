"""Run separately: python tests/pretty_server_host_integration.py /path/to/DriveCat/backend

Real host PluginContext + persistent SQLAlchemyJobStore, routes mounted on a FastAPI app, the host tick job
dispatching a watch sync against local fakes, unload cancelling a running sync, and hot reload. Then 实时刷新
through the real HookDispatcher + process PluginSandbox, with drives listed from a host database.
Only temporary directories and local fake servers are used.
"""
import asyncio
import importlib.util
import json
import logging
import shutil
import sys
import tempfile
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, sys.argv[1])
sys.path.insert(0, str(Path(__file__).resolve().parent))
import httpx
from app.auth.service import AuthService
from app.core.scheduler import init_scheduler
from app.database import get_db
from app.models.drive import DriveConfig
from app.models.user import Base, User
from app.plugin.base import HookContext, PluginContext
from app.plugin.hooks import HookDispatcher
from app.plugin.sandbox import PluginSandbox
from fastapi import FastAPI
from loguru import logger as host_logger
from pretty_server_fakes import FakeWorld
from pretty_server_sync_fakes import PLEX_TOKEN, SyncWorld, seed_demo
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

logging.getLogger("aiohttp.server").setLevel(logging.CRITICAL)
PLUGIN_ID = "pretty-host-it"


def plugin_token(plugin_id=PLUGIN_ID):
    """What the plugin page gets from the host: a token for this plugin's routes only."""
    return AuthService.create_access_token(data={"sub": "admin", "scope": "plugin", "plugin_id": plugin_id})


AUTH = {"Authorization": f"Bearer {plugin_token()}"}


def host_db(directory):
    """Host database with the user the tokens belong to (the real get_current_user looks it up)."""
    engine = create_engine(f"sqlite:///{directory}/host.sqlite3")
    Base.metadata.create_all(engine)
    factory = sessionmaker(bind=engine)
    with factory() as db:
        db.add(User(username="admin", hashed_password="x"))
        db.commit()
    return engine, factory


def host_app(factory):
    app = FastAPI()

    def override():
        db = factory()
        try:
            yield db
        finally:
            db.close()

    app.dependency_overrides[get_db] = override
    return app


async def check_login_required(app, factory, base, module, runtime):
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://t") as anon:
        assert (await anon.get(base + "/overview")).status_code == 401
        assert (await anon.post(base + "/servers", json={})).status_code == 401
        other = {"Authorization": f"Bearer {plugin_token('someotherplugin')}"}
        assert (await anon.get(base + "/overview", headers=other)).status_code == 403
    # An older host mounts the router without a login check: the plugin's own dependency still applies.
    old_host = host_app(factory)
    old_host.include_router(module.build_router(runtime, module._auth_dependencies()), prefix=base)
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=old_host), base_url="http://t") as c:
        assert (await c.get(base + "/overview")).status_code == 401
        assert (await c.get(base + "/overview", headers=AUTH)).status_code == 200


def load_module(package):
    spec = importlib.util.spec_from_file_location("pretty_server_host_plugin", package / "main.py")
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


async def settle(plugin):
    scheduler = plugin.runtime.scheduler
    await asyncio.gather(*scheduler._running.values(), return_exceptions=True)


async def run():
    world = seed_demo(SyncWorld())
    await world.start()
    with tempfile.TemporaryDirectory() as directory:
        package = Path(directory) / "plugin"
        shutil.copytree(ROOT / "plugins/pretty-server", package, ignore=shutil.ignore_patterns("__pycache__"))
        manifest = json.loads((package / "manifest.json").read_text())
        (package / "manifest.json").write_text(json.dumps({**manifest, "version": "0.0.0"}))
        module = load_module(package)
        engine, factory = host_db(directory)
        app = host_app(factory)
        logger = logging.getLogger("pretty-host-it")
        context = PluginContext(PLUGIN_ID, hooks=None, permissions=["fs.read", "fs.write"], logger=logger, app=app,
                                plugin_data_dir=directory + "/plugin_data")
        scheduler = init_scheduler("sqlite:///" + directory + "/jobs.sqlite3")
        scheduler.start(paused=True)
        plugin = module.PrettyServerPlugin()
        assert plugin.get_meta().version == "0.0.0"
        await plugin.on_load(context)

        base = f"/api/plugins/{PLUGIN_ID}/pretty-server"
        await check_login_required(app, factory, base, module, plugin.runtime)
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://t", headers=AUTH) as c:
            ids = {}
            for name, body in (("plex", {"type": "plex", "url": world.url_of("plexA"), "token": PLEX_TOKEN}),
                               ("emby", {"type": "emby", "url": world.url_of("embyA"), "username": "admin",
                                         "password": "pw"})):
                r = await c.post(base + "/servers", json={"name": name, **body})
                assert r.status_code == 200, r.text
                assert "pw" not in r.text and PLEX_TOKEN not in r.text
                ids[name] = r.json()["server"]["id"]
            r = await c.post(base + "/sync-tasks", json={"name": "家", "server_ids": [ids["plex"], ids["emby"]],
                                                         "enabled": True, "is_first": True})
            assert r.status_code == 200, r.text
            task_id = r.json()["task"]["id"]

            jobs = scheduler.get_jobs()
            assert [j.id for j in jobs] == [f"plugin:{PLUGIN_ID}:tick"], jobs
            job = scheduler._jobstores["default"].lookup_job(jobs[0].id)  # round-trips through the job store
            assert job is not None and job.func is module.scheduled_tick

            # The host tick dispatches the due sync: is_first makes it a full sync.
            plugin.runtime.scheduler.clock = lambda: time.time() + 120
            await job.func()
            await settle(plugin)
            writes = {(w[0], w[1], w[2]) for w in world.writes}
            assert writes == {("embyA", "played", "e1"), ("plexA", "position", "p2"), ("embyA", "played", "es-1")}, \
                writes
            listing = (await c.get(base + "/sync-tasks")).json()["tasks"][0]
            assert listing["state"]["status"] == "success" and not listing["is_first"], listing
            assert listing["watermark_at"]

            # Unload cancels a sync stuck on the network within the 5 s budget.
            world.hold = asyncio.Event()
            r = await c.post(base + f"/sync-tasks/{task_id}/run", json={})
            assert r.status_code == 200, r.text
            while not plugin.runtime.scheduler.running_keys():
                await asyncio.sleep(0.01)
            await asyncio.sleep(0.2)
            started = time.monotonic()
            runtime = plugin.runtime
            await plugin.on_unload()
            context.unregister_jobs()
            assert time.monotonic() - started < 6
            assert not runtime.scheduler.running_keys()
            world.hold.set()
            world.hold = None
            last = runtime.state.runs(owner_id=task_id, limit=1)["items"][0]
            assert last["status"] == "cancelled", last
            assert not scheduler.get_jobs()
            await job.func()  # a stale job firing after unload is a no-op

        # Hot reload re-executes main.py: fresh sibling modules, config and state kept.
        old_sync = sys.modules["ps_sync"]
        module = load_module(package)
        assert sys.modules["ps_sync"] is not old_sync
        app = host_app(factory)
        context = PluginContext(PLUGIN_ID, hooks=None, permissions=["fs.read", "fs.write"], logger=logger, app=app,
                                plugin_data_dir=directory + "/plugin_data")
        plugin = module.PrettyServerPlugin()
        await plugin.on_load(context)
        assert len(scheduler.get_jobs()) == 1
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://t", headers=AUTH) as c:
            servers = (await c.get(base + "/servers")).json()["servers"]
            assert sorted(s["name"] for s in servers) == ["emby", "plex"]
            runs = (await c.get(base + "/runs", params={"owner_id": task_id})).json()
            assert [r["status"] for r in runs["items"]] == ["cancelled", "success"], runs
        data_dir = Path(directory) / "plugin_data" / PLUGIN_ID
        assert oct((data_dir / "config.json").stat().st_mode & 0o777) == "0o600"
        assert oct((data_dir / "state.sqlite3").stat().st_mode & 0o777) == "0o600"
        await plugin.on_unload()
        context.unregister_jobs()
        scheduler.shutdown(wait=False)
        await asyncio.sleep(0)
        engine.dispose()
    await world.stop()
    print("PASS: real host context, routes need login (also on hosts without the check), persistent job store, "
          "tick-driven full sync, unload cancels within 5 s, hot reload keeps config/state")


async def run_hooks():
    world = FakeWorld()
    await world.start()
    with tempfile.TemporaryDirectory() as directory:
        package = Path(directory) / "plugin"
        shutil.copytree(ROOT / "plugins/pretty-server", package, ignore=shutil.ignore_patterns("__pycache__"))
        module = load_module(package)
        engine, factory = host_db(directory)
        with factory() as db:
            db.add_all([DriveConfig(id=1, name="115 主盘", drive_type="115", config_data={"cookie": "private-cookie"},
                                    is_active=True),
                        DriveConfig(id=2, name="本地", drive_type="local", config_data={}, is_active=False)])
            db.commit()
        sandbox = PluginSandbox(max_workers=1)
        sandbox.set_plugin_specs([(module.__name__, module.__file__, str(package))])
        hooks = HookDispatcher()
        hooks.set_sandbox(sandbox)
        plugin = module.PrettyServerPlugin()
        meta = plugin.get_meta()
        assert {"drive.upload", "drive.config.list"} <= set(meta.permissions)
        assert meta.hooks == ["after_upload", "after_transfer"]
        app = host_app(factory)
        context = PluginContext(PLUGIN_ID, hooks=hooks, permissions=meta.permissions, logger=logging.getLogger("it"),
                                db_factory=factory, app=app, plugin_data_dir=directory + "/plugin_data")
        hooks.set_plugins_ref({PLUGIN_ID: (meta, plugin, True)})
        scheduler = init_scheduler("sqlite:///" + directory + "/jobs.sqlite3")
        scheduler.start(paused=True)
        await plugin.on_load(context)
        assert sorted(hooks.get_hook_names()) == ["after_transfer", "after_upload"]
        base = f"/api/plugins/{PLUGIN_ID}/pretty-server"
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://t", headers=AUTH) as c:
            r = await c.post(base + "/servers", json={"name": "emby", "type": "emby", "url": world.url + "/emby",
                                                      "username": "admin", "password": "pw"})
            assert r.status_code == 200, r.text
            server_id = r.json()["server"]["id"]
            view = (await c.get(base + "/refresh")).json()
            assert view["hooks"] is True
            assert [(d["id"], d["name"], d["is_active"]) for d in view["drives"]] == [(1, "115 主盘", True),
                                                                                     (2, "本地", False)]
            assert "private-cookie" not in json.dumps(view)
            r = await c.post(base + "/refresh/rules", json={"drive_id": 1, "drive_path": "/影视", "server_id": server_id,
                                                            "server_path": "/mnt/media/tv", "delay_minutes": 1})
            assert r.status_code == 200, r.text

            async def dispatch(name, data):
                result = await hooks.dispatch(name, HookContext(hook_name=name, data=data))
                assert result.success and not result.errors and not result.modified, result

            await dispatch("after_upload", {"upload_task_id": 7, "drive_config_id": 1, "filename": "01.mkv",
                                            "remote_path": "/影视/某剧/S01/01.mkv"})
            await dispatch("after_transfer", {"task_id": 8, "target_drive_id": 1, "target_path": "/影视/某剧/S01",
                                              "filename": "02.mkv", "rel_path": "S01/02.mkv", "batch_id": "b"})
            await dispatch("after_transfer", {"task_id": 9, "target_drive_id": 2, "target_path": "/影视/某剧",
                                              "filename": "x.mkv"})  # no rule for drive 2
            assert (await c.get(base + "/refresh")).json()["queue"]["inbox"] == 2

            # The host tick job opens the window and, a delay later, sends the refresh.
            runtime = plugin.runtime
            runtime.refresher.clock = lambda: time.time() + 61
            await module.scheduled_tick()
            await runtime.scheduler._refresh_task
            sent = [w[3] for w in world.writes if w[1] == "media_updated"]
            assert sent == [{"Updates": [{"Path": "/mnt/media/tv/某剧/S01", "UpdateType": "Created"}]}], sent
            queue = (await c.get(base + "/refresh")).json()["queue"]
            assert [(w["files"], w["phase"]) for w in queue["items"]] == [(2, "second")], queue

            # A broken config must not fail the hook (three failures would auto-disable the plugin).
            config_file = Path(runtime.directory) / "config.json"
            config_text = config_file.read_text(encoding="utf-8")
            config_file.write_text("{broken", encoding="utf-8")
            await dispatch("after_upload", {"upload_task_id": 10, "drive_config_id": 1, "filename": "03.mkv",
                                            "remote_path": "/影视/某剧/S01/03.mkv"})
            assert (await c.get(base + "/refresh")).json()["queue"]["inbox"] == 0

            # A capture that cannot write is reported through ctx.logger: the host carries the line back and logs
            # it as this plugin's (older hosts have no ctx.logger; the line only reaches their console).
            config_file.write_text(config_text, encoding="utf-8")
            state_file = Path(runtime.directory) / "state.sqlite3"
            mode = state_file.stat().st_mode
            lines = []
            sink = host_logger.add(lambda m: lines.append(str(m).rstrip("\n")),
                                   format="{name}:{function} | {level} | {message}")
            state_file.chmod(0o444)
            try:
                await dispatch("after_upload", {"upload_task_id": 11, "drive_config_id": 1, "filename": "04.mkv",
                                                "remote_path": "/影视/某剧/S01/04.mkv"})
            finally:
                state_file.chmod(mode)
                host_logger.remove(sink)
            if hasattr(HookContext, "logger"):
                prefix = f"plugin/{PLUGIN_ID}:on_drive_event | WARNING | [PrettyServer] 实时刷新：记录「04.mkv」失败（"
                assert any(line.startswith(prefix) and line.endswith("这个文件不会触发刷新") for line in lines), lines
        await plugin.on_unload()
        hooks.unregister_plugin(PLUGIN_ID)
        context.unregister_jobs()
        assert not hooks.get_hook_names()
        scheduler.shutdown(wait=False)
        await asyncio.sleep(0)
        await sandbox.shutdown()
        engine.dispose()
    await world.stop()
    print("PASS: 实时刷新 hooks through the real HookDispatcher + process sandbox, host drive list, tick-driven refresh")


asyncio.run(run())
asyncio.run(run_hooks())
