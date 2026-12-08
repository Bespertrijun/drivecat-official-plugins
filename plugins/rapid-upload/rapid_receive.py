"""接收方 B：解析链接 / 旧分享码 → 预览 → 后台接收任务（PROTOCOL.md §1、§1.1、§4.3~4.5、§8）。

单文件流程（最多 3 轮握手）：
  rapid_upload → success / unavailable / failed / challenge[s, e]
  challenge：整文件区间 → 清单 sha1；preid 且区间 0-131071 → preid；否则向 Relay 发签名 challenge；
  Relay 503 share_offline → share_offline；429 / 504 / 网络错误 → 退避 2s、5s 后从头重来，仍失败 → failed；
  目标 115 凭证失效 → 暂停整个任务（auth_expired）。
文件状态 6 种：success、skipped、unavailable、share_offline、failed、auth_expired（未处理的是 pending）。
"""

import asyncio
import secrets
import time
from typing import Any, Callable, Dict, List, Optional, Tuple
from urllib.parse import urlsplit

import aiohttp

from rapid_codec import entries_to_items, looks_like_codes, parse_codes
from rapid_common import HostTooOld, UserError, host_method, is_auth_error, require_115_drive
from rapid_crypto import (
    LINK_ERRORS,
    PREID_RANGE,
    ManifestError,
    b64u_decode,
    challenge_mac,
    decrypt_manifest,
    derive_keys,
    is_int,
    normalize_password,
    parse_link,
    validate_manifest,
)
from rapid_netguard import RelayAddressError, check_relay_url, same_origin
from rapid_relay import RelayClient, RelayError, describe_relay_error
from rapid_store import JsonStore, safe_name

FINAL_STATUSES = ("success", "skipped", "unavailable", "share_offline", "failed", "auth_expired")
RETRY_STATUSES = ("failed", "share_offline", "auth_expired")
COUNT_KEYS = ("pending",) + FINAL_STATUSES
MAX_ROUNDS = 3
RESTART_DELAYS = (2, 5)
MAX_TASKS = 30
CACHED_ITEM_SETS = 4
SAVE_INTERVAL = 1.0
INDEX_FILE = "receive_tasks.json"
TASK_DIR = "receive_tasks"
ACTIVE_TASK_STATES = ("queued", "running")


class _Restart(Exception):
    """可重试的临时错误：退避后从头重发秒传（拿新的 sign_key）。"""

    def __init__(self, message: str):
        super().__init__(message)
        self.message = message


class _ItemDone(Exception):
    def __init__(self, status: str, message: str = ""):
        super().__init__(message)
        self.status = status
        self.message = message


class _AuthExpired(Exception):
    pass


class _DirError(Exception):
    pass


LOST_MESSAGE = "任务明细文件丢失或损坏，无法继续；请删除这条记录后重新导入"
_ITEM_KEYS = (("id", str), ("path", str), ("size", int), ("sha1", str), ("status", str))


def _valid_task_data(raw: Any) -> bool:
    """receive_tasks/{id}.json 的结构是否完整（逐项检查引擎会用到的字段）。"""
    if not isinstance(raw, dict) or not isinstance(raw.get("items"), list):
        return False
    if not isinstance(raw.get("empty_dirs", []), list):
        return False
    return all(
        isinstance(item, dict) and all(isinstance(item.get(k), t) for k, t in _ITEM_KEYS)
        for item in raw["items"]
    )


def _open_manifest(enc_key: bytes, encrypted: str) -> Dict[str, Any]:
    return validate_manifest(decrypt_manifest(enc_key, encrypted))


def _relay_host(relay: str) -> str:
    return urlsplit(relay).netloc


def _split(path: str) -> Tuple[str, str]:
    head, _, name = path.rpartition("/")
    return head, name


class ReceiveService:
    def __init__(self, context: Any, store: JsonStore, sessions: Any,
                 get_settings: Callable[[], Dict[str, Any]], logger: Any):
        self.ctx = context
        self.store = store
        self.sessions = sessions
        self.get_settings = get_settings
        self.log = logger
        self.tasks: Dict[str, Dict[str, Any]] = {}
        self._items: Dict[str, Dict[str, Any]] = {}      # task_id → {"items": [...], "empty_dirs": [...]}
        self._dirty: set = set()
        self._index_dirty = False
        self._queue: "asyncio.Queue[str]" = asyncio.Queue()
        self._worker_task: Optional[asyncio.Task] = None
        self._saver_task: Optional[asyncio.Task] = None
        self._current: Optional[asyncio.Task] = None
        self._current_id: Optional[str] = None
        self._closing = False

    # ── 生命周期 ──

    async def start(self) -> None:
        data = self.store.read(INDEX_FILE, {}, expect=dict)     # 损坏时已另存为 .corrupt-*
        tasks = data.get("tasks", [])
        if not isinstance(tasks, list):
            tasks = []
        changed = False
        for task in tasks:
            if not isinstance(task, dict) or not isinstance(task.get("id"), str):
                continue
            if task.get("status") in ACTIVE_TASK_STATES:
                task["status"] = "interrupted"
                task["message"] = "DriveCat 或插件重启，任务已中断，点「继续」可接着处理"
                task["current"] = []
                changed = True
            self.tasks[task["id"]] = task
        if changed:
            self._write_index()
        self._worker_task = asyncio.create_task(self._worker(), name="rapid-receive-worker")
        self._saver_task = asyncio.create_task(self._saver(), name="rapid-receive-saver")

    async def close(self) -> None:
        self._closing = True
        current = self._current
        if current is not None and not current.done():
            current.cancel()
            await asyncio.gather(current, return_exceptions=True)
        for task in (self._worker_task, self._saver_task):
            if task is not None:
                task.cancel()
                await asyncio.gather(task, return_exceptions=True)
        for task in self.tasks.values():
            if task.get("status") in ACTIVE_TASK_STATES:
                task["status"] = "interrupted"
                task["message"] = "插件已停用，任务已中断，点「继续」可接着处理"
                task["current"] = []
                self._dirty.add(task["id"])
        self._flush()

    # ── 持久化 ──

    def _write_index(self) -> None:
        tasks = sorted(self.tasks.values(), key=lambda t: t.get("created_at", 0))
        self.store.write(INDEX_FILE, {"tasks": tasks})
        self._index_dirty = False       # 写成功后才清标记，失败时下一轮保存重试

    def _items_of(self, task_id: str) -> Dict[str, Any]:
        data = self._items.get(task_id)
        if data is None:
            raw = self.store.read(f"{TASK_DIR}/{safe_name(task_id)}.json", None, expect=dict)
            data = raw if _valid_task_data(raw) else None
            if data is None:
                # 明细文件丢失或损坏（损坏的已另存为 .corrupt-*）：不能当成"0 个文件"，
                # 否则「继续」会直接报告完成
                self.log.warning(f"[RapidUpload] 接收任务 {task_id} 的明细文件丢失或损坏")
                data = {"items": [], "empty_dirs": [], "lost": True}
            data.setdefault("empty_dirs", [])
            self._items[task_id] = data
        # 简单 LRU：只缓存最近的几个任务明细
        self._items[task_id] = self._items.pop(task_id)
        while len(self._items) > CACHED_ITEM_SETS:
            oldest = next(iter(self._items))
            if oldest == self._current_id or oldest in self._dirty:
                break
            self._items.pop(oldest)
        return data

    def _flush(self) -> None:
        """写出所有脏任务。某个文件写失败时保留它的脏标记（下一轮 _saver 重试），继续写其他的，
        最后抛出第一个错误。"""
        error: Optional[BaseException] = None
        for task_id in list(self._dirty):
            self._dirty.discard(task_id)
            task = self.tasks.get(task_id)
            data = self._items.get(task_id)
            if task is None or data is None:
                continue
            task["counts"] = self._counts(data["items"])
            try:
                self.store.write(f"{TASK_DIR}/{safe_name(task_id)}.json", data)
            except Exception as exc:  # noqa: BLE001
                self._dirty.add(task_id)
                error = error or exc
                continue
            self._index_dirty = True
        if self._index_dirty:
            try:
                self._write_index()
            except Exception as exc:  # noqa: BLE001
                error = error or exc
        if error is not None:
            raise error

    async def _saver(self) -> None:
        while True:
            await asyncio.sleep(SAVE_INTERVAL)
            try:
                self._flush()
            except Exception as exc:  # noqa: BLE001
                self.log.warning(f"[RapidUpload] 保存接收任务失败: {exc}")

    def _touch(self, task: Dict[str, Any], *, now: bool = False) -> None:
        task["updated_at"] = int(time.time())
        self._dirty.add(task["id"])
        if now:
            # 状态已经在内存里改好；落盘失败只记日志（脏标记保留，_saver 每秒重试），
            # 不能让调用方在状态切换到一半时抛出——那会留下无人负责的 running / queued 任务
            try:
                self._flush()
            except Exception as exc:  # noqa: BLE001
                self.log.warning(f"[RapidUpload] 保存接收任务失败（稍后重试）: {exc}")

    @staticmethod
    def _counts(items: List[Dict[str, Any]]) -> Dict[str, int]:
        counts = {key: 0 for key in COUNT_KEYS}
        for item in items:
            counts[item.get("status", "pending")] = counts.get(item.get("status", "pending"), 0) + 1
        return counts

    # ── 来源解析（链接 / 旧分享码） ──

    async def _resolve_relay(self, relay: Optional[str]) -> Tuple[str, bool]:
        configured = self.get_settings().get("relay_url", "")
        if relay is None:
            if not configured:
                raise UserError("这个分享码没有指定 Relay，请先在设置中配置默认 Relay 地址")
            return configured, True
        try:
            return await check_relay_url(relay, configured)
        except RelayAddressError as exc:
            raise UserError(str(exc)) from None

    async def resolve(self, text: str, password: str = "", *, need_manifest: bool = True) -> Dict[str, Any]:
        text = (text or "").strip()
        if not text:
            raise UserError("请粘贴分享链接或旧分享码")
        if looks_like_codes(text):
            entries, errors = parse_codes(text)
            if not entries:
                first = errors[0]["message"] if errors else "没有有效的分享码"
                raise UserError(f"没有可导入的分享码：{first}", extra={"errors": errors[:50]})
            items = entries_to_items(entries)
            return {
                "kind": "legacy",
                "title": f"旧分享码导入（{len(items)} 个文件）",
                "items": items,
                "empty_dirs": [],
                "errors": errors,
            }

        link = parse_link(text.splitlines()[0])
        if "error" in link:
            raise UserError(LINK_ERRORS.get(link["error"], "无法识别的链接"))
        relay, trusted = await self._resolve_relay(link["relay"])
        client = RelayClient(self.sessions.get(trusted), relay)
        share_id = link["share_id"]
        base = {
            "kind": "dc115", "share_id": share_id, "relay": relay, "trusted": trusted,
            "relay_host": _relay_host(relay),
        }
        try:
            meta = await client.meta(share_id)
        except RelayError as err:
            status = 404 if err.status == 404 else (400 if 400 <= err.status < 500 else 502)
            raise UserError(f"{describe_relay_error(err)}（Relay：{base['relay_host']}）", status,
                            extra={"relay_host": base["relay_host"]}) from None
        has_pwd = bool(meta.get("has_pwd"))
        base.update({
            "has_pwd": has_pwd,
            "online": bool(meta.get("online")),
            "online_providers": meta.get("online_providers") or 0,
            "expire_at": meta.get("expire_at"),
        })
        pwd = normalize_password(password) if has_pwd else ""
        if has_pwd and not pwd:
            return {**base, "need_password": True}
        if not need_manifest:
            return base
        keys = derive_keys(b64u_decode(link["key_b64u"]), pwd)
        try:
            data = await client.fetch_manifest(share_id, keys["auth_token"])
        except RelayError as err:
            if err.code == "invalid_auth_token":
                message = "提取码错误" if has_pwd else "链接不完整或已损坏"
                raise UserError(message, extra={"need_password": has_pwd, **base}) from None
            status = 404 if err.status == 404 else (429 if err.status == 429 else 502)
            raise UserError(describe_relay_error(err), status) from None
        try:
            # base64 + AES-GCM + gunzip（最多 16 MiB）+ JSON 解析 + 校验都是 CPU 活，放到线程里，
            # 不阻塞事件循环（同一循环上还有 WebSocket 心跳与其他请求）
            manifest = await asyncio.to_thread(_open_manifest, keys["enc_key"], data["encrypted_manifest"])
        except ManifestError as exc:
            raise UserError(f"无法读取分享清单：{exc}") from None
        base.update({
            "online": bool(data.get("online", base["online"])),
            "online_providers": data.get("online_providers", base["online_providers"]) or 0,
            "title": manifest["title"],
            "created_at": manifest["created_at"],
            "items": manifest["items"],
            "empty_dirs": manifest["empty_dirs"],
            "auth_token": keys["auth_token"],
            "mac_key": keys["mac_key"].hex(),
        })
        return base

    async def preview(self, text: str, password: str = "") -> Dict[str, Any]:
        src = await self.resolve(text, password)
        if src.get("need_password"):
            return {k: v for k, v in src.items() if k not in ("auth_token", "mac_key", "trusted")}
        items = src["items"]
        out = {
            "kind": src["kind"],
            "title": src.get("title", ""),
            "items": [
                {"id": i["id"], "path": i["path"], "size": i["size"], "has_preid": bool(i["preid"])}
                for i in items
            ],
            "empty_dirs": src["empty_dirs"],
            "file_count": len(items),
            "total_size": sum(i["size"] for i in items),
            "need_password": False,
        }
        if src["kind"] == "legacy":
            out["errors"] = src["errors"][:200]
            out["error_count"] = len(src["errors"])
        else:
            for key in ("share_id", "relay_host", "relay", "has_pwd", "online", "online_providers",
                        "expire_at", "created_at"):
                out[key] = src.get(key)
        return out

    # ── 任务管理 ──

    async def create_task(self, *, text: str, password: str, drive_id: int, parent_id: str,
                          target_label: str = "", selected_item_ids: Optional[List[str]] = None,
                          selected_empty_dirs: Optional[List[str]] = None) -> Dict[str, Any]:
        drive_info = require_115_drive(self.ctx, drive_id)
        src = await self.resolve(text, password)
        if src.get("need_password"):
            raise UserError("这个分享需要提取码", extra={"need_password": True})
        items = src["items"]
        empty_dirs = src["empty_dirs"]
        if selected_item_ids is not None:
            wanted = {str(i) for i in selected_item_ids}
            items = [i for i in items if i["id"] in wanted]
            if selected_empty_dirs is None:
                empty_dirs = []
        if selected_empty_dirs is not None:
            wanted_dirs = set(selected_empty_dirs)
            empty_dirs = [d for d in empty_dirs if d in wanted_dirs]
        if not items and not empty_dirs:
            raise UserError("没有选中任何文件")

        task_id = secrets.token_hex(8)
        now = int(time.time())
        task = {
            "id": task_id,
            "kind": src["kind"],
            "title": src.get("title", ""),
            "status": "queued",
            "message": "",
            "created_at": now,
            "updated_at": now,
            "started_at": None,
            "finished_at": None,
            "target": {"drive_id": drive_id, "drive_name": drive_info.get("name", ""),
                       "parent_id": str(parent_id or "0"), "label": target_label or ""},
            "total": len(items),
            "total_size": sum(i["size"] for i in items),
            "current": [],
            "warnings": [],
            "counts": {},
        }
        if src["kind"] == "dc115":
            task["source"] = {k: src[k] for k in ("share_id", "relay", "relay_host", "auth_token", "mac_key")}
        task_items = [
            {"id": i["id"], "path": i["path"], "size": i["size"], "sha1": i["sha1"],
             "preid": i.get("preid", ""), "status": "pending", "message": "", "file_id": ""}
            for i in items
        ]
        self.tasks[task_id] = task
        self._items[task_id] = {"items": task_items, "empty_dirs": list(empty_dirs)}
        self._prune()
        self._touch(task, now=True)
        await self._queue.put(task_id)
        return self.public_task(task, include_items=False)

    def _prune(self) -> None:
        if len(self.tasks) <= MAX_TASKS:
            return
        finished = sorted(
            (t for t in self.tasks.values() if t.get("status") not in ACTIVE_TASK_STATES),
            key=lambda t: t.get("created_at", 0),
        )
        for task in finished[: len(self.tasks) - MAX_TASKS]:
            self._delete_files(task["id"])

    def _delete_files(self, task_id: str) -> None:
        self.tasks.pop(task_id, None)
        self._items.pop(task_id, None)
        self._dirty.discard(task_id)
        self.store.delete(f"{TASK_DIR}/{safe_name(task_id)}.json")
        self._index_dirty = True

    def public_task(self, task: Dict[str, Any], include_items: bool = True) -> Dict[str, Any]:
        out = {k: v for k, v in task.items() if k != "source"}
        source = task.get("source") or {}
        out["share_id"] = source.get("share_id")
        out["relay_host"] = source.get("relay_host")
        data = self._items.get(task["id"]) if not include_items else self._items_of(task["id"])
        if data is not None:
            out["counts"] = self._counts(data["items"])
        if include_items:
            out["items"] = [
                {k: i.get(k) for k in ("id", "path", "size", "status", "message")}
                for i in data["items"]
            ]
            out["empty_dirs"] = data["empty_dirs"]
        return out

    def list_tasks(self) -> List[Dict[str, Any]]:
        tasks = sorted(self.tasks.values(), key=lambda t: t.get("created_at", 0), reverse=True)
        return [self.public_task(t, include_items=False) for t in tasks]

    def get_task(self, task_id: str) -> Dict[str, Any]:
        task = self.tasks.get(task_id)
        if task is None:
            raise UserError("任务不存在", 404)
        return task

    async def retry(self, task_id: str) -> Dict[str, Any]:
        task = self.get_task(task_id)
        if task["status"] in ACTIVE_TASK_STATES:
            raise UserError("任务正在进行中")
        data = self._items_of(task_id)
        if data.get("lost"):
            raise UserError(LOST_MESSAGE)
        for item in data["items"]:
            if item["status"] in RETRY_STATUSES:
                item["status"] = "pending"
                item["message"] = ""
        task["status"] = "queued"
        task["message"] = ""
        task["warnings"] = []
        self._touch(task, now=True)
        await self._queue.put(task_id)
        return self.public_task(task, include_items=False)

    async def cancel(self, task_id: str) -> Dict[str, Any]:
        task = self.get_task(task_id)
        if task["status"] == "queued":
            task["status"] = "cancelled"
            task["message"] = "已取消"
            self._touch(task, now=True)
        elif task["status"] == "running" and self._current_id == task_id and self._current is not None:
            task["cancel_requested"] = True
            self._current.cancel()
            await asyncio.gather(self._current, return_exceptions=True)
        return self.public_task(task, include_items=False)

    def delete(self, task_id: str) -> None:
        task = self.get_task(task_id)
        if task["status"] in ACTIVE_TASK_STATES:
            raise UserError("任务正在进行中，请先取消")
        self._delete_files(task_id)
        self._flush()

    # ── 执行 ──

    async def _worker(self) -> None:
        while True:
            task_id = await self._queue.get()
            task = self.tasks.get(task_id)
            if task is None or task.get("status") != "queued":
                continue
            self._current_id = task_id
            self._current = asyncio.create_task(self._run_task(task), name=f"rapid-receive:{task_id}")
            try:
                await asyncio.wait({self._current})
            finally:
                if self._closing and not self._current.done():
                    self._current.cancel()
                self._current = None
                self._current_id = None

    async def _run_task(self, task: Dict[str, Any]) -> None:
        # 进入 try 之前不能有任何可能抛错的步骤：finally 是把任务从 running 改成终态的唯一出口
        final_status, message = "done", ""
        try:
            task["status"] = "running"
            task["started_at"] = int(time.time())
            task["message"] = ""
            task.pop("cancel_requested", None)
            data = self._items_of(task["id"])
            self._touch(task, now=True)
            if data.get("lost"):
                raise UserError(LOST_MESSAGE)
            engine = await self._build_engine(task, data)
            await engine.run()
            if engine.auth_failed:
                final_status = "auth_expired"
                message = "目标 115 网盘登录已失效，请在 DriveCat 重新登录后点「继续」"
        except asyncio.CancelledError:
            final_status = "cancelled" if task.get("cancel_requested") else "interrupted"
            message = "已取消" if final_status == "cancelled" else "插件已停用，任务已中断"
            if not task.get("cancel_requested"):
                raise
        except _AuthExpired:
            final_status = "auth_expired"
            message = "目标 115 网盘登录已失效，请在 DriveCat 重新登录后点「继续」"
        except HostTooOld as exc:
            final_status, message = "failed", exc.message
        except UserError as exc:
            final_status, message = "failed", exc.message
        except Exception as exc:  # noqa: BLE001
            self.log.warning(f"[RapidUpload] 接收任务异常: {type(exc).__name__}: {exc}")
            final_status, message = "failed", f"任务出错：{exc}"
        finally:
            task["status"] = final_status
            if message:
                task["message"] = message
            task["current"] = []
            task["finished_at"] = int(time.time())
            task.pop("cancel_requested", None)
            self._touch(task, now=True)

    async def _build_engine(self, task: Dict[str, Any], data: Dict[str, Any]) -> "_Engine":
        target = task["target"]
        try:
            drive = await self.ctx.get_drive(target["drive_id"])
        except Exception as exc:
            if is_auth_error(exc):
                raise _AuthExpired() from None
            raise UserError(f"无法打开目标网盘：{exc}") from None
        rapid_upload = host_method(drive, "rapid_upload")
        ensure_dir = host_method(drive, "ensure_dir")
        list_files = host_method(drive, "list_files")
        client = None
        source = task.get("source")
        if source:
            configured = self.get_settings().get("relay_url", "")
            trusted = bool(configured) and same_origin(source["relay"], configured)
            if not trusted:
                try:
                    await check_relay_url(source["relay"], configured)
                except RelayAddressError as exc:
                    raise UserError(str(exc)) from None
            client = RelayClient(self.sessions.get(trusted), source["relay"])
        return _Engine(self, task, data, rapid_upload, ensure_dir, list_files, client)


class _Engine:
    """单个任务的一次执行。"""

    def __init__(self, svc: ReceiveService, task: Dict[str, Any], data: Dict[str, Any],
                 rapid_upload: Any, ensure_dir: Any, list_files: Any, client: Optional[RelayClient]):
        self.svc = svc
        self.task = task
        self.data = data
        self.rapid_upload = rapid_upload
        self.ensure_dir = ensure_dir
        self.list_files = list_files
        self.client = client
        self.source = task.get("source") or {}
        self.dir_ids: Dict[str, str] = {"": task["target"]["parent_id"]}
        self.dir_errors: Dict[str, str] = {}
        self.dir_locks: Dict[str, asyncio.Lock] = {}
        self.listings: Dict[str, Dict[str, List[Tuple[bool, str]]]] = {}
        self.list_locks: Dict[str, asyncio.Lock] = {}
        self.auth_failed = False

    # 目录

    async def ensure_path(self, rel: str) -> str:
        """逐级（迭代，不递归）确保目录存在，返回最深一级的目录 ID。"""
        if rel in self.dir_ids:
            return self.dir_ids[rel]
        if rel in self.dir_errors:
            raise _DirError(self.dir_errors[rel])
        dir_id = self.dir_ids[""]
        path = ""
        for name in rel.split("/"):
            path = f"{path}/{name}" if path else name
            dir_id = await self._ensure_one(path, dir_id, name)
        return dir_id

    async def _ensure_one(self, rel: str, parent_id: str, name: str) -> str:
        """确保 parent_id 下有名为 name 的目录（rel 是它的相对路径，用作缓存 / 锁的键）。"""
        if rel in self.dir_ids:
            return self.dir_ids[rel]
        if rel in self.dir_errors:
            raise _DirError(self.dir_errors[rel])
        lock = self.dir_locks.setdefault(rel, asyncio.Lock())
        async with lock:
            if rel in self.dir_ids:
                return self.dir_ids[rel]
            if rel in self.dir_errors:
                raise _DirError(self.dir_errors[rel])
            try:
                dir_id = await self.ensure_dir(parent_id, name)
            except asyncio.CancelledError:
                raise
            except Exception as exc:  # noqa: BLE001
                if is_auth_error(exc):
                    raise _AuthExpired() from None
                if isinstance(exc, (PermissionError, NotImplementedError)):
                    raise HostTooOld() from None
                message = f"创建目录 {rel} 失败：{exc}"
                self.dir_errors[rel] = message
                raise _DirError(message) from None
            if not isinstance(dir_id, (str, int)) or str(dir_id) == "":
                message = f"创建目录 {rel} 失败：宿主返回值异常"
                self.dir_errors[rel] = message
                raise _DirError(message)
            self.dir_ids[rel] = str(dir_id)
            return self.dir_ids[rel]

    async def listing(self, dir_id: str) -> Dict[str, List[Tuple[bool, str]]]:
        if dir_id in self.listings:
            return self.listings[dir_id]
        lock = self.list_locks.setdefault(dir_id, asyncio.Lock())
        async with lock:
            if dir_id not in self.listings:
                index: Dict[str, List[Tuple[bool, str]]] = {}
                for f in await self.list_files(dir_id):
                    sha1 = getattr(f, "content_hash", None) or ""
                    index.setdefault(f.name, []).append((bool(f.is_dir), str(sha1).lower()))
                self.listings[dir_id] = index
            return self.listings[dir_id]

    # 主循环

    async def run(self) -> None:
        for rel in self.data["empty_dirs"]:
            try:
                await self.ensure_path(rel)
            except _DirError as exc:
                self.task.setdefault("warnings", []).append(str(exc))
        pending = [i for i in self.data["items"] if i["status"] == "pending"]
        concurrency = max(1, int(self.svc.get_settings().get("receiver_concurrency", 1)))
        queue = list(reversed(pending))

        async def worker() -> None:
            while queue and not self.auth_failed:
                item = queue.pop()
                called = await self.process(item)
                if called and queue and not self.auth_failed:
                    interval = self.svc.get_settings().get("receiver_interval_ms", 500)
                    if interval > 0:
                        await asyncio.sleep(interval / 1000)

        # TaskGroup：任何一个 worker 抛错（HostTooOld 或意外异常）都会立刻取消其他 worker，
        # 不会出现任务已标记为失败、兄弟 worker 却还在继续秒传的情况；被取消的文件保持 pending，
        # 「继续」时会重新处理。外层被取消（用户取消 / 插件停用）时同样会取消全部 worker。
        try:
            async with asyncio.TaskGroup() as group:
                for _ in range(min(concurrency, max(1, len(pending)))):
                    group.create_task(worker())
        except BaseExceptionGroup as errors:
            raise errors.exceptions[0] from None

    def _mark(self, item: Dict[str, Any], status: str, message: str = "", file_id: str = "") -> None:
        item["status"] = status
        item["message"] = message
        if file_id:
            item["file_id"] = file_id
        self.svc._touch(self.task)

    async def process(self, item: Dict[str, Any]) -> bool:
        """处理单个文件；返回是否真正调用了 115 秒传（决定是否需要间隔）。"""
        rel_dir, name = _split(item["path"])
        current = self.task.setdefault("current", [])
        current.append(item["path"])
        try:
            try:
                dir_id = await self.ensure_path(rel_dir)
                listing = await self.listing(dir_id)
            except _DirError as exc:
                self._mark(item, "failed", str(exc))
                return False
            except (_AuthExpired, HostTooOld, asyncio.CancelledError):
                raise
            except Exception as exc:  # noqa: BLE001
                if is_auth_error(exc):
                    raise _AuthExpired() from None
                self._mark(item, "failed", f"读取目标目录失败：{exc}")
                return False
            if any(not is_dir and sha1 == item["sha1"] for is_dir, sha1 in listing.get(name, [])):
                self._mark(item, "skipped", "目标目录已有同名且内容相同的文件")
                return False
            status, message, file_id = await self.upload(item, dir_id, name)
            self._mark(item, status, message, file_id)
            if status == "success":
                listing.setdefault(name, []).append((False, item["sha1"]))
            return True
        except _AuthExpired:
            self.auth_failed = True
            self._mark(item, "auth_expired", "目标 115 网盘登录已失效")
            return False
        finally:
            if item["path"] in current:
                current.remove(item["path"])

    async def upload(self, item: Dict[str, Any], dir_id: str, name: str) -> Tuple[str, str, str]:
        restarts = 0
        while True:
            try:
                return await self.handshake(item, dir_id, name)
            except _ItemDone as done:
                return done.status, done.message, ""
            except _Restart as again:
                if restarts >= len(RESTART_DELAYS):
                    return "failed", f"{again.message}，重试 {restarts} 次后仍失败", ""
                await asyncio.sleep(RESTART_DELAYS[restarts])
                restarts += 1

    async def handshake(self, item: Dict[str, Any], dir_id: str, name: str) -> Tuple[str, str, str]:
        size, sha1, preid = item["size"], item["sha1"], item.get("preid") or ""
        sign_key = sign_value = ""
        for rnd in range(MAX_ROUNDS):
            try:
                res = await self.rapid_upload(name, size, sha1, dir_id,
                                              sign_key=sign_key, sign_value=sign_value)
            except asyncio.CancelledError:
                raise
            except Exception as exc:  # noqa: BLE001
                if is_auth_error(exc):
                    raise _AuthExpired() from None
                if isinstance(exc, (TypeError, PermissionError)):
                    # 旧宿主的 rapid_upload 不接受 sign_key / sign_value
                    raise HostTooOld() from None
                if isinstance(exc, NotImplementedError):
                    raise HostTooOld("目标网盘不支持秒传") from None
                if isinstance(exc, (aiohttp.ClientError, TimeoutError, ConnectionError, OSError)):
                    raise _Restart(f"115 网络错误：{type(exc).__name__}") from None
                return "failed", f"秒传出错：{exc}", ""
            status = getattr(res, "status", None)
            if not isinstance(status, str):
                raise HostTooOld()
            message = str(getattr(res, "message", "") or "")
            if status == "success":
                info = getattr(res, "file", None)
                return "success", "", str(getattr(info, "id", "") or "")
            if status == "unavailable":
                return "unavailable", message or "115 上没有这个文件，无法秒传", ""
            if status == "failed":
                return "failed", message or "115 秒传失败", ""
            if status != "challenge":
                return "failed", f"未知的秒传结果：{status}", ""
            if rnd == MAX_ROUNDS - 1:
                return "failed", "115 连续要求二次校验，超过 3 轮握手", ""
            start, end = getattr(res, "range_start", None), getattr(res, "range_end", None)
            if not (is_int(start) and is_int(end)) or not 0 <= start <= end < max(size, 1):
                return "failed", f"115 返回的校验区间异常：{getattr(res, 'sign_check', '')}", ""
            sign_value = await self.answer(item, start, end, sha1, preid, size)
            sign_key = str(getattr(res, "sign_key", "") or "")
        return "failed", "超过 3 轮握手", ""

    async def answer(self, item: Dict[str, Any], start: int, end: int, sha1: str, preid: str,
                     size: int) -> str:
        if start == 0 and end == size - 1:
            return sha1
        if preid and (start, end) == PREID_RANGE:
            return preid
        if self.client is None:
            raise _ItemDone("failed", f"115 要求校验区间 {start}-{end}，旧分享码没有在线应答方，无法秒传")
        ts = int(time.time())
        mac_key = bytes.fromhex(self.source["mac_key"])
        mac = challenge_mac(mac_key, self.source["share_id"], item["id"], start, end, ts)
        try:
            return await self.client.challenge(self.source["share_id"], self.source["auth_token"],
                                               item["id"], start, end, ts, mac)
        except RelayError as err:
            if err.code == "share_offline":
                raise _ItemDone("share_offline", "分享方当前不在线") from None
            if err.code in ("too_many_attempts", "invalid_auth_token"):
                raise _ItemDone("failed", describe_relay_error(err)) from None
            if err.code in ("provider_busy", "challenge_timeout", "rate_limited", "network") \
                    or err.status in (429, 503, 504):
                raise _Restart(describe_relay_error(err)) from None
            raise _ItemDone("failed", describe_relay_error(err)) from None
