"""接收方 B：解析链接 / 旧分享码 → 预览 → 后台接收任务（PROTOCOL.md §1、§1.1、§4.3~4.5、§8）。

单文件流程（最多 3 轮握手）：
  rapid_upload → success / unavailable / failed / challenge[s, e]
  challenge：整文件区间 → 清单 sha1；preid 且区间 0-131071 → preid；否则向 Relay 发签名 challenge；
  Relay 503 share_offline → share_offline；429 / 504 / 网络错误 → 退避 2s、5s 后从头重来，仍失败 → failed；
  目标 115 凭证失效 → 暂停整个任务（auth_expired）。
文件状态 6 种：success、skipped、unavailable、share_offline、failed、auth_expired（未处理的是 pending）。
"""

import asyncio
import hashlib
import json
import re
import secrets
import threading
import time
from typing import Any, Callable, Dict, Iterable, List, Optional, Set, Tuple
from urllib.parse import urlsplit

import aiohttp

from rapid_codec import MAX_PARSE_ERRORS, entries_to_items, looks_like_codes, parse_codes_detailed
from rapid_common import (
    HostTooOld,
    UserError,
    file_pickcode,
    host_method,
    is_auth_error,
    is_rate_limit_error,
    require_115_drive,
)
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
JOURNAL_COMPACT_LINES = 5000   # 运行中增量日志累积满该条数自动合并回主 JSON
MAX_TASK_WARNINGS = 20         # 单任务告警数组上限（防大量空目录报错撑爆 receive_tasks.json）
PARSE_OFFLOAD_CHARS = 65536    # 超过此字符数的旧分享码放线程解析，避免阻塞事件循环
VIEW_CACHE_MAX = 16            # public_task 过滤视图缓存上限（避免展开多条大任务反复读盘/全表扫）
INDEX_FILE = "receive_tasks.json"
TASK_DIR = "receive_tasks"
ACTIVE_TASK_STATES = ("queued", "running")
_COMMIT_GEN_HEAD_RE = re.compile(rb'^\s*\{\s*"commit_gen"\s*:\s*(\d+)\b')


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
        self._dirty: Set[str] = set()
        self._full_req_gen: Dict[str, int] = {}          # task_id → 要求全量压实的变更代次
        self._base_written: Set[str] = set()             # 主 JSON 已成功落盘过的任务
        self._dirty_gen: Dict[str, int] = {}             # 每任务内存变更代次（写盘期间如有新变更保留脏标记）
        self._persisted_detail_gen: Dict[str, int] = {}  # 每任务最近一次成功落盘的 detail/journal 代次
        self._persisted_task_snap: Dict[str, Dict[str, Any]] = {}  # 每任务最近一次与磁盘明细一致的索引快照
        self._pending_journal: Dict[str, List[Dict[str, Any]]] = {}  # task_id → 待追加的紧凑状态增量
        self._journal_lines: Dict[str, int] = {}         # task_id → 当前增量日志累计行数
        self._skipped_written: Set[str] = set()          # skipped_sha1s 旁路文件已落盘的任务
        self._skipped_meta: Dict[str, Tuple[int, str]] = {}  # task_id → (count, sha256_hex) 旁路完整性元数据
        self._deleted: Set[str] = set()                  # P2-1：尚未完成文件删除与索引落盘确认的删除墓碑集合（落盘确认后即时释放）
        self._pending_deletes: Set[str] = set()          # 待删除磁盘文件的任务 ID
        self._finalizing: Set[str] = set()               # 正在终态落盘与群组落账的任务（阻塞 delete/retry/追更）
        self._non_success: Dict[str, Dict[int, None]] = {}  # task_id → 非 success 项位置有序集合（O(1) 轮询）
        self._view_cache: Dict[Tuple[str, int, Optional[str], Optional[int]], Dict[str, Any]] = {}
        self._index_dirty = False
        self._index_gen = 0
        self._disk_index_gen = 0                         # _io_thread_lock 保护：磁盘索引已写入的最高代次
        self._flush_lock = asyncio.Lock()
        self._io_thread_lock = threading.Lock()
        self._inflight_flushes: Set[asyncio.Task] = set()
        self._saver_stop = asyncio.Event()
        self._saver_wake = asyncio.Event()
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

    @staticmethod
    def _detail_rel(task_id: str) -> str:
        return f"{TASK_DIR}/{safe_name(task_id)}.json"

    @staticmethod
    def _journal_rel(task_id: str) -> str:
        return f"{TASK_DIR}/{safe_name(task_id)}.journal.jsonl"

    @staticmethod
    def _skipped_rel(task_id: str) -> str:
        return f"{TASK_DIR}/{safe_name(task_id)}.skipped.json"

    def _detail_commit_gen(self, task_id: str) -> Optional[int]:
        """O(1) 读主明细文件前 128 字节提取 commit_gen，正常启动不解析 15 MiB 完整 JSON。"""
        read_head = getattr(self.store, "read_head", None)
        head = read_head(self._detail_rel(task_id), 128) if callable(read_head) else self.store.read_bytes(self._detail_rel(task_id))
        if not head:
            return None
        match = _COMMIT_GEN_HEAD_RE.match(head[:128])
        return int(match.group(1)) if match else None

    @staticmethod
    def _skipped_digest(items: List[str]) -> str:
        encoded = json.dumps({"skipped_sha1s": items}, ensure_ascii=False, separators=(",", ":"), sort_keys=True)
        return hashlib.sha256(encoded.encode("utf-8")).hexdigest()

    def _hydrate_skipped(self, task: Dict[str, Any]) -> bool:
        """P0-R4A：从旁路文件恢复 skipped_sha1s 并做非空/SHA1 格式/数量/摘要校验；异常时打 skipped_sha1s_lost。"""
        source = task.get("source")
        if not isinstance(source, dict) or not source.get("skipped_sha1s_external"):
            return True
        existing = source.get("skipped_sha1s")
        if isinstance(existing, list) and existing and all(isinstance(s, str) and is_sha1_lower(s) for s in existing):
            source.pop("skipped_sha1s_lost", None)
            return True
        tid = task.get("id")
        if not isinstance(tid, str):
            return False
        raw = self.store.read(self._skipped_rel(tid), None, expect=dict)
        vals = raw.get("skipped_sha1s") if isinstance(raw, dict) else None
        valid = (
            isinstance(vals, list)
            and len(vals) > 0
            and all(isinstance(s, str) and is_sha1_lower(s) for s in vals)
        )
        if valid and is_int(source.get("skipped_sha1s_count")) and len(vals) != source["skipped_sha1s_count"]:
            valid = False
        exp_digest = source.get("skipped_sha1s_digest")
        if valid and isinstance(exp_digest, str) and exp_digest and self._skipped_digest(vals) != exp_digest:
            valid = False
        if valid:
            source["skipped_sha1s"] = list(vals)
            source.pop("skipped_sha1s_lost", None)
            self._skipped_written.add(tid)
            self._skipped_meta[tid] = (len(vals), self._skipped_digest(vals))
            return True
        source.pop("skipped_sha1s", None)
        source["skipped_sha1s_lost"] = True
        self.log.warning(f"[RapidUpload] 接收任务 {tid} 的跳过文件名单文件丢失、为空或校验失败，已暂停关联自动追更")
        return False

    async def start(self) -> None:
        self._closing = False
        self._saver_stop.clear()
        self._saver_wake.clear()
        data = self.store.read(INDEX_FILE, {}, expect=dict)     # 损坏时已另存为 .corrupt-*
        tasks = data.get("tasks", [])
        if not isinstance(tasks, list):
            tasks = []
        changed = False
        need_compact_wake = False
        for task in tasks:
            if not isinstance(task, dict) or not isinstance(task.get("id"), str):
                continue
            tid = task["id"]
            src = task.get("source")
            # P0-2 / P0-R4A：旧版内嵌 skipped_sha1s 启动迁移——先写旁路并记录数量与摘要，成功后再从索引剥离
            if isinstance(src, dict) and isinstance(src.get("skipped_sha1s"), list) and src["skipped_sha1s"]:
                clean_sk = [s for s in src["skipped_sha1s"] if isinstance(s, str) and is_sha1_lower(s)]
                if clean_sk:
                    try:
                        self.store.write(self._skipped_rel(tid), {"skipped_sha1s": clean_sk})
                        src["skipped_sha1s"] = clean_sk
                        src["skipped_sha1s_count"] = len(clean_sk)
                        src["skipped_sha1s_digest"] = self._skipped_digest(clean_sk)
                        self._skipped_written.add(tid)
                        self._skipped_meta[tid] = (len(clean_sk), src["skipped_sha1s_digest"])
                        changed = True
                    except Exception as exc:  # noqa: BLE001 - 写旁路失败时保留索引内嵌名单，绝不丢失
                        self.log.warning(f"[RapidUpload] 迁移任务 {tid} 的跳过文件名单失败，暂保留内嵌: {exc}")
            elif isinstance(src, dict) and src.get("skipped_sha1s_external"):
                if is_int(src.get("skipped_sha1s_count")) and isinstance(src.get("skipped_sha1s_digest"), str):
                    self._skipped_meta[tid] = (src["skipped_sha1s_count"], src["skipped_sha1s_digest"])
                if task.get("status") not in ("interrupted", "auth_expired") and task.get("status") not in ACTIVE_TASK_STATES and not task.get("group_commit_pending"):
                    try:
                        if self.store.read_bytes(self._skipped_rel(tid)) is not None:
                            self._skipped_written.add(tid)
                    except Exception as exc:  # noqa: BLE001
                        self.log.warning(f"[RapidUpload] 启动检查任务 {tid} 跳过名单文件失败: {type(exc).__name__}: {exc}")

            if task.get("status") in ACTIVE_TASK_STATES:
                task["status"] = "interrupted"
                task["message"] = "DriveCat 或插件重启，任务已中断，点「继续」可接着处理"
                task["current"] = []
                changed = True
            if task.pop("cancel_requested", None) is not None:
                changed = True
            self.tasks[tid] = task
            self._base_written.add(tid)
            idx_gen_val = task.get("persist_gen") if is_int(task.get("persist_gen")) else 0
            self._dirty_gen[tid] = idx_gen_val
            self._persisted_detail_gen[tid] = idx_gen_val
            if task.get("status") in ("interrupted", "auth_expired") or task.get("group_commit_pending"):
                try:
                    self._hydrate_skipped(task)
                except Exception as exc:  # noqa: BLE001 - 单任务读盘 I/O 异常保留原状态并继续启动
                    self.log.warning(f"[RapidUpload] 启动读取任务 {tid} 的跳过文件名单失败（保留待恢复）: {type(exc).__name__}: {exc}")

            # P0-4 / R5-P1-1：检查增量日志、commit_gen 一致性或 counts 完整性；单任务 I/O 异常按任务隔离，不中断启动
            try:
                has_journal = self.store.read_bytes(self._journal_rel(tid)) is not None
                detail_gen = self._detail_commit_gen(tid)
                gen_mismatch = (
                    (detail_gen is not None and task.get("persist_gen") != detail_gen)
                    or (is_int(task.get("persist_gen")) and detail_gen is None)
                )
                if has_journal or gen_mismatch or not self._counts_valid(task):
                    loaded = self._items_of(tid)
                    if not loaded.get("lost"):
                        task["counts"] = self._counts(loaded["items"])
                        reconciled_gen = max(idx_gen_val, loaded.get("commit_gen", 0) if is_int(loaded.get("commit_gen")) else 0)
                        if reconciled_gen > 0:
                            task["persist_gen"] = reconciled_gen
                            self._dirty_gen[tid] = reconciled_gen
                            self._persisted_detail_gen[tid] = reconciled_gen
                        if task.get("status") == "done" and task["counts"].get("pending", 0) > 0 and (has_journal or gen_mismatch):
                            task["status"] = "interrupted"
                            task["message"] = "上次任务未完整落盘，已恢复剩余进度，点「继续」可接着处理"
                            task["current"] = []
                        changed = True
                        if has_journal:
                            self._dirty.add(tid)
                            self._dirty_gen[tid] = self._dirty_gen.get(tid, 0) + 1
                            self._full_req_gen[tid] = self._dirty_gen[tid]
                            need_compact_wake = True
            except Exception as exc:  # noqa: BLE001 - 单任务明细/日志读盘失败保留原任务及 pending 状态，不覆盖原数据
                self.log.warning(f"[RapidUpload] 启动校验任务 {tid} 明细或日志失败（保留原状态继续启动）: {type(exc).__name__}: {exc}")
            self._persisted_task_snap[tid] = self._snapshot_task_for_index(task, skipped_written=self._skipped_written)
        if changed:
            self._index_dirty = True
            self._index_gen += 1
            try:
                self._write_index()
            except Exception as exc:  # noqa: BLE001
                self.log.warning(f"[RapidUpload] 启动回写任务索引失败（稍后重试）: {exc}")
        # P0-R3：若 groups 已注入，启动即尝试重放重启前遗留的 group_commit_pending
        if self.groups is not None:
            self.replay_pending_group_commits()
        self._worker_task = asyncio.create_task(self._worker(), name="rapid-receive-worker")
        self._saver_task = asyncio.create_task(self._saver(), name="rapid-receive-saver")
        if need_compact_wake:
            self._saver_wake.set()

    async def close(self) -> None:
        self._closing = True
        current = self._current
        if current is not None and not current.done():
            # P0-R3：若当前任务已进入终态收尾（_finalizing），等待其完成终态写盘与群组落账，
            # 绝不半路 cancel 导致任务已写 done 却跳过 record_saved()
            if self._current_id not in self._finalizing:
                current.cancel()
            await asyncio.gather(current, return_exceptions=True)
        if self._worker_task is not None:
            self._worker_task.cancel()
            await asyncio.gather(self._worker_task, return_exceptions=True)
            self._worker_task = None
        for task in self.tasks.values():
            if task.get("status") in ACTIVE_TASK_STATES:
                task["status"] = "interrupted"
                task["message"] = "插件已停用，任务已中断，点「继续」可接着处理"
                task["current"] = []
                tid = task["id"]
                self._dirty.add(tid)
                self._dirty_gen[tid] = self._dirty_gen.get(tid, 0) + 1
                self._full_req_gen[tid] = self._dirty_gen[tid]
                self._index_dirty = True
                self._index_gen += 1
        # P0-R3 / P1-3：关闭前尽力重放所有尚未完成的群组台账提交（单任务读盘异常绝不阻断后续关闭与压实）
        if self.groups is not None:
            try:
                self.replay_pending_group_commits()
            except Exception as exc:  # noqa: BLE001
                self.log.warning(f"[RapidUpload] 关闭前重放待落账群组任务失败: {exc}")
        # 绝不直接 cancel 正在等待 to_thread 写盘的 _saver_task 或受保护写盘任务：温和退出并等其收尾
        self._saver_stop.set()
        self._saver_wake.set()
        if self._saver_task is not None:
            await asyncio.gather(self._saver_task, return_exceptions=True)
            self._saver_task = None
        if self._inflight_flushes:
            await asyncio.gather(*list(self._inflight_flushes), return_exceptions=True)
        try:
            await self._flush_async(compact=True)
        except Exception as exc:  # noqa: BLE001
            self.log.warning(f"[RapidUpload] 关闭时保存接收任务失败: {exc}")

    # ── 持久化（单写入者 + 主 JSON + 增量 .jsonl） ──

    @staticmethod
    def _counts_valid(task: Dict[str, Any]) -> bool:
        counts = task.get("counts")
        if not isinstance(counts, dict) or not counts:
            return False
        total = task.get("total")
        if not is_int(total):
            return False
        return all(is_int(v) and v >= 0 for v in counts.values()) and sum(counts.values()) == total

    def _snapshot_task_for_index(
        self,
        task: Dict[str, Any],
        *,
        skipped_written: Optional[Set[str]] = None,
        persist_gen: Optional[int] = None,
    ) -> Dict[str, Any]:
        """构造无共享可变引用的任务摘要快照；仅在旁路已确认落盘后才从索引剥离 skipped_sha1s。"""
        tid = task["id"]
        written_set = self._skipped_written if skipped_written is None else skipped_written
        snap = dict(task)
        if persist_gen is not None and persist_gen > 0:
            snap["persist_gen"] = persist_gen
        elif tid in self._persisted_detail_gen and self._persisted_detail_gen[tid] > 0:
            snap["persist_gen"] = self._persisted_detail_gen[tid]
        if isinstance(task.get("target"), dict):
            snap["target"] = dict(task["target"])
        if isinstance(task.get("counts"), dict):
            snap["counts"] = dict(task["counts"])
        if isinstance(task.get("current"), list):
            snap["current"] = list(task["current"])
        if isinstance(task.get("warnings"), list):
            snap["warnings"] = list(task["warnings"])
        src = task.get("source")
        if isinstance(src, dict):
            src_copy = dict(src)
            src_copy.pop("skipped_sha1s_lost", None)
            if "skipped_sha1s" in src_copy:
                if tid in written_set:
                    sk_list = src_copy.pop("skipped_sha1s", None)
                    src_copy["skipped_sha1s_external"] = True
                    meta = self._skipped_meta.get(tid)
                    if meta is not None:
                        src_copy["skipped_sha1s_count"], src_copy["skipped_sha1s_digest"] = meta
                    elif isinstance(sk_list, list) and sk_list:
                        src_copy["skipped_sha1s_count"] = len(sk_list)
                        src_copy["skipped_sha1s_digest"] = self._skipped_digest(sk_list)
                else:
                    src_copy["skipped_sha1s"] = list(src_copy["skipped_sha1s"])
                    src_copy.pop("skipped_sha1s_external", None)
            snap["source"] = src_copy
        return snap

    def _snapshot_index(self) -> Dict[str, Any]:
        tasks = sorted(self.tasks.values(), key=lambda t: t.get("created_at", 0))
        return {"tasks": [self._snapshot_task_for_index(t) for t in tasks if t["id"] not in self._deleted]}

    def _write_index(self) -> None:
        idx_gen = self._index_gen
        snap = self._snapshot_index()
        with self._io_thread_lock:
            if idx_gen < self._disk_index_gen:
                return
            filtered = [t for t in snap["tasks"] if t["id"] not in self._deleted]
            self.store.write(INDEX_FILE, {"tasks": filtered})
            self._disk_index_gen = max(self._disk_index_gen, idx_gen)
        for t in filtered:
            self._persisted_task_snap[t["id"]] = t
        if self._index_gen == idx_gen:
            self._index_dirty = False       # 写成功后才清标记，失败时下一轮保存重试

    def _invalidate_view_cache(self, task_id: str) -> None:
        for k in [k for k in self._view_cache if k[0] == task_id]:
            self._view_cache.pop(k, None)

    def _evict_cache(self, *, protect: Optional[str] = None) -> None:
        """LRU 淘汰：跳过 protect、未首次落盘、运行中、终态收尾中、脏或仍有未写增量日志的任务。"""
        while len(self._items) > CACHED_ITEM_SETS:
            victim = next(
                (tid for tid in self._items
                 if tid != protect
                 and tid in self._base_written
                 and tid != self._current_id
                 and tid not in self._finalizing
                 and tid not in self._dirty
                 and tid not in self._pending_journal
                 and tid not in self._full_req_gen),
                None,
            )
            if victim is None:
                break
            self._items.pop(victim, None)
            self._non_success.pop(victim, None)

    def _replay_journal(self, task_id: str, data: Dict[str, Any]) -> bool:
        """将增量日志按顺序回放到主 JSON 的 items；忽略断电产生的残缺尾行及已被主文件覆盖的旧代次记录（P1-R3）。"""
        raw = self.store.read_bytes(self._journal_rel(task_id))
        if not raw:
            return False
        items = data.get("items") or []
        id_index: Optional[Dict[str, int]] = None
        replayed = False
        base_gen = data.get("commit_gen") if is_int(data.get("commit_gen")) else 0
        max_gen = base_gen
        for line in raw.splitlines():
            if not line.strip():
                continue
            try:
                rec = json.loads(line.decode("utf-8"))
            except (UnicodeDecodeError, ValueError):
                break  # 断电写半截的尾行直接丢弃
            if not isinstance(rec, dict):
                continue
            # P1-R3：若主文件已有 commit_gen，跳过 gen <= base_gen（或无 gen）的旧 journal 记录，
            # 防止原子替换主文件成功、删除旧 journal 前崩溃时，旧失败记录反向覆盖重试后的新状态
            rec_gen = rec.get("gen")
            if base_gen > 0 and (not is_int(rec_gen) or rec_gen <= base_gen):
                continue
            item_id = rec.get("id")
            status = rec.get("status")
            if not isinstance(item_id, str) or not isinstance(status, str):
                continue
            idx = rec.get("idx")
            target: Optional[Dict[str, Any]] = None
            if is_int(idx) and 0 <= idx < len(items) and items[idx].get("id") == item_id:
                target = items[idx]
            else:
                if id_index is None:
                    id_index = {it.get("id"): i for i, it in enumerate(items) if isinstance(it.get("id"), str)}
                pos = id_index.get(item_id)
                if pos is not None:
                    target = items[pos]
            if target is None:
                continue
            target["status"] = status
            if isinstance(rec.get("message"), str):
                target["message"] = rec["message"]
            if isinstance(rec.get("file_id"), str) and rec["file_id"]:
                target["file_id"] = rec["file_id"]
            if isinstance(rec.get("pickcode"), str) and rec["pickcode"]:
                target["pickcode"] = rec["pickcode"]
            if isinstance(rec.get("parent_id"), str) and rec["parent_id"]:
                target["parent_id"] = rec["parent_id"]
            if is_int(rec_gen) and rec_gen > max_gen:
                max_gen = rec_gen
            replayed = True
        if max_gen > 0:
            data["commit_gen"] = max_gen
        return replayed

    def _items_of(self, task_id: str) -> Dict[str, Any]:
        data = self._items.get(task_id)
        if data is None:
            raw = self.store.read(self._detail_rel(task_id), None, expect=dict)
            data = raw if _valid_task_data(raw) else None
            if data is None:
                # 明细文件丢失或损坏（损坏的已另存为 .corrupt-*）：不能当成"0 个文件"，
                # 否则「继续」会直接报告完成
                self.log.warning(f"[RapidUpload] 接收任务 {task_id} 的明细文件丢失或损坏")
                data = {"items": [], "empty_dirs": [], "lost": True}
            else:
                data.setdefault("empty_dirs", [])
                self._base_written.add(task_id)
                if self._replay_journal(task_id, data):
                    task = self.tasks.get(task_id)
                    if task is not None:
                        task["counts"] = self._counts(data["items"])
            self._items[task_id] = data
            self._non_success.pop(task_id, None)
        # 简单 LRU：只缓存最近的几个任务明细；绝不淘汰当前正要返回给调用方的 task_id（P1-R2）
        self._items[task_id] = self._items.pop(task_id)
        self._evict_cache(protect=task_id)
        return data

    def _write_skipped_if_needed_sync(self, task_id: str, skipped_snap: Optional[List[str]]) -> bool:
        if skipped_snap is None or task_id in self._deleted:
            return False
        self.store.write(self._skipped_rel(task_id), {"skipped_sha1s": skipped_snap})
        return True

    def _write_full_sync(self, task_id: str, data_snap: Dict[str, Any],
                         skipped_snap: Optional[List[str]]) -> Tuple[bool, bool]:
        with self._io_thread_lock:
            if task_id in self._deleted:
                return False, False
            wrote_skipped = self._write_skipped_if_needed_sync(task_id, skipped_snap)
            self.store.write(self._detail_rel(task_id), data_snap)
            self.store.delete(self._journal_rel(task_id))
            return True, wrote_skipped

    def _delete_disk_sync(self, task_id: str) -> None:
        with self._io_thread_lock:
            self.store.delete(self._detail_rel(task_id))
            self.store.delete(self._journal_rel(task_id))
            self.store.delete(self._skipped_rel(task_id))

    def _skipped_snap_for(self, task_id: str, task: Dict[str, Any]) -> Optional[List[str]]:
        if task_id in self._skipped_written:
            return None
        src = task.get("source")
        if isinstance(src, dict) and isinstance(src.get("skipped_sha1s"), list) and src["skipped_sha1s"]:
            return list(src["skipped_sha1s"])
        return None

    @staticmethod
    def _encode_journal(deltas: List[Dict[str, Any]]) -> bytes:
        return "".join(
            json.dumps(d, ensure_ascii=False, separators=(",", ":")) + "\n"
            for d in deltas
        ).encode("utf-8")

    def _has_async_writer(self) -> bool:
        return (self._saver_task is not None and not self._saver_task.done()) or bool(self._inflight_flushes)

    def _flush(self) -> None:
        """同步全量落盘（供未启动后台 saver 的同步单测使用；与异步路径共用 _io_thread_lock 与 _disk_index_gen）。"""
        error: Optional[BaseException] = None
        for task_id in list(self._pending_deletes):
            self._pending_deletes.discard(task_id)
            try:
                self._delete_disk_sync(task_id)
            except Exception as exc:  # noqa: BLE001
                self._pending_deletes.add(task_id)
                error = error or exc
        failed_tids: Set[str] = set()
        for task_id in list(self._dirty):
            self._dirty.discard(task_id)
            self._full_req_gen.pop(task_id, None)
            self._pending_journal.pop(task_id, None)
            task = self.tasks.get(task_id)
            data = self._items.get(task_id)
            if task is None or data is None or data.get("lost") or task_id in self._deleted:
                continue
            if not self._counts_valid(task):
                task["counts"] = self._counts(data["items"])
            gen_now = self._dirty_gen.get(task_id, 0) or 1
            self._dirty_gen[task_id] = gen_now
            snap = {
                "commit_gen": gen_now,
                "items": [dict(i) for i in data["items"]],
                "empty_dirs": list(data["empty_dirs"]),
            }
            skipped_snap = self._skipped_snap_for(task_id, task)
            try:
                wrote, wrote_skipped = self._write_full_sync(task_id, snap, skipped_snap)
            except Exception as exc:  # noqa: BLE001
                self._dirty.add(task_id)
                self._full_req_gen[task_id] = gen_now
                failed_tids.add(task_id)
                error = error or exc
                continue
            if wrote:
                if wrote_skipped and skipped_snap is not None:
                    self._skipped_written.add(task_id)
                    self._skipped_meta[task_id] = (len(skipped_snap), self._skipped_digest(skipped_snap))
                self._base_written.add(task_id)
                self._persisted_detail_gen[task_id] = gen_now
                task["persist_gen"] = gen_now
                self._journal_lines[task_id] = 0
                self._index_dirty = True
                self._index_gen += 1
        if self._index_dirty:
            idx_gen = self._index_gen
            tasks_sorted = sorted(self.tasks.values(), key=lambda t: t.get("created_at", 0))
            out_tasks: List[Dict[str, Any]] = []
            for t in tasks_sorted:
                tid = t["id"]
                if tid in self._deleted:
                    continue
                if tid in failed_tids:
                    fb = self._persisted_task_snap.get(tid)
                    if fb is not None:
                        out_tasks.append(fb)
                else:
                    out_tasks.append(self._snapshot_task_for_index(t))
            try:
                deleted_in_sync = set(self._deleted)
                with self._io_thread_lock:
                    if idx_gen >= self._disk_index_gen:
                        filtered = [t for t in out_tasks if t["id"] not in self._deleted]
                        self.store.write(INDEX_FILE, {"tasks": filtered})
                        self._disk_index_gen = max(self._disk_index_gen, idx_gen)
                        for t in filtered:
                            if t["id"] not in failed_tids:
                                self._persisted_task_snap[t["id"]] = t
                        for del_id in deleted_in_sync:
                            if del_id not in self._pending_deletes:
                                self._deleted.discard(del_id)
                if self._index_gen == idx_gen and not failed_tids and not self._pending_deletes:
                    self._index_dirty = False
            except Exception as exc:  # noqa: BLE001
                error = error or exc
        if error is not None:
            raise error

    async def _flush_async(self, *, compact: bool = False) -> None:
        """受取消保护的单写入者入口：即使调用方协程被取消，后台写盘任务仍持有锁直至完成并处理回执。"""
        task = asyncio.create_task(self._flush_serialized(compact=compact), name="rapid-receive-flush")
        self._inflight_flushes.add(task)

        def _done(fut: asyncio.Task) -> None:
            self._inflight_flushes.discard(fut)
            if not fut.cancelled():
                fut.exception()  # 防止调用方取消后出现未检索异常告警

        task.add_done_callback(_done)
        await asyncio.shield(task)

    async def _flush_serialized(self, *, compact: bool = False) -> None:
        """单写入者异步落盘：在事件循环拍不可变快照，将删/旁路/明细/索引合并为单次后台线程批量 fsync。
        P0-R2：取消独立 _drain_extra 补写路径；若写盘期间又有新删除，在同一循环内复用完全相同的
        失败回退与 _base_written 守卫，绝不提前发布未落盘终态或新建任务。"""
        async with self._flush_lock:
            error: Optional[BaseException] = None
            max_passes = 4
            for _pass in range(max_passes):
                deletes = list(self._pending_deletes)
                self._pending_deletes.clear()

                # 1. 在事件循环采集脏任务计划（绝不把 lost 占位数据写回明细；仅索引变化跳过明细写盘）
                plans: List[Tuple[str, int, int, bool, bool, Any, int, Optional[List[str]]]] = []
                plan_gen_by_tid: Dict[str, int] = {}
                planned_detail_tids: Set[str] = set()
                for task_id in list(self._dirty):
                    if task_id in self._deleted:
                        self._dirty.discard(task_id)
                        self._full_req_gen.pop(task_id, None)
                        self._pending_journal.pop(task_id, None)
                        continue
                    task = self.tasks.get(task_id)
                    data = self._items.get(task_id)
                    if task is None:
                        self._dirty.discard(task_id)
                        self._full_req_gen.pop(task_id, None)
                        self._pending_journal.pop(task_id, None)
                        continue
                    gen_before = self._dirty_gen.get(task_id, 0) or 1
                    self._dirty_gen[task_id] = gen_before
                    if data is None or data.get("lost"):
                        # P0-1：绝不持久化丢失明细占位对象；保留已有索引变更照常提交
                        self._pending_journal.pop(task_id, None)
                        self._full_req_gen.pop(task_id, None)
                        self._dirty.discard(task_id)
                        continue
                    full_req_before = self._full_req_gen.get(task_id, 0)
                    deltas = self._pending_journal.pop(task_id, [])
                    jlines = self._journal_lines.get(task_id, 0)
                    need_full = (
                        compact
                        or full_req_before > 0
                        or task_id not in self._base_written
                        or (jlines + len(deltas) >= JOURNAL_COMPACT_LINES)
                    )
                    need_journal = (not need_full) and bool(deltas)
                    skipped_snap = self._skipped_snap_for(task_id, task)
                    if not need_full and not need_journal and skipped_snap is None:
                        # P1-4：仅索引摘要变化（如开始 running / 标失效 / 清 pending），无需重写 15 MiB 明细文件
                        self._dirty.discard(task_id)
                        continue
                    if need_full:
                        payload: Any = {
                            "commit_gen": gen_before,
                            "items": [dict(i) for i in data["items"]],
                            "empty_dirs": list(data["empty_dirs"]),
                        }
                    elif need_journal:
                        # P1-4：增量日志 JSON 序列化推迟到后台线程执行，不在事件循环拼接字符串
                        payload = [{**d, "gen": gen_before} for d in deltas]
                    else:
                        payload = None
                    plans.append((task_id, gen_before, full_req_before, need_full, need_journal, payload, jlines, skipped_snap))
                    if need_full or need_journal:
                        plan_gen_by_tid[task_id] = gen_before
                        planned_detail_tids.add(task_id)

                want_index = self._index_dirty or bool(plans) or bool(deletes)
                was_index_dirty = self._index_dirty
                idx_gen = self._index_gen
                already_skipped = set(self._skipped_written)
                base_written_snap = set(self._base_written)
                # (tid, cand_snap, fallback_snap, requires_detail_ok, skipped_meta_cand)
                index_entries: List[Tuple[str, Dict[str, Any], Optional[Dict[str, Any]], bool, Optional[Tuple[int, str]]]] = []
                if want_index:
                    for t in sorted(self.tasks.values(), key=lambda x: x.get("created_at", 0)):
                        tid = t["id"]
                        if tid in self._deleted:
                            continue
                        cand_gen = plan_gen_by_tid.get(tid, self._persisted_detail_gen.get(tid, t.get("persist_gen", 0)))
                        cand_snap = self._snapshot_task_for_index(t, skipped_written=already_skipped, persist_gen=cand_gen)
                        fallback_snap = self._persisted_task_snap.get(tid)
                        # P0-R2：尚未首次落盘或存在未落盘明细修改的任务，必须本次明细写盘成功才能发布新摘要
                        requires_detail_ok = (
                            (tid not in base_written_snap)
                            or (tid in planned_detail_tids)
                            or bool(self._pending_journal.get(tid))
                            or (self._full_req_gen.get(tid, 0) > 0)
                        )
                        src = t.get("source")
                        sk_meta_cand: Optional[Tuple[int, str]] = None
                        if tid not in already_skipped and isinstance(src, dict) and isinstance(src.get("skipped_sha1s"), list) and src["skipped_sha1s"]:
                            sk_meta_cand = (len(src["skipped_sha1s"]), self._skipped_digest(src["skipped_sha1s"]))
                        index_entries.append((tid, cand_snap, fallback_snap, requires_detail_ok, sk_meta_cand))

                if not deletes and not plans and not want_index:
                    break
                deleted_in_pass = set(self._deleted)

                def _io_batch() -> Tuple[
                    List[str],
                    List[Tuple[str, bool, bool, Optional[BaseException]]],
                    bool,
                    Dict[str, Dict[str, Any]],
                    Optional[BaseException],
                ]:
                    failed_del: List[str] = []
                    results: List[Tuple[str, bool, bool, Optional[BaseException]]] = []
                    batch_skipped_ok: Set[str] = set()
                    succeeded_detail_tids: Set[str] = set()
                    failed_tids: Set[str] = set()
                    wrote_any = False
                    deleted_any = False
                    idx_ok = False
                    committed_snaps: Dict[str, Dict[str, Any]] = {}
                    idx_err: Optional[BaseException] = None
                    with self._io_thread_lock:
                        for del_id in deletes:
                            try:
                                self.store.delete(self._detail_rel(del_id))
                                self.store.delete(self._journal_rel(del_id))
                                self.store.delete(self._skipped_rel(del_id))
                                deleted_any = True
                            except Exception as exc:  # noqa: BLE001
                                failed_del.append(del_id)
                                idx_err = idx_err or exc
                        for task_id, _gen, _freq, need_full, need_journal, payload, _jlines, skipped_snap in plans:
                            if task_id in self._deleted:
                                results.append((task_id, False, False, None))
                                continue
                            wrote_skipped = False
                            try:
                                wrote_skipped = self._write_skipped_if_needed_sync(task_id, skipped_snap)
                                if wrote_skipped:
                                    batch_skipped_ok.add(task_id)
                                if need_full:
                                    self.store.write(self._detail_rel(task_id), payload)
                                    self.store.delete(self._journal_rel(task_id))
                                elif need_journal:
                                    self.store.append_bytes(self._journal_rel(task_id), self._encode_journal(payload))
                                results.append((task_id, True, wrote_skipped, None))
                                if need_full or need_journal:
                                    succeeded_detail_tids.add(task_id)
                                wrote_any = True
                            except Exception as exc:  # noqa: BLE001
                                failed_tids.add(task_id)
                                results.append((task_id, False, wrote_skipped, exc))
                        if want_index and (was_index_dirty or wrote_any or deleted_any) and idx_gen >= self._disk_index_gen:
                            out_tasks: List[Dict[str, Any]] = []
                            for tid, cand_snap, fallback_snap, requires_detail_ok, sk_meta_cand in index_entries:
                                if tid in self._deleted:
                                    continue
                                if tid in failed_tids or (requires_detail_ok and tid not in succeeded_detail_tids):
                                    # P0-4 / P0-R2：明细未成功落盘的任务绝不发布新终态/新计数，沿用上次已落盘摘要（新任务省略）
                                    if fallback_snap is not None:
                                        out_tasks.append(fallback_snap)
                                    continue
                                snap = cand_snap
                                if tid in batch_skipped_ok:
                                    src = snap.get("source")
                                    if isinstance(src, dict) and "skipped_sha1s" in src:
                                        src = dict(src)
                                        src.pop("skipped_sha1s", None)
                                        src["skipped_sha1s_external"] = True
                                        if sk_meta_cand is not None:
                                            src["skipped_sha1s_count"], src["skipped_sha1s_digest"] = sk_meta_cand
                                        snap = dict(snap)
                                        snap["source"] = src
                                out_tasks.append(snap)
                                committed_snaps[tid] = snap
                            try:
                                self.store.write(INDEX_FILE, {"tasks": out_tasks})
                                self._disk_index_gen = max(self._disk_index_gen, idx_gen)
                                idx_ok = True
                            except Exception as exc:  # noqa: BLE001
                                idx_err = idx_err or exc
                                committed_snaps.clear()
                    return failed_del, results, idx_ok, committed_snaps, idx_err

                failed_del, results, idx_ok, committed_snaps, idx_err = await asyncio.to_thread(_io_batch)
                for del_id in failed_del:
                    self._pending_deletes.add(del_id)
                if idx_err is not None:
                    error = error or idx_err

                any_plan_failed = False
                for (task_id, gen_before, full_req_before, need_full, need_journal, payload, jlines, skipped_snap), (
                    _, wrote, wrote_skipped, exc
                ) in zip(plans, results):
                    if wrote_skipped and skipped_snap is not None:
                        self._skipped_written.add(task_id)
                        self._skipped_meta[task_id] = (len(skipped_snap), self._skipped_digest(skipped_snap))
                    if exc is not None:
                        any_plan_failed = True
                        error = error or exc
                        # P0-4：无论是全量写还是增量追加失败，下轮均强制原子全量压实（绝不往残缺尾行后继续追加）
                        self._dirty.add(task_id)
                        self._pending_journal.pop(task_id, None)
                        self._full_req_gen[task_id] = max(
                            self._full_req_gen.get(task_id, 0),
                            self._dirty_gen.get(task_id, 0),
                            gen_before,
                        )
                        self._index_dirty = True
                        continue
                    if wrote:
                        if need_full or need_journal:
                            self._persisted_detail_gen[task_id] = max(self._persisted_detail_gen.get(task_id, 0), gen_before)
                            if task_id in self.tasks:
                                self.tasks[task_id]["persist_gen"] = self._persisted_detail_gen[task_id]
                        if need_full:
                            self._base_written.add(task_id)
                            self._journal_lines[task_id] = 0
                            # P0-4：仅清除已被本次快照覆盖的全量压实请求，保留写盘期间新到达的压实请求
                            if self._full_req_gen.get(task_id, 0) <= full_req_before:
                                self._full_req_gen.pop(task_id, None)
                        elif need_journal:
                            self._journal_lines[task_id] = jlines + (len(payload) if isinstance(payload, list) else 0)
                        if not idx_ok:
                            self._index_dirty = True
                    if (self._dirty_gen.get(task_id, 0) == gen_before
                            and not self._pending_journal.get(task_id)
                            and self._full_req_gen.get(task_id, 0) == 0):
                        self._dirty.discard(task_id)

                if idx_ok:
                    for tid, snap in committed_snaps.items():
                        if tid not in self._deleted:
                            self._persisted_task_snap[tid] = snap
                    # P2-1：文件删除与新索引均已确认落盘的墓碑立即释放，防止 _deleted 随进程生命周期无限增长
                    for del_id in deleted_in_pass:
                        if del_id not in self._pending_deletes:
                            self._deleted.discard(del_id)
                    if self._index_gen == idx_gen and not any_plan_failed and not self._pending_deletes:
                        self._index_dirty = False

                # 若后台写盘期间又有新删除且上次删除没报错，直接走同一套安全逻辑再跑一轮；否则退出循环
                if not self._pending_deletes or failed_del:
                    break

            self._evict_cache()
            if error is not None:
                raise error

    def _try_commit_group_saved(self, task: Dict[str, Any], items: List[Dict[str, Any]]) -> bool:
        """P0-1 / P0-R3：向群组台账提交终态结果；群索引未就绪或写入失败均保留待重放标记并持续阻断追更。"""
        if task.get("kind") != "group" or self.groups is None:
            task.pop("group_commit_pending", None)
            return True
        ready_fn = getattr(self.groups, "is_ready_for_commits", None)
        if callable(ready_fn) and not ready_fn():
            task["group_commit_pending"] = True
            return False
        tid = task.get("id")
        if task.get("status") == "cancelled" and isinstance(tid, str) and tid in self._cancel_notified:
            if task.pop("group_commit_pending", None) is not None:
                self._touch(task, now=False, full=False)
            return True
        try:
            res = self.groups.record_saved(task, items)
            ok = res is not False
        except Exception as exc:  # noqa: BLE001 - 台账写失败绝不影响任务终态，但保留待落账状态
            self.log.warning(f"[RapidUpload] 写入群组已存台账失败: {type(exc).__name__}: {exc}")
            ok = False
        if ok:
            if task.get("status") == "cancelled" and isinstance(tid, str):
                self._cancel_notified.add(tid)
            if task.pop("group_commit_pending", None) is not None:
                self._touch(task, now=False, full=False)
            return True
        task["group_commit_pending"] = True
        self._touch(task, now=False, full=False)
        return False

    def replay_pending_group_commits(self) -> int:
        """P0-1 / P0-R3 / P1-3：重放因停用、异常或重启遗留的 group_commit_pending 任务；
        按任务隔离读盘异常，单条读盘失败保留 pending 并记告警，绝不终止 _saver、其他任务重放或 close() 收尾。"""
        if self.groups is None:
            return 0
        ready_fn = getattr(self.groups, "is_ready_for_commits", None)
        if callable(ready_fn) and not ready_fn():
            return 0
        replayed = 0
        for task in list(self.tasks.values()):
            if not task.get("group_commit_pending") or task.get("kind") != "group":
                continue
            tid = task.get("id")
            if not isinstance(tid, str) or tid in self._finalizing or task.get("status") in ACTIVE_TASK_STATES:
                continue
            if task.get("status") in ("interrupted", "auth_expired"):
                task.pop("group_commit_pending", None)
                self._touch(task, now=False, full=False)
                continue
            try:
                if not self._hydrate_skipped(task):
                    continue
                data = self._items_of(tid)
                if data.get("lost"):
                    continue
                items_copy = [dict(i) for i in data["items"]]
            except Exception as exc:  # noqa: BLE001 - 单任务读盘 I/O 异常保留 pending 并继续处理其他任务
                self.log.warning(
                    f"[RapidUpload] 读取待落账群组任务 {tid} 明细或跳过名单失败（保留待重放）: {type(exc).__name__}: {exc}"
                )
                continue
            if self._try_commit_group_saved(task, items_copy):
                replayed += 1
        if replayed and self._has_async_writer():
            self._saver_wake.set()
        return replayed

    async def _saver(self) -> None:
        while not self._saver_stop.is_set():
            self._saver_wake.clear()
            try:
                await asyncio.wait_for(self._saver_wake.wait(), timeout=SAVE_INTERVAL)
            except asyncio.TimeoutError:
                pass
            if self._saver_stop.is_set():
                break
            if self.groups is not None and any(t.get("group_commit_pending") for t in self.tasks.values()):
                try:
                    self.replay_pending_group_commits()
                except Exception as exc:  # noqa: BLE001 - 重放异常绝不终止后台保存协程
                    self.log.warning(f"[RapidUpload] 重放待落账群组任务失败: {exc}")
            if not (self._dirty or self._index_dirty or self._pending_deletes):
                continue
            try:
                await self._flush_async(compact=False)
            except Exception as exc:  # noqa: BLE001
                self.log.warning(f"[RapidUpload] 保存接收任务失败: {exc}")

    def _touch(self, task: Dict[str, Any], *, now: bool = False, full: bool = False) -> None:
        tid = task["id"]
        task["updated_at"] = int(time.time())
        self._dirty.add(tid)
        new_gen = self._dirty_gen.get(tid, 0) + 1
        self._dirty_gen[tid] = new_gen
        if full:
            self._full_req_gen[tid] = new_gen
        self._index_dirty = True
        self._index_gen += 1
        self._invalidate_view_cache(tid)
        if now:
            if not self._has_async_writer():
                try:
                    self._flush()
                except Exception as exc:  # noqa: BLE001
                    self.log.warning(f"[RapidUpload] 保存接收任务失败（稍后重试）: {exc}")
            else:
                self._saver_wake.set()

    async def _commit_task(self, task: Dict[str, Any], *, full: bool = True) -> None:
        """异步关键节点持久化（建任务 / 终态 / 取消 / 重试）：在线程落盘且失败不抛出（保留脏标记由 _saver 重试）。"""
        self._touch(task, now=False, full=full)
        try:
            await self._flush_async(compact=False)
        except Exception as exc:  # noqa: BLE001
            self.log.warning(f"[RapidUpload] 保存接收任务失败（稍后重试）: {exc}")

    def _record_item_update(self, task: Dict[str, Any], item: Dict[str, Any], idx: int,
                            old_status: str, new_status: str) -> None:
        """O(1) 更新内存 counts 并登记一条增量日志（绝不阻塞事件循环）。"""
        counts = task.get("counts")
        if not isinstance(counts, dict) or not counts:
            data = self._items.get(task["id"])
            counts = self._counts(data["items"]) if data is not None else {k: 0 for k in COUNT_KEYS}
            task["counts"] = counts
        elif old_status != new_status:
            if counts.get(old_status, 0) > 0:
                counts[old_status] -= 1
            counts[new_status] = counts.get(new_status, 0) + 1
        delta: Dict[str, Any] = {"idx": idx, "id": item["id"], "status": new_status}
        if item.get("message"):
            delta["message"] = item["message"]
        if item.get("file_id"):
            delta["file_id"] = item["file_id"]
        if item.get("pickcode"):
            delta["pickcode"] = item["pickcode"]
        if item.get("parent_id"):
            delta["parent_id"] = item["parent_id"]
        self._pending_journal.setdefault(task["id"], []).append(delta)
        ns = self._non_success.get(task["id"])
        if ns is not None and idx >= 0:
            if new_status == "success":
                ns.pop(idx, None)
            else:
                ns[idx] = None
        self._touch(task, now=False, full=False)

    @staticmethod
    def _add_warning(task: Dict[str, Any], message: str) -> None:
        warnings = task.setdefault("warnings", [])
        omitted = int(task.get("warnings_omitted") or 0)
        if len(warnings) < MAX_TASK_WARNINGS:
            warnings.append(message)
        else:
            omitted += 1
            task["warnings_omitted"] = omitted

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
            entries, errors, total_errors = (
                await asyncio.to_thread(parse_codes_detailed, text)
                if len(text) > PARSE_OFFLOAD_CHARS
                else parse_codes_detailed(text)
            )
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
                "error_count": total_errors,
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
            out["errors"] = src["errors"][: MAX_PARSE_ERRORS + 1]
            out["error_count"] = src.get("error_count", len(src["errors"]))
        else:
            for key in ("share_id", "relay_host", "relay", "has_pwd", "online", "online_providers",
                        "expire_at", "created_at"):
                out[key] = src.get(key)
        return out

    # ── 任务管理 ──

    async def create_task(self, *, text: str, password: str, drive_id: int, parent_id: str,
                          target_label: str = "", selected_item_ids: Optional[List[str]] = None,
                          selected_empty_dirs: Optional[List[str]] = None) -> Dict[str, Any]:
        if self._closing:
            raise UserError("插件正在停用，请稍后再试", 503)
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
            "counts": {k: (len(items) if k == "pending" else 0) for k in COUNT_KEYS},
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
        self._touch(task, now=False, full=True)
        self._prune()
        self._evict_cache(protect=task_id)
        try:
            await self._commit_task(task, full=True)
        finally:
            if task_id in self.tasks and task.get("status") == "queued" and not self._closing:
                self._enqueue_nowait(task_id)
        self._remember_target(task["target"], used_at=now)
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
        if self._closing:
            raise UserError("插件正在停用，请稍后再试", 503)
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
                "counts": {k: (len(items) if k == "pending" else 0) for k in COUNT_KEYS},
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
            self._touch(task, now=False, full=True)
            registered = True
            self._prune()
            self._evict_cache(protect=task_id)
            try:
                await self._commit_task(task, full=True)
            finally:
                if task_id in self.tasks and task.get("status") == "queued" and not self._closing:
                    self._enqueue_nowait(task_id)
            if not auto_follow:
                self._remember_target(task["target"], used_at=now)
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
                 and t.get("id") not in self._finalizing
                 and not t.get("group_commit_pending")
                 and (auto or not self._is_protected_recoverable(t))),
                key=lambda t: t.get("created_at", 0),
            )
            for task in finished[: len(pool) - limit]:
                self._delete_files(task["id"])

    def _delete_files(self, task_id: str) -> None:
        self._deleted.add(task_id)
        self.tasks.pop(task_id, None)
        self._items.pop(task_id, None)
        self._dirty.discard(task_id)
        self._full_req_gen.pop(task_id, None)
        self._base_written.discard(task_id)
        self._skipped_written.discard(task_id)
        self._skipped_meta.pop(task_id, None)
        self._persisted_detail_gen.pop(task_id, None)
        self._persisted_task_snap.pop(task_id, None)
        self._pending_journal.pop(task_id, None)
        self._journal_lines.pop(task_id, None)
        self._dirty_gen.pop(task_id, None)
        self._non_success.pop(task_id, None)
        self._invalidate_view_cache(task_id)
        self._cancel_notified.discard(task_id)
        self._pending_deletes.add(task_id)
        self._index_dirty = True
        self._index_gen += 1
        if not self._has_async_writer():
            try:
                self._delete_disk_sync(task_id)
                self._pending_deletes.discard(task_id)
            except Exception as exc:  # noqa: BLE001
                self.log.warning(f"[RapidUpload] 删除任务明细失败（稍后重试）: {exc}")
        else:
            self._saver_wake.set()

    def _notify_group_cancelled(self, task: Dict[str, Any]) -> None:
        """R4-P1-01 / P0-R3：排队取消 / 协程首步前取消走统一的待落账提交，确保持久化取消版本可重试恢复。"""
        if task.get("kind") != "group" or self.groups is None:
            return
        tid = task.get("id")
        if not isinstance(tid, str) or tid in self._cancel_notified:
            return
        data = self._items.get(tid) or {}
        final_items = [] if data.get("lost") else [dict(i) for i in (data.get("items") or [])]
        self._try_commit_group_saved(task, final_items)

    def public_task(
        self,
        task: Dict[str, Any],
        include_items: bool = True,
        *,
        exclude_status: Optional[str] = None,
        items_limit: Optional[int] = None,
    ) -> Dict[str, Any]:
        out = {k: v for k, v in task.items() if k != "source"}
        source = task.get("source") or {}
        out["share_id"] = source.get("share_id")
        out["relay_host"] = source.get("relay_host")
        # 群来源任务：只暴露定位帖子所需的标识（source 里本来就不含任何密钥）
        out["group_id"] = source.get("group_id")
        out["post_id"] = source.get("post_id")
        out["revision"] = source.get("revision")
        tid = task["id"]
        if tid in self._finalizing:
            out["status"] = "running"
        if isinstance(out.get("warnings"), list) and len(out["warnings"]) > MAX_TASK_WARNINGS:
            extra = len(out["warnings"]) - MAX_TASK_WARNINGS + int(task.get("warnings_omitted") or 0)
            out["warnings"] = list(out["warnings"][:MAX_TASK_WARNINGS])
            out["warnings_omitted"] = extra
        gen = self._dirty_gen.get(tid, task.get("persist_gen", 0) if is_int(task.get("persist_gen")) else 0)
        out["view_gen"] = gen
        cache_key = (tid, gen, exclude_status, items_limit)
        cached_view = self._view_cache.get(cache_key) if include_items else None
        if cached_view is not None:
            # 真正 LRU：命中时移到队尾
            self._view_cache[cache_key] = self._view_cache.pop(cache_key)
            if self._counts_valid(task):
                out["counts"] = dict(task["counts"])
            elif "counts" in cached_view:
                out["counts"] = dict(cached_view["counts"])
            if cached_view.get("lost"):
                out["lost"] = True
            out["items"] = [dict(i) for i in cached_view["items"]]
            out["items_truncated"] = cached_view["items_truncated"]
            out["empty_dirs_count"] = cached_view["empty_dirs_count"]
            out["empty_dirs"] = list(cached_view["empty_dirs"])
            return out

        data = self._items.get(tid) if not include_items else self._items_of(tid)
        if self._counts_valid(task):
            out["counts"] = dict(task["counts"])
        elif data is not None and not data.get("lost"):
            task["counts"] = self._counts(data["items"])
            out["counts"] = dict(task["counts"])
        if include_items and data is not None:
            if data.get("lost"):
                out["lost"] = True
            filtered: List[Dict[str, Any]] = []
            truncated = False
            items_list = data["items"]
            if exclude_status == "success":
                ns = self._non_success.get(tid)
                if ns is None:
                    ns = {i: None for i, it in enumerate(items_list) if it.get("status") != "success"}
                    self._non_success[tid] = ns
                for pos in ns:
                    if pos >= len(items_list):
                        continue
                    item = items_list[pos]
                    if item.get("status") == "success":
                        continue
                    if items_limit is not None and len(filtered) >= items_limit:
                        truncated = True
                        break
                    filtered.append({k: item.get(k) for k in ("id", "path", "size", "status", "message")})
            else:
                for item in items_list:
                    if exclude_status and item.get("status") == exclude_status:
                        continue
                    if items_limit is not None and len(filtered) >= items_limit:
                        truncated = True
                        break
                    filtered.append({k: item.get(k) for k in ("id", "path", "size", "status", "message")})
            out["items"] = filtered
            out["items_truncated"] = truncated
            out["empty_dirs_count"] = len(data["empty_dirs"])
            if exclude_status is None and items_limit is None:
                out["empty_dirs"] = list(data["empty_dirs"])
            else:
                out["empty_dirs"] = list(data["empty_dirs"][: (items_limit or MAX_TASK_WARNINGS)])
            if not data.get("lost") and (items_limit is not None or len(filtered) <= 5000):
                if len(self._view_cache) >= VIEW_CACHE_MAX:
                    self._view_cache.pop(next(iter(self._view_cache)), None)
                self._view_cache[cache_key] = {
                    "items": [dict(i) for i in filtered],
                    "items_truncated": truncated,
                    "empty_dirs_count": out["empty_dirs_count"],
                    "empty_dirs": list(out["empty_dirs"]),
                    "counts": dict(out["counts"]) if isinstance(out.get("counts"), dict) else {},
                }
        return out

    def list_tasks(self) -> List[Dict[str, Any]]:
        tasks = sorted(self.tasks.values(), key=lambda t: t.get("created_at", 0), reverse=True)
        return [self.public_task(t, include_items=False) for t in tasks]

    def get_task(self, task_id: str) -> Dict[str, Any]:
        task = self.tasks.get(task_id)
        if task is None:
            raise UserError("任务不存在", 404)
        return task

    def _enqueue_nowait(self, task_id: str) -> None:
        if task_id in self._enqueued:
            return
        self._enqueued.add(task_id)
        self._queue.put_nowait(task_id)

    async def _enqueue(self, task_id: str) -> None:
        self._enqueue_nowait(task_id)

    async def retry(self, task_id: str) -> Dict[str, Any]:
        if self._closing:
            raise UserError("插件正在停用，请稍后再试", 503)
        task = self.get_task(task_id)
        if task["status"] in ACTIVE_TASK_STATES or task_id in self._finalizing:
            raise UserError("任务正在进行中")
        if task.get("group_commit_pending"):
            self.replay_pending_group_commits()
            if task.get("group_commit_pending"):
                raise UserError("任务的群组台账尚未落盘，请稍后再试", 409)
        if task.get("kind") == "group" and self.groups is not None \
                and not self.groups.matches_identity(task.get("source") or {}):
            raise UserError("该群的成员身份已更换，无法继续旧身份的接收任务", 409)
        if not self._hydrate_skipped(task):
            raise UserError("任务的跳过文件名单文件丢失或损坏，无法安全继续；请删除此任务后重新从群组选择保存")
        data = self._items_of(task_id)
        if data.get("lost"):
            raise UserError(LOST_MESSAGE)
        for item in data["items"]:
            if item["status"] in RETRY_STATUSES:
                item["status"] = "pending"
                item["message"] = ""
        # P1-R2：确保修改后的明细留在 _items 缓存中且立即标记脏，避免在缓存压力下被淘汰丢失修改
        self._items[task_id] = data
        self._non_success.pop(task_id, None)
        task["counts"] = self._counts(data["items"])
        task["status"] = "queued"
        task["message"] = ""
        task["warnings"] = []
        task.pop("warnings_omitted", None)
        task.pop("cancel_requested", None)              # R3-P1-01：重试前清掉临时取消标记
        self._cancel_notified.discard(task_id)
        self._pending_journal.pop(task_id, None)
        self._touch(task, now=False, full=True)
        try:
            await self._commit_task(task, full=True)
        finally:
            if task_id in self.tasks and task.get("status") == "queued" and not self._closing:
                self._enqueue_nowait(task_id)
        return self.public_task(task, include_items=False)

    # ── 最近秒存目录 ──

    def _remember_target(self, target: Any, *, used_at: Optional[int] = None) -> None:
        if not isinstance(target, dict):
            return
        try:
            did = int(target.get("drive_id") or 0)
            if did <= 0:
                return
            if not self.store.has_recent_targets():
                seed = self._backfill_recent_from_tasks()
                if seed:
                    self.store.save_recent_targets(seed)
            self.store.record_recent_target(
                drive_id=did,
                drive_name=str(target.get("drive_name") or ""),
                parent_id=str(target.get("parent_id") or "0"),
                label=str(target.get("label") or ""),
                used_at=used_at,
            )
        except Exception as exc:  # noqa: BLE001
            self.log.warning(f"[RapidUpload] 记录最近秒存目录失败：{exc}")

    def _filter_recent(self, items: List[Dict[str, Any]], active_drives: Dict[int, str]) -> List[Dict[str, Any]]:
        out: List[Dict[str, Any]] = []
        seen = set()
        for item in items:
            try:
                did = int(item.get("drive_id") or 0)
            except (TypeError, ValueError):
                continue
            if did not in active_drives:
                continue
            pid = str(item.get("parent_id") or "0").strip() or "0"
            key = (did, pid)
            if key in seen:
                continue
            seen.add(key)
            label = str(item.get("label") or "").strip()
            if pid == "0":
                label = "/"
            elif label and not label.startswith("/"):
                label = "/" + label
            out.append({
                "drive_id": did,
                "drive_name": active_drives[did],
                "parent_id": pid,
                "label": label,
                "used_at": int(item.get("used_at") or 0),
            })
            if len(out) >= self.store.MAX_RECENT_TARGETS:
                break
        return out

    def _backfill_recent_from_tasks(self) -> List[Dict[str, Any]]:
        if not self.tasks:
            return []
        ordered = sorted(
            (t for t in self.tasks.values() if not t.get("auto_follow") and isinstance(t.get("target"), dict)),
            key=lambda t: int(t.get("created_at") or 0),
            reverse=True,
        )
        out: List[Dict[str, Any]] = []
        seen = set()
        for t in ordered:
            tgt = t["target"]
            try:
                did = int(tgt.get("drive_id") or 0)
            except (TypeError, ValueError):
                continue
            if did <= 0:
                continue
            pid = str(tgt.get("parent_id") or "0").strip() or "0"
            if (did, pid) in seen:
                continue
            seen.add((did, pid))
            label = str(tgt.get("label") or "").strip()
            if pid == "0":
                label = "/"
            elif label and not label.startswith("/"):
                label = "/" + label
            out.append({
                "drive_id": did,
                "drive_name": str(tgt.get("drive_name") or "").strip(),
                "parent_id": pid,
                "label": label,
                "used_at": int(t.get("created_at") or 0),
            })
            if len(out) >= self.store.MAX_RECENT_TARGETS:
                break
        return out

    def list_recent_targets(self, active_drives: Dict[int, str]) -> List[Dict[str, Any]]:
        if self.store.has_recent_targets():
            stored = self.store.load_recent_targets()
        else:
            stored = self._backfill_recent_from_tasks()
        return self._filter_recent(stored, active_drives)

    def remove_recent_target(self, drive_id: int, parent_id: str,
                             active_drives: Dict[int, str]) -> List[Dict[str, Any]]:
        did = int(drive_id or 0)
        pid = str(parent_id or "0").strip() or "0"
        base = self.store.load_recent_targets() if self.store.has_recent_targets() else self._backfill_recent_from_tasks()
        items = [x for x in base if (x["drive_id"], x["parent_id"]) != (did, pid)]
        self.store.save_recent_targets(items)
        return self._filter_recent(items, active_drives)

    async def cancel(self, task_id: str) -> Dict[str, Any]:
        task = self.get_task(task_id)
        if task["status"] == "queued":
            self._finalizing.add(task_id)
            try:
                task["status"] = "cancelled"
                task["message"] = "已取消"
                task["finished_at"] = int(time.time())
                task.pop("cancel_requested", None)          # R3-P1-01：直接进入终态，不遗留临时取消标记
                if task.get("kind") == "group" and self.groups is not None:
                    task["group_commit_pending"] = True
                await self._commit_task(task, full=True)
                self._notify_group_cancelled(task)          # R4-P1-01：排队取消也持久化追更取消版本
            finally:
                self._finalizing.discard(task_id)
        elif task["status"] == "running" and self._current_id == task_id and self._current is not None:
            task["cancel_requested"] = True
            self._current.cancel()
            await asyncio.gather(self._current, return_exceptions=True)
            # R2-P1-06 / R4-P1-01：若在 _run_task 首个执行步之前被取消，其 finally 不会运行，这里补齐终态并通知一次
            if task.get("status") != "cancelled":
                self._finalizing.add(task_id)
                try:
                    task["status"] = "cancelled"
                    task["message"] = "已取消"
                    task["current"] = []
                    task["finished_at"] = int(time.time())
                    task.pop("cancel_requested", None)
                    if task.get("kind") == "group" and self.groups is not None:
                        task["group_commit_pending"] = True
                    await self._commit_task(task, full=True)
                    self._notify_group_cancelled(task)
                finally:
                    self._finalizing.discard(task_id)
            else:
                if self._inflight_flushes:
                    await asyncio.gather(*list(self._inflight_flushes), return_exceptions=True)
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

    def _prepare_delete(self, task_id: str) -> Optional[Tuple[str, str]]:
        task = self.get_task(task_id)
        if task["status"] in ACTIVE_TASK_STATES or task_id in self._finalizing:
            raise UserError("任务正在进行中，请先取消")
        if task.get("group_commit_pending") and self.groups is not None:
            self.replay_pending_group_commits()
        # P1-1：自动追更取消任务的 cancelled_follow_revision 尚未成功落账前拒绝删除，防止丢失取消意图
        if task.get("group_commit_pending") and task.get("auto_follow") and task.get("status") == "cancelled":
            raise UserError("该自动追更任务的取消状态尚未写入台账，请等待磁盘恢复后再删除，以免重新触发同版本追更", 409)
        status = task.get("status")
        had_pending_commit = bool(task.get("group_commit_pending"))
        source = task.get("source") if isinstance(task, dict) else None
        is_manual_group = (
            task.get("kind") == "group" and not task.get("auto_follow")
            and isinstance(source, dict) and source.get("kind") == "group"
        )
        self._delete_files(task_id)
        if is_manual_group and (
            had_pending_commit
            or (status in ("interrupted", "auth_expired")
                and (source.get("skipped_sha1s") or source.get("skipped_sha1s_lost") or source.get("skipped_sha1s_external")))
        ):
            gid, pid = source.get("group_id"), source.get("post_id")
            if isinstance(gid, str) and isinstance(pid, str):
                return gid, pid
        return None

    def _after_delete_notify(self, unblock: Optional[Tuple[str, str]]) -> None:
        if unblock is None or self.groups is None:
            return
        sync = getattr(self.groups, "sync", None)
        if sync is not None and hasattr(sync, "schedule_pending_if_idle"):
            sync.schedule_pending_if_idle(unblock[0], unblock[1])

    async def delete_async(self, task_id: str) -> None:
        """P1-1 / P2-1 生产异步删除：通过统一单写入者确认本次删除的文件清理与索引写入全部落盘后再返回；
        无关任务的明细写盘失败不阻断本删除，但若本次删除自身的文件删除或索引写入未提交必须报错。"""
        unblock = self._prepare_delete(task_id)
        flush_err: Optional[Exception] = None
        try:
            await self._flush_async(compact=False)
        except Exception as exc:  # noqa: BLE001
            flush_err = exc
        if task_id in self._deleted or task_id in self._pending_deletes:
            self.log.warning(f"[RapidUpload] 删除任务 {task_id} 持久化未完成: {flush_err}")
            raise UserError(f"删除任务记录失败（持久化未完成）：{flush_err or '磁盘写入失败'}", 500) from flush_err
        if flush_err is not None:
            self.log.warning(f"[RapidUpload] 删除任务 {task_id} 已落盘，但同批其他任务写盘异常（稍后重试）: {flush_err}")
        self._after_delete_notify(unblock)

    def delete(self, task_id: str) -> None:
        unblock = self._prepare_delete(task_id)
        if not self._has_async_writer():
            self._flush()
        else:
            self._saver_wake.set()
        self._after_delete_notify(unblock)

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
                    self._finalizing.add(task_id)
                    try:
                        task["status"] = "cancelled" if task.get("cancel_requested") else "interrupted"
                        if not task.get("message"):
                            task["message"] = "已取消" if task["status"] == "cancelled" else "插件已停用，任务已中断"
                        task["current"] = []
                        task["finished_at"] = int(time.time())
                        task.pop("cancel_requested", None)
                        if task["status"] == "cancelled" and task.get("kind") == "group" and self.groups is not None:
                            task["group_commit_pending"] = True
                        await self._commit_task(task, full=True)
                        if task["status"] == "cancelled":
                            self._notify_group_cancelled(task)
                    finally:
                        self._finalizing.discard(task_id)
                self._current = None
                self._current_id = None

    async def _run_task(self, task: Dict[str, Any]) -> None:
        # R2-P1-06：进入执行前再核对一次取消标记，避免已取消任务被误切回 running
        if task.get("status") == "cancelled" or task.get("cancel_requested"):
            tid = task["id"]
            self._finalizing.add(tid)
            try:
                task["status"] = "cancelled"
                if not task.get("message"):
                    task["message"] = "已取消"
                task["current"] = []
                task["finished_at"] = int(time.time())
                task.pop("cancel_requested", None)
                if task.get("kind") == "group" and self.groups is not None:
                    task["group_commit_pending"] = True
                await self._commit_task(task, full=True)
                self._notify_group_cancelled(task)
            finally:
                self._finalizing.discard(tid)
            return
        # 进入 try 之前不能有任何可能抛错的步骤：finally 是把任务从 running 改成终态的唯一出口
        final_status, message = "done", ""
        try:
            task["status"] = "running"
            task["started_at"] = int(time.time())
            task["message"] = ""
            task.pop("cancel_requested", None)
            data = self._items_of(task["id"])
            if data.get("lost"):
                raise UserError(LOST_MESSAGE)
            if not self._counts_valid(task):
                task["counts"] = self._counts(data["items"])
            await self._commit_task(task, full=False)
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
            tid = task["id"]
            # P0-5A / P0-R3：在终态写盘与群组落账全部完成前维持内部 finalizing 守卫并拍下不可变条目快照，
            # 同时在落盘前持久化 group_commit_pending=True；即使期间停用/崩溃/落账失败，重启或恢复后
            # 仍能自动重放 record_saved() 并在落账前持续阻断同帖自动追更
            self._finalizing.add(tid)
            try:
                cur_data = self._items.get(tid) or {}
                final_items = [] if cur_data.get("lost") else [dict(i) for i in (cur_data.get("items") or [])]
                task["status"] = final_status
                if message:
                    task["message"] = message
                task["current"] = []
                task["finished_at"] = int(time.time())
                task.pop("cancel_requested", None)
                if task.get("kind") == "group" and self.groups is not None and final_status in ("done", "failed", "cancelled"):
                    task["group_commit_pending"] = True
                await self._commit_task(task, full=True)
                if task.get("kind") == "group" and self.groups is not None:
                    self._try_commit_group_saved(task, final_items)
            finally:
                self._finalizing.discard(tid)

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
        self.list_errors: Dict[str, str] = {}
        self.list_locks: Dict[str, asyncio.Lock] = {}
        self._item_idx: Dict[int, int] = {id(it): idx for idx, it in enumerate(data.get("items") or ())}
        self._multi_child_dirs: Set[str] = self._compute_multi_child_dirs(data)
        self.auth_failed = False

    @staticmethod
    def _compute_multi_child_dirs(data: Dict[str, Any]) -> Set[str]:
        """P1-2：找出包含 >=2 个直接子目录的父目录路径，建子目录前主动预热该父目录缓存以 O(1) 复用已有子目录。"""
        children: Dict[str, Set[str]] = {}
        dir_paths: Set[str] = set()
        for rel in data.get("empty_dirs") or ():
            if rel:
                dir_paths.add(rel)
        for it in data.get("items") or ():
            rel_dir, _ = _split(it.get("path", ""))
            if rel_dir:
                dir_paths.add(rel_dir)
        for rel in dir_paths:
            cur = ""
            for part in rel.split("/"):
                children.setdefault(cur, set()).add(part)
                cur = f"{cur}/{part}" if cur else part
        return {parent for parent, subs in children.items() if len(subs) >= 2}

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
        parent_rel = rel.rpartition("/")[0]
        if (parent_rel in self._multi_child_dirs
                and parent_id not in self.listings
                and parent_id not in self.list_errors):
            try:
                await self.listing(parent_id)
            except _DirError:
                pass  # 预热列举失败时仍允许 ensure_dir 尝试建目录，并已缓存 list_errors 防止文件级重复列举
        lock = self.dir_locks.setdefault(rel, asyncio.Lock())
        async with lock:
            if rel in self.dir_ids:
                return self.dir_ids[rel]
            if rel in self.dir_errors:
                raise _DirError(self.dir_errors[rel])
            # 若父目录列表已缓存且同名目录已存在，直接复用 ID（省掉重复 ensure_dir）
            cached_parent = self.listings.get(parent_id)
            if cached_parent is not None:
                for is_dir, _sha1, _pc, fid in cached_parent.get(name, ()):
                    if is_dir and fid:
                        self.dir_ids[rel] = fid
                        return fid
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
            if cached_parent is not None:
                cached_parent.setdefault(name, []).append((True, "", "", self.dir_ids[rel]))
            return self.dir_ids[rel]

    @staticmethod
    def _is_transient_list_error(exc: Exception) -> bool:
        """P2-2：仅对明确瞬时网络/超时/限流/HTTP 5xx 错做重试；HTTP 400/403/404 与非网络 OSError 不重复请求。"""
        if is_rate_limit_error(exc):
            return True
        if isinstance(exc, aiohttp.ClientResponseError):
            return exc.status == 429 or exc.status >= 500
        return isinstance(exc, (aiohttp.ClientConnectionError, aiohttp.ServerTimeoutError,
                                TimeoutError, ConnectionError))

    async def listing(self, dir_id: str) -> Dict[str, List[Tuple[bool, str, str, str]]]:
        if dir_id in self.listings:
            return self.listings[dir_id]
        if dir_id in self.list_errors:
            raise _DirError(self.list_errors[dir_id])
        lock = self.list_locks.setdefault(dir_id, asyncio.Lock())
        async with lock:
            if dir_id in self.listings:
                return self.listings[dir_id]
            if dir_id in self.list_errors:
                raise _DirError(self.list_errors[dir_id])
            # P1-R6：瞬时网络/限流错误先有界退避重试，重试耗尽或确定性错误再缓存为本任务目录级失败
            retry_delays = (0.5, 1.5)
            rows = None
            for attempt in range(len(retry_delays) + 1):
                try:
                    rows = await self.list_files(dir_id)
                    break
                except (asyncio.CancelledError, HostTooOld, _AuthExpired):
                    raise
                except Exception as exc:  # noqa: BLE001
                    if is_auth_error(exc):
                        raise _AuthExpired() from None
                    if attempt < len(retry_delays) and self._is_transient_list_error(exc):
                        await asyncio.sleep(retry_delays[attempt])
                        continue
                    msg = f"读取目标目录失败：{exc}"
                    self.list_errors[dir_id] = msg
                    raise _DirError(msg) from None
            index: Dict[str, List[Tuple[bool, str, str, str]]] = {}
            for f in (rows or ()):
                sha1 = getattr(f, "content_hash", None) or ""
                # (is_dir, sha1, pickcode, file_id)：已存台账 / 自动保种零开销取 pickcode（设计 §4.2 第 4 条）
                index.setdefault(f.name, []).append((bool(f.is_dir), str(sha1).lower(), file_pickcode(f),
                    str(getattr(f, "id", "") or "")))
            self.listings[dir_id] = index
            return self.listings[dir_id]

    # 主循环

    async def run(self) -> None:
        empty_dirs = self.data["empty_dirs"]
        if empty_dirs:
            total_dirs = len(empty_dirs)
            for idx, rel in enumerate(empty_dirs, start=1):
                if self.auth_failed:
                    break
                self.task["current"] = [f"创建目录 ({idx}/{total_dirs}): {rel}"]
                try:
                    await self.ensure_path(rel)
                except _DirError as exc:
                    self.svc._add_warning(self.task, str(exc))
                except _AuthExpired:
                    self.auth_failed = True
                    break
            self.task["current"] = []
        if self.auth_failed:
            return
        pending = [item for item in self.data["items"] if item["status"] == "pending"]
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

    def _mark(self, item: Dict[str, Any], idx: int, status: str, message: str = "", file_id: str = "") -> None:
        old_status = item.get("status", "pending")
        item["status"] = status
        item["message"] = message
        if file_id:
            item["file_id"] = file_id
        self.svc._record_item_update(self.task, item, idx, old_status, status)

    async def process(self, item: Dict[str, Any]) -> bool:
        """处理单个文件；返回是否真正调用了 115 秒传（决定是否需要间隔）。"""
        idx = self._item_idx.get(id(item), -1)
        rel_dir, name = _split(item["path"])
        current = self.task.setdefault("current", [])
        current.append(item["path"])
        try:
            try:
                dir_id = await self.ensure_path(rel_dir)
                listing = await self.listing(dir_id)
            except _DirError as exc:
                self._mark(item, idx, "failed", str(exc))
                return False
            except (_AuthExpired, HostTooOld, asyncio.CancelledError):
                raise
            except Exception as exc:  # noqa: BLE001
                if is_auth_error(exc):
                    raise _AuthExpired() from None
                self._mark(item, idx, "failed", f"读取目标目录失败：{exc}")
                return False
            same = [e for e in listing.get(name, []) if not e[0] and e[1] == item["sha1"]]
            if same:
                # 已有同内容文件：也记下 pickcode / 所在目录，供已存台账与自动保种使用（设计 §4.2 第 4 条）
                item["pickcode"], item["parent_id"] = same[0][2], dir_id
                self._mark(item, idx, "skipped", "目标目录已有同名且内容相同的文件", same[0][3])
                return False
            status, message, file_id = await self.upload(item, dir_id, name)
            if status == "success":
                item["parent_id"] = dir_id
            self._mark(item, idx, status, message, file_id)
            if status == "success":
                listing.setdefault(name, []).append((False, item["sha1"], item.get("pickcode", ""), file_id))
            return True
        except _AuthExpired:
            self.auth_failed = True
            self._mark(item, idx, "auth_expired", "目标 115 网盘登录已失效")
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
