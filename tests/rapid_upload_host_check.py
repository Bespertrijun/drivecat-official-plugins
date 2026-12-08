"""对真实 DriveCat 宿主模块跑 115 秒传插件（单独进程，宿主的 app 包与 devrt 桩不能混用）。

DRIVECAT_BACKEND=/path/to/DriveCat/backend PYTHONPATH=$DRIVECAT_BACKEND \\
    /path/to/DriveCat/backend/.venv/bin/python tests/rapid_upload_host_check.py -v

验证：真实 get_current_user 鉴权（无 token 401 / 其他插件 token 403 / 本插件 token 200）、
真实 DriveProxy 权限表 + RapidUploadResult / FileInfo / DriveAuthError / DriveBusyError 的配合、
旧权限表下给出"宿主版本过旧"。
"""

import asyncio
import hashlib
import importlib.util
import logging
import os
import sys
import tempfile
import time
import unittest
from datetime import timedelta
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
BACKEND = Path(os.environ.get("DRIVECAT_BACKEND", ROOT.parent / "DriveCat/backend"))
sys.path.insert(0, str(BACKEND))

import httpx  # noqa: E402
from fastapi import FastAPI  # noqa: E402
from sqlalchemy import create_engine  # noqa: E402
from sqlalchemy.orm import sessionmaker  # noqa: E402

from app.auth.service import AuthService  # noqa: E402
from app.database import get_db  # noqa: E402
from app.drives.base import DriveAuthError, DriveBusyError, FileInfo, RapidUploadResult  # noqa: E402
from app.models.user import Base, User  # noqa: E402
from app.plugin.base import DriveProxy, PluginContext  # noqa: E402

PLUGIN_ID = "rapidhostcheck01"


def load_plugin():
    name = f"drivecat_plugin_{PLUGIN_ID}_main"
    spec = importlib.util.spec_from_file_location(name, ROOT / "plugins/rapid-upload/main.py")
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module
    spec.loader.exec_module(module)
    return module


class HostDrive:
    """只实现插件用到的方法，返回宿主真实模型。"""

    def __init__(self):
        self.data = os.urandom(300_000)
        self.sha1 = hashlib.sha1(self.data).hexdigest()
        self.files = {"0": [FileInfo(id="10", name="a.bin", size=len(self.data), is_dir=False,
                                     content_hash=self.sha1, download_id="pcabc")]}
        self.hash_error = None
        self.challenges = {}

    async def list_files(self, parent_id="0"):
        return list(self.files.get(str(parent_id), []))

    async def ensure_dir(self, parent_id, name):
        for f in self.files.setdefault(str(parent_id), []):
            if f.is_dir and f.name == name:
                return f.id
        fid = f"d{len(self.files) + 100}"
        self.files[str(parent_id)].append(FileInfo(id=fid, name=name, size=0, is_dir=True))
        return fid

    async def rapid_upload(self, name, size, sha1, parent_id="0", *, sign_key="", sign_value=""):
        if sha1.lower() != self.sha1:
            return RapidUploadResult(status="unavailable", message="none")
        if not sign_key:
            self.challenges["k"] = (0, size - 1)
            return RapidUploadResult(status="challenge", sign_key="k", sign_check=f"0-{size - 1}",
                                     range_start=0, range_end=size - 1)
        if sign_value.lower() != self.sha1:
            return RapidUploadResult(status="failed", message="bad sign")
        info = FileInfo(id="99", name=name, size=size, is_dir=False, content_hash=self.sha1)
        self.files.setdefault(str(parent_id), []).append(info)
        return RapidUploadResult(status="success", file=info)

    async def hash_range(self, file_id, start, end, *, algorithm="sha1"):
        if self.hash_error:
            raise self.hash_error
        return hashlib.sha1(self.data[start:end + 1]).hexdigest()


class Context(PluginContext):
    def __init__(self, drive, **kw):
        super().__init__(**kw)
        self.drive = drive

    def list_drives(self):
        return [{"id": 1, "name": "115", "drive_type": "115", "is_active": True}]

    async def get_drive(self, drive_config_id):
        return DriveProxy(self.drive, self.permissions)


class RealHostTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        engine = create_engine(f"sqlite:///{self.temp.name}/host.db")
        Base.metadata.create_all(engine)
        factory = sessionmaker(bind=engine)
        with factory() as db:
            db.add(User(username="admin", hashed_password="x"))
            db.commit()
        self.app = FastAPI()

        def db_override():
            db = factory()
            try:
                yield db
            finally:
                db.close()

        self.app.dependency_overrides[get_db] = db_override
        self.drive = HostDrive()
        module = load_plugin()
        self.plugin = module.RapidUploadPlugin()
        manifest_perms = self.plugin.get_meta().permissions
        self.ctx = Context(self.drive, plugin_id=PLUGIN_ID, hooks=None, permissions=manifest_perms,
                           logger=logging.getLogger("hostcheck"), app=self.app,
                           plugin_data_dir=self.temp.name)
        await self.plugin.on_load(self.ctx)
        self.addAsyncCleanup(self.plugin.on_unload)
        self.client = httpx.AsyncClient(transport=httpx.ASGITransport(app=self.app), base_url="http://h")
        self.addAsyncCleanup(self.client.aclose)
        self.base = f"/api/plugins/{PLUGIN_ID}/rapid"

    def token(self, **claims):
        return AuthService.create_access_token({"sub": "admin", **claims}, timedelta(minutes=5))

    async def test_route_auth(self):
        self.assertEqual((await self.client.get(self.base + "/status")).status_code, 401)
        other = self.token(scope="plugin", plugin_id="someoneelse")
        resp = await self.client.get(self.base + "/status", headers={"Authorization": f"Bearer {other}"})
        self.assertEqual(resp.status_code, 403)
        mine = self.token(scope="plugin", plugin_id=PLUGIN_ID)
        resp = await self.client.get(self.base + "/status", headers={"Authorization": f"Bearer {mine}"})
        self.assertEqual(resp.status_code, 200, resp.text)
        full = self.token()
        resp = await self.client.get(self.base + "/shares", headers={"Authorization": f"Bearer {full}"})
        self.assertEqual(resp.status_code, 200)

    async def test_receive_and_provider_with_real_models(self):
        headers = {"Authorization": f"Bearer {self.token(scope='plugin', plugin_id=PLUGIN_ID)}"}
        text = f"115://dir/b.bin|{len(self.drive.data)}|{self.drive.sha1.upper()}"
        resp = await self.client.post(self.base + "/receive/tasks", headers=headers, json={
            "text": text, "drive_id": 1, "parent_id": "0"})
        self.assertEqual(resp.status_code, 200, resp.text)
        task_id = resp.json()["id"]
        for _ in range(200):
            task = (await self.client.get(f"{self.base}/receive/tasks/{task_id}", headers=headers)).json()
            if task["status"] not in ("queued", "running"):
                break
            await asyncio.sleep(0.02)
        self.assertEqual(task["status"], "done", task)
        self.assertEqual(task["items"][0]["status"], "success", task)

        # 应答器：真实 DriveBusyError（TimeoutError 子类）→ busy；真实 DriveAuthError → error
        shares = self.plugin.shares
        from rapid_crypto import challenge_mac, derive_keys

        keys = derive_keys(bytes(16), "")
        sid = "aB3k9Xm2Qp7Z"
        shares.shares[sid] = {"share_id": sid, "relay_url": "http://r", "owner_secret": "o", "key_b64u": "k",
                              "mac_key": keys["mac_key"].hex(), "status": "active", "paused": False,
                              "expire_at": None, "max_challenges": 0, "used_challenges": 0}
        shares._items[sid] = {"1": {"drive_id": 1, "pickcode": "pcabc", "size": len(self.drive.data),
                                    "sha1": self.drive.sha1, "path": "a.bin"}}

        def msg(start):
            ts = int(time.time())
            return {"share_id": sid, "item_id": "1", "start": start, "end": start + 4095, "ts": ts,
                    "mac": challenge_mac(keys["mac_key"], sid, "1", start, start + 4095, ts)}

        ok = await shares.handle_challenge(msg(0))
        self.assertEqual(ok, {"ok": True, "sha1": hashlib.sha1(self.drive.data[:4096]).hexdigest()})
        self.drive.hash_error = DriveBusyError("slots full")
        self.assertEqual((await shares.handle_challenge(msg(4096)))["code"], "busy")
        self.drive.hash_error = DriveAuthError("expired")
        self.assertEqual((await shares.handle_challenge(msg(8192)))["code"], "error")

    async def test_old_permission_map_reports_old_host(self):
        saved = DriveProxy.PERMISSION_MAP
        DriveProxy.PERMISSION_MAP = {**saved, "drive.upload": ["upload_file", "mkdir", "rapid_upload"],
                                     "drive.download": ["download_file"]}
        self.addCleanup(setattr, DriveProxy, "PERMISSION_MAP", saved)
        headers = {"Authorization": f"Bearer {self.token()}"}
        text = f"115://b.bin|{len(self.drive.data)}|{self.drive.sha1}"
        task_id = (await self.client.post(self.base + "/receive/tasks", headers=headers, json={
            "text": text, "drive_id": 1, "parent_id": "0"})).json()["id"]
        for _ in range(200):
            task = (await self.client.get(f"{self.base}/receive/tasks/{task_id}", headers=headers)).json()
            if task["status"] not in ("queued", "running"):
                break
            await asyncio.sleep(0.02)
        self.assertEqual(task["status"], "failed")
        self.assertIn("宿主版本过旧", task["message"])
        self.plugin.update_settings({**self.plugin.settings, "relay_url": "http://127.0.0.1:9"})
        resp = await self.client.post(self.base + "/shares", headers=headers, json={
            "drive_id": 1, "parent_id": "0", "items": [{"id": "10"}]})
        self.assertEqual(resp.status_code, 400)
        self.assertIn("宿主版本过旧", resp.json()["detail"])


if __name__ == "__main__":
    unittest.main()
