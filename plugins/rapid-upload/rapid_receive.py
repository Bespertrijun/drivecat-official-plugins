"""接收方 B：解析链接 / 旧分享码 → 预览 → 后台接收任务（PROTOCOL.md §1、§1.1、§4.3~4.5、§8）。

单文件流程（最多 3 轮握手）：
  rapid_upload → success / unavailable / failed / challenge[s, e]
  challenge：整文件区间 → 清单 sha1；preid 且区间 0-131071 → preid；否则向 Relay 发签名 challenge；
  Relay 503 share_offline → share_offline；429 / 504 / 网络错误 → 退避 2s、5s 后从头重来，仍失败 → failed；
  目标 115 凭证失效 → 暂停整个任务（auth_expired）。
文件状态 6 种：success、skipped、unavailable、share_offline、failed、auth_expired（未处理的是 pending）。
"""

import asyncio
import re
import secrets
import time
from typing import Any, Callable, Dict, Iterable, List, Optional, Tuple
from urllib.parse import urlsplit

import aiohttp

from rapid_codec import entries_to_items, looks_like_codes, parse_codes
from rapid_common import HostTooOld, UserError, file_pickcode, host_method, is_auth_error, require_115_drive
import rapid_group_crypto as gc
from rapid_crypto import (
    LINK_ERRORS,
    PREID_RANGE,
    ManifestError,
    b64u_decode,
    challenge_mac,
    decrypt_manifest,
    derive_keys,
    is_int,
    is_sha1_lower,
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
MAX_BAD_SEEDERS = 3            # GROUPS_PROTOCOL.md §9.6：同一文件最多换 3 个不同的群保种者（与油猴脚本一致）
RESTART_DELAYS = (2, 5)
MAX_TASKS = 30
MAX_AUTO_TASKS = 30            # 2.13：自动追更任务的独立历史上限（不挤占手动接收的 MAX_TASKS）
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
        # 群组服务（rapid_groups.GroupService），由 main.py 在其启动后注入；为 None 时群来源任务直接报错
        self.groups: Any = None
        self.tasks: Dict[str, Dict[str, Any]] = {}
        self._items: Dict[str, Dict[str, Any]] = {}      # task_id → {"items": [...], "empty_dirs": [...]}
        self._dirty: set = set()
        self._index_dirty = False
        self._queue: "asyncio.Queue[str]" = asyncio.Queue()
        self._enqueued: set = set()                     # R3-P1-01：已在队列中的 task_id 去重，防 cancel→retry 重复入队
        self._cancel_notified: set = set()              # R4-P1-01：取消终态只向 groups 通知一次（防重复）
        self._inflight_creates: Dict[Tuple[str, str], int] = {}       # R4-P1-03：尚未建成任务的同帖在途创建计数
        self._inflight_manual_saves: Dict[Tuple[str, str], int] = {}  # R4-P1-02：等待清单中的同帖手动保存计数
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
            if task.pop("cancel_requested", None) is not None:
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
        await self._enqueue(task_id)
        return self.public_task(task, include_items=False)

    async def create_group_task(self, *, group_id: str, post_id: str, drive_id: int, parent_id: str,
                                target_label: str = "", selected_item_ids: Optional[List[str]] = None,
                                selected_empty_dirs: Optional[List[str]] = None,
                                exclude_sha1s: Optional[Iterable[str]] = None,
                                preloaded: Optional[Any] = None,
                                auto_follow: bool = False,
                                enable_auto_follow: Optional[bool] = None,
                                expected_revision: Optional[int] = None,
                                remote_default_follow: bool = False,
                                expected_clear_gen: Optional[int] = None) -> Dict[str, Any]:
        """从群帖子建接收任务（GROUPS_PROTOCOL.md §9.5 / §9.6）。

        清单由 GroupService.load_manifest 拉取、解密并校验（卡片 / 清单一致、防回滚）；
        任务 source 只记 (kind, group_id, post_id, revision)，不落任何密钥——区间校验时按群取用。
        exclude_sha1s：已存过的文件（自动追更只取新增，只增不删）。
        preloaded：2.16 调用方刚经 load_manifest 验证过的 (帖子信息, 清单)；属于同一帖子且版本不落后于
        本地已知最新 revision 时直接复用，不再二次请求 Relay（远程 /save 要在 Relay 15 秒超时内回执）。
        """
        if self.groups is None:
            raise UserError("群组功能未启用，无法从群组秒存")
        # R2-P2-03：在写入任何元数据前先完成同步身份与帖子 ID 合法性校验，避免非法请求污染 group_saved_meta.json
        if not isinstance(group_id, str) or group_id not in getattr(self.groups, "groups", {}):
            raise UserError("群不存在或已移除", 404)
        if not gc.is_ident(post_id):
            raise UserError("帖子 ID 不合法")
        drive_info = require_115_drive(self.ctx, drive_id)
        if expected_revision is not None and selected_item_ids is not None:
            known_rev = self.groups.known_revision(group_id, post_id)
            if known_rev > 0 and known_rev != expected_revision:
                raise UserError(
                    f"资源已更新到第 {known_rev} 版（当前勾选基于第 {expected_revision} 版），请重新打开详情确认勾选",
                    409,
                )
        # P1-02 / P1-03 / P1-04 / R2-P1-05 / R4-P1-02 / R4-P1-03：在首次可能让出执行权（load_manifest）之前
        # 同步登记同帖在途创建与手动保存计数、捕获单帖 clear_gen 并分配单调递增 intent_gen
        ledger = getattr(self.groups, "ledger", None)
        post_key = (group_id, post_id)
        clear_gen = (
            expected_clear_gen if expected_clear_gen is not None
            else (ledger.clear_gen(group_id, post_id) if ledger is not None else 0)
        )
        need_intent_gen = (not auto_follow) or (enable_auto_follow is not None)
        self._inflight_creates[post_key] = self._inflight_creates.get(post_key, 0) + 1
        if not auto_follow:
            self._inflight_manual_saves[post_key] = self._inflight_manual_saves.get(post_key, 0) + 1
        intent_gen: Optional[int] = None
        registered = False
        try:
            intent_gen = ledger.next_intent_gen(group_id, post_id) if (ledger is not None and need_intent_gen) else None
            info = manifest = None
            if isinstance(preloaded, tuple) and len(preloaded) == 2:
                p_info, p_manifest = preloaded
                if (isinstance(p_info, dict) and isinstance(p_manifest, dict)
                        and p_info.get("post_id") == post_id and is_int(p_info.get("revision"))
                        and p_info["revision"] >= self.groups.known_revision(group_id, post_id)
                        and isinstance(p_manifest.get("items"), list)
                        and isinstance(p_manifest.get("empty_dirs"), list)):
                    info, manifest = p_info, p_manifest
            if info is None or manifest is None:
                info, manifest = await self.groups.load_manifest(group_id, post_id)
            # P1-05：详情弹窗部分勾选必须绑定看到的清单 revision，防止弹窗打开后升版把新增文件误记为「主动跳过」
            if expected_revision is not None and selected_item_ids is not None and info["revision"] != expected_revision:
                raise UserError(
                    f"资源已更新到第 {info['revision']} 版（当前勾选基于第 {expected_revision} 版），请重新打开详情确认勾选",
                    409,
                )
            all_manifest_items = list(manifest["items"])
            items = list(all_manifest_items)
            empty_dirs = list(manifest["empty_dirs"])
            wanted: set = set()
            if selected_item_ids is not None:
                wanted = {str(i) for i in selected_item_ids}
                items = [i for i in items if i["id"] in wanted]
                if selected_empty_dirs is None:
                    empty_dirs = []
            if selected_empty_dirs is not None:
                wanted_dirs = set(selected_empty_dirs)
                empty_dirs = [d for d in empty_dirs if d in wanted_dirs]
            if exclude_sha1s is not None:
                seen = {str(s).lower() for s in exclude_sha1s}
                items = [i for i in items if i["sha1"] not in seen]
                empty_dirs = []
            if not items and not empty_dirs:
                raise UserError("没有需要秒存的文件" if exclude_sha1s is not None else "没有选中任何文件")

            # P2-01：手动保存（非自动追更、非增量）传满所有文件 ID 与省略 selected_item_ids 等价视为全选；
            # 决策 2A：非全选且同时勾了自动追更时，按内容 SHA1 去重记录未勾选旧文件到 skipped_sha1s（同 SHA1 副本视为同一内容）
            all_item_ids = {str(i["id"]) for i in all_manifest_items if "id" in i}
            is_full_selection = (
                not auto_follow
                and exclude_sha1s is None
                and (selected_item_ids is None or (bool(all_item_ids) and all_item_ids.issubset(wanted)))
            )
            unselected_sha1s: List[str] = []
            if not is_full_selection and selected_item_ids is not None and enable_auto_follow is True:
                selected_sha1s = {i["sha1"] for i in items if is_sha1_lower(i.get("sha1"))}
                all_sha1s = {i["sha1"] for i in all_manifest_items if is_sha1_lower(i.get("sha1"))}
                unselected_sha1s = sorted(all_sha1s - selected_sha1s)

            card = info.get("card") or {}
            task_id = secrets.token_hex(8)
            now = int(time.time())
            source: Dict[str, Any] = {
                "kind": "group", "group_id": group_id, "post_id": post_id,
                "revision": info["revision"], "total_items": len(manifest["items"]),
                # 2.6 ①：绑定创建时的群身份代次，覆盖导入换身份后禁止旧任务继续或回写新身份台账/保种
                "identity_epoch": self.groups.identity_epoch(group_id),
                # 2.6 ⑪：同时绑定不可复用的本地身份标识与成员 ID，退群 + forget 后重新加入同群代次归零也无法复用
                "identity_id": self.groups.identity_id(group_id),
                "member_id": (self.groups.groups.get(group_id) or {}).get("member_id"),
                # P1-04：绑定创建时的单帖 clear_gen，clear() 后旧任务不可回写复活台账
                "clear_gen": clear_gen,
            }
            if not auto_follow and intent_gen is not None:
                source["target_gen"] = intent_gen
            if enable_auto_follow is not None:
                source["enable_auto_follow"] = bool(enable_auto_follow)
                if intent_gen is not None:
                    source["auto_follow_gen"] = intent_gen
                if remote_default_follow:
                    source["remote_default_follow"] = True
            if is_full_selection:
                source["full_selection"] = True
                if intent_gen is not None:
                    source["selection_gen"] = intent_gen
            elif unselected_sha1s:
                source["skipped_sha1s"] = unselected_sha1s
                if intent_gen is not None:
                    source["selection_gen"] = intent_gen
            task = {
                "id": task_id,
                "kind": "group",
                "title": card.get("title") or manifest.get("title", ""),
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
                "source": source,
                # 2.13：自动追更任务单独计入 MAX_AUTO_TASKS 历史池，不挤占手动接收的 MAX_TASKS 条历史
                "auto_follow": bool(auto_follow),
            }
            task_items = [
                {"id": i["id"], "path": i["path"], "size": i["size"], "sha1": i["sha1"],
                 "preid": i.get("preid", ""), "status": "pending", "message": "", "file_id": ""}
                for i in items
            ]
            self.tasks[task_id] = task
            self._items[task_id] = {"items": task_items, "empty_dirs": empty_dirs}
            registered = True
            self._prune()
            self._touch(task, now=True)
            await self._enqueue(task_id)
            return self.public_task(task, include_items=False)
        finally:
            rem = self._inflight_creates.get(post_key, 0) - 1
            if rem > 0:
                self._inflight_creates[post_key] = rem
            else:
                self._inflight_creates.pop(post_key, None)
            if not auto_follow:
                mrem = self._inflight_manual_saves.get(post_key, 0) - 1
                if mrem > 0:
                    self._inflight_manual_saves[post_key] = mrem
                else:
                    self._inflight_manual_saves.pop(post_key, None)
            if not registered:
                # R3-P2-02 / R4-P1-03：仅当不再有任何其他在途请求、任务或台账时才回收未用的元数据条目
                if ledger is not None and intent_gen is not None and hasattr(ledger, "release_unused_intent"):
                    ledger.release_unused_intent(group_id, post_id, intent_gen)
                # R4-P1-02：若手动请求创建失败导致此前延后的自动追更仍在等待 pending_revision，立即恢复补追
                if not auto_follow and self.groups is not None:
                    sync = getattr(self.groups, "sync", None)
                    if sync is not None and hasattr(sync, "schedule_pending_if_idle"):
                        sync.schedule_pending_if_idle(group_id, post_id)

    def _is_protected_recoverable(self, task: Dict[str, Any]) -> bool:
        """R5-P1-02：仍承担部分勾选跳过保护的可恢复手动任务不参与历史池自动淘汰（与 R5-P1-01 共用判定）。"""
        if self.groups is None or task.get("kind") != "group" or task.get("auto_follow"):
            return False
        sync = getattr(self.groups, "sync", None)
        check = getattr(sync, "is_blocking_recoverable_manual_save", None)
        return bool(check(task)) if callable(check) else False

    def _prune(self) -> None:
        """淘汰最早结束的历史任务。2.13：手动接收（含普通分享）与自动追更分两个池子各自限额：
        手动池 MAX_TASKS 条、自动追更池 MAX_AUTO_TASKS 条；进行中的任务及仍承担部分勾选跳过保护的可恢复手动任务从不淘汰。
        旧版本落盘的任务没有 auto_follow 字段，按手动任务计。"""
        for auto, limit in ((False, MAX_TASKS), (True, MAX_AUTO_TASKS)):
            pool = [t for t in self.tasks.values() if bool(t.get("auto_follow")) is auto]
            if len(pool) <= limit:
                continue
            finished = sorted(
                (t for t in pool
                 if t.get("status") not in ACTIVE_TASK_STATES
                 and (auto or not self._is_protected_recoverable(t))),
                key=lambda t: t.get("created_at", 0),
            )
            for task in finished[: len(pool) - limit]:
                self._delete_files(task["id"])

    def _delete_files(self, task_id: str) -> None:
        self.tasks.pop(task_id, None)
        self._items.pop(task_id, None)
        self._dirty.discard(task_id)
        self._cancel_notified.discard(task_id)
        self.store.delete(f"{TASK_DIR}/{safe_name(task_id)}.json")
        self._index_dirty = True

    def _notify_group_cancelled(self, task: Dict[str, Any]) -> None:
        """R4-P1-01：排队取消 / 协程首步前取消不会走 _run_task finally，统一触发一次群组取消回调持久化取消版本。"""
        if task.get("kind") != "group" or self.groups is None:
            return
        tid = task.get("id")
        if not isinstance(tid, str) or tid in self._cancel_notified:
            return
        self._cancel_notified.add(tid)
        data = self._items.get(tid) or {}
        try:
            self.groups.record_saved(task, data.get("items") or [])
        except Exception as exc:  # noqa: BLE001 - 回调失败不能影响取消终态
            self.log.warning(f"[RapidUpload] 通知群组任务取消失败: {type(exc).__name__}: {exc}")

    def public_task(self, task: Dict[str, Any], include_items: bool = True) -> Dict[str, Any]:
        out = {k: v for k, v in task.items() if k != "source"}
        source = task.get("source") or {}
        out["share_id"] = source.get("share_id")
        out["relay_host"] = source.get("relay_host")
        # 群来源任务：只暴露定位帖子所需的标识（source 里本来就不含任何密钥）
        out["group_id"] = source.get("group_id")
        out["post_id"] = source.get("post_id")
        out["revision"] = source.get("revision")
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

    async def _enqueue(self, task_id: str) -> None:
        if task_id in self._enqueued:
            return
        self._enqueued.add(task_id)
        await self._queue.put(task_id)

    async def retry(self, task_id: str) -> Dict[str, Any]:
        task = self.get_task(task_id)
        if task["status"] in ACTIVE_TASK_STATES:
            raise UserError("任务正在进行中")
        if task.get("kind") == "group" and self.groups is not None \
                and not self.groups.matches_identity(task.get("source") or {}):
            raise UserError("该群的成员身份已更换，无法继续旧身份的接收任务", 409)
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
        task.pop("cancel_requested", None)              # R3-P1-01：重试前清掉临时取消标记
        self._cancel_notified.discard(task_id)
        self._touch(task, now=True)
        await self._enqueue(task_id)
        return self.public_task(task, include_items=False)

    async def cancel(self, task_id: str) -> Dict[str, Any]:
        task = self.get_task(task_id)
        if task["status"] == "queued":
            task["status"] = "cancelled"
            task["message"] = "已取消"
            task["finished_at"] = int(time.time())
            task.pop("cancel_requested", None)          # R3-P1-01：直接进入终态，不遗留临时取消标记
            self._touch(task, now=True)
            self._notify_group_cancelled(task)          # R4-P1-01：排队取消也持久化追更取消版本
        elif task["status"] == "running" and self._current_id == task_id and self._current is not None:
            task["cancel_requested"] = True
            self._current.cancel()
            await asyncio.gather(self._current, return_exceptions=True)
            # R2-P1-06 / R4-P1-01：若在 _run_task 首个执行步之前被取消，其 finally 不会运行，这里补齐终态并通知一次
            if task.get("status") != "cancelled":
                task["status"] = "cancelled"
                task["message"] = "已取消"
                task["current"] = []
                task["finished_at"] = int(time.time())
                task.pop("cancel_requested", None)
                self._touch(task, now=True)
            self._notify_group_cancelled(task)
        return self.public_task(task, include_items=False)

    def cancel_group_tasks(self, gid: str) -> int:
        """2.6 ⑪：群身份隔离（覆盖导入换身份）或 forget 清除本机记录时，取消该群全部排队 / 运行中的旧接收任务。

        同步执行（forget() 为同步方法）：排队任务直接标记 cancelled；运行中的任务置 cancel_requested 后取消，
        由 _run_task 的 finally 收尾为 cancelled。即使取消生效前任务又走到 challenge / 回写，
        _Engine._check_identity() 与 GroupService.matches_identity() 也会拦截。返回取消的任务数。

        此外，本机持久化存储里属于该群的全部任务（含已中断 / 失败 / 已结束 / 旧格式无 identity_id 的任务）
        统一在 source 上打 identity_invalidated 标记并立即落盘，退群 forget 重加同群后也无法被重试或回写。"""
        if not isinstance(gid, str) or not gid:
            return 0
        count = invalidated = 0
        for task_id, task in list(self.tasks.items()):
            source = task.get("source") if isinstance(task, dict) else None
            if not isinstance(source, dict) or source.get("group_id") != gid:
                continue
            if source.get("kind") != "group" and task.get("kind") != "group":
                continue
            status = task.get("status")
            if status == "queued":
                task["status"] = "cancelled"
                task["message"] = "群身份已变化，旧任务已取消"
                count += 1
            elif (status == "running" and self._current_id == task_id and self._current is not None
                    and not self._current.done()):
                task["cancel_requested"] = True
                self._current.cancel()
                count += 1
            # 2.6 ⑪：该群全部持久化任务统一打标失效并落盘（matches_identity() 据此直接拒绝重试 / 回写）。
            # 标记写在任务索引里：历史任务的条目往往不在内存缓存（_flush 会跳过其条目文件），
            # 所以显式置 _index_dirty，确保索引一定重写
            source["identity_invalidated"] = True
            self._index_dirty = True
            self._touch(task, now=True)
            invalidated += 1
        if count or invalidated:
            self.log.info(f"[RapidUpload] 群 {gid} 身份已变化 / 已清除，取消了 {count} 个旧接收任务，"
                          f"标记失效 {invalidated} 个")
        return count

    def delete(self, task_id: str) -> None:
        task = self.get_task(task_id)
        if task["status"] in ACTIVE_TASK_STATES:
            raise UserError("任务正在进行中，请先取消")
        status = task.get("status")
        source = task.get("source") if isinstance(task, dict) else None
        is_manual_group = (
            task.get("kind") == "group" and not task.get("auto_follow")
            and isinstance(source, dict) and source.get("kind") == "group"
        )
        self._delete_files(task_id)
        self._flush()
        # R4-P1-02：用户显式删除放弃中断/登录失效的手动部分保存任务后，解除其对同帖追更的延后阻塞
        if is_manual_group and status in ("interrupted", "auth_expired") and source.get("skipped_sha1s"):
            gid, pid = source.get("group_id"), source.get("post_id")
            sync = getattr(self.groups, "sync", None) if self.groups is not None else None
            if isinstance(gid, str) and isinstance(pid, str) and sync is not None and hasattr(sync, "schedule_pending_if_idle"):
                sync.schedule_pending_if_idle(gid, pid)

    # ── 执行 ──

    async def _worker(self) -> None:
        while True:
            task_id = await self._queue.get()
            self._enqueued.discard(task_id)
            task = self.tasks.get(task_id)
            if task is None or task.get("status") != "queued" or task.get("cancel_requested"):
                continue
            # R2-P1-06：领取任务后同步切为 running 再建协程任务，消除 queued→running 之间 cancel() 失效窗口
            task["status"] = "running"
            self._current_id = task_id
            self._current = asyncio.create_task(self._run_task(task), name=f"rapid-receive:{task_id}")
            try:
                await asyncio.wait({self._current})
            finally:
                if self._closing and not self._current.done():
                    self._current.cancel()
                if task.get("status") == "running":
                    task["status"] = "cancelled" if task.get("cancel_requested") else "interrupted"
                    if not task.get("message"):
                        task["message"] = "已取消" if task["status"] == "cancelled" else "插件已停用，任务已中断"
                    task["current"] = []
                    task["finished_at"] = int(time.time())
                    task.pop("cancel_requested", None)
                    self._touch(task, now=True)
                    if task["status"] == "cancelled":
                        self._notify_group_cancelled(task)
                self._current = None
                self._current_id = None

    async def _run_task(self, task: Dict[str, Any]) -> None:
        # R2-P1-06：进入执行前再核对一次取消标记，避免已取消任务被误切回 running
        if task.get("status") == "cancelled" or task.get("cancel_requested"):
            task["status"] = "cancelled"
            if not task.get("message"):
                task["message"] = "已取消"
            task["current"] = []
            task["finished_at"] = int(time.time())
            task.pop("cancel_requested", None)
            self._touch(task, now=True)
            self._notify_group_cancelled(task)
            return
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
            if task.get("kind") == "group" and self.groups is not None \
                    and not self.groups.matches_identity(task.get("source") or {}):
                raise UserError("该群的成员身份已更换，旧身份的接收任务已停止", 409)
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
            if task.get("kind") == "group" and self.groups is not None:
                if final_status == "cancelled" and isinstance(task.get("id"), str):
                    self._cancel_notified.add(task["id"])
                data = self._items.get(task["id"]) or {}
                try:
                    self.groups.record_saved(task, data.get("items") or [])
                except Exception as exc:  # noqa: BLE001 - 台账写失败不能影响任务终态
                    self.log.warning(f"[RapidUpload] 写入群组已存台账失败: {type(exc).__name__}: {exc}")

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
        if source and source.get("kind") == "group":
            # 群来源：区间校验走 GroupService.challenge（X-Member-Secret + post_mac_key），不建分享 Relay 客户端
            groups = getattr(self, "groups", None)
            if groups is None:
                raise UserError("群组功能未启用，无法从群组秒存")
            gid = source.get("group_id")
            rec = groups.groups.get(gid) if isinstance(gid, str) else None
            if rec is None:
                raise UserError("这个群已不在本机的群列表里（可能已退出或凭证已清除）")
            if rec.get("status") != "active":
                raise UserError(f"这个群当前不可用（{rec.get('status')}），无法从群组秒存")
        elif source:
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
        self.listings: Dict[str, Dict[str, List[Tuple[bool, str, str, str]]]] = {}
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

    async def listing(self, dir_id: str) -> Dict[str, List[Tuple[bool, str, str, str]]]:
        if dir_id in self.listings:
            return self.listings[dir_id]
        lock = self.list_locks.setdefault(dir_id, asyncio.Lock())
        async with lock:
            if dir_id not in self.listings:
                index: Dict[str, List[Tuple[bool, str, str, str]]] = {}
                for f in await self.list_files(dir_id):
                    sha1 = getattr(f, "content_hash", None) or ""
                    # (is_dir, sha1, pickcode, file_id)：已存台账 / 自动保种零开销取 pickcode（设计 §4.2 第 4 条）
                    index.setdefault(f.name, []).append((bool(f.is_dir), str(sha1).lower(), file_pickcode(f),
                        str(getattr(f, "id", "") or "")))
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
            same = [e for e in listing.get(name, []) if not e[0] and e[1] == item["sha1"]]
            if same:
                # 已有同内容文件：也记下 pickcode / 所在目录，供已存台账与自动保种使用（设计 §4.2 第 4 条）
                item["pickcode"], item["parent_id"] = same[0][2], dir_id
                self._mark(item, "skipped", "目标目录已有同名且内容相同的文件", same[0][3])
                return False
            status, message, file_id = await self.upload(item, dir_id, name)
            if status == "success":
                item["parent_id"] = dir_id
            self._mark(item, status, message, file_id)
            if status == "success":
                listing.setdefault(name, []).append((False, item["sha1"], item.get("pickcode", ""), file_id))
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
        avoid: List[str] = []          # 本文件已确认应答错误的群保种者（跨重试保留）
        while True:
            try:
                return await self.handshake(item, dir_id, name, avoid)
            except _ItemDone as done:
                return done.status, done.message, ""
            except _Restart as again:
                if restarts >= len(RESTART_DELAYS):
                    return "failed", f"{again.message}，重试 {restarts} 次后仍失败", ""
                await asyncio.sleep(RESTART_DELAYS[restarts])
                restarts += 1

    async def handshake(self, item: Dict[str, Any], dir_id: str, name: str,
                        avoid: Optional[List[str]] = None) -> Tuple[str, str, str]:
        """GROUPS_PROTOCOL.md §9.6：群来源某轮提交的 sign_val 被 115 判失败 → 避开该保种者从头重新握手；
        同一文件最多换 MAX_BAD_SEEDERS 个不同的保种者。

        2.11：只有「明确确认的校验值拒绝」才调用 challenge_feedback 举报；其他未知 115 失败（频控、
        status=9、缺 status 等）只换节点重试，绝不举报，避免误伤诚实保种者。"""
        avoid = [] if avoid is None else avoid
        while True:
            result, verdict = await self._handshake_once(item, dir_id, name, avoid)
            if verdict is None:
                return result
            bad_ref, confirmed = verdict
            avoid.append(bad_ref)
            if confirmed:
                self._check_identity()                 # 2.6 ⑪：举报前同样复核身份，绝不以新身份凭证举报
                await self.svc.groups.challenge_feedback(self.source["group_id"], self.source["post_id"], bad_ref)
            if len(avoid) >= MAX_BAD_SEEDERS:
                return "failed", f"{result[1]}（已换 {len(avoid)} 个保种者，仍未通过 115 校验）", ""

    _FAIL_PREFIX = "115 秒传失败(status="
    # 2.11：明确的「校验值不对」失败语义（与油猴 runner.js isCheckValueRejection 及 GROUPS_PROTOCOL.md §9.6 完全对齐，
    # 不匹配裸 "sign" / "check" / "sha1" 子串，避免 "check service unavailable" 等非校验失败误举报诚实保种者）
    _CHECK_VALUE_FAIL_RE = re.compile(
        r"二次校验|校验失败|校验错误|校验不通过"
        r"|sign[\s_-]*(?:check[\s_-]*)?(?:fail|invalid|error|wrong|mismatch)"
        r"|check[\s_-]*(?:fail|invalid|error|wrong|mismatch)"
        r"|sha1[\s_-]*(?:fail|invalid|error|wrong|mismatch)",
        re.IGNORECASE,
    )
    # 与保种者无关的失败：出现任一即不认定为校验值拒绝
    _NOT_SEEDER_FAIL_RE = re.compile(
        r"频繁|频控|限流|空间不足|容量不足|目录不存在|target missing|rate[\s_-]*limit|quota|too many",
        re.IGNORECASE,
    )

    @classmethod
    def _seeder_verdict(cls, res: Any, message: str) -> Optional[bool]:
        """提交群保种者 sign_val 后 115 返回 failed 时的判定。

        返回 True = 明确确认的校验值拒绝（换节点 + 举报）；False = 其他 115 失败（只换节点，不举报）；
        None = 宿主本地的参数 / 解析类失败，与保种者无关（不换节点）。
        宿主把 2 / 1 / 7 以外的状态统一提示为「115 秒传失败(status=X): statusmsg」，并在 code 带上 115 错误码；
        登录失效时宿主的 login() 已抛 DriveAuthError（→ _AuthExpired），走不到这里。"""
        if not message.startswith(cls._FAIL_PREFIX):
            return None
        raw_status, _, tail = message[len(cls._FAIL_PREFIX):].partition(")")
        if cls._NOT_SEEDER_FAIL_RE.search(tail):
            return False
        if raw_status.strip() != "0":
            return False
        code = getattr(res, "code", None)
        code_701 = (is_int(code) and code == 701) or (isinstance(code, str) and code.strip() == "701")
        return bool(code_701 or cls._CHECK_VALUE_FAIL_RE.search(tail))

    async def _handshake_once(self, item: Dict[str, Any], dir_id: str, name: str,
                              avoid: List[str]) -> Tuple[Tuple[str, str, str], Optional[Tuple[str, bool]]]:
        """一次完整握手。返回 (结果, None 或 (需要避开的 provider_ref, 是否确认为校验值拒绝))。"""
        size, sha1, preid = item["size"], item["sha1"], item.get("preid") or ""
        sign_key = sign_value = ""
        ref: Optional[str] = None       # 本轮提交给 115 的 sign_val 来自哪个群保种者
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
                return ("failed", f"秒传出错：{exc}", ""), None
            status = getattr(res, "status", None)
            if not isinstance(status, str):
                raise HostTooOld()
            message = str(getattr(res, "message", "") or "")
            if status == "success":
                info = getattr(res, "file", None)
                item["pickcode"] = file_pickcode(info) if info is not None else ""
                return ("success", "", str(getattr(info, "id", "") or "")), None
            if status == "unavailable":
                return ("unavailable", message or "115 上没有这个文件，无法秒传", ""), None
            if status == "failed":
                # 2.11：只在本轮提交的是群保种者 sign_val 时判定；确认的校验值拒绝才举报，其余 115 失败只换节点
                verdict = self._seeder_verdict(res, message) if ref else None
                bad = (ref, verdict) if verdict is not None else None
                return ("failed", message or "115 秒传失败", ""), bad
            if status != "challenge":
                return ("failed", f"未知的秒传结果：{status}", ""), None
            if rnd == MAX_ROUNDS - 1:
                return ("failed", "115 连续要求二次校验，超过 3 轮握手", ""), None
            start, end = getattr(res, "range_start", None), getattr(res, "range_end", None)
            if not (is_int(start) and is_int(end)) or not 0 <= start <= end < max(size, 1):
                return ("failed", f"115 返回的校验区间异常：{getattr(res, 'sign_check', '')}", ""), None
            sign_value, ref = await self._answer(item, start, end, sha1, preid, size, avoid)
            sign_key = str(getattr(res, "sign_key", "") or "")
        return ("failed", "超过 3 轮握手", ""), None

    async def _answer(self, item: Dict[str, Any], start: int, end: int, sha1: str, preid: str,
                      size: int, avoid: List[str]) -> Tuple[str, Optional[str]]:
        """返回 (sign_value, provider_ref)；只有真正向群保种者要了区间 SHA1 时才有 provider_ref。"""
        local = (start == 0 and end == size - 1) or (bool(preid) and (start, end) == PREID_RANGE)
        if self.source.get("kind") == "group" and not local:
            return await self._group_answer(item, start, end, avoid)
        return await self.answer(item, start, end, sha1, preid, size), None

    def _check_identity(self) -> None:
        """2.6 ⑪：群来源任务每次向 Relay 发起 challenge / challenge_feedback 前实时复核任务身份；
        运行中覆盖导入换身份、或退群 + forget 后重新加入同群时立即终止旧任务，绝不用新身份凭证发请求。"""
        if self.source.get("kind") != "group":
            return
        groups = getattr(self.svc, "groups", None)
        matches = getattr(groups, "matches_identity", None)
        if not callable(matches) or not matches(self.source):
            raise UserError("群身份已变化，旧任务已终止", 409)

    async def _group_answer(self, item: Dict[str, Any], start: int, end: int,
                            avoid: List[str]) -> Tuple[str, str]:
        from rapid_group_relay import MEMBERSHIP_ERRORS, describe_group_error  # 群组模块按需加载
        groups = getattr(self.svc, "groups", None)
        if groups is None:
            raise _ItemDone("failed", "群组功能未启用，无法应答 115 的区间校验")
        self._check_identity()                         # 2.6 ⑪：在 try 之外，身份变化终止整个任务而非单文件失败
        try:
            return await groups.challenge(self.source["group_id"], self.source["post_id"], item["id"],
                                          start, end, avoid=list(avoid))
        except UserError as exc:
            raise _ItemDone("failed", str(exc)) from None
        except RelayError as err:
            if err.code == "seed_offline":
                raise _ItemDone("share_offline", "当前没有在线的保种者") from None
            if err.code in MEMBERSHIP_ERRORS or err.code == "rate_limited":
                # 成员身份失效，或本小时群 challenge 配额已用完：短时间重试没有意义
                raise _ItemDone("failed", describe_group_error(err)) from None
            if err.code in ("provider_busy", "challenge_timeout", "provider_error", "network") \
                    or err.status in (503, 504):
                raise _Restart(describe_group_error(err)) from None
            raise _ItemDone("failed", describe_group_error(err)) from None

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
