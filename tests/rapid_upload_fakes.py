"""115 秒传插件测试替身：假 115 云（全局去重 + status 2/1/7 随机区间二次校验）、假 Relay（HTTP + WS，
按 PROTOCOL.md §4/§5 实现）、假宿主上下文（FileProxy / DriveProxy 权限 / 路由挂载）。

插件 A（分享方）与插件 B（接收方）都跑真实插件代码，只有 115 与 Relay 是假的。
"""

import asyncio
import base64
import hashlib
import importlib.util
import json
import logging
import random
import secrets
import sys
import time
import types
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

from aiohttp import WSMsgType, web

ROOT = Path(__file__).resolve().parents[1]
PLUGIN_DIR = ROOT / "plugins/rapid-upload"
VECTORS = json.loads((Path(__file__).with_name("rapid_upload_vectors.json")).read_text(encoding="utf-8"))

sys.path.insert(0, str(ROOT))
from devrt import stubs  # noqa: E402

sys.modules.setdefault("app", types.ModuleType("app"))
sys.modules.setdefault("app.plugin", types.ModuleType("app.plugin"))
sys.modules["app.plugin.base"] = stubs
if str(PLUGIN_DIR) not in sys.path:
    sys.path.insert(0, str(PLUGIN_DIR))


def load_plugin_module(name: str = "rapid_upload_main_test"):
    if name in sys.modules:
        return sys.modules[name]
    spec = importlib.util.spec_from_file_location(name, PLUGIN_DIR / "main.py")
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module
    spec.loader.exec_module(module)
    return module


def sha1_hex(data: bytes) -> str:
    return hashlib.sha1(data).hexdigest()


class DriveAuthError(Exception):
    """与宿主同名：插件按类名识别凭证失效。"""


class DriveRateLimitError(Exception):
    """与宿主同名：插件按类名识别 115 频率限制（透传 HTTP 429）。"""


class DriveListLimitError(RuntimeError):
    """与宿主同名：插件按类名识别平铺安全上限短路。"""


class DriveBusyError(TimeoutError):
    pass


# ── 假 115 ──


class FakeFile:
    def __init__(self, id, name, size=0, is_dir=False, parent_id="0", content_hash=None,
                 download_id=None, location=None, modified_at=0):
        self.id = id
        self.name = name
        self.size = size
        self.is_dir = is_dir
        self.parent_id = parent_id
        self.content_hash = content_hash
        self.download_id = download_id
        self.location = location
        self.modified_at = modified_at


class RapidResult:
    """形状与宿主 RapidUploadResult 一致。"""

    def __init__(self, status, file=None, sign_key="", sign_check="", range_start=None,
                 range_end=None, code=None, message=""):
        self.status = status
        self.file = file
        self.sign_key = sign_key
        self.sign_check = sign_check
        self.range_start = range_start
        self.range_end = range_end
        self.code = code
        self.message = message


class Cloud:
    """115 全局内容库（按 SHA1 去重）。"""

    def __init__(self):
        self.blobs: Dict[str, bytes] = {}

    def add(self, data: bytes) -> str:
        digest = sha1_hex(data)
        self.blobs[digest] = data
        return digest


class FakeDrive115:
    """一个 115 账号。rapid_upload 模拟 initupload：status 2 直秒 / 1 没有 / 7 二次校验（校验真实数据）。"""

    def __init__(self, cloud: Cloud, label: str, seed: int = 1):
        self.cloud = cloud
        self.label = label
        self.rng = random.Random(seed)
        self.nodes: Dict[str, FakeFile] = {}
        self.data_by_pickcode: Dict[str, bytes] = {}
        self._next = 1000
        # sha1 → 二次校验区间序列（[] = 直秒）；未配置时随机
        self.policies: Dict[str, List[Tuple[int, int]]] = {}
        self.challenges: Dict[str, Tuple[str, int, int, List[Tuple[int, int]], str, str, int]] = {}
        self.calls: List[Tuple] = []
        self.hash_calls: List[Tuple[str, int, int]] = []
        self.ensure_calls: List[Tuple[str, str]] = []
        self.auth_expired = False
        self.rate_limited = False
        self.fail_list = False
        self.hash_error: Optional[BaseException] = None
        self.hash_delay = 0.0
        self.rapid_errors: List[BaseException] = []

    def _id(self) -> str:
        self._next += 1
        return str(self._next)

    def add_dir(self, parent_id: str, name: str, *, modified_at: int = 0) -> str:
        fid = self._id()
        self.nodes[fid] = FakeFile(fid, name, 0, True, parent_id, modified_at=modified_at)
        return fid

    def add_file(self, parent_id: str, name: str, data: bytes, *, with_hash: bool = True,
                 with_pickcode: bool = True, in_cloud: bool = True, modified_at: int = 0) -> FakeFile:
        fid = self._id()
        digest = sha1_hex(data)
        if in_cloud:
            self.cloud.add(data)
        pickcode = f"pc{self.label}{fid}" if with_pickcode else None
        info = FakeFile(fid, name, len(data), False, parent_id,
                        digest if with_hash else None, pickcode, modified_at=modified_at)
        self.nodes[fid] = info
        if pickcode:
            self.data_by_pickcode[pickcode] = data
        return info

    def children(self, parent_id: str) -> List[FakeFile]:
        return [n for n in self.nodes.values() if n.parent_id == str(parent_id)]

    def tree(self, parent_id: str = "0", prefix: str = "") -> Dict[str, Optional[str]]:
        """相对路径 → sha1（目录为 None）。"""
        out: Dict[str, Optional[str]] = {}
        for node in self.children(parent_id):
            path = f"{prefix}{node.name}"
            if node.is_dir:
                out[path] = None
                out.update(self.tree(node.id, path + "/"))
            else:
                out[path] = node.content_hash
        return out

    # 宿主 Drive 接口

    async def list_files(self, parent_id: str = "0"):
        await asyncio.sleep(0)
        if self.auth_expired:
            raise DriveAuthError("115 cookie expired")
        if self.rate_limited:
            raise DriveRateLimitError("115 接口触发频率限制，请稍等几分钟再试")
        if self.fail_list:
            raise RuntimeError("list failed")
        return [FakeFile(n.id, n.name, n.size, n.is_dir, n.parent_id, n.content_hash, n.download_id, modified_at=n.modified_at)
                for n in sorted(self.children(parent_id), key=lambda n: n.id)]

    async def list_files_detail(self, parent_id: str = "0"):
        await asyncio.sleep(0)
        if self.auth_expired:
            raise DriveAuthError("115 cookie expired")
        if self.rate_limited:
            raise DriveRateLimitError("115 接口触发频率限制，请稍等几分钟再试")
        if self.fail_list:
            raise RuntimeError("list failed")
        pid = str(parent_id or "0")
        if pid != "0":
            node = self.nodes.get(pid)
            if node is None or not node.is_dir:
                raise RuntimeError(f"115 列举 cid={pid} 响应路径不匹配")
            anc = self._ancestors_sync(pid)
        else:
            anc = []
        files = [FakeFile(n.id, n.name, n.size, n.is_dir, n.parent_id, n.content_hash, n.download_id, modified_at=n.modified_at)
                 for n in sorted(self.children(pid), key=lambda n: n.id)]
        return stubs.ListDetailResult(files=files, ancestors=anc)

    async def list_files_flat_detail(self, folder_id: str = "0", *, max_items: Optional[int] = None):
        await asyncio.sleep(0)
        if self.auth_expired:
            raise DriveAuthError("115 cookie expired")
        if self.rate_limited:
            raise DriveRateLimitError("115 接口触发频率限制，请稍等几分钟再试")
        if self.fail_list:
            raise RuntimeError("list failed")
        fid = str(folder_id or "0")
        if fid != "0":
            node = self.nodes.get(fid)
            if node is None or not node.is_dir:
                raise RuntimeError(f"115 平铺列举 cid={fid} 响应路径不匹配")
            anc = self._ancestors_sync(fid)
        else:
            anc = []
        cap = int(max_items) if max_items is not None and max_items > 0 else None
        out: List[FakeFile] = []
        queue = [fid]
        seen = {fid}
        while queue:
            cur = queue.pop(0)
            for n in sorted(self.children(cur), key=lambda x: x.id):
                if n.is_dir:
                    if n.id not in seen:
                        seen.add(n.id)
                        queue.append(n.id)
                else:
                    out.append(FakeFile(n.id, n.name, n.size, False, n.parent_id, n.content_hash, n.download_id))
                    if cap is not None and len(out) > cap:
                        raise DriveListLimitError(f"115 平铺列举 cid={fid} 超过安全上限 {cap}")
        return stubs.ListDetailResult(files=out, ancestors=anc)

    async def list_files_flat(self, folder_id: str = "0", *, max_items: Optional[int] = None):
        return (await self.list_files_flat_detail(folder_id, max_items=max_items)).files

    def _ancestors_sync(self, folder_id: str) -> List[Dict[str, str]]:
        cid = str(folder_id)
        if cid == "0":
            return []
        chain = []
        seen = set()
        while cid and cid != "0" and cid not in seen:
            seen.add(cid)
            node = self.nodes.get(cid)
            if node is None:
                return []
            chain.append({"id": node.id, "name": node.name})
            cid = str(node.parent_id or "0")
        chain.reverse()
        return chain

    async def list_files_page(
        self,
        parent_id: str = "0",
        page_token: Optional[str] = None,
        limit: int = 100,
        order_by: str = "name",
        order_dir: str = "asc",
    ):
        await asyncio.sleep(0)
        if self.auth_expired:
            raise DriveAuthError("115 cookie expired")
        if self.rate_limited:
            raise DriveRateLimitError("115 接口触发频率限制，请稍等几分钟再试")
        if self.fail_list:
            raise RuntimeError("list failed")
        offset = int(page_token) if page_token else 0
        desc = order_dir == "desc"
        all_children = [
            FakeFile(n.id, n.name, n.size, n.is_dir, n.parent_id, n.content_hash, n.download_id, modified_at=n.modified_at)
            for n in self.children(parent_id)
        ]
        dirs = [x for x in all_children if x.is_dir]
        reg = [x for x in all_children if not x.is_dir]

        def _sort(group):
            if order_by == "modified_at":
                group.sort(key=lambda x: (x.modified_at, x.name.lower()), reverse=desc)
            elif order_by == "size":
                group.sort(key=lambda x: (x.size, x.name.lower()), reverse=desc)
            else:
                group.sort(key=lambda x: x.name.lower(), reverse=desc)

        _sort(dirs)
        _sort(reg)
        ordered = dirs + reg
        page = ordered[offset:offset + limit]
        next_offset = offset + len(page)
        next_token = str(next_offset) if next_offset < len(ordered) else None
        return stubs.ListResult(files=page, next_page_token=next_token)

    async def get_ancestors(self, folder_id: str):
        await asyncio.sleep(0)
        if self.auth_expired:
            raise DriveAuthError("115 cookie expired")
        if self.rate_limited:
            raise DriveRateLimitError("115 接口触发频率限制，请稍等几分钟再试")
        return self._ancestors_sync(folder_id)

    async def search_files(self, keyword: str):
        await asyncio.sleep(0)
        if self.auth_expired:
            raise DriveAuthError("115 cookie expired")
        if self.rate_limited:
            raise DriveRateLimitError("115 接口触发频率限制，请稍等几分钟再试")
        if self.fail_list:
            raise RuntimeError("search failed")
        ql = str(keyword or "").strip().lower()
        out = []
        for n in sorted(self.nodes.values(), key=lambda x: x.id):
            if ql in n.name.lower():
                parent = self.nodes.get(str(n.parent_id))
                loc = parent.name if parent is not None else "根目录"
                out.append(FakeFile(n.id, n.name, n.size, n.is_dir, n.parent_id,
                                    n.content_hash, n.download_id, location=loc, modified_at=n.modified_at))
        return out

    async def ensure_dir(self, parent_id: str, name: str) -> str:
        await asyncio.sleep(0)
        if self.auth_expired:
            raise DriveAuthError("115 cookie expired")
        if not name or "/" in name or name in (".", ".."):
            raise ValueError(f"bad name {name!r}")
        self.ensure_calls.append((str(parent_id), name))
        for node in self.children(parent_id):
            if node.is_dir and node.name == name:
                return node.id
        return self.add_dir(str(parent_id), name)

    def _random_ranges(self, size: int) -> List[Tuple[int, int]]:
        choice = self.rng.random()
        if choice < 0.25 or size <= 4096:
            return []
        if choice < 0.4:
            return [(0, size - 1)]
        length = self.rng.randint(4096, min(size, 131072))
        start = self.rng.randint(0, size - length)
        return [(start, start + length - 1)]

    async def rapid_upload(self, name, size, sha1, parent_id="0", *, sign_key="", sign_value=""):
        await asyncio.sleep(0)
        self.calls.append((name, size, sha1, str(parent_id), sign_key, sign_value))
        if self.rapid_errors:
            raise self.rapid_errors.pop(0)
        if self.auth_expired:
            raise DriveAuthError("115 cookie expired")
        sha1 = sha1.lower()
        if sign_key:
            pending = self.challenges.pop(sign_key, None)
            if pending is None:
                return RapidResult("failed", message="sign_key 已失效")
            p_sha1, start, end, rest, p_name, p_parent, p_size = pending
            data = self.cloud.blobs[p_sha1]
            if sign_value.lower() != sha1_hex(data[start:end + 1]):
                return RapidResult("failed", code=701, message="二次校验失败")
            if rest:
                return self._challenge(p_sha1, rest, p_name, p_parent, p_size)
            return self._success(name, size, sha1, parent_id)
        data = self.cloud.blobs.get(sha1)
        if data is None or len(data) != size:
            return RapidResult("unavailable", code=1, message="115 服务器上没有该文件，需要真实上传")
        ranges = self.policies.get(sha1)
        if ranges is None:
            ranges = self._random_ranges(size)
        if not ranges:
            return self._success(name, size, sha1, parent_id)
        return self._challenge(sha1, list(ranges), name, str(parent_id), size)

    def _challenge(self, sha1, ranges, name, parent_id, size):
        (start, end), rest = ranges[0], ranges[1:]
        key = secrets.token_hex(8)
        self.challenges[key] = (sha1, start, end, rest, name, parent_id, size)
        return RapidResult("challenge", sign_key=key, sign_check=f"{start}-{end}",
                           range_start=start, range_end=end, code=7)

    def _success(self, name, size, sha1, parent_id):
        fid = self._id()
        pickcode = f"pc{self.label}{fid}"
        info = FakeFile(fid, name, size, False, str(parent_id), sha1, pickcode)
        self.nodes[fid] = info
        self.data_by_pickcode[pickcode] = self.cloud.blobs[sha1]
        return RapidResult("success", file=info, code=2)

    async def hash_range(self, file_id, start, end, *, algorithm="sha1"):
        self.hash_calls.append((file_id, start, end))
        if self.hash_delay:
            await asyncio.sleep(self.hash_delay)
        if self.hash_error is not None:
            raise self.hash_error
        if isinstance(start, bool) or not isinstance(start, int) or not 0 <= start <= end:
            raise ValueError("bad range")
        if end - start + 1 > 1024 * 1024:
            raise ValueError("range too long")
        data = self.data_by_pickcode.get(file_id)
        if data is None:
            raise ValueError("unknown pickcode")
        return sha1_hex(data[start:end + 1])

    async def mkdir(self, parent_id, name):
        return await self.ensure_dir(parent_id, name)


class OldHostDrive(FakeDrive115):
    """旧宿主：rapid_upload(name, size, sha1, parent_id, preid) 直接返回 FileInfo。"""

    async def rapid_upload(self, name, size, sha1, parent_id="0", preid=None):  # type: ignore[override]
        return FakeFile("1", name, size, False, parent_id, sha1, "pc")


# 与宿主 app/plugin/base.py 的 DriveProxy 一致
OLD_PERMISSION_MAP = {
    "drive.list": ["list_files", "resolve_path", "get_quota"],
    "drive.upload": ["upload_file", "mkdir", "rapid_upload"],
    "drive.download": ["download_file"],
}
NEW_PERMISSION_MAP = {
    "drive.list": [
        "list_files", "list_files_page", "list_files_detail", "list_files_flat", "list_files_flat_detail",
        "search_files", "resolve_path", "get_quota", "get_ancestors",
    ],
    "drive.rename": ["rename"],
    "drive.upload": ["upload_file", "mkdir", "ensure_dir", "rapid_upload"],
    "drive.download": ["download_file", "hash_range"],
    "drive.delete": ["delete"],
}


class DriveProxy:
    def __init__(self, drive, permissions, permission_map=None):
        self._drive = drive
        self._allowed = set()
        for perm in permissions:
            self._allowed.update((permission_map or NEW_PERMISSION_MAP).get(perm, []))

    def __getattr__(self, name):
        if name.startswith("_"):
            raise AttributeError(name)
        if name in self._allowed:
            return getattr(self._drive, name)
        raise PermissionError(f"Plugin does not have permission to call Drive.{name}()")


MANIFEST = json.loads((PLUGIN_DIR / "manifest.json").read_text(encoding="utf-8"))


class FakeContext:
    def __init__(self, plugin_id: str, data_dir: Path, drives: Dict[int, Any],
                 drive_types: Optional[Dict[int, str]] = None, permission_map=None):
        from fastapi import FastAPI

        self.plugin_id = plugin_id
        self.permissions = list(MANIFEST["permissions"])
        self.logger = logging.getLogger(f"test.rapid.{plugin_id}")
        self.hooks = None
        self.app = FastAPI()
        self._data_dir = Path(data_dir)
        self._drives = drives
        self._types = drive_types or {}
        self._permission_map = permission_map
        self.routers: List[str] = []
        self.registered: List[Any] = []

    def get_fs(self):
        return stubs.FileProxy(self._data_dir / self.plugin_id, True, True)

    def register_router(self, router, prefix="", tags=None):
        self.registered.append(router)
        self.app.include_router(router, prefix=f"/api/plugins/{self.plugin_id}{prefix}", tags=tags)
        self.routers.append(prefix)

    def list_drives(self):
        return [{"id": i, "name": f"115-{i}", "drive_type": self._types.get(i, "115"), "is_active": True}
                for i in self._drives]

    async def get_drive(self, drive_id):
        if drive_id not in self._drives:
            raise ValueError(f"DriveConfig#{drive_id} not found")
        return DriveProxy(self._drives[drive_id], self.permissions, self._permission_map)


# ── 假 Relay（PROTOCOL.md §4 / §5） ──


ERROR_HTTP = {
    "busy": (429, "provider_busy"),
    "limit_exceeded": (403, "share_limit_exceeded"),
    "rejected": (403, "challenge_rejected"),
    "not_found": (404, "item_not_found"),
    "bad_request": (400, "invalid_range"),
    "error": (502, "provider_error"),
}


def _err(status: int, code: str) -> web.Response:
    return web.json_response({"error": code}, status=status)


class FakeRelay:
    def __init__(self, challenge_wait: float = 5.0):
        self.challenge_wait = challenge_wait
        self.shares: Dict[str, Dict[str, Any]] = {}
        self.providers: Dict[str, List[web.WebSocketResponse]] = {}
        self.pending: Dict[str, Tuple[asyncio.Future, web.WebSocketResponse]] = {}
        self.sockets: List[web.WebSocketResponse] = []
        self.requests: List[Tuple[str, str, int]] = []
        self.overrides: List[Tuple[int, str]] = []
        self.forwarded: List[Dict[str, Any]] = []
        self.results: List[Dict[str, Any]] = []
        self.registers: List[Dict[str, Any]] = []
        self.unregisters: List[List[str]] = []
        self.next_share_id: Optional[str] = None     # 测试用：让下一次创建返回指定（可能不合法的）分享 ID
        self._rr = 0
        self.url = ""

    async def start(self) -> None:
        app = web.Application(middlewares=[self._log])
        app.router.add_post("/v1/shares", self.create)
        app.router.add_delete("/v1/shares/{sid}", self.delete)
        app.router.add_get("/v1/shares/{sid}/meta", self.meta)
        app.router.add_get("/v1/shares/{sid}", self.fetch)
        app.router.add_post("/v1/shares/{sid}/challenge", self.challenge)
        app.router.add_get("/v1/ws", self.ws)
        app.router.add_get("/healthz", self.health)
        self.runner = web.AppRunner(app)
        await self.runner.setup()
        site = web.TCPSite(self.runner, "127.0.0.1", 0)
        await site.start()
        port = site._server.sockets[0].getsockname()[1]
        self.url = f"http://127.0.0.1:{port}"

    async def stop(self) -> None:
        for ws in list(self.sockets):
            await ws.close()
        await self.runner.cleanup()

    @web.middleware
    async def _log(self, request, handler):
        resp = await handler(request)
        self.requests.append((request.method, request.path, resp.status))
        return resp

    def online(self, share_id: str) -> List[web.WebSocketResponse]:
        conns = [ws for ws in self.providers.get(share_id, []) if not ws.closed]
        self.providers[share_id] = conns
        return conns

    def _share(self, share_id: str) -> Optional[Dict[str, Any]]:
        rec = self.shares.get(share_id)
        if rec is None:
            return None
        if rec["expire_at"] is not None and rec["expire_at"] <= time.time():
            return None
        return rec

    async def health(self, request):
        return web.json_response({"status": "ok", "online_connections": len(self.sockets)})

    async def create(self, request):
        body = await request.json()
        enc = body.get("encrypted_manifest")
        token = body.get("auth_token")
        ttl = body.get("ttl_seconds")
        try:
            payload = base64.b64decode(enc, validate=True)
        except Exception:
            return _err(400, "invalid_request")
        if payload[0] != 1 or len(payload) <= 29 or len(payload) > 2 * 1024 * 1024:
            return _err(400, "invalid_request")
        if not isinstance(token, str) or len(token) != 64:
            return _err(400, "invalid_request")
        if not isinstance(ttl, int) or not (ttl == 0 or 3600 <= ttl <= 2592000):
            return _err(400, "invalid_request")
        share_id = self.next_share_id or "".join(
            random.choice("abcdefghijkmnopqrstuvwxyzABCDEFGHJKLMNPQRSTUVWXYZ23456789") for _ in range(12))
        self.next_share_id = None
        owner_secret = base64.urlsafe_b64encode(secrets.token_bytes(32)).rstrip(b"=").decode()
        now = int(time.time())
        self.shares[share_id] = {
            "owner_hash": hashlib.sha256(owner_secret.encode()).hexdigest(),
            "auth_token": token, "enc": enc, "has_pwd": bool(body.get("has_pwd")),
            "created_at": now, "expire_at": now + ttl if ttl else None,
        }
        return web.json_response({"share_id": share_id, "owner_secret": owner_secret,
                                  "expire_at": self.shares[share_id]["expire_at"]}, status=201)

    async def delete(self, request):
        sid = request.match_info["sid"]
        rec = self.shares.get(sid)
        secret = request.headers.get("X-Owner-Secret", "")
        if rec is None or hashlib.sha256(secret.encode()).hexdigest() != rec["owner_hash"]:
            return _err(404, "share_not_found")
        self.shares.pop(sid)
        self.providers.pop(sid, None)
        return web.Response(status=204)

    async def meta(self, request):
        sid = request.match_info["sid"]
        rec = self._share(sid)
        if rec is None:
            return _err(404, "share_not_found")
        online = len(self.online(sid))
        return web.json_response({"share_id": sid, "has_pwd": rec["has_pwd"], "online": online > 0,
                                  "online_providers": online, "created_at": rec["created_at"],
                                  "expire_at": rec["expire_at"]})

    def _auth(self, request, sid):
        rec = self._share(sid)
        if rec is None:
            return None, _err(404, "share_not_found")
        if request.headers.get("X-Auth-Token") != rec["auth_token"]:
            return None, _err(403, "invalid_auth_token")
        return rec, None

    async def fetch(self, request):
        sid = request.match_info["sid"]
        rec, error = self._auth(request, sid)
        if error:
            return error
        online = len(self.online(sid))
        return web.json_response({"share_id": sid, "encrypted_manifest": rec["enc"],
                                  "has_pwd": rec["has_pwd"], "online": online > 0,
                                  "online_providers": online, "expire_at": rec["expire_at"]})

    async def challenge(self, request):
        sid = request.match_info["sid"]
        rec, error = self._auth(request, sid)
        if error:
            return error
        body = await request.json()
        item_id, start, end, ts, mac = (body.get(k) for k in ("item_id", "start", "end", "ts", "mac"))
        if not isinstance(item_id, str) or not 1 <= len(item_id) <= 32:
            return _err(400, "invalid_request")
        if not all(isinstance(v, int) and not isinstance(v, bool) for v in (start, end, ts)):
            return _err(400, "invalid_request")
        if not 0 <= start <= end or end - start + 1 > 1048576:
            return _err(400, "invalid_range")
        if not isinstance(mac, str) or len(mac) != 64:
            return _err(400, "invalid_request")
        if self.overrides:
            status, code = self.overrides.pop(0)
            return _err(status, code)
        conns = self.online(sid)
        if not conns:
            return _err(503, "share_offline")
        ws = conns[self._rr % len(conns)]
        self._rr += 1
        req_id = secrets.token_hex(8)
        fut = asyncio.get_running_loop().create_future()
        self.pending[req_id] = (fut, ws)
        frame = {"type": "challenge", "req_id": req_id, "share_id": sid, "item_id": item_id,
                 "start": start, "end": end, "ts": ts, "mac": mac}
        self.forwarded.append(frame)
        await ws.send_str(json.dumps(frame))
        try:
            result = await asyncio.wait_for(fut, self.challenge_wait)
        except asyncio.TimeoutError:
            return _err(504, "challenge_timeout")
        finally:
            self.pending.pop(req_id, None)
        self.results.append(result)
        if result.get("ok") is True and isinstance(result.get("sha1"), str):
            return web.json_response({"sha1": result["sha1"]})
        status, code = ERROR_HTTP.get(result.get("code"), (502, "provider_error"))
        return _err(status, code)

    async def ws(self, request):
        ws = web.WebSocketResponse(heartbeat=30)
        await ws.prepare(request)
        self.sockets.append(ws)
        try:
            async for msg in ws:
                if msg.type != WSMsgType.TEXT:
                    continue
                data = json.loads(msg.data)
                kind = data.get("type")
                if kind == "register":
                    self.registers.append(data)
                    accepted, rejected = [], []
                    for entry in data.get("shares", []):
                        sid, secret = entry.get("share_id"), entry.get("owner_secret", "")
                        rec = self._share(sid)
                        if rec and hashlib.sha256(secret.encode()).hexdigest() == rec["owner_hash"]:
                            conns = self.providers.setdefault(sid, [])
                            if ws not in conns:
                                conns.append(ws)
                            accepted.append(sid)
                        else:
                            rejected.append({"share_id": sid, "reason": "not_found_or_expired"})
                    await ws.send_str(json.dumps({"type": "register_ack", "accepted": accepted,
                                                  "rejected": rejected}))
                elif kind == "unregister":
                    self.unregisters.append(list(data.get("share_ids", [])))
                    for sid in data.get("share_ids", []):
                        if ws in self.providers.get(sid, []):
                            self.providers[sid].remove(ws)
                elif kind == "challenge_result":
                    entry = self.pending.get(data.get("req_id"))
                    if entry and entry[1] is ws and not entry[0].done():
                        entry[0].set_result(data)
                elif kind == "ping":
                    await ws.send_str(json.dumps({"type": "pong"}))
        finally:
            self.sockets.remove(ws)
            for conns in self.providers.values():
                if ws in conns:
                    conns.remove(ws)
        return ws

    async def kick(self) -> None:
        for ws in list(self.sockets):
            await ws.close()


async def wait_for(predicate, timeout: float = 5.0, interval: float = 0.02):
    end = time.monotonic() + timeout
    while time.monotonic() < end:
        value = predicate()
        if value:
            return value
        await asyncio.sleep(interval)
    raise AssertionError("condition not met in time")


# ── A / B 双端测试台 ──


class Harness:
    """假 Relay + 两个 115 账号（共享云端内容库）+ 两个真实插件实例（A 分享、B 接收）。"""

    def __init__(self, data_dir: Path):
        self.data_dir = Path(data_dir)
        self.cloud = Cloud()
        self.relay = FakeRelay()
        self.drive_a = FakeDrive115(self.cloud, "A", seed=11)
        self.drive_b = FakeDrive115(self.cloud, "B", seed=22)
        self.plugins: Dict[str, Any] = {}
        self.clients: Dict[str, Any] = {}
        self.contexts: Dict[str, FakeContext] = {}

    async def start(self, *, b_drive=None, b_permission_map=None, relay_for_b: Optional[bool] = True):
        import httpx

        import rapid_provider
        import rapid_receive

        rapid_receive.RESTART_DELAYS = (0, 0)
        rapid_provider.BACKOFF_STEPS = (0.05, 0.05, 0.1, 0.1, 0.2)
        await self.relay.start()
        await self.load("a", {1: self.drive_a})
        await self.load("b", {2: b_drive or self.drive_b}, permission_map=b_permission_map)
        self.set_settings("a", relay_url=self.relay.url, receiver_interval_ms=0)
        self.set_settings("b", relay_url=self.relay.url if relay_for_b else "", receiver_interval_ms=0)
        self.httpx = httpx

    async def load(self, side: str, drives, permission_map=None):
        import httpx

        module = load_plugin_module()
        ctx = FakeContext(f"plugin-{side}", self.data_dir, drives, permission_map=permission_map)
        plugin = module.RapidUploadPlugin()
        await plugin.on_load(ctx)
        self.plugins[side] = plugin
        self.contexts[side] = ctx
        self.clients[side] = httpx.AsyncClient(transport=httpx.ASGITransport(app=ctx.app),
                                               base_url="http://host")
        return plugin

    async def unload(self, side: str):
        await self.clients.pop(side).aclose()
        await self.plugins.pop(side).on_unload()

    def set_settings(self, side: str, **values):
        plugin = self.plugins[side]
        updated = dict(plugin.settings)
        updated.update(values)
        plugin.update_settings(updated)

    async def call(self, side: str, method: str, path: str, body=None, expect: Optional[int] = 200):
        client = self.clients[side]
        url = f"/api/plugins/plugin-{side}/rapid{path}"
        resp = await client.request(method, url, json=body)
        if expect is not None:
            assert resp.status_code == expect, (resp.status_code, resp.text)
        return resp.json() if resp.content else None

    async def wait_task(self, task_id: str, timeout: float = 15.0) -> Dict[str, Any]:
        end = time.monotonic() + timeout
        while time.monotonic() < end:
            task = await self.call("b", "GET", f"/receive/tasks/{task_id}")
            if task["status"] not in ("queued", "running"):
                return task
            await asyncio.sleep(0.02)
        raise AssertionError(f"task {task_id} did not finish")

    async def close(self):
        for side in list(self.plugins):
            await self.unload(side)
        await self.relay.stop()
