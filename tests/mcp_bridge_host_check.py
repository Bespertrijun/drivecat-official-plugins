"""对真实 DriveCat 宿主模块跑 MCP 桥接插件（单独进程，宿主的 app 包与 devrt 桩不能混用）。

DRIVECAT_BACKEND=/path/to/DriveCat/backend /path/to/DriveCat/backend/.venv/bin/python tests/mcp_bridge_host_check.py -v

验证：
- 真实 register_router + get_current_user：/admin 无令牌 401、别的插件令牌 403、本插件令牌 200；
  /v1 是 public：不认 DriveCat 登录令牌，只认本插件密钥；
- 真实 EventBus：emit_hook（宿主业务代码发事件的同一入口）→ 长轮询收到；吊销后退订；
- 真实 PluginContext 阶段 1 方法 + SQLite 表（网盘、同步 / 监控规则、批次、自定义任务、日志文件）；
- 二次确认在真实宿主上执行（镜像同步、启用删本地文件的监控规则、删除网盘文件）；
- context.revoke() 之后工具调用一律 403。
"""

import asyncio
import importlib.util
import json
import logging
import os
import sys
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
BACKEND = Path(os.environ.get("DRIVECAT_BACKEND", ROOT.parent / "DriveCat/backend"))
sys.path.insert(0, str(BACKEND))

import httpx  # noqa: E402
from fastapi import FastAPI  # noqa: E402
from sqlalchemy import create_engine  # noqa: E402
from sqlalchemy.orm import sessionmaker  # noqa: E402
from sqlalchemy.pool import StaticPool  # noqa: E402

from app.auth.service import AuthService  # noqa: E402
from app.core import scheduler as scheduler_core  # noqa: E402
from app.core.drive_health import get_drive_health  # noqa: E402
from app.core.hook_events import emit_hook  # noqa: E402
from app.database import get_db  # noqa: E402
from app.drives.base import FileInfo, ListResult  # noqa: E402
from app.models.custom_job import CustomJob  # noqa: E402
from app.models.drive import DriveConfig  # noqa: E402
from app.models.sync import SyncRule  # noqa: E402
from app.models.transfer import TransferBatch, TransferTask  # noqa: E402
from app.models.user import Base, User  # noqa: E402
from app.models.watch import WatchRule  # noqa: E402
from app.plugin.base import PluginContext  # noqa: E402
from app.plugin.events import get_event_bus  # noqa: E402
from app.plugin.hooks import HookDispatcher  # noqa: E402
from app.plugin.plugin_log import plugin_logger  # noqa: E402

sys.path.insert(0, str(ROOT))
from devrt.mock_drive import MockDrive  # noqa: E402  （只借它的内存文件系统，返回值换成宿主真实模型）

PLUGIN_ID = "f0b216002557b0a1"
BASE = f"/api/plugins/{PLUGIN_ID}"
SECRET_COOKIE = "UID=SECRET_COOKIE_VALUE"


def load_plugin():
    name = f"drivecat_plugin_{PLUGIN_ID}_main"
    spec = importlib.util.spec_from_file_location(name, ROOT / "plugins/mcp-bridge/main.py")
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module
    spec.loader.exec_module(module)
    return module


def _host_file(f, location=None):
    return FileInfo(id=f.id, name=f.name, size=f.size, is_dir=f.is_dir, parent_id=f.parent_id,
                    modified_at=f.modified_at, location=location or getattr(f, "location", None))


class HostDrive:
    """网盘实例替身：方法签名同 BaseDrive，返回宿主真实的 FileInfo / ListResult。"""

    def __init__(self):
        self.mem = MockDrive()

    async def list_files(self, parent_id="0"):
        return [_host_file(f) for f in await self.mem.list_files(parent_id)]

    async def list_files_page(self, parent_id="0", page_token=None, limit=100, order_by="name", order_dir="asc"):
        page = await self.mem.list_files_page(parent_id, page_token, limit, order_by, order_dir)
        return ListResult(files=[_host_file(f) for f in page.files], next_page_token=page.next_page_token)

    async def search_files(self, keyword):
        return [_host_file(f) for f in await self.mem.search_files(keyword)]

    async def get_ancestors(self, folder_id):
        return await self.mem.get_ancestors(folder_id)

    async def rename(self, file_id, new_name):
        return await self.mem.rename(file_id, new_name)

    async def move(self, file_id, new_parent_id):
        return await self.mem.move(file_id, new_parent_id)

    async def delete(self, file_id):
        return await self.mem.delete(file_id)

    async def ensure_dir(self, parent_id, name):
        return await self.mem.ensure_dir(parent_id, name)

    async def mkdir(self, parent_id, name):
        return await self.mem.mkdir(parent_id, name)

    async def get_quota(self):
        return await self.mem.get_quota()


class _Job:
    def __init__(self, job_id, name, paused=False):
        self.id, self.name, self.trigger, self.args = job_id, name, "interval[0:05:00]", [job_id]
        self.next_run_time = None if paused else datetime.now(timezone.utc)

    def modify(self, **kwargs):
        pass


class _Scheduler:
    def __init__(self, jobs):
        self.jobs = {j.id: j for j in jobs}

    def get_job(self, job_id):
        return self.jobs.get(job_id)

    def get_jobs(self):
        return list(self.jobs.values())

    def pause_job(self, job_id):
        self.jobs[job_id].next_run_time = None

    def resume_job(self, job_id):
        self.jobs[job_id].next_run_time = datetime.now(timezone.utc)

    def remove_job(self, job_id):
        self.jobs.pop(job_id, None)

    def add_job(self, func, trigger, args=None, id=None, name=None, replace_existing=False):
        self.jobs[id] = _Job(id, name)


class RealHostTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        engine = create_engine("sqlite://", connect_args={"check_same_thread": False}, poolclass=StaticPool)
        Base.metadata.create_all(engine)
        self.addCleanup(engine.dispose)
        self.factory = sessionmaker(bind=engine, autocommit=False, autoflush=False)
        with self.factory() as db:
            db.add(User(username="admin", hashed_password="x"))
            db.add_all([
                DriveConfig(id=1, name="gd-a", drive_type="google", config_data={"refresh_token": "SECRET_RT"}),
                DriveConfig(id=2, name="115-b", drive_type="115", config_data={"cookies": SECRET_COOKIE}),
                DriveConfig(id=3, name="off", drive_type="google", config_data={}, is_active=False),
            ])
            db.add_all([
                SyncRule(id=1, name="电影库", source_drive_id=2, target_drive_id=1, source_path="/电影",
                         target_path="/电影"),
                SyncRule(id=2, name="镜像", source_drive_id=2, target_drive_id=1, source_path="/a",
                         target_path="/b", sync_direction="mirror"),
                SyncRule(id=3, name="停用", source_drive_id=2, target_drive_id=1, source_path="/c",
                         target_path="/d", is_enabled=False),
                WatchRule(id=1, name="上传后删除", local_path=str(Path(self.temp.name) / "w1"), post_action="delete",
                          is_enabled=False),
                WatchRule(id=2, name="保留", local_path=str(Path(self.temp.name) / "w2"), post_action="keep",
                          is_enabled=False),
                CustomJob(id="custom_1", name="我的脚本", code="print('secret code')", trigger_type="interval",
                          trigger_args={"minutes": 5}, is_enabled=True),
                TransferBatch(id=9, kind="folder", origin_type="manual", name="动漫", phase="ready"),
            ])
            db.commit()
            db.add_all([
                TransferTask(id=i, source_drive_id=2, target_drive_id=1, source_path=f"/s/{i}", target_path="/t",
                             filename=f"f{i}.mkv", status="failed" if i % 2 else "success",
                             error_message="boom https://h/x?token=LEAK" if i % 2 else None,
                             batch_id=9 if i > 3 else None)
                for i in range(1, 7)
            ])
            db.commit()

        self.app = FastAPI()

        def db_override():
            db = self.factory()
            try:
                yield db
            finally:
                db.close()

        self.app.dependency_overrides[get_db] = db_override

        # 宿主单例 / 外部依赖替身
        self.drive = HostDrive()

        async def fake_instance(config_id, drive_type, config_data):
            return self.drive

        self.sync_runs = []
        test = self

        class FakeSync:
            async def run_sync(self, rule_id, *, manual=False, on_batch_opened=None):
                test.sync_runs.append(rule_id)
                on_batch_opened(100 + len(test.sync_runs))

        self.toggled = []
        running = set()

        def toggle_rule(rule):
            self.toggled.append((rule.id, rule.is_enabled))
            (running.add if rule.is_enabled else running.discard)(rule.id)

        watcher = SimpleNamespace(
            toggle_rule=toggle_rule,
            get_status=lambda: {"active_watchers": len(running), "active_rule_ids": sorted(running),
                                "queue_size": 0, "worker_running": True},
        )
        log_path = Path(self.temp.name) / "app.log"
        log_path.write_text(
            "2026-12-12 10:00:00 | ERROR    | app.core.sync_manager:run:1 | [SyncManager] 同步失败 "
            "https://api.example.com/x?access_token=LEAKED\n"
            "2026-12-12 10:00:01 | INFO     | app.core.x:f:1 | [Other] hello\n", encoding="utf-8")
        self.scheduler = _Scheduler([_Job("prune_empty_dirs", "Prune"), _Job("sync_1", "sync"),
                                     _Job("custom_1", "我的脚本")])
        patches = [
            mock.patch("app.drives.drive_factory.get_drive_instance", fake_instance),
            mock.patch("app.core.sync_manager.get_sync_manager", lambda: FakeSync()),
            mock.patch("app.plugin.context_control.BATCH_WAIT_SECONDS", 0.5),
            mock.patch("app.api.watcher.get_watcher_service", lambda: watcher),
            mock.patch("app.core.watcher_service.get_watcher_service", lambda: watcher),
            mock.patch("app.api.logs._get_log_path", lambda: log_path),
            mock.patch.object(scheduler_core, "_scheduler", self.scheduler),
            mock.patch.object(scheduler_core, "_scheduler_db_factory", self.factory),
        ]
        for p in patches:
            p.start()
            self.addCleanup(p.stop)
        health = get_drive_health()
        health._state[2] = {"status": "auth_expired", "message": "cookie 过期 " + SECRET_COOKIE,
                            "since": datetime(2026, 12, 1, tzinfo=timezone.utc), "checked_at": None}
        self.addCleanup(lambda: health._state.pop(2, None))

        get_event_bus().reset()
        self.addCleanup(get_event_bus().reset)
        module = load_plugin()
        self.plugin = module.McpBridgePlugin()

        async def no_sleep(_):
            return None

        self.plugin.throttle._sleep = no_sleep
        self.ctx = PluginContext(plugin_id=PLUGIN_ID, hooks=HookDispatcher(), permissions=self.plugin.get_meta().permissions,
                                 logger=plugin_logger(PLUGIN_ID), db_factory=self.factory, app=self.app,
                                 plugin_data_dir=self.temp.name)
        await self.plugin.on_load(self.ctx)
        self.client = httpx.AsyncClient(transport=httpx.ASGITransport(app=self.app), base_url="http://dc.test")
        self.addAsyncCleanup(self.client.aclose)
        self.unloaded = False

    async def asyncTearDown(self):
        if not self.unloaded:
            await self.plugin.on_unload()
            self.ctx.revoke()

    # ── helpers ──

    def token(self, **claims):
        return AuthService.create_access_token({"sub": "admin", **claims}, timedelta(minutes=5))

    def admin_headers(self):
        return {"Authorization": f"Bearer {self.token(scope='plugin', plugin_id=PLUGIN_ID)}"}

    async def new_key(self, tiers, events=True):
        r = await self.client.post(f"{BASE}/admin/keys", headers=self.admin_headers(),
                                   json={"name": "host", "tiers": tiers, "events": events})
        self.assertEqual(r.status_code, 200, r.text)
        return {"Authorization": "Bearer " + r.json()["secret"]}

    async def tool(self, h, name, args=None, status=200):
        r = await self.client.post(f"{BASE}/v1/tools/{name}", headers=h, json=args or {})
        self.assertEqual(r.status_code, status, r.text)
        return r.json()

    async def confirm(self, h, issued):
        self.assertTrue(issued.get("needs_confirmation"), issued)
        return (await self.tool(h, "confirm_action", {"confirm_token": issued["confirm_token"],
                                                      "description": issued["description"]}))["result"]

    # ── tests ──

    async def test_admin_requires_drivecat_login_and_v1_requires_bridge_key(self):
        self.assertEqual((await self.client.get(f"{BASE}/admin/state")).status_code, 401)
        other = {"Authorization": f"Bearer {self.token(scope='plugin', plugin_id='someoneelse')}"}
        self.assertEqual((await self.client.get(f"{BASE}/admin/state", headers=other)).status_code, 403)
        r = await self.client.get(f"{BASE}/admin/state", headers=self.admin_headers())
        self.assertEqual(r.status_code, 200, r.text)
        state = r.json()
        self.assertTrue(state["public_routes"])
        self.assertEqual(state["missing_capabilities"], [])
        self.assertEqual(state["host_api_version"], 2)
        self.assertEqual(state["subscribed"], ["after_folder_transfer", "after_sync", "on_error", "on_startup"])
        full = {"Authorization": f"Bearer {self.token()}"}
        self.assertEqual((await self.client.get(f"{BASE}/admin/state", headers=full)).status_code, 200)
        # /v1：DriveCat 的令牌不算数，桥接密钥不需要 DriveCat 登录
        self.assertEqual((await self.client.get(f"{BASE}/v1/ping", headers=full)).status_code, 401)
        self.assertEqual((await self.client.get(f"{BASE}/v1/ping", headers=self.admin_headers())).status_code, 401)
        h = await self.new_key({"read": True})
        r = await self.client.get(f"{BASE}/v1/ping", headers=h)
        self.assertEqual(r.status_code, 200, r.text)
        # 桥接密钥也进不了 /admin
        self.assertEqual((await self.client.get(f"{BASE}/admin/state", headers=h)).status_code, 401)

    async def test_read_tools_against_real_context(self):
        h = await self.new_key({"read": True})
        status = (await self.tool(h, "drives_status"))["result"]
        dumped = json.dumps(status, ensure_ascii=False)
        self.assertNotIn("SECRET", dumped)
        drives = {d["id"]: d for d in status["drives"]}
        self.assertEqual(drives[2]["health"]["status"], "auth_expired")
        self.assertEqual(drives[3]["health"]["status"], "disabled")
        self.assertIn("today_upload", drives[1])
        listing = (await self.tool(h, "list_dir", {"drive_id": 1, "folder_id": "d1", "limit": 2}))["result"]
        self.assertEqual(listing["folder_path"], "/动漫")
        self.assertEqual(listing["next_page_token"], "2")
        self.assertTrue(listing["items"][0]["modified_at"].endswith("+00:00"))
        found = (await self.tool(h, "search_files", {"drive_id": 1, "keyword": "千与千寻"}))["result"]
        self.assertEqual(found["items"][0]["location"], "电影")
        logs = (await self.tool(h, "query_logs", {"level": "ERROR"}))["result"]
        self.assertEqual(len(logs["items"]), 1)
        self.assertNotIn("LEAKED", json.dumps(logs, ensure_ascii=False))
        tasks = (await self.tool(h, "list_tasks", {"status": "failed"}))["result"]
        self.assertTrue(tasks["items"])
        self.assertNotIn("LEAK", json.dumps(tasks, ensure_ascii=False))
        batch = (await self.tool(h, "list_tasks", {"view": "batch", "batch_id": "batch-9"}))["result"]
        self.assertEqual(batch["total"], 3)
        await self.tool(h, "list_tasks", {"view": "batch", "batch_id": "batch-404"}, status=404)
        rules = (await self.tool(h, "list_rules", {"kind": "sync"}))["result"]["sync_rules"]
        self.assertEqual({r["id"]: r["sync_direction"] for r in rules}, {1: "one_way", 2: "mirror", 3: "one_way"})
        watch = (await self.tool(h, "list_rules", {"kind": "watch"}))["result"]
        self.assertEqual(watch["watcher"]["worker_running"], True)
        jobs = (await self.tool(h, "list_rules", {"kind": "jobs"}))["result"]["jobs"]
        self.assertNotIn("secret code", json.dumps(jobs))
        self.assertEqual({j["id"]: j["kind"] for j in jobs},
                         {"prune_empty_dirs": "builtin", "sync_1": "sync", "custom_1": "custom"})

    async def test_control_and_confirmations_on_real_host(self):
        h = await self.new_key({"read": True, "control": True, "organize": True, "delete": True})
        started = (await self.tool(h, "trigger_sync", {"rule_id": 1}))["result"]
        self.assertEqual(started["status"], "started")
        self.assertEqual(started["batch_id"], "batch-101")
        await self.tool(h, "trigger_sync", {"rule_id": 3}, status=409)
        mirror = await self.confirm(h, (await self.tool(h, "trigger_sync", {"rule_id": 2}))["result"])
        self.assertEqual(mirror["result"]["status"], "started")
        await asyncio.sleep(0.05)
        self.assertEqual(self.sync_runs, [1, 2])
        # 监控规则：启用 post_action=delete 的规则需要确认，确认后走宿主真实的 set_rule_enabled
        issued = (await self.tool(h, "set_watch_rule", {"rule_id": 1, "enabled": True}))["result"]
        self.assertIn("删除本地文件", issued["risk"])
        self.assertEqual(self.toggled, [])
        done = await self.confirm(h, issued)
        self.assertEqual(done["result"], {"rule_id": 1, "is_enabled": True, "changed": True, "active": True})
        plain = (await self.tool(h, "set_watch_rule", {"rule_id": 2, "enabled": True}))["result"]
        self.assertTrue(plain["changed"])
        self.assertEqual(self.toggled, [(1, True), (2, True)])
        # 定时任务：sync 只读 → 403；自定义任务 resume / trigger → 确认；内置 pause 直接执行
        await self.tool(h, "job_action", {"job_id": "sync_1", "action": "trigger"}, status=403)
        trig = await self.confirm(h, (await self.tool(h, "job_action", {"job_id": "custom_1", "action": "trigger"}))["result"])
        self.assertTrue(trig["result"]["ok"])
        paused = (await self.tool(h, "job_action", {"job_id": "prune_empty_dirs", "action": "pause"}))["result"]
        self.assertEqual(paused["kind"], "builtin")
        err = await self.tool(h, "job_action", {"job_id": "prune_empty_dirs", "action": "trigger"}, status=409)
        self.assertIn("paused", err["error"]["message"])  # 已暂停 → ValueError
        # 任务：宿主真实的 retry / cancel 规则（源盘凭证失效时宿主拒绝重试，原因原样给到 Agent）
        err = await self.tool(h, "task_action", {"action": "retry", "item_id": "transfer-1"}, status=409)
        self.assertIn("凭证", err["error"]["message"])
        get_drive_health()._state.pop(2, None)
        r = (await self.tool(h, "task_action", {"action": "retry", "item_id": "transfer-1"}))["result"]
        self.assertEqual(r, {"id": "transfer-1", "status": "quota_pending"})
        await self.tool(h, "task_action", {"action": "retry", "item_id": "transfer-2"}, status=409)  # 成功的不能重试
        batch = (await self.tool(h, "task_action", {"action": "retry_batch_failed", "item_id": "batch-9"}))["result"]
        self.assertEqual(batch["retried_count"], 1)
        # 同一文件已有进行中的任务（目标目录带不带末尾斜杠算同一个）→ 宿主拒绝重试，原因原样给到 Agent
        with self.factory() as db:
            db.add(TransferTask(id=7, source_drive_id=2, target_drive_id=1, source_path="/s/3", target_path="/t/",
                                filename="f3.mkv", status="pending"))
            db.commit()
        err = await self.tool(h, "task_action", {"action": "retry", "item_id": "transfer-3"}, status=409)
        self.assertIn("同一文件已有进行中的任务 transfer-7", err["error"]["message"])
        # 不存在的网盘 → LookupError → 404
        err = await self.tool(h, "create_transfer", {"source_drive_id": 99, "target_drive_id": 1,
                                                     "source_path": "/a.mkv"}, status=404)
        self.assertIn("not found", err["error"]["message"])
        await self.tool(h, "create_transfer", {"source_drive_id": 2, "target_drive_id": 1,
                                               "source_path": "/电影/不存在.mkv"}, status=404)
        await self.tool(h, "create_transfer", {"source_drive_id": 2, "target_drive_id": 1,
                                               "source_path": "/电影"}, status=409)  # 目录
        # 网盘整理 + 删除（真实 DriveProxy 权限表）
        made = (await self.tool(h, "make_dir", {"drive_id": 1, "path": "整理/2026"}))["result"]
        self.assertEqual(made["folder_path"], "/整理/2026")
        moved = (await self.tool(h, "move_items", {"drive_id": 1, "folder_id": "0", "file_ids": ["f10"],
                                                   "target_folder_id": made["folder_id"], "dry_run": False}))["result"]
        self.assertEqual(moved["moved"], 1)
        renamed = (await self.tool(h, "rename_items", {"drive_id": 1, "folder_id": made["folder_id"], "dry_run": False,
                                                       "items": [{"file_id": "f10", "new_name": "说明.txt"}]}))["result"]
        self.assertEqual(renamed["renamed"], 1)
        deleted = await self.confirm(h, (await self.tool(h, "delete_items", {"drive_id": 1, "folder_id": made["folder_id"],
                                                                             "file_ids": ["f10"]}))["result"])
        self.assertEqual(deleted["result"]["deleted"], 1)
        self.assertIsNone(self.drive.mem.get_file("f10"))

    async def test_real_event_bus_to_long_poll(self):
        h = await self.new_key({"read": True, "control": True})
        cursor = (await self.client.get(f"{BASE}/v1/events", headers=h)).json()["next_after"]
        waiter = asyncio.create_task(self.client.get(f"{BASE}/v1/events", headers=h,
                                                     params={"after": cursor, "wait": 10}))
        await asyncio.sleep(0.1)
        self.assertFalse(waiter.done())
        emit_hook("on_error", {"source": "drive_auth", "message": "凭证失效 " + SECRET_COOKIE, "drive_id": 2,
                               "drive_name": "115-b", "drive_type": "115"})
        r = await asyncio.wait_for(waiter, 5)
        body = r.json()
        self.assertEqual(len(body["events"]), 1, body)
        ev = body["events"][0]
        self.assertEqual((ev["name"], ev["kind"], ev["wake"]), ("on_error", "drive_auth", True))
        self.assertNotIn("SECRET_COOKIE_VALUE", json.dumps(ev, ensure_ascii=False))
        self.assertTrue(ev["ts"].endswith("+00:00"))
        # AI 触发同步后，宿主发出的 after_sync 被标 ai_related；批次内单文件失败不唤醒；after_upload 默认不记录
        started = (await self.tool(h, "trigger_sync", {"rule_id": 1}))["result"]
        bid = int(started["batch_id"].split("-")[1])
        emit_hook("after_sync", {"batch_id": bid, "kind": "sync_run", "name": "电影库", "sync_rule_id": 1,
                                 "success_count": 3, "failed_count": 0, "deferred_count": 0})
        emit_hook("on_error", {"source": "transfer", "message": "x", "task_id": 5, "batch_id": 9})
        emit_hook("after_upload", {"filename": "a.mkv"})
        await asyncio.sleep(0.2)
        body = (await self.client.get(f"{BASE}/v1/events", headers=h,
                                      params={"after": body["next_after"], "wait": 0})).json()
        self.assertEqual([(e["name"], e["wake"], e["ai_related"]) for e in body["events"]],
                         [("after_sync", True, True), ("on_error", False, False)])
        # 关闭 on_error 后宿主不再投递给本插件
        r = await self.client.put(f"{BASE}/admin/settings", headers=self.admin_headers(),
                                  json={"events": {"on_error": False}})
        self.assertNotIn("on_error", r.json()["subscribed"])
        latest = body["latest_id"]
        emit_hook("on_error", {"source": "sync", "message": "y"})
        await asyncio.sleep(0.2)
        self.assertEqual((await self.client.get(f"{BASE}/v1/events", headers=h,
                                                params={"after": latest, "wait": 0})).json()["events"], [])

    async def test_unload_then_revoke_like_plugin_manager(self):
        h = await self.new_key({"read": True})
        cursor = (await self.client.get(f"{BASE}/v1/events", headers=h)).json()["next_after"]
        waiter = asyncio.create_task(self.client.get(f"{BASE}/v1/events", headers=h,
                                                     params={"after": cursor, "wait": 20}))
        await asyncio.sleep(0.1)
        # PluginManager._unload_plugin：on_unload → 注销钩子 → 摘路由 → revoke
        await self.plugin.on_unload()
        r = await asyncio.wait_for(waiter, 3)
        self.assertEqual(r.json()["events"], [])
        self.ctx.revoke()
        self.unloaded = True
        self.assertFalse(get_event_bus().has_subscribers("on_error"))
        # 路由还没摘掉的窗口期：工具调用不会碰到已吊销的 context
        err = await self.tool(h, "drives_status", status=403)
        self.assertIn("停用", err["error"]["message"])

    async def test_revoked_context_while_loaded(self):
        h = await self.new_key({"read": True})
        self.ctx.revoke()
        err = await self.tool(h, "list_rules", {"kind": "sync"}, status=403)
        self.assertIn("revoked", err["error"]["message"])
        self.assertFalse(get_event_bus().has_subscribers("after_sync"))


if __name__ == "__main__":
    unittest.main()
