"""连载事件总线与单资源自动追更（设计 §4.2 第 6 条）。

发布方（源侧自动同步）：
- 仅当宿主声明 "events" 能力且 context.events 可用时订阅 after_upload / after_transfer；不改 manifest 权限表
  （插件已有 drive.upload），不加 drive.sync，不写 context.hooks 兜底。旧宿主 supported=False，只能手动同步。
- 事件带路径与（新宿主透传的）结果元数据（result_file_id / result_parent_id / result_content_hash /
  result_download_id），触发后分三级执行：
  1) 定点 0 请求增量合入：命中被监听目录且事件带齐 size / sha1 / pickcode / file_id / parent_id，
     且目标目录 ID 已缓存（或经一次 get_ancestors 校验归属源目录）→ 直接增量合并清单并发布，0 次 list_files；
  2) 单层目录定点 list：事件缺结果字段（旧宿主或 115 补查留空）或遇到同路径不同内容 → 只校验并 list_files
     变动的那一层目录，绝不递归扫兄弟目录；
  3) 全量扫描兜底：手动「同步更新」、队列丢事件（dropped 增大）、单文件监听、目录被删/改名/校验不通过、
     或本机保种映射版本不一致 → 执行一次全量 scan_selection 并直接复用扫描结果发布（不重复扫两遍）。
- 2.12：监听索引按「实际选中的每一项」建立 watch_paths = 上级目录路径 + 选中项名称（附 id / root）：
  目录按前缀匹配，文件按完整路径（及其非根上级目录）匹配，绝不产生空前缀（选根目录下的连载文件夹不会让
  任意上传都触发扫描）。非根上级目录必须拿到完整的祖先路径链（drive_115_base 异常时返回 [] → 报错，不开启监听）。
  cached_path 仍记录发布时 parent_id 的路径（兼容旧记录与界面展示）。
- 源目录是否还在按选中项 ID 判断（115 对失效 cid 可能回落到根目录列表，按路径 / 列表非空判断会误扫根盘）；
  找不到 → source_missing = true，停止自动扫描。
- 首个命中事件后防抖 DEBOUNCE_SECONDS 合批；扫描进行中又收到事件 → 保留新事件批并记待重扫标记（dirty），
  本轮结束后按防抖 / 最小间隔自动补扫，不丢事件。单帖锁内统一执行 MIN_SCAN_INTERVAL、失败时间记录与超限停用：
  任何一次扫描 / 发布触发 100000 文件、2 MiB 清单等上限 → 永久设置 sync_error 并写告警（手动同步时清除）。
- 事件总线队列满丢事件（dropped 增大）时，把全部可自动同步的连载排一次全量扫描。

接收方（单资源自动追更）：
- 帖子出现新 revision 且已存台账 auto_follow=True → 只取 saved_sha1s 之外的新文件入队（只增不删），
  目标沿用台账里的目录；同一 (gid, pid) 只保留一条追更任务（覆盖上一条已结束的）。
- 2.13：上一轮追更任务 queued / running 期间又来新版本 → 持久化 pending_revision；任务结束（task_listeners）
  或本轮追更结束时，若 pending_revision 高于刚处理的版本立即再追一次。追更任务带 auto_follow=True，
  计入接收服务独立的历史池，不挤占手动接收的 30 条历史。
  没有新文件时只把台账的 saved_revision 推进到新版本。

由 rapid_groups.GroupService 持有（svc），本模块不反向导入 rapid_groups。
"""

import asyncio
import inspect
import time
from typing import Any, Dict, Iterable, List, Optional, Set, Tuple

import rapid_crypto as rc
from rapid_common import (
    DEFAULT_POLL_INTERVAL, HOST_FLAT_MAX_ITEMS, HostTooOld, POLL_INTERVALS, UserError, build_watch_entry,
    chain_items as _chain_items, file_pickcode, file_sha1, host_method, is_auth_error,
    is_list_limit_error, is_rate_limit_error, list_flat_with_ancestors, list_with_ancestors,
    optional_host_method, validate_poll_interval,
)

SERIES = "series"
EVENTS = ("after_upload", "after_transfer")
DEBOUNCE_SECONDS = 45
MIN_SCAN_INTERVAL = 600
RETRY_BACKOFFS = (60, 300, 900, 1800)  # 决策 3-A：临时失败有限退避重试（最多 4 次，仍失败写告警停手）
POLL_TICK_SECONDS = 60                 # 定时平铺同步调度巡检间隔（秒）
POLL_STAGGER_SECONDS = 3.0             # 同网盘连续定时同步之间的错峰间隔（秒）
POLL_RETRY_BACKOFFS = (300, 900, 1800) # 定时同步临时失败退避（耗尽后告警并顺延至下一个完整周期）
POLL_MULTI_PAGE_THRESHOLD = 1000       # 115 单页上限：达到该条数视为可能跨多页，删除需二次复核防偏移漂移
MAX_POLL_VERIFY_DIRS = 50              # 定时平铺发现变更时顺手复核祖先链的变动子目录上限
MAX_POLL_MISSING_DIRS = 20             # 多页平铺检测到文件减少时，单层复核目录数超过此值则回退全扫
MAX_BATCH_ENTRIES = 500                # 单批容量上限，超出自动坍缩为全量扫描
INDEX_TTL = 60                 # 连载索引缓存（秒）；发布 / 开关变化时主动失效
MAX_ALERTS = 50
ACTIVE = ("queued", "running")
MAX_FOLLOW_ROUNDS = 3          # 一次追更调用里因 pending_revision 连续补追的最多轮数
TEMP_STATUSES = (401, 429, 500, 502, 503, 504)
LIMIT_MARKERS = ("上限", "超过", "最多")
EMPTY_CHAIN = "无法读取连载源目录的路径（网盘返回了空路径链），为避免误扫整个根目录，自动同步未开启"

Key = Tuple[str, str]
# (gid, pid, drive_id, watch_path, is_dir, watch_id, root, source_epoch, dup_roots)
Watch = Tuple[str, str, int, str, bool, str, str, int, bool]
DirTarget = Tuple[str, str, Optional[str]]      # (watch_id, root, hint_parent_id)


def _source_epoch(local: Any) -> int:
    val = local.get("source_epoch") if isinstance(local, dict) else None
    return val if rc.is_int(val) and val > 0 else 0


def _source_sig(local: Any) -> Tuple[Any, ...]:
    """发布源身份签名（epoch + drive + parent + selection 坐标），用于并发异步返回前的一致性校验（P0-2 / P1-3）。"""
    if not isinstance(local, dict):
        return ()
    default = str(local.get("parent_id") or "0")
    sel = tuple(
        (str(i.get("id") or ""), str(i.get("parent_id") or default))
        for i in (local.get("selection") or [])
        if isinstance(i, dict) and i.get("id")
    )
    return (_source_epoch(local), local.get("drive_id"), default, sel)


def _selection_parents(local: Any) -> Dict[str, str]:
    """当前 selection 中每个选中项 ID 对应的权威父目录 ID（P0-1 / P0-2）。"""
    if not isinstance(local, dict):
        return {}
    default = str(local.get("parent_id") or "0")
    out: Dict[str, str] = {}
    for entry in local.get("selection") or []:
        if isinstance(entry, dict) and entry.get("id"):
            out[str(entry["id"])] = str(entry.get("parent_id") or default)
    return out


def _has_duplicate_roots(local: Any) -> bool:
    """P1-6：多选不同父目录的同名目录（如 /A/Show + /B/Show）→ 禁用定点替换，回退全扫。"""
    seen: Dict[str, str] = {}
    for w in (local.get("watch_paths") if isinstance(local, dict) else None) or []:
        if not isinstance(w, dict) or not w.get("dir"):
            continue
        root = _norm(w.get("root"))
        wid = str(w.get("id") or "").strip()
        if not root or not wid:
            continue
        prev = seen.get(root)
        if prev is not None and prev != wid:
            return True
        seen[root] = wid
    return False


def _needs_prepare(local: Any) -> bool:
    """P2-4 / 五轮 P1-3：缺 watch_paths、旧版目录监听项缺 id / root、或存在未完成的 watch_dirty 时重建监听。"""
    if not isinstance(local, dict) or not local.get("selection"):
        return False
    if local.get("watch_dirty") or "watch_paths" not in local:
        return True
    return any(
        isinstance(w, dict) and w.get("dir") and not (w.get("id") and w.get("root"))
        for w in local.get("watch_paths") or []
    )


class _Batch:
    """单帖防抖窗口内累积的事件批：绑定 source_epoch，检测同批重名冲突并限制容量。"""

    __slots__ = ("source_epoch", "full", "files", "dirs", "live_replay", "verify_dirs")

    def __init__(self, source_epoch: int = 0) -> None:
        self.source_epoch = source_epoch
        self.full = False
        self.files: Dict[str, Dict[str, Any]] = {}
        self.dirs: Dict[str, DirTarget] = {}
        self.live_replay = False               # 六轮 P1-3：是否来自无缺口过渡态的实时重放
        self.verify_dirs = False               # P0-1：手动扫描异常恢复的批次必须重新校验目录归属，不得信任旧 dir_ids

    def mark_full(self) -> None:
        self.full = True
        self.live_replay = False
        self.verify_dirs = False
        self.files.clear()
        self.dirs.clear()

    def demote_files_to_dirs(self) -> None:
        """P0-R2-1 / P0-R2-2：跨越扫描中断或首次发布窗口的事件批失去文件级时序可信度，
        将其中所有 Tier 1 直合文件降级为 Tier 2 目录核验（归属链校验 + 单层实时列举）。"""
        if self.full:
            return
        self.verify_dirs = True
        for ev in list(self.files.values()):
            self.add_dir(ev["dir"], (ev["watch_id"], ev["root"], ev["parent_id"] or None))
            if self.full:
                return

    def _check_cap(self) -> None:
        if len(self.files) + len(self.dirs) > MAX_BATCH_ENTRIES:
            self.mark_full()

    def add_dir(self, mdir: str, target: DirTarget) -> None:
        if self.full:
            return
        # P2-2：先检查该目录下已有完整事件是否与待加入目录存在 watch_id / root / parent_id 冲突，再清理
        hint = target[2]
        for mpath, ev in list(self.files.items()):
            if ev["dir"] != mdir:
                continue
            if (ev["watch_id"] != target[0] or ev["root"] != target[1]
                    or (hint and ev["parent_id"] and ev["parent_id"] != hint)):
                self.mark_full()
                return
            hint = hint or (ev["parent_id"] or None)
            self.files.pop(mpath, None)
        target = (target[0], target[1], hint)
        prev = self.dirs.get(mdir)
        if prev is not None:
            # 同批内同一目录出现不同 watch_id / parent_id → 目录身份冲突，直接回退全扫
            if prev[0] != target[0] or prev[1] != target[1] or (
                    prev[2] and target[2] and prev[2] != target[2]):
                self.mark_full()
                return
            merged_hint = prev[2] or target[2]
            self.dirs[mdir] = (prev[0], prev[1], merged_hint)
        else:
            self.dirs[mdir] = target
        self._check_cap()

    def add_file(self, ev: Dict[str, Any]) -> None:
        """P1-4：同批内出现同路径不同文件（115 允许重名）或同目录不同 cid 时降级 / 回退全扫。"""
        if self.full:
            return
        mdir = ev["dir"]
        if mdir in self.dirs:
            self.add_dir(mdir, (ev["watch_id"], ev["root"], ev["parent_id"] or None))
            return
        for existing in self.files.values():
            if existing["dir"] == mdir and (
                    existing["parent_id"] != ev["parent_id"] or existing["watch_id"] != ev["watch_id"]):
                self.mark_full()
                return
        mpath = ev["path"]
        prev = self.files.get(mpath)
        if prev is not None:
            sig_prev = (prev["file_id"], prev["sha1"], prev["size"], prev["parent_id"], prev["watch_id"])
            sig_new = (ev["file_id"], ev["sha1"], ev["size"], ev["parent_id"], ev["watch_id"])
            if sig_prev != sig_new:
                self.files.pop(mpath, None)
                hint = ev["parent_id"] if prev["parent_id"] == ev["parent_id"] else None
                if prev["watch_id"] != ev["watch_id"] or prev["parent_id"] != ev["parent_id"]:
                    self.mark_full()
                    return
                self.add_dir(mdir, (ev["watch_id"], ev["root"], hint))
                return
        self.files[mpath] = ev
        self._check_cap()

    def merge(self, other: "_Batch") -> None:
        """合并同代次批次（保留重名冲突检测与容量上限）；不同 source_epoch 时保留更新的代次。"""
        if other.source_epoch > self.source_epoch:
            self.source_epoch = other.source_epoch
            self.full = other.full
            self.live_replay = other.live_replay
            self.verify_dirs = other.verify_dirs
            self.files = dict(other.files)
            self.dirs = dict(other.dirs)
            return
        if other.source_epoch < self.source_epoch:
            return
        if other.full or self.full:
            self.mark_full()
            return
        self.live_replay = self.live_replay and other.live_replay
        self.verify_dirs = self.verify_dirs or other.verify_dirs
        for mdir, target in other.dirs.items():
            self.add_dir(mdir, target)
        for ev in other.files.values():
            self.add_file(ev)


def _norm(path: Any) -> str:
    if not isinstance(path, str):
        return ""
    return "/".join(p for p in path.replace("\\", "/").split("/") if p)


def _under(path: str, prefix: str) -> bool:
    return not prefix or path == prefix or path.startswith(prefix + "/")


def _hit(path: str, watch: str, is_dir: bool) -> bool:
    """事件路径是否命中一条监听路径（watch 永不为空）。"""
    if not path or not watch:
        return False
    if path == watch or (is_dir and path.startswith(watch + "/")):
        return True
    if not is_dir:
        parent = watch.rpartition("/")[0]
        return bool(parent) and path == parent        # 宿主只给上级目录路径时：仅限非根上级目录
    return False


def _parse_event(name: Any, data: Dict[str, Any]) -> Optional[Dict[str, Any]]:
    """解析宿主 after_upload / after_transfer 事件。返回 None 表示缺少关键路径或网盘 ID。

    P2-3：保留合法文件名的前后空格（不做 strip），区分缺失 target_path 与显式根目录 '/'。"""
    if name == "after_upload":
        drive_id = data.get("drive_config_id")
        file_path = _norm(data.get("remote_path"))
        dir_path, _, fname = file_path.rpartition("/")
        has_file = bool(file_path and fname)
    elif name == "after_transfer":
        drive_id = data.get("target_drive_id")
        raw_target_val = data.get("target_path")
        if not isinstance(raw_target_val, str) or not raw_target_val.strip():
            return None                                # 缺失 target_path 不得当成根目录 '/'
        raw_target = _norm(raw_target_val)
        raw_name = data.get("filename")
        if (isinstance(raw_name, str) and bool(raw_name)
                and "/" not in raw_name and "\\" not in raw_name
                and raw_name not in (".", "..")):
            fname = raw_name                           # 保留原始文件名（含合法空格）
            dir_path = raw_target
            file_path = f"{raw_target}/{fname}" if raw_target else fname
            has_file = True
        else:
            fname = ""
            dir_path = raw_target
            file_path = raw_target
            has_file = False
    else:
        return None
    if not rc.is_int(drive_id) or not file_path:
        return None
    raw_size = data.get("file_size")
    size = raw_size if rc.is_int(raw_size) and raw_size >= 0 else None
    raw_hash = data.get("result_content_hash")
    sha1 = raw_hash.strip().lower() if isinstance(raw_hash, str) else ""
    if not rc.is_sha1_lower(sha1):
        sha1 = ""
    raw_fid = data.get("result_file_id")
    file_id = "" if raw_fid in (None, "", 0, "0") or isinstance(raw_fid, bool) else str(raw_fid).strip()
    if file_id == "0":
        file_id = ""
    raw_pid = data.get("result_parent_id")
    parent_id = "" if raw_pid is None or isinstance(raw_pid, bool) else str(raw_pid).strip()
    raw_pc = data.get("result_download_id")
    pickcode = "" if raw_pc in (None, "", 0, "0") or isinstance(raw_pc, bool) else str(raw_pc).strip()
    if pickcode == "0":
        pickcode = ""
    return {
        "drive_id": drive_id, "file_path": file_path, "dir_path": dir_path, "filename": fname,
        "has_file": has_file, "size": size, "sha1": sha1, "pickcode": pickcode,
        "file_id": file_id, "parent_id": parent_id,
    }


def _watch_entries(local: Any) -> List[Tuple[str, bool, str, str]]:
    raw = local.get("watch_paths") if isinstance(local, dict) else None
    out: List[Tuple[str, bool, str, str]] = []
    for w in raw if isinstance(raw, list) else []:
        if isinstance(w, dict) and isinstance(w.get("path"), str) and _norm(w["path"]):
            raw_root = w.get("root")
            if isinstance(raw_root, str) and raw_root and rc.segment_error(raw_root):
                continue                       # P1-5：拦截历史或异常写入的非法根目录名
            out.append((_norm(w["path"]), bool(w.get("dir")),
                        str(w.get("id") or "").strip(), raw_root if isinstance(raw_root, str) else ""))
    if not out and isinstance(local, dict) and "watch_paths" not in local:
        legacy = _norm(local.get("cached_path"))       # 旧记录：只有非空的上级目录路径才可监听
        if legacy:
            out.append((legacy, True, "", ""))
    return out


def _watch_paths(local: Any) -> List[Tuple[str, bool]]:
    return [(path, is_dir) for path, is_dir, _, _ in _watch_entries(local)]


def _watchable(local: Any) -> bool:
    return (isinstance(local, dict) and bool(local.get("is_series")) and bool(local.get("auto_sync"))
            and not local.get("source_missing") and not local.get("sync_error")
            and rc.is_int(local.get("drive_id")) and bool(_watch_paths(local)))


def _poll_interval(local: Any) -> int:
    val = local.get("poll_interval") if isinstance(local, dict) else None
    return val if (not isinstance(val, bool) and isinstance(val, int) and val in POLL_INTERVALS) else 0


def _pollable(local: Any) -> bool:
    return (isinstance(local, dict) and bool(local.get("is_series")) and _poll_interval(local) > 0
            and not local.get("source_missing") and not local.get("sync_error")
            and rc.is_int(local.get("drive_id")) and bool(local.get("selection")))


def _content(entries: Iterable[Dict[str, Any]]) -> Set[Tuple[str, int, str]]:
    return {(e["path"], e["size"], e["sha1"]) for e in entries}


def _is_limit(exc: UserError) -> bool:
    if getattr(exc, "status", 0) == 413 or getattr(exc, "code", "") == "too_large":
        return True
    text = str(exc)
    return any(m in text for m in LIMIT_MARKERS)


def _int(value: Any) -> int:
    return value if rc.is_int(value) and value > 0 else 0


def _empty_dirs_after(existing_empty: Iterable[str], files: Iterable[Dict[str, Any]]) -> List[str]:
    """根据更新后的文件集合清理不再为空的空目录，保留仍为空的叶子目录。"""
    implied: Set[str] = set()
    file_paths: Set[str] = set()
    for f in files:
        path = f["path"]
        file_paths.add(path)
        segs = path.split("/")
        for i in range(1, len(segs)):
            implied.add("/".join(segs[:i]))
    candidates = list(dict.fromkeys(
        d for d in existing_empty if isinstance(d, str) and d and d not in implied and d not in file_paths
    ))
    ancestors: Set[str] = set()
    for d in candidates:
        segs = d.split("/")
        for i in range(1, len(segs)):
            ancestors.add("/".join(segs[:i]))
    return sorted(d for d in candidates if d not in ancestors)


class SyncManager:
    def __init__(self, svc: Any):
        self.svc = svc
        self.log = svc.log
        self.supported = False
        self.poll_supported = False
        self.closed = False
        self._unsub: List[Any] = []
        self._index: Optional[List[Watch]] = None
        self._cid_index: Optional[Dict[Tuple[int, str], List[Tuple[str, str, int]]]] = None
        self._index_at = 0.0
        self._dropped = 0
        self._pending: Dict[Key, asyncio.Task] = {}
        self._locks: Dict[Key, asyncio.Lock] = {}
        self._batches: Dict[Key, _Batch] = {}   # 防抖窗口内累积的事件批（定点增量用）
        self._retries: Dict[Key, int] = {}      # P1-1：连续临时失败计数
        self._retry_due: Dict[Key, float] = {}  # P1-1：下一次退避重试到期时间戳
        self._poll_task: Optional[asyncio.Task] = None
        self._drive_poll_locks: Dict[int, asyncio.Lock] = {}   # 锁序最外层：同网盘定时同步严格串行
        self._poll_failures: Dict[Key, int] = {}
        self._poll_retry_due: Dict[Key, float] = {}
        self._poll_meta_cache: Dict[Key, Tuple[int, int, Dict[str, Any]]] = {}  # A3-2：按 (mtime_ns, size) 缓存调度小摘要
        self._scanning: Set[Key] = set()        # 2.12：正在扫描的帖子
        self._dirty: Set[Key] = set()           # 2.12：扫描期间收到新事件，结束后需要补扫
        self._prepare_gen: Dict[Key, int] = {}  # P2-1：监听刷新代次，防同源根改名时旧 prepare 覆盖新监听
        self._prepare_applied_gen: Dict[Key, int] = {}  # 六轮 P1-2：记录实际完成落盘的 prepare 代次
        self._config_gen: Dict[Key, int] = {}  # P1-R2-2：单帖开关配置代次，防止并发开启覆盖后到的关闭
        self._refresh_seq = 0
        # 四轮 P1-2 / P1-3：按 token 隔离的过渡态事件缓冲，支持嵌套（换源与同源根改名统一保护）
        self._refreshing: Dict[Key, Dict[int, Dict[str, Any]]] = {}
        self._publish_buf_seq = 0
        # P1-6：首次发布扫描/发帖期间的过渡态事件缓冲（正常无事件时 0 额外请求）
        self._publish_buffers: Dict[int, Dict[str, Any]] = {}
        self._watch_retry_tasks: Dict[Key, asyncio.Task] = {}
        self._following: Set[Key] = set()
        self._bg: Set[asyncio.Task] = set()
        listeners = getattr(svc, "task_listeners", None)
        if isinstance(listeners, list):
            listeners.append(self._on_task_done)   # 2.13：追更任务结束后复检 pending_revision

    # ── 生命周期（start 必须在事件循环里调用：宿主要求首次 subscribe 在 on_load 内） ──

    def start(self) -> None:
        ctx = self.svc.ctx
        caps = getattr(ctx, "capabilities", None) or ()
        self.poll_supported = "drive.list_files_flat" in caps
        events = getattr(ctx, "events", None) if "events" in caps else None
        if events is None:
            if not self.poll_supported:
                self.log.info("[RapidUpload] 宿主没有事件总线：连载只能手动「同步更新」（升级 DriveCat 后可自动同步）")
            else:
                self.log.info("[RapidUpload] 宿主没有事件总线：仅支持定时平铺同步与手动「同步更新」")
        else:
            for name in EVENTS:
                try:
                    self._unsub.append(events.subscribe(name, self._on_event))
                except Exception as exc:  # noqa: BLE001 - 订阅失败只降级
                    self.log.warning(f"[RapidUpload] 订阅 {name} 失败，连载实时同步不可用: {exc}")
            self.supported = bool(self._unsub)
            if self.supported:
                self._background(self._prepare_missing())
        if self.poll_supported and not self.closed:
            try:
                self._poll_task = asyncio.get_running_loop().create_task(self._poll_loop())
            except RuntimeError:
                pass

    async def close(self) -> None:
        self.closed = True
        for unsubscribe in self._unsub:
            try:
                unsubscribe()
            except Exception:  # noqa: BLE001
                pass
        self._unsub.clear()
        tasks = list(self._pending.values()) + list(self._watch_retry_tasks.values()) + list(self._bg)
        if self._poll_task is not None:
            tasks.append(self._poll_task)
            self._poll_task = None
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
        self._pending.clear()
        self._watch_retry_tasks.clear()
        self._batches.clear()
        self._retries.clear()
        self._retry_due.clear()
        self._poll_failures.clear()
        self._poll_retry_due.clear()
        self._drive_poll_locks.clear()
        self._prepare_gen.clear()
        self._prepare_applied_gen.clear()
        self._config_gen.clear()
        self._refreshing.clear()
        self._publish_buffers.clear()
        self._cid_index = None
        self._bg.clear()
        self._dirty.clear()

    def _background(self, coro: Any) -> None:
        if self.closed:
            coro.close()
            return
        task = asyncio.get_running_loop().create_task(self._guarded(coro))
        self._bg.add(task)
        task.add_done_callback(self._bg.discard)

    async def _guarded(self, coro: Any) -> None:
        try:
            await coro
        except asyncio.CancelledError:
            raise
        except UserError as exc:
            self.log.info(f"[RapidUpload] 连载同步未完成: {exc}")
        except Exception as exc:  # noqa: BLE001
            self.log.warning(f"[RapidUpload] 连载同步异常: {type(exc).__name__}: {exc}")

    def purge_group(self, gid: str) -> int:
        """2.6：群身份变化 / 清除时：取消该群的待扫描调度，清掉连载发布记录与运行状态。返回清除的帖子数。"""
        for key in [k for k in self._pending if k[0] == gid]:
            task = self._pending.pop(key)
            task.cancel()
        for key in [k for k in self._watch_retry_tasks if k[0] == gid]:
            task = self._watch_retry_tasks.pop(key)
            task.cancel()
        for store in (self._dirty, self._scanning, self._following):
            for key in [k for k in store if k[0] == gid]:
                store.discard(key)
        for key in [k for k in self._batches if k[0] == gid]:
            self._batches.pop(key, None)
        for store in (self._retries, self._retry_due, self._poll_failures, self._poll_retry_due,
                      self._prepare_gen, self._prepare_applied_gen, self._config_gen, self._refreshing):
            for key in [k for k in store if k[0] == gid]:
                store.pop(key, None)
        for key in [k for k, lock in self._locks.items() if k[0] == gid and not lock.locked()]:
            self._locks.pop(key, None)
        pids = self.svc.gstore.list_post_files(gid, SERIES)
        for pid in pids:
            self.svc.gstore.delete_post_file(gid, SERIES, pid)
        self.invalidate()
        return len(pids)

    # ── 本地发布记录 ──

    def _load(self, gid: str, pid: str) -> Optional[Dict[str, Any]]:
        local = self.svc.gstore.load_post_file(gid, SERIES, pid)
        return local if isinstance(local, dict) and rc.is_int(local.get("next_item_id")) else None

    def _save(self, gid: str, pid: str, local: Dict[str, Any]) -> None:
        self.svc.gstore.save_post_file(gid, SERIES, pid, local)
        self.invalidate()

    def invalidate(self) -> None:
        self._index = None
        self._cid_index = None

    def invalidate_post(self, gid: str, pid: str) -> None:
        """P0-2 / P2-1：换源时立刻作废该帖的待执行防抖任务、旧事件批、重试状态、旧监听重试与在途旧 prepare。"""
        key = (gid, pid)
        self._prepare_gen[key] = self._prepare_gen.get(key, 0) + 1
        self._config_gen[key] = self._config_gen.get(key, 0) + 1
        task = self._pending.pop(key, None)
        if task is not None and not task.done():
            task.cancel()
        wtask = self._watch_retry_tasks.pop(key, None)
        if wtask is not None and not wtask.done():
            wtask.cancel()
        self._batches.pop(key, None)
        self._retries.pop(key, None)
        self._retry_due.pop(key, None)
        self._poll_failures.pop(key, None)
        self._poll_retry_due.pop(key, None)
        self._dirty.discard(key)
        self.invalidate()

    def prune_watch_ids(self, gid: str, pid: str, removed_ids: Set[str]) -> None:
        """P0-1：多选目录部分移出后，清理待执行 Hook 批中已移出监听根的事件并取消空防抖调度。"""
        if not removed_ids:
            return
        key = (gid, pid)
        batch = self._batches.get(key)
        if batch is not None and not batch.full:
            for mpath, ev in list(batch.files.items()):
                if ev.get("watch_id") in removed_ids:
                    batch.files.pop(mpath, None)
            for mdir, target in list(batch.dirs.items()):
                if target[0] in removed_ids:
                    batch.dirs.pop(mdir, None)
            if not batch.files and not batch.dirs:
                self._batches.pop(key, None)
                self._dirty.discard(key)
                task = self._pending.get(key)
                if task is not None and not task.done() and task is not asyncio.current_task():
                    self._pending.pop(key, None)
                    task.cancel()
        self.invalidate()

    def _prune_inactive_watches(self, gid: str, pid: str, fresh: Dict[str, Any],
                                active_root_ids: Set[str]) -> bool:
        """无文件变化但多选中的某个根已确认移出时，同步收敛 watch_paths 与待处理批次。"""
        cur_watches = fresh.get("watch_paths")
        if not active_root_ids or not isinstance(cur_watches, list):
            return False
        pruned: Set[str] = set()
        kept: List[Dict[str, Any]] = []
        for w in cur_watches:
            if isinstance(w, dict) and w.get("id"):
                wid = str(w["id"])
                if wid not in active_root_ids:
                    pruned.add(wid)
                    continue
            kept.append(w)
        if not pruned:
            return False
        fresh["watch_paths"] = kept
        self.prune_watch_ids(gid, pid, pruned)
        return True

    def _prune_stale_scope_before_publish(
        self, gid: str, pid: str, base_sig: Tuple[Any, ...],
        active_root_ids: Set[str], active_dir_ids: Optional[Dict[str, str]],
        *, extra_batch: Optional[_Batch] = None,
    ) -> None:
        """P0-R2-1 / P0-R3-1：已确认部分根或内部子目录移出发布范围时，在提交发布（或空清单报错）前即收敛
        watch_paths / dir_ids、待执行批以及本轮已出队的暂存批，避免 502 / 空清单恢复旧 Hook 时越界回灌。"""
        fresh = self._fresh_if_same_source(gid, pid, base_sig)
        if fresh is None:
            return
        changed = False
        removed_watch_ids: Set[str] = set()
        cur_watches = fresh.get("watch_paths")
        if active_root_ids and isinstance(cur_watches, list):
            kept: List[Dict[str, Any]] = []
            for w in cur_watches:
                if isinstance(w, dict) and w.get("id"):
                    wid = str(w["id"])
                    if wid not in active_root_ids:
                        removed_watch_ids.add(wid)
                        continue
                kept.append(w)
            if removed_watch_ids:
                fresh["watch_paths"] = kept
                changed = True
        old_dirs = fresh.get("dir_ids")
        dropped_dir_paths: Set[str] = set()
        dropped_dir_cids: Set[str] = set()
        if active_dir_ids is not None and isinstance(old_dirs, dict):
            kept_dirs: Dict[str, str] = {}
            for rel, did in old_dirs.items():
                if not isinstance(rel, str) or not rel or did in (None, ""):
                    continue
                s_did = str(did)
                if active_dir_ids.get(rel) == s_did:
                    kept_dirs[rel] = s_did
                else:
                    dropped_dir_paths.add(rel)
                    dropped_dir_cids.add(s_did)
            if dropped_dir_paths:
                fresh["dir_ids"] = kept_dirs
                changed = True
        if changed:
            self._save(gid, pid, fresh)
        if removed_watch_ids:
            self.prune_watch_ids(gid, pid, removed_watch_ids)
        targets: List[_Batch] = []
        live_batch = self._batches.get((gid, pid))
        if live_batch is not None:
            targets.append(live_batch)
        if extra_batch is not None and extra_batch is not live_batch:
            targets.append(extra_batch)
        for batch in targets:
            if batch.full:
                continue
            if removed_watch_ids:
                for mpath, ev in list(batch.files.items()):
                    if ev.get("watch_id") in removed_watch_ids:
                        batch.files.pop(mpath, None)
                for mdir, target in list(batch.dirs.items()):
                    if target[0] in removed_watch_ids:
                        batch.dirs.pop(mdir, None)
            if dropped_dir_paths or dropped_dir_cids:
                stale_files = [
                    mpath for mpath, ev in batch.files.items()
                    if ev.get("dir") in dropped_dir_paths or ev.get("parent_id") in dropped_dir_cids
                ]
                for mpath in stale_files:
                    ev = batch.files.pop(mpath, None)
                    if ev is not None:
                        batch.add_dir(ev["dir"], (ev["watch_id"], ev["root"], ev["parent_id"]))

    def on_publish_prepare_failed(self, gid: str, pid: str, exc: UserError) -> None:
        """P1-4：首次发布后 prepare() 临时失败时持久化监听恢复状态并排退避重试。"""
        if getattr(exc, "status", 0) in TEMP_STATUSES:
            local = self._load(gid, pid)
            if local is not None and local.get("is_series") and local.get("auto_sync"):
                local["watch_dirty"] = True
                local["needs_resync"] = True
                self._save(gid, pid, local)
                self.schedule_watch_retry(gid, pid)
        self._alert(gid, pid, str(exc))

    def begin_source_refresh(self, gid: str, pid: str, *, drive_id: int) -> int:
        """四轮 P1-2 / P1-3：扫描/提交/刷新监听全窗口内的过渡态事件缓冲，返回唯一 token。"""
        key = (gid, pid)
        self._refresh_seq += 1
        token = self._refresh_seq
        self._refreshing.setdefault(key, {})[token] = {
            "drive_id": drive_id, "events": [], "needs_full": False,
        }
        return token

    @staticmethod
    def source_sig(local: Any) -> Tuple[Any, ...]:
        return _source_sig(local)

    def end_source_refresh(self, gid: str, pid: str, token: int, *,
                           replay: bool, clear_resync: bool = False,
                           expected_sig: Optional[Tuple[Any, ...]] = None) -> None:
        """结束过渡态缓冲；成功刷新监听且源签名仍匹配时重放缓冲事件，绝不跨源重放或误清补偿标记（六轮 P1-2）。"""
        key = (gid, pid)
        scopes = self._refreshing.get(key)
        scope = scopes.pop(token, None) if scopes is not None else None
        if scopes is not None and not scopes:
            self._refreshing.pop(key, None)
        if scope is None or not replay or self.closed:
            return
        fresh = self._load(gid, pid)
        if fresh is None or not _watchable(fresh):
            return
        if expected_sig is not None and _source_sig(fresh) != expected_sig:
            return                             # 六轮 P1-2：源已变化，旧 token 绝不重放或清除新源 needs_resync
        if self.svc.groups.get(gid, {}).get("status") != "active":
            return
        epoch = _source_epoch(fresh)
        dup_roots = _has_duplicate_roots(fresh)
        sel_ids = set(_selection_parents(fresh))
        watches = [
            (wpath, is_dir, wid, root)
            for wpath, is_dir, wid, root in _watch_entries(fresh)
            if not (wid and sel_ids and wid not in sel_ids)
        ]
        matched = False
        had_batch = key in self._batches
        for ev in scope["events"]:
            if ev["drive_id"] != fresh["drive_id"]:
                continue
            for wpath, is_dir, wid, root in watches:
                if _hit(ev["file_path"], wpath, is_dir):
                    self._record_hit(key, ev, wpath, is_dir, wid, root, epoch, dup_roots)
                    matched = True
        if scope["needs_full"]:
            self._batch_for(key, epoch).mark_full()
            matched = True
        if matched:
            if not scope["needs_full"]:
                # P0-R3-1：换源/监听刷新窗口内缓冲的事件跨越了扫描时间线，必须降级至 Tier 2 实时核验目录当前内容
                self._demote_pending_batch(key, epoch)
            # 六轮 P1-3：无缺口过渡态缓冲命中的实时重放标记 live_replay，在 Tier 2 核验成功后清除 needs_resync；
            # 若后续该批重试耗尽，新事件不带 live_replay，将按 needs_resync 强制补全扫
            if not scope["needs_full"] and not had_batch and key in self._batches and not self._batches[key].full:
                self._batches[key].live_replay = True
            self._schedule(key)
        elif clear_resync and not fresh.get("watch_dirty") and fresh.pop("needs_resync", None) is not None:
            self._save(gid, pid, fresh)

    def begin_publish_buffer(self, drive_id: int) -> int:
        """P1-6：首次发布扫描→加密→Relay 创建帖子期间开启过渡态事件缓冲，返回唯一 token。"""
        self._publish_buf_seq += 1
        token = self._publish_buf_seq
        self._publish_buffers[token] = {
            "drive_id": drive_id, "events": [], "needs_full": False,
        }
        return token

    async def _recover_publish_watch(self, gid: str, pid: str, base_sig: Tuple[Any, ...]) -> None:
        if self.closed:
            return
        cur = self._fresh_if_same_source(gid, pid, base_sig)
        if cur is None or not cur.get("auto_sync") or not _needs_prepare(cur):
            return
        ok = await self.refresh_watch(gid, pid, clear_resync=True)
        if not ok and not self.closed:
            cur2 = self._fresh_if_same_source(gid, pid, base_sig)
            if cur2 is not None and cur2.get("auto_sync") and _needs_prepare(cur2):
                self.schedule_watch_retry(gid, pid)

    def _demote_pending_batch(self, key: Key, expected_epoch: Optional[int] = None) -> None:
        """P0-R2-1 / P0-R2-2：将待执行的同代次 Hook 批降级至至少 Tier 2 实时列举核验。"""
        live_batch = self._batches.get(key)
        if live_batch is None or live_batch.full:
            return
        if expected_epoch is not None and live_batch.source_epoch != expected_epoch:
            return
        live_batch.demote_files_to_dirs()

    def end_publish_buffer(
        self, token: int, *, gid: Optional[str] = None,
        pid: Optional[str] = None, commit: bool = False,
    ) -> None:
        """P1-6 / P0-R2-2 / P1-R2-4 / P2-R2-3：结束首次发布过渡缓冲。正常无相关事件且无丢事件时 0 额外请求；
        发布期间命中的事件因跨越扫描时间线，必须降级到 Tier 2 实时核实目录当前内容；
        覆盖跨父目录多选的全部有效上级路径，同时精确排除可证明无关的兄弟/松散文件事件。"""
        scope = self._publish_buffers.pop(token, None)
        if scope is None or not commit or not gid or not pid or self.closed:
            return
        if not scope["events"] and not scope["needs_full"]:
            return
        fresh = self._load(gid, pid)
        if fresh is None or not _watchable(fresh):
            return
        if self.svc.groups.get(gid, {}).get("status") != "active":
            return
        key = (gid, pid)
        epoch = _source_epoch(fresh)
        base_sig = _source_sig(fresh)
        dup_roots = _has_duplicate_roots(fresh)
        sel_ids = set(_selection_parents(fresh))
        watches = [
            (wpath, is_dir, wid, root)
            for wpath, is_dir, wid, root in _watch_entries(fresh)
            if not (wid and sel_ids and wid not in sel_ids)
        ]
        active_roots = {root for _, is_dir, _, root in watches if is_dir and root}
        known_cids: Set[str] = {wid for _, is_dir, wid, _ in watches if is_dir and wid}
        for rel, did in (fresh.get("dir_ids") or {}).items():
            if isinstance(rel, str) and rel and did not in (None, "") and rel.split("/", 1)[0] in active_roots:
                known_cids.add(str(did))
        # P1-R2-4：从全部有效 watch_paths 提取所有监听父目录路径，并记录是否含单文件监听与目录根 ID 完整性
        parent_meta: Dict[str, Tuple[bool, bool]] = {}
        for wpath, is_dir, wid, _ in watches:
            pp = wpath.rpartition("/")[0]
            has_f, all_id = parent_meta.get(pp, (False, True))
            if not is_dir:
                has_f = True
            elif not wid:
                all_id = False
            parent_meta[pp] = (has_f, all_id)
        cached_path = _norm(fresh.get("cached_path"))
        if cached_path and cached_path not in parent_meta:
            parent_meta[cached_path] = (False, False)

        def _could_be_renamed_watch(ev: Dict[str, Any]) -> bool:
            pid_ev = ev["parent_id"]
            if pid_ev and pid_ev != "0" and pid_ev in known_cids:
                return True
            fpath = ev["file_path"]
            dpath = ev["dir_path"]
            for pp, (has_file_watch, all_dirs_have_id) in parent_meta.items():
                if pp:
                    if fpath == pp:
                        if has_file_watch:
                            return True
                        continue
                    if not fpath.startswith(pp + "/"):
                        continue
                    rel_dir = "" if dpath == pp else (dpath[len(pp) + 1:] if dpath.startswith(pp + "/") else "")
                else:
                    rel_dir = dpath
                if not rel_dir:
                    if has_file_watch:
                        return True
                    continue
                if "/" not in rel_dir:
                    # P2-R2-3：一级子目录携带明确 parent_id 且不命中任何已知监听根 ID，可确定为无关兄弟目录
                    if pid_ev and all_dirs_have_id and pid_ev not in known_cids:
                        continue
                    return True
                return True
            return False

        matched = False
        needs_watch_refresh = bool(scope["needs_full"])
        for ev in scope["events"]:
            if ev["drive_id"] != fresh["drive_id"]:
                continue
            ev_matched = False
            for wpath, is_dir, wid, root in watches:
                if _hit(ev["file_path"], wpath, is_dir):
                    self._record_hit(key, ev, wpath, is_dir, wid, root, epoch, dup_roots)
                    ev_matched = True
                    matched = True
            if not ev_matched and _could_be_renamed_watch(ev):
                needs_watch_refresh = True
        if needs_watch_refresh:
            fresh["watch_dirty"] = True
            fresh["needs_resync"] = True
            self._save(gid, pid, fresh)
            self._background(self._recover_publish_watch(gid, pid, base_sig))
            return
        if matched:
            # P0-R2-2：禁止直接信任扫描窗口前的 Tier 1 文件事件，降级为 Tier 2 实时列举目录确认文件当前仍在
            self._demote_pending_batch(key, epoch)
            self._schedule(key)

    def _clear_resync(self, gid: str, pid: str, base_sig: Tuple[Any, ...]) -> None:
        """五轮 P1-3：补偿同步真正完成后清除磁盘 needs_resync（前提是监听已就绪且源未变更）。"""
        fresh = self._fresh_if_same_source(gid, pid, base_sig)
        if fresh is not None and not fresh.get("watch_dirty") and fresh.pop("needs_resync", None) is not None:
            self._save(gid, pid, fresh)

    def schedule_watch_retry(self, gid: str, pid: str) -> None:
        """四轮 P1-2 / 五轮 P1-3：监听待刷新或启动遇 502 时后台按退避恢复监听并触发补偿全扫。"""
        if self.closed:
            return
        key = (gid, pid)
        existing = self._watch_retry_tasks.get(key)
        if existing is not None and not existing.done():
            return
        local = self._load(gid, pid)
        if local is None or not local.get("is_series") or not _needs_prepare(local):
            return
        base_sig = _source_sig(local)
        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            return

        async def _retry_loop() -> None:
            for delay in RETRY_BACKOFFS:
                await asyncio.sleep(delay)
                if self.closed:
                    return
                cur = self._fresh_if_same_source(gid, pid, base_sig)
                if cur is None or not _needs_prepare(cur):
                    return
                if await self.refresh_watch(gid, pid, clear_resync=True):
                    return

        task = loop.create_task(self._guarded(_retry_loop()))
        self._watch_retry_tasks[key] = task
        task.add_done_callback(
            lambda t, k=key: self._watch_retry_tasks.pop(k, None) if self._watch_retry_tasks.get(k) is t else None
        )

    def _known_rev(self, gid: str, pid: str) -> int:
        if callable(getattr(self.svc, "known_revision", None)):
            val = self.svc.known_revision(gid, pid)
            if rc.is_int(val) and val > 0:
                return val
        return 0

    def set_seed_stopped(self, gid: str, pid: str, stopped: bool) -> None:
        """决策 2-A：持久化作者对本帖的「停止保种」意图，避免自动同步擅自重新开启保种。"""
        local = self._load(gid, pid)
        if local is None:
            return
        flag = bool(stopped)
        if bool(local.get("seed_stopped")) != flag:
            local["seed_stopped"] = flag
            self._save(gid, pid, local)

    def _fresh_if_same_source(self, gid: str, pid: str, base_sig: Tuple[Any, ...]) -> Optional[Dict[str, Any]]:
        """P1-3：异步扫描/请求完成后重新加载 local，确认未被删除且发布源（epoch / selection）未变更。"""
        fresh = self._load(gid, pid)
        if fresh is None or _source_sig(fresh) != base_sig:
            return None
        return fresh

    def _series(self) -> List[Watch]:
        now = time.monotonic()
        if self._index is None or self._cid_index is None or now - self._index_at > INDEX_TTL:
            index: List[Watch] = []
            cid_index: Dict[Tuple[int, str], List[Tuple[str, str, int]]] = {}
            for gid, rec in list(self.svc.groups.items()):
                if rec.get("status") != "active":
                    continue
                for pid in self.svc.gstore.list_post_files(gid, SERIES):
                    local = self._load(gid, pid)
                    if _watchable(local):
                        epoch = _source_epoch(local)
                        dup_roots = _has_duplicate_roots(local)
                        sel_ids = set(_selection_parents(local))
                        active_roots: Set[str] = set()
                        cids_for_post: Set[str] = set()
                        for path, is_dir, watch_id, root in _watch_entries(local):
                            if watch_id and sel_ids and watch_id not in sel_ids:
                                continue               # P0-2：忽略不属于当前 selection 的过期 watch 项
                            index.append((gid, pid, local["drive_id"], path, is_dir,
                                          watch_id, root, epoch, dup_roots))
                            if is_dir and watch_id:
                                cids_for_post.add(watch_id)
                                if root:
                                    active_roots.add(root)
                        for rel, did in (local.get("dir_ids") or {}).items():
                            if (isinstance(rel, str) and rel and did not in (None, "")
                                    and rel.split("/", 1)[0] in active_roots):
                                cids_for_post.add(str(did))
                        for cid in cids_for_post:
                            if cid and cid != "0":
                                cid_index.setdefault((local["drive_id"], cid), []).append((gid, pid, epoch))
            self._index, self._cid_index, self._index_at = index, cid_index, now
        return self._index

    def _alert(self, gid: str, pid: str, message: str) -> None:
        cache = self.svc.cache(gid)
        cache["alerts"].append({"type": "series_sync", "post_id": pid, "message": message,
                                "at": int(self.svc.clock())})
        del cache["alerts"][:-MAX_ALERTS]
        self.svc._save_cache(gid)
        self.log.warning(f"[RapidUpload] 群 {gid} 资源 {pid}：{message}")

    @staticmethod
    async def _dir_path(get_ancestors: Any, dir_id: str) -> str:
        """目录 ID → 相对网盘根的路径；根目录为 ""。非根目录拿到空 / 缺字段 / 尾 ID 不符的路径链一律报 502（六轮 P1-1）。"""
        if dir_id == "0":
            return ""
        chain = await get_ancestors(dir_id)
        items = _chain_items(chain)
        if not items or items[-1][0] != str(dir_id):
            raise UserError(EMPTY_CHAIN, 502)
        return "/".join(name for _, name in items)

    async def prepare(self, gid: str, pid: str, *, clear_resync: bool = True) -> str:
        """按实际选中项建立监听路径 watch_paths，并记下 parent_id 的路径 cached_path（返回值）。

        clear_resync=True（默认，含重启恢复 / 重试恢复 / 重开自动同步）：成功写入新监听时清除 watch_dirty，
        若磁盘存在 needs_resync=True 则保留该标记并立即排一次补偿全量扫描，待补偿全扫完成后再清除（五轮 P1-3）。"""
        key = (gid, pid)
        gen = self._prepare_gen.get(key, 0) + 1
        self._prepare_gen[key] = gen
        local = self._load(gid, pid)
        if local is None:
            raise UserError("本机没有这个资源的发布记录", 404)
        base_sig = _source_sig(local)
        default = str(local.get("parent_id") or "0")
        selection = [i for i in local.get("selection") or [] if isinstance(i, dict) and i.get("id")]
        if not selection:
            raise UserError("连载没有选中的源文件或目录，自动同步未开启", 409)
        paths: Dict[str, Optional[str]] = {}
        watch: List[Dict[str, Any]] = []
        found = 0
        unwatchable = 0
        uncertain = False
        try:
            drive = await self.svc.ctx.get_drive(local["drive_id"])
            list_files = host_method(drive, "list_files")
            has_detail = optional_host_method(drive, "list_files_detail") is not None
            get_ancestors = (
                optional_host_method(drive, "get_ancestors")
                if has_detail
                else (
                    host_method(drive, "get_ancestors")
                    if any(str(i.get("parent_id") or default) != "0" for i in selection) or default != "0"
                    else None
                )
            )
            listings: Dict[str, Dict[str, Any]] = {}
            for entry in selection:
                parent = str(entry.get("parent_id") or default)
                eid = str(entry["id"])
                if has_detail:
                    if parent not in listings:
                        try:
                            rows, anc = await list_with_ancestors(drive, parent, strict_ancestors=True)
                            paths[parent] = "" if parent == "0" else "/".join(name for _, name in (anc or []))
                            listings[parent] = {str(getattr(f, "id", "")): f for f in rows}
                        except UserError as exc:
                            if getattr(exc, "status", 0) != 502:
                                raise
                            paths[parent] = None
                        except Exception as exc:  # noqa: BLE001
                            if is_auth_error(exc) or is_rate_limit_error(exc):
                                raise
                            if parent == "0":
                                raise
                            paths[parent] = None
                else:
                    if parent not in paths:
                        try:
                            paths[parent] = await self._dir_path(get_ancestors, parent)
                        except UserError as exc:
                            if getattr(exc, "status", 0) != 502:
                                raise
                            paths[parent] = None
                parent_path = paths.get(parent)
                if parent_path is None:
                    # 八轮 P1-1：非根父目录链不可确认时不列举失效父目录；
                    # 若选中目录自身完整链证明已移出，跳过该项，不阻塞多选其他健康源建立监听
                    if bool(entry.get("is_dir")) and get_ancestors is not None:
                        e_items = _chain_items(await get_ancestors(eid))
                        if e_items and e_items[-1][0] == eid:
                            actual_parent = e_items[-2][0] if len(e_items) >= 2 else "0"
                            if actual_parent != parent:
                                continue
                    uncertain = True
                    continue
                if parent not in listings:
                    rows = await list_files(parent)
                    if parent != "0" and get_ancestors is not None:
                        p_post = _chain_items(await get_ancestors(parent))
                        if not p_post or p_post[-1][0] != parent:
                            raise UserError(EMPTY_CHAIN, 502)
                    listings[parent] = {str(getattr(f, "id", "")): f for f in rows}
                info = listings[parent].get(eid)
                if info is None:
                    continue                   # 不在了：由扫描时的 source_missing 处理
                found += 1
                # 名称优先取网盘真实列表，其次取选中项自带的 name（只用于事件过滤，扫描仍按 ID）
                raw_name = getattr(info, "name", "") or entry.get("name") or ""
                is_dir = bool(getattr(info, "is_dir", entry.get("is_dir", False)))
                item, bad = build_watch_entry(
                    entry_id=eid, name=raw_name, is_dir=is_dir, parent_id=parent, parent_path=parent_path,
                )
                if bad:
                    unwatchable += 1           # 根目录下名称未知：无法安全监听，绝不生成空前缀
                    continue
                if item is not None and item not in watch:
                    watch.append(item)
            if uncertain:
                raise UserError(EMPTY_CHAIN, 502)
            # 八轮 P1-1：若默认父目录对应已确认移出项的失效父目录且已有其他健康监听项，
            # 不再重查已失效的默认父目录，cached_path 回退到首个有效父目录路径
            if default in paths:
                cached_path = paths[default]
            elif default == "0":
                cached_path = ""
            elif found and get_ancestors is not None:
                try:
                    cached_path = await self._dir_path(get_ancestors, default)
                except UserError as exc:
                    if getattr(exc, "status", 0) != 502:
                        raise
                    cached_path = None
            else:
                cached_path = None
            if cached_path is None:
                cached_path = next((p for p in paths.values() if p is not None), "")
        except UserError:
            raise
        except HostTooOld as exc:
            raise UserError(exc.message) from None
        except Exception as exc:  # noqa: BLE001
            if is_auth_error(exc):
                raise UserError("115 登录已失效，请重新登录后再试", 401) from None
            if is_rate_limit_error(exc):
                raise UserError(str(exc) or "115 接口触发频率限制，请稍等几分钟再试", 429) from None
            raise UserError(f"读取连载源目录路径失败：{exc}", 502) from None
        if not found:
            raise UserError("在源目录里找不到连载选中的文件或目录，自动同步未开启", 404)
        # P0-2 / P2-1 / 六轮 P1-2 / P1-R2-2：异步网盘请求期间若已换源、删帖、关闭 Hook 或有更新的 prepare 接管，
        # 放弃落盘且不登记 applied_gen
        fresh = self._fresh_if_same_source(gid, pid, base_sig)
        if fresh is None or self._prepare_gen.get(key) != gen or (clear_resync and not fresh.get("auto_sync")):
            latest = self._load(gid, pid)
            return str(latest.get("cached_path") or "") if isinstance(latest, dict) else ""
        if unwatchable:
            self._alert(gid, pid, f"有 {unwatchable} 个连载选中项读不到有效名称或名称不支持，"
                                  "为避免误扫整个根目录，这些项不会自动同步（可手动同步）")
        fresh["watch_paths"] = watch
        fresh["cached_path"] = cached_path
        valid_roots = {str(w["root"]) for w in watch if w.get("dir") and w.get("root")}
        dir_ids = {
            k: str(v) for k, v in (fresh.get("dir_ids") or {}).items()
            if isinstance(k, str) and k and v not in (None, "")
            and (not valid_roots or k.split("/", 1)[0] in valid_roots)
        }
        for w in watch:
            if w.get("dir") and w.get("root") and w.get("id"):
                dir_ids[w["root"]] = str(w["id"])
        fresh["dir_ids"] = dir_ids
        fresh.pop("watch_dirty", None)
        # 五轮 P1-3：clear_resync=True 时仅安排补偿全扫，不提前清除磁盘 needs_resync，直到补偿全扫真正完成再清除
        compensate = bool(clear_resync and fresh.get("needs_resync"))
        self._save(gid, pid, fresh)
        self._prepare_applied_gen[key] = gen
        if compensate and _watchable(fresh) and self.svc.groups.get(gid, {}).get("status") == "active":
            self._batch_for(key, _source_epoch(fresh)).mark_full()
            self._schedule(key)
        return fresh["cached_path"]

    async def refresh_watch(self, gid: str, pid: str, *, clear_resync: bool = True) -> bool:
        """2.12：republish() 换了 selection / drive_id / parent_id 或根目录改名后刷新监听路径与 cached_path。
        失败时仅在发布源与刷新代次均未变更的前提下清理旧监听并写告警（P0-2 / P2-1）。返回是否实际应用成功。"""
        key = (gid, pid)
        local = self._load(gid, pid)
        if local is None or not local.get("is_series"):
            return False
        base_sig = _source_sig(local)
        expected_gen = self._prepare_gen.get(key, 0) + 1
        try:
            await self.prepare(gid, pid, clear_resync=clear_resync)
            return self._prepare_applied_gen.get(key) == expected_gen
        except UserError as exc:
            fresh = self._fresh_if_same_source(gid, pid, base_sig)
            if fresh is not None and self._prepare_gen.get(key) == expected_gen:
                fresh.pop("watch_paths", None)
                fresh.pop("cached_path", None)
                self._save(gid, pid, fresh)
                self._alert(gid, pid, f"更新文件后无法刷新连载监听目录：{exc}")
            return False

    async def _prepare_missing(self) -> None:
        for gid, rec in list(self.svc.groups.items()):
            if rec.get("status") != "active":
                continue
            for pid in self.svc.gstore.list_post_files(gid, SERIES):
                local = self._load(gid, pid)
                if not (local and local.get("is_series") and local.get("auto_sync")):
                    continue
                if local.get("source_missing") or local.get("sync_error"):
                    continue
                if _needs_prepare(local):
                    try:
                        await self.prepare(gid, pid)
                    except UserError as exc:
                        self._alert(gid, pid, str(exc))
                        if getattr(exc, "status", 0) in TEMP_STATUSES:
                            self.schedule_watch_retry(gid, pid)
                elif local.get("needs_resync") and _watchable(local):
                    # 五轮 P1-3 场景 C：监听已恢复但上次退出前补偿全扫尚未跑完，重启后继续补排全扫
                    key = (gid, pid)
                    self._batch_for(key, _source_epoch(local)).mark_full()
                    self._schedule(key)

    # ── 事件 → 防抖调度 ──

    def _batch_for(self, key: Key, source_epoch: int) -> _Batch:
        batch = self._batches.get(key)
        if batch is None or batch.source_epoch < source_epoch:
            batch = _Batch(source_epoch)
            self._batches[key] = batch
        return batch

    def _record_hit(self, key: Key, ev: Dict[str, Any], watch_path: str, is_dir: bool,
                    watch_id: str, root: str, source_epoch: int, dup_roots: bool) -> None:
        """把命中的事件合入该帖的待处理批（绑定 source_epoch，检测重名冲突与容量上限）。"""
        batch = self._batch_for(key, source_epoch)
        if batch.source_epoch > source_epoch:
            return
        if not is_dir or not watch_id or not root or dup_roots:
            batch.mark_full()
            return
        file_path = ev["file_path"]
        if ev["has_file"] and file_path.startswith(watch_path + "/"):
            tail = file_path[len(watch_path) + 1:]
            mpath = f"{root}/{tail}"
            mdir = mpath.rpartition("/")[0]
            if (ev["size"] is not None and ev["sha1"] and ev["pickcode"]
                    and ev["file_id"] and ev["parent_id"]):
                batch.add_file({
                    "path": mpath, "dir": mdir, "watch_id": watch_id, "root": root,
                    "size": ev["size"], "sha1": ev["sha1"], "pickcode": ev["pickcode"],
                    "file_id": ev["file_id"], "parent_id": ev["parent_id"], "name": ev["filename"],
                })
            else:
                batch.add_dir(mdir, (watch_id, root, ev["parent_id"] or None))
        elif file_path == watch_path or file_path.startswith(watch_path + "/"):
            tail = file_path[len(watch_path) + 1:] if file_path != watch_path else ""
            mdir = f"{root}/{tail}" if tail else root
            batch.add_dir(mdir, (watch_id, root, ev["parent_id"] or None))
        else:
            batch.mark_full()

    async def _on_event(self, event: Any) -> None:
        if self.closed or not isinstance(event, dict):
            return
        dropped = event.get("dropped")
        if rc.is_int(dropped) and dropped > self._dropped:
            self._dropped = dropped           # 中间丢过事件：所有连载（含过渡刷新与首次发布中）都排一次全量扫描
            for scopes in list(self._refreshing.values()):
                for scope in list(scopes.values()):
                    scope["needs_full"] = True
                    scope["events"].clear()
            for scope in list(self._publish_buffers.values()):
                scope["needs_full"] = True
                scope["events"].clear()
            for gid, pid, epoch in {(w[0], w[1], w[7]) for w in self._series()}:
                self._batch_for((gid, pid), epoch).mark_full()
                self._schedule((gid, pid))
        data = event.get("data")
        if not isinstance(data, dict):
            return
        ev = _parse_event(event.get("name"), data)
        if ev is None:
            return
        # 四轮 P1-2 / P1-3 / P1-6：过渡态期内记录所在网盘的全部事件，等新监听建好后按新路径重新匹配
        for scopes in list(self._refreshing.values()):
            for scope in list(scopes.values()):
                if scope["drive_id"] == ev["drive_id"] and not scope["needs_full"]:
                    buf = scope["events"]
                    if len(buf) >= MAX_BATCH_ENTRIES:
                        buf.clear()
                        scope["needs_full"] = True
                    else:
                        buf.append(dict(ev))
        for scope in list(self._publish_buffers.values()):
            if scope["drive_id"] == ev["drive_id"] and not scope["needs_full"]:
                buf = scope["events"]
                if len(buf) >= MAX_BATCH_ENTRIES:
                    buf.clear()
                    scope["needs_full"] = True
                else:
                    buf.append(dict(ev))
        matched: Set[Key] = set()
        for gid, pid, d, wpath, is_dir, watch_id, root, epoch, dup_roots in self._series():
            if d == ev["drive_id"] and _hit(ev["file_path"], wpath, is_dir):
                key = (gid, pid)
                self._record_hit(key, ev, wpath, is_dir, watch_id, root, epoch, dup_roots)
                matched.add(key)
        # P1-6：目录在发布窗口或运行期间原地改名后，若后续事件带 result_parent_id 命中已知监听目录 CID，
        # 标记强制全量扫描（由安全全扫复核归属、刷新 watch_paths，绝不直接走 Tier 1）
        if ev["parent_id"] and ev["parent_id"] != "0" and self._cid_index:
            for gid, pid, epoch in self._cid_index.get((ev["drive_id"], ev["parent_id"]), ()):
                key = (gid, pid)
                if key not in matched:
                    self._batch_for(key, epoch).mark_full()
                    matched.add(key)
        for key in matched:
            self._schedule(key)

    def _schedule(self, key: Key) -> None:
        if self.closed:
            return
        if key in self._scanning:
            self._dirty.add(key)               # 2.12：扫描进行中：记待重扫，本轮结束后补扫
            return
        task = self._pending.get(key)
        if task is not None and not task.done():
            return                             # 已在防抖窗口内：合批
        retry_due = self._retry_due.get(key)
        if retry_due is not None:
            wait = max(0.0, retry_due - self.svc.clock())
        else:
            local = self._load(*key) or {}
            last = _int(local.get("last_scan_at"))
            wait = max(DEBOUNCE_SECONDS, last + MIN_SCAN_INTERVAL - self.svc.clock())
        task = asyncio.get_running_loop().create_task(self._delayed(key, wait))
        self._pending[key] = task
        task.add_done_callback(lambda t, k=key: self._on_delayed_done(k, t))

    def _on_delayed_done(self, key: Key, task: asyncio.Task) -> None:
        if self._pending.get(key) is task:
            self._pending.pop(key, None)
        if key in self._dirty and not self.closed and not task.cancelled():
            self._dirty.discard(key)
            self._schedule(key)

    def _after_scan(self, key: Key) -> None:
        """扫描结束：有待重扫标记时补排一次（受防抖 / 最小间隔约束）。"""
        if key not in self._dirty or self.closed:
            return
        task = self._pending.get(key)
        if task is not None and not task.done():
            if task is asyncio.current_task():
                return                         # 由 _on_delayed_done 补排
            self._dirty.discard(key)           # 已有排队中的扫描会覆盖这些事件
            return
        self._dirty.discard(key)
        self._schedule(key)

    async def _delayed(self, key: Key, wait: float) -> None:
        await asyncio.sleep(wait)
        # P1-R2-3：离开防抖等待准备进入 run_sync 时先移出 _pending 并挂入 _bg，
        # 使关闭 Hook 仅取消尚未执行的防抖任务，绝不误杀已在途提交 Relay 的同步任务
        cur = asyncio.current_task()
        if self._pending.get(key) is cur:
            self._pending.pop(key, None)
        if self.closed:
            return
        if cur is not None:
            self._bg.add(cur)
        try:
            await self._guarded(self.run_sync(*key, auto=True))
        finally:
            if cur is not None:
                self._bg.discard(cur)

    # ── 定点增量同步辅助 ──

    async def _get_drive(self, drive_id: int) -> Any:
        try:
            return await self.svc.ctx.get_drive(drive_id)
        except HostTooOld as exc:
            raise UserError(exc.message) from None
        except Exception as exc:  # noqa: BLE001
            if is_auth_error(exc):
                raise UserError("115 登录已失效，请重新登录后再试", 401) from None
            if is_rate_limit_error(exc):
                raise UserError(str(exc) or "115 接口触发频率限制，请稍等几分钟再试", 429) from None
            raise UserError(f"打开连载源网盘失败：{exc}", 502) from None

    @staticmethod
    def _check_verified_chain_items(
        items: List[Tuple[str, str]], watch_id: str, root: str, target_dir: str,
        target_dir_id: str, dir_ids: Dict[str, str], expected_watch_parent: str,
        *, orig_dir_ids: Optional[Dict[str, str]] = None,
        existing_dirs: Optional[Set[str]] = None,
    ) -> bool:
        """校验已规范化的祖先链 [(cid, raw_name), ...] 是否归属 watch_id 下的 target_dir，并更新沿途 dir_ids。"""
        if not target_dir_id or not watch_id or not root:
            return False
        if target_dir == root:
            if str(target_dir_id) != str(watch_id):
                return False
            rel_segs: List[str] = []
        elif target_dir.startswith(root + "/"):
            rel_segs = target_dir[len(root) + 1:].split("/")
        else:
            return False
        if not items or items[-1][0] != str(target_dir_id):
            return False
        idx = next((i for i in range(len(items) - 1, -1, -1) if items[i][0] == str(watch_id)), -1)
        if idx < 0 or items[idx][1] != root:
            return False
        # P0-1：115 的 get_ancestors / detail path 均跳过根 '0'，所以 idx == 0 代表直接父目录是根 '0'
        actual_watch_parent = items[idx - 1][0] if idx > 0 else "0"
        if actual_watch_parent != str(expected_watch_parent):
            return False
        tail = items[idx + 1:]
        if [name for _, name in tail] != rel_segs:
            return False
        updates: Dict[str, str] = {root: str(watch_id)}
        cur = root
        for cid, seg in tail:
            cur = f"{cur}/{seg}"
            if orig_dir_ids is not None:
                if cur in orig_dir_ids and orig_dir_ids[cur] != cid:
                    return False                       # P1-3：同名子目录被替换了 cid
                if existing_dirs is not None and cur in existing_dirs and cur not in orig_dir_ids:
                    return False                       # P1-3：旧记录缺失已知祖先目录 cid，回退全扫确认身份
            updates[cur] = cid
        dir_ids.update(updates)
        return True

    async def _verify_dir_chain(self, drive: Any, watch_id: str, root: str, target_dir: str,
                                target_dir_id: str, dir_ids: Dict[str, str],
                                expected_watch_parent: str,
                                orig_dir_ids: Optional[Dict[str, str]] = None,
                                existing_dirs: Optional[Set[str]] = None) -> bool:
        """经 get_ancestors 确认 target_dir_id 确为 watch_id 下的 target_dir，并缓存沿途 dir_id。"""
        if not target_dir_id or not watch_id or not root:
            return False
        if target_dir != root and not target_dir.startswith(root + "/"):
            return False
        if target_dir == root and str(target_dir_id) != str(watch_id):
            return False
        try:
            get_ancestors = host_method(drive, "get_ancestors")
            raw_chain = await get_ancestors(str(target_dir_id))
        except HostTooOld as exc:
            raise UserError(exc.message) from None
        except Exception as exc:  # noqa: BLE001
            if is_auth_error(exc):
                raise UserError("115 登录已失效，请重新登录后再试", 401) from None
            if is_rate_limit_error(exc):
                raise UserError(str(exc) or "115 接口触发频率限制，请稍等几分钟再试", 429) from None
            raise UserError(f"校验连载目录链失败：{exc}", 502) from None
        return self._check_verified_chain_items(
            _chain_items(raw_chain), watch_id, root, target_dir, target_dir_id, dir_ids,
            expected_watch_parent, orig_dir_ids=orig_dir_ids, existing_dirs=existing_dirs,
        )

    async def _resolve_dir_readonly(self, drive: Any, watch_id: str, root: str, target_dir: str,
                                    dir_ids: Dict[str, str], orig_dir_ids: Dict[str, str],
                                    expected_watch_parent: str,
                                    existing_dirs: Optional[Set[str]] = None) -> Optional[str]:
        """纯只读解析 target_dir 的 dir_id（绝不调 resolve_path，防止误建空目录）。"""
        cached = dir_ids.get(target_dir)
        if cached:
            if await self._verify_dir_chain(
                    drive, watch_id, root, target_dir, cached, dir_ids,
                    expected_watch_parent, orig_dir_ids, existing_dirs):
                return cached
            return None                                # 已有缓存目录失效或被替换：回退全扫清理旧子树
        if target_dir == root:
            if await self._verify_dir_chain(
                    drive, watch_id, root, root, watch_id, dir_ids,
                    expected_watch_parent, orig_dir_ids, existing_dirs):
                return watch_id
            return None
        if not target_dir.startswith(root + "/"):
            return None
        # 从最深的有效缓存祖先开始沿单链向下找（绝不碰兄弟目录）
        parts = target_dir[len(root) + 1:].split("/")
        cur_path, cur_id, start = root, watch_id, 0
        for depth in range(len(parts) - 1, 0, -1):
            cand_path = f"{root}/{'/'.join(parts[:depth])}"
            cand_id = dir_ids.get(cand_path)
            if cand_id:
                if await self._verify_dir_chain(
                        drive, watch_id, root, cand_path, cand_id, dir_ids,
                        expected_watch_parent, orig_dir_ids, existing_dirs):
                    cur_path, cur_id, start = cand_path, cand_id, depth
                    break
                return None                            # 缓存祖先失效或改名：回退全扫
        else:
            if not await self._verify_dir_chain(
                    drive, watch_id, root, root, watch_id, dir_ids,
                    expected_watch_parent, orig_dir_ids, existing_dirs):
                return None
        try:
            list_files = host_method(drive, "list_files")
            for seg in parts[start:]:
                children = await list_files(cur_id)
                nxt = next((c for c in children if getattr(c, "is_dir", False) and getattr(c, "name", "") == seg), None)
                if nxt is None or not getattr(nxt, "id", ""):
                    return None
                cur_path = f"{cur_path}/{seg}"
                nxt_id = str(nxt.id)
                if cur_path in orig_dir_ids and orig_dir_ids[cur_path] != nxt_id:
                    return None                        # P1-3：同名子目录被替换
                if existing_dirs is not None and cur_path in existing_dirs and cur_path not in orig_dir_ids:
                    return None                        # P1-3：旧记录缺失已知祖先目录 cid，回退全扫
                cur_id = nxt_id
                dir_ids[cur_path] = cur_id
        except HostTooOld as exc:
            raise UserError(exc.message) from None
        except Exception as exc:  # noqa: BLE001
            if is_auth_error(exc):
                raise UserError("115 登录已失效，请重新登录后再试", 401) from None
            if is_rate_limit_error(exc):
                raise UserError(str(exc) or "115 接口触发频率限制，请稍等几分钟再试", 429) from None
            raise UserError(f"读取连载子目录失败：{exc}", 502) from None
        return cur_id

    @staticmethod
    def _parse_single_dir_children(
        raw_children: Iterable[Any], mdir: str, dir_id: str,
        existing_dirs: Set[str], dir_ids: Dict[str, str], orig_dir_ids: Dict[str, str],
    ) -> Optional[Tuple[List[Dict[str, Any]], Set[str]]]:
        children = sorted(raw_children, key=lambda f: (not getattr(f, "is_dir", False), str(getattr(f, "name", ""))))
        seen_names: Set[str] = set()
        found_subs: Set[str] = set()
        out: List[Dict[str, Any]] = []
        for child in children:
            # P0-1 纵深防御：若驱动返回了真实的 parent_id 且与请求目录不一致，直接拒绝
            child_pid = getattr(child, "parent_id", None)
            if child_pid not in (None, "") and str(child_pid) != str(dir_id):
                return None
            name = str(getattr(child, "name", "") or "")
            if rc.segment_error(name):
                continue
            rel = f"{mdir}/{name}"
            if getattr(child, "is_dir", False):
                err = rc.path_limit_error(rel)
                if err:
                    raise UserError(f"无法同步：目录「{rc.short_path(rel, 200)}」{err}", extra={"path": rel})
                seen_names.add(name)
                found_subs.add(rel)
                cid = str(getattr(child, "id", "") or "")
                if rel not in existing_dirs:
                    return None                        # 目录里新增了未扫描过的子目录：回退全扫
                # P1-3 / P1-5：已知子目录必须有历史 cid 且与当前 cid 一致；旧记录缺子目录 cid 时回退一次全扫补齐
                if not cid or orig_dir_ids.get(rel) != cid:
                    return None
                dir_ids[rel] = cid
                continue
            if name in seen_names:
                continue
            sha1 = file_sha1(child)
            pickcode = file_pickcode(child)
            size = getattr(child, "size", 0)
            if not sha1 or not pickcode or not rc.is_int(size) or size < 0:
                continue
            err = rc.path_limit_error(rel)
            if err:
                raise UserError(f"无法同步：文件「{rc.short_path(rel, 200)}」{err}", extra={"path": rel})
            seen_names.add(name)
            out.append({
                "path": rel, "size": size, "sha1": sha1, "pickcode": pickcode, "name": name,
                "file_id": str(getattr(child, "id", "") or ""), "parent_id": str(dir_id),
            })
        expected_subs = {d for d in existing_dirs if d.rpartition("/")[0] == mdir}
        if not expected_subs.issubset(found_subs):
            return None                                # 原有子目录被删或改名：回退全扫清理残留
        return out, found_subs

    async def _list_single_dir(
        self, drive: Any, mdir: str, dir_id: str,
        existing_dirs: Set[str], dir_ids: Dict[str, str], orig_dir_ids: Dict[str, str],
    ) -> Optional[Tuple[List[Dict[str, Any]], Set[str]]]:
        """旧宿主单层 list_files；若返回 parent_id 异常、新增/删除/替换子目录则返回 None 回退全扫。"""
        try:
            list_files = host_method(drive, "list_files")
            raw_children = await list_files(dir_id)
        except HostTooOld as exc:
            raise UserError(exc.message) from None
        except Exception as exc:  # noqa: BLE001
            if is_auth_error(exc):
                raise UserError("115 登录已失效，请重新登录后再试", 401) from None
            if is_rate_limit_error(exc):
                raise UserError(str(exc) or "115 接口触发频率限制，请稍等几分钟再试", 429) from None
            raise UserError(f"读取连载源目录失败：{exc}", 502) from None
        return self._parse_single_dir_children(
            raw_children, mdir, dir_id, existing_dirs, dir_ids, orig_dir_ids,
        )

    def _refresh_seeding_coords(self, gid: str, pid: str, base_sig: Tuple[Any, ...], rev: int,
                                items: List[Dict[str, Any]],
                                fresh_by_path: Dict[str, Dict[str, Any]], *,
                                full: bool = False) -> None:
        """P1-2 / P1-5 / P1-7：清单内容未变但本机保种缺失 / 版本落后 / pickcode 变更时，就地修复保种映射。

        写入前同步重新加载最新 local 复核 source_sig 与 seed_stopped（无 await），绝不复活并发停止的保种。"""
        fresh = self._fresh_if_same_source(gid, pid, base_sig)
        if fresh is None or fresh.get("seed_stopped"):
            return
        # P1-2：绝不用落后于当前 known_revision 的旧版本倒退覆盖保种映射
        if self._known_rev(gid, pid) > rev:
            return
        drive_id = fresh.get("drive_id")
        if not rc.is_int(drive_id) or rev < 1 or not items:
            return
        seeding = self.svc.seed.get(gid, pid)
        stale_rev = not isinstance(seeding, dict) or seeding.get("revision") != rev
        prev_items = (seeding.get("items") or {}) if (isinstance(seeding, dict) and not stale_rev) else {}
        if not full and stale_rev:
            return
        mapping: Dict[str, Dict[str, Any]] = {}
        changed = stale_rev
        for item in items:
            iid = item.get("id")
            path = item.get("path")
            if not isinstance(iid, str) or not isinstance(path, str):
                continue
            fresh_file = fresh_by_path.get(path)
            if (isinstance(fresh_file, dict) and isinstance(fresh_file.get("pickcode"), str) and fresh_file["pickcode"]
                    and fresh_file.get("size") == item.get("size") and fresh_file.get("sha1") == item.get("sha1")):
                entry = {
                    "drive_id": drive_id, "pickcode": fresh_file["pickcode"],
                    "size": fresh_file["size"], "sha1": fresh_file["sha1"], "path": path,
                    "file_id": str(fresh_file.get("file_id") or ""),
                    "parent_id": str(fresh_file.get("parent_id") or ""),
                }
                old = prev_items.get(iid)
                if (not isinstance(old, dict) or old.get("pickcode") != entry["pickcode"]
                        or old.get("file_id") != entry["file_id"]
                        or old.get("parent_id") != entry["parent_id"]):
                    changed = True
                mapping[iid] = entry
            elif iid in prev_items:
                mapping[iid] = prev_items[iid]
        if changed and mapping:
            self.svc.seed.upsert(gid, pid, rev, len(items), mapping, replace=True)
            self.svc._spawn(self.svc.seed.flush())

    async def _run_targeted(self, gid: str, pid: str, local: Dict[str, Any],
                            batch: _Batch, now: int) -> Optional[Dict[str, Any]]:
        """三级定点增量：Tier 1 事件元数据 0 请求直合 → Tier 2 单层目录校验 + list_files → 返回 None 回退全扫。"""
        rec = self.svc.groups.get(gid)
        if not isinstance(rec, dict) or rec.get("status") != "active":
            return {"changed": False, "skipped": True}
        base_epoch = _source_epoch(local)
        base_sig = _source_sig(local)
        if batch.source_epoch < base_epoch:
            return {"changed": False, "skipped": True} # P0-2：旧源防抖批已作废，直接丢弃
        if _has_duplicate_roots(local):
            return None                                # P1-6：多选同名根目录，回退安全全扫
        sel_parents = _selection_parents(local)
        valid_watches = {
            (str(w["id"]), _norm(w["root"]))
            for w in local.get("watch_paths") or []
            if isinstance(w, dict) and w.get("dir") and w.get("id") and _norm(w.get("root"))
            and str(w["id"]) in sel_parents            # P0-2：与当前 selection 的权威 ID 集合交叉核实
        }
        if not valid_watches:
            return None
        for ev in batch.files.values():
            if (ev["watch_id"], ev["root"]) not in valid_watches:
                return None                            # P0-2：watch_id 已不属于当前监听源
        for watch_id, root, _ in batch.dirs.values():
            if (watch_id, root) not in valid_watches:
                return None

        info, current = await self.svc.load_manifest(gid, pid)
        if info.get("author_member_id") != rec.get("member_id"):
            return None
        base_rev = info["revision"]
        seed_stopped = bool(local.get("seed_stopped"))
        seeding = self.svc.seed.get(gid, pid)
        if not seed_stopped and (not isinstance(seeding, dict) or seeding.get("revision") != base_rev):
            return None                                # 保种映射缺失或版本不齐：回退全扫并修复
        prev_seed = (seeding.get("items") or {}) if (isinstance(seeding, dict) and seeding.get("revision") == base_rev) else {}

        existing_items = list(current.get("items") or [])
        existing_empty = list(current.get("empty_dirs") or [])
        existing_by_path = {i["path"]: i for i in existing_items}
        # P2-1：同时展开现有文件与空目录的全部祖先路径
        existing_dirs: Set[str] = set()
        for i in existing_items:
            segs = i["path"].split("/")
            for k in range(1, len(segs)):
                existing_dirs.add("/".join(segs[:k]))
        for d in existing_empty:
            if isinstance(d, str) and d:
                segs = d.split("/")
                for k in range(1, len(segs) + 1):
                    existing_dirs.add("/".join(segs[:k]))

        dir_ids: Dict[str, str] = {
            k: str(v) for k, v in (local.get("dir_ids") or {}).items()
            if isinstance(k, str) and k and v not in (None, "")
        }
        for w in local.get("watch_paths") or []:
            if isinstance(w, dict) and w.get("dir") and w.get("root") and w.get("id"):
                dir_ids.setdefault(str(w["root"]), str(w["id"]))
        orig_dir_ids = dict(dir_ids)

        drive: Any = None

        async def need_drive() -> Any:
            nonlocal drive
            if drive is None:
                drive = await self._get_drive(local["drive_id"])
            return drive

        # Tier 1：检查事件自带完整元数据的文件（命中缓存 dir_id 时 0 请求）
        dirty_dirs: Dict[str, DirTarget] = dict(batch.dirs)
        direct_adds: Dict[str, Dict[str, Any]] = {}
        verified_tier1_dirs: Set[Tuple[str, str]] = set()
        for mpath, ev in batch.files.items():
            mdir = ev["dir"]
            if mdir in dirty_dirs:
                continue
            segs = mpath.split("/")
            if any(rc.segment_error(s) for s in segs):
                continue
            err = rc.path_limit_error(mpath)
            if err:
                raise UserError(f"无法同步：文件「{rc.short_path(mpath, 200)}」{err}", extra={"path": mpath})
            # 校验事件 parent_id 归属（P0-1 / P1-3：已有或本批已校验目录换 cid 一律回退全扫清理旧子树；
            # 手动全扫中断后恢复的批次带有 verify_dirs=True，必须重新核验目录完整归属链，不得直接信任旧 dir_ids 缓存）
            cached_same = dir_ids.get(mdir) == ev["parent_id"]
            if not cached_same:
                if mdir in orig_dir_ids or mdir in existing_dirs or mdir in dir_ids:
                    return None
                if not await self._verify_dir_chain(
                        await need_drive(), ev["watch_id"], ev["root"], mdir,
                        ev["parent_id"], dir_ids, sel_parents[ev["watch_id"]],
                        orig_dir_ids=orig_dir_ids, existing_dirs=existing_dirs):
                    return None
                verified_tier1_dirs.add((mdir, ev["parent_id"]))
            elif batch.verify_dirs and (mdir, ev["parent_id"]) not in verified_tier1_dirs:
                if not await self._verify_dir_chain(
                        await need_drive(), ev["watch_id"], ev["root"], mdir,
                        ev["parent_id"], dir_ids, sel_parents[ev["watch_id"]],
                        orig_dir_ids=orig_dir_ids, existing_dirs=existing_dirs):
                    return None
                verified_tier1_dirs.add((mdir, ev["parent_id"]))
            # 冲突检查
            if mpath in existing_dirs:
                dirty_dirs[mdir] = (ev["watch_id"], ev["root"], ev["parent_id"])
                continue
            old = existing_by_path.get(mpath)
            if old is not None:
                if old["size"] == ev["size"] and old["sha1"] == ev["sha1"]:
                    # P1-5：内容相同但物理坐标（pickcode / file_id）变了 → 降级单层核实并刷新保种坐标
                    if not seed_stopped:
                        kept = prev_seed.get(old["id"])
                        if (not isinstance(kept, dict) or kept.get("pickcode") != ev["pickcode"]
                                or (kept.get("file_id") and kept.get("file_id") != ev["file_id"])):
                            dirty_dirs[mdir] = (ev["watch_id"], ev["root"], ev["parent_id"])
                    continue
                # 同路径不同内容（可能是 115 重名并存或覆盖）：降级到该单层目录 list_files 核实
                dirty_dirs[mdir] = (ev["watch_id"], ev["root"], ev["parent_id"])
                continue
            direct_adds[mpath] = ev

        # Tier 2（P0-1 / P1-R3-1）：新宿主优先消费严格 list_files_detail() 单次原子校验快照与归属链，
        # 拒绝缺失 data / 短页 / 条目 cid 矛盾；旧宿主继续使用前后归属链核验 + 单层 list_files
        dir_replacements: Dict[str, List[Dict[str, Any]]] = {}
        dir_found_subs: Dict[str, Set[str]] = {}
        has_detail: Optional[bool] = None
        for mdir, (watch_id, root, hint_pid) in dirty_dirs.items():
            # 旧记录缺少有子目录的父目录 dir_id 缓存时，回退一次全扫补齐（防止嵌套同名子目录被替换）
            if mdir in existing_dirs and mdir not in orig_dir_ids and any(
                    d.rpartition("/")[0] == mdir for d in existing_dirs):
                return None
            expected_parent = sel_parents[watch_id]
            drv = await need_drive()
            if has_detail is None:
                has_detail = optional_host_method(drv, "list_files_detail") is not None
            if hint_pid:
                if mdir in orig_dir_ids and orig_dir_ids[mdir] != hint_pid:
                    return None                        # P1-3：同名子目录被替换了 cid
                target_id: Optional[str] = hint_pid
            else:
                target_id = await self._resolve_dir_readonly(
                    drv, watch_id, root, mdir, dir_ids, orig_dir_ids, expected_parent, existing_dirs)
                if not target_id:
                    return None
            if has_detail:
                try:
                    raw_children, anc_items = await list_with_ancestors(
                        drv, target_id, strict_ancestors=True,
                    )
                except HostTooOld as exc:
                    raise UserError(exc.message) from None
                except UserError as exc:
                    if getattr(exc, "status", 0) == 502 and not await self._verify_dir_chain(
                            drv, watch_id, root, mdir, target_id, dir_ids,
                            expected_parent, orig_dir_ids=orig_dir_ids, existing_dirs=existing_dirs):
                        return None
                    raise
                except Exception as exc:  # noqa: BLE001
                    if is_auth_error(exc):
                        raise UserError("115 登录已失效，请重新登录后再试", 401) from None
                    if is_rate_limit_error(exc):
                        raise UserError(str(exc) or "115 接口触发频率限制，请稍等几分钟再试", 429) from None
                    # 严格快照被拒（缺 data / 短页 / cid 矛盾 / 目录已删除回落）：
                    # 先确认目录是否已删或移出；已移出/删除回退全扫，目录仍健康则 502 临时重试绝不缩减清单
                    if not await self._verify_dir_chain(
                            drv, watch_id, root, mdir, target_id, dir_ids,
                            expected_parent, orig_dir_ids=orig_dir_ids, existing_dirs=existing_dirs):
                        return None
                    raise UserError(f"严格读取连载源目录失败：{exc}", 502) from None
                if not anc_items or not self._check_verified_chain_items(
                        anc_items, watch_id, root, mdir, target_id, dir_ids,
                        expected_parent, orig_dir_ids=orig_dir_ids, existing_dirs=existing_dirs):
                    return None
                res = self._parse_single_dir_children(
                    raw_children, mdir, target_id, existing_dirs, dir_ids, orig_dir_ids,
                )
                if res is None:
                    return None
            else:
                if hint_pid and not await self._verify_dir_chain(
                        drv, watch_id, root, mdir, target_id, dir_ids,
                        expected_parent, orig_dir_ids=orig_dir_ids, existing_dirs=existing_dirs):
                    return None                        # P0-1：目录或监听根已删/移出原父目录，回退安全全扫
                res = await self._list_single_dir(drv, mdir, target_id, existing_dirs, dir_ids, orig_dir_ids)
                if res is None:
                    return None
                # 七轮 P0-1：消费单层目录列表前复核一次目录完整归属，封堵前置校验与 list_files 之间目录被移出范围的窗口
                if not await self._verify_dir_chain(
                        drv, watch_id, root, mdir, target_id, dir_ids,
                        expected_parent, orig_dir_ids=orig_dir_ids, existing_dirs=existing_dirs):
                    return None
            listed, found_subs = res
            dir_replacements[mdir] = listed
            dir_found_subs[mdir] = found_subs

        # 合并新文件集合
        merged: List[Dict[str, Any]] = [
            {"path": i["path"], "size": i["size"], "sha1": i["sha1"]}
            for i in existing_items
            if i["path"].rpartition("/")[0] not in dir_replacements
        ]
        for listed in dir_replacements.values():
            merged.extend(listed)
        for ev in direct_adds.values():
            if ev["dir"] not in dir_replacements:
                merged.append(ev)

        if not merged:
            return None                                # 变成空清单：回退全扫确认源是否还在
        if len(merged) > rc.MAX_ITEMS:
            raise UserError(f"文件数超过单个分享 {rc.MAX_ITEMS} 个的上限，请分批创建")
        implied_dirs: Set[str] = set()
        for f in merged:
            segs = f["path"].split("/")
            for k in range(1, len(segs)):
                implied_dirs.add("/".join(segs[:k]))
        if any(f["path"] in implied_dirs for f in merged):
            return None                                # 同批出现同名文件与目录冲突：回退全扫
        merged.sort(key=lambda f: f["path"])

        # P2-1：将刚变空的目录纳入候选空目录，再清理不再为空的目录
        candidate_empty = list(existing_empty) + [
            mdir for mdir, listed in dir_replacements.items()
            if not listed and not dir_found_subs.get(mdir)
        ]
        new_empty = _empty_dirs_after(candidate_empty, merged)

        old_content = _content(existing_items)
        new_content = _content(merged)
        if new_content == old_content and set(new_empty) == set(existing_empty):
            # P1-3：写回本地前确认发布源未变更且无并发新版本
            fresh = self._fresh_if_same_source(gid, pid, base_sig)
            if fresh is None:
                return {"changed": False, "skipped": True}
            known_rev = self.svc.known_revision(gid, pid) if callable(getattr(self.svc, "known_revision", None)) else 0
            if rc.is_int(known_rev) and known_rev > base_rev:
                raise UserError("资源在同步期间已被更新，需要重新同步", 409)
            # P1-2 / P1-5：内容未变但 Tier 2 拿到了更新后的物理坐标时，就地刷新保种映射（内部复核最新 seed_stopped）
            fresh_by_path = {f["path"]: f for listed in dir_replacements.values() for f in listed}
            if fresh_by_path:
                self._refresh_seeding_coords(gid, pid, base_sig, base_rev, existing_items, fresh_by_path)
            fresh["last_scan_at"] = now
            fresh["dir_ids"] = dir_ids
            self._save(gid, pid, fresh)
            return {"changed": False}

        added, removed = len(new_content - old_content), len(old_content - new_content)
        if added or removed:
            summary = f"自动同步：新增 {added} 个文件" + (f"、移除 {removed} 个" if removed else "")
        else:
            summary = "自动同步：更新目录结构"
        try:
            result = await self.svc.publisher.publish_incremental(
                gid, pid, files=merged, empty_dirs=new_empty, dir_ids=dir_ids,
                change_summary=summary, expected_revision=base_rev, expected_source_epoch=base_epoch)
        except UserError as exc:
            if getattr(exc, "status", 0) == 409 and "保种映射" in str(exc):
                return None                            # 保种条目不齐：回退全量扫描
            raise
        self.invalidate()
        return {"changed": True, **result}

    # ── 扫描与发布 ──

    async def _scan_source(
        self, local: Dict[str, Any], scanned_dirs: Dict[str, str],
        scanned_roots: Dict[str, str],
        *,
        resolved_types_out: Optional[Dict[str, bool]] = None,
        scan_status_out: Optional[Dict[str, Any]] = None,
        use_flat: bool = False,
        allow_empty: bool = False,
    ):
        """按固定单遍扫描契约调用 PostManager._scan（P2-5：无双实现分支）。"""
        return await self.svc.publisher._scan(
            local["drive_id"],
            local.get("parent_id", "0"),
            local.get("selection") or [],
            dir_ids_out=scanned_dirs,
            root_names_out=scanned_roots,
            resolved_types_out=resolved_types_out,
            scan_status_out=scan_status_out,
            use_flat=use_flat,
            allow_empty=allow_empty,
        )

    def _stop(self, gid: str, pid: str, base_sig: Tuple[Any, ...], exc: UserError, now: int) -> None:
        """超出 100000 文件 / 2 MiB 等确定性上限或无权限：永久停用自动同步与定时同步（手动同步时清除）并告警。"""
        key = (gid, pid)
        self._retries.pop(key, None)
        self._retry_due.pop(key, None)
        self._poll_failures.pop(key, None)
        self._poll_retry_due.pop(key, None)
        # P1-3：发布源已变更时绝不把旧源错误写入新源
        fresh = self._fresh_if_same_source(gid, pid, base_sig)
        if fresh is None:
            return
        fresh.update(sync_error=str(exc), last_scan_at=now, last_error_at=now)
        self._save(gid, pid, fresh)
        self._alert(gid, pid, f"自动同步已停止：{exc}")

    def _restore_batch(self, key: Key, batch: _Batch) -> None:
        cur = self._batches.get(key)
        if cur is None:
            self._batches[key] = batch
        else:
            # 保留并发到达的新事件优先，把旧批合回当前批
            merged = _Batch(batch.source_epoch)
            merged.merge(batch)
            merged.merge(cur)
            self._batches[key] = merged

    def _temp_fail(self, gid: str, pid: str, base_sig: Tuple[Any, ...], exc: UserError, now: int, *,
                   batch: Optional[_Batch] = None) -> Dict[str, Any]:
        """P1-1 / P1-3 / 决策 3-A：临时失败时校验发布源未变更，保留批次并按 RETRY_BACKOFFS 有限退避重试。"""
        key = (gid, pid)
        fresh = self._fresh_if_same_source(gid, pid, base_sig)
        if fresh is None:
            self._clear_retries(key)
            return {"changed": False, "skipped": True}
        fresh.update(last_scan_at=now, last_error_at=now)
        self._save(gid, pid, fresh)
        if batch is not None:
            attempt = self._retries.get(key, 0)
            if attempt < len(RETRY_BACKOFFS):
                delay = RETRY_BACKOFFS[attempt]
                self._retries[key] = attempt + 1
                self._restore_batch(key, batch)
                self._retry_due[key] = self.svc.clock() + delay
                self._dirty.add(key)
                self.log.info(
                    f"[RapidUpload] 连载自动同步临时失败，将在 {delay} 秒后第 {attempt + 1}/{len(RETRY_BACKOFFS)} 次重试: {exc}"
                )
                return {"changed": False, "error": str(exc), "retry_scheduled": True}
            self._retries.pop(key, None)
            self._retry_due.pop(key, None)
            self._alert(gid, pid, f"自动同步连续重试 {len(RETRY_BACKOFFS)} 次仍失败，已暂停本次重试"
                                  f"（可手动「同步更新」）：{exc}")
            return {"changed": False, "error": str(exc), "retries_exhausted": True}
        self.log.info(f"[RapidUpload] 连载自动同步失败（稍后重试）: {exc}")
        return {"changed": False, "error": str(exc)}

    def _clear_retries(self, key: Key) -> None:
        self._retries.pop(key, None)
        self._retry_due.pop(key, None)

    def _clear_poll_failures(self, key: Key) -> None:
        self._poll_failures.pop(key, None)
        self._poll_retry_due.pop(key, None)

    def _poll_due_at(self, gid: str, pid: str, local: Dict[str, Any]) -> int:
        interval = _poll_interval(local)
        if interval <= 0:
            return 0
        base = _int(local.get("last_poll_at")) or _int(local.get("last_scan_at"))
        regular = base + interval
        retry_due = self._poll_retry_due.get((gid, pid))
        if retry_due is not None:
            return max(regular, int(retry_due))
        return regular

    def _poll_temp_fail(self, gid: str, pid: str, base_sig: Tuple[Any, ...], exc: UserError, now: int) -> Dict[str, Any]:
        """定时同步临时失败：按 POLL_RETRY_BACKOFFS 退避重试，耗尽后写告警并推迟到下一完整周期（不永久停用定时）。"""
        key = (gid, pid)
        fresh = self._fresh_if_same_source(gid, pid, base_sig)
        if fresh is None:
            self._clear_poll_failures(key)
            return {"changed": False, "skipped": True}
        # P0-1 / P0-R2-1：定时扫描中途因 429/502 中断时，待执行的 Hook 批降级至至少 Tier 2 实时列举核验
        self._demote_pending_batch(key, _source_epoch(fresh))
        fresh.update(last_error_at=now)
        self._save(gid, pid, fresh)
        attempt = self._poll_failures.get(key, 0)
        if attempt < len(POLL_RETRY_BACKOFFS):
            delay = POLL_RETRY_BACKOFFS[attempt]
            self._poll_failures[key] = attempt + 1
            self._poll_retry_due[key] = self.svc.clock() + delay
            self.log.info(
                f"[RapidUpload] 连载定时同步临时失败，将在 {delay} 秒后第 "
                f"{attempt + 1}/{len(POLL_RETRY_BACKOFFS)} 次重试: {exc}"
            )
            return {"changed": False, "error": str(exc), "retry_scheduled": True}
        self._poll_failures.pop(key, None)
        interval = _poll_interval(fresh) or DEFAULT_POLL_INTERVAL
        self._poll_retry_due[key] = self.svc.clock() + interval
        self._alert(gid, pid, f"定时同步连续重试 {len(POLL_RETRY_BACKOFFS)} 次仍失败，"
                              f"将在下一轮周期重试（也可手动「同步更新」）：{exc}")
        return {"changed": False, "error": str(exc), "retries_exhausted": True}

    async def _poll_loop(self) -> None:
        while not self.closed:
            try:
                await asyncio.sleep(POLL_TICK_SECONDS)
            except asyncio.CancelledError:
                return
            if self.closed:
                return
            try:
                await self._poll_tick()
            except asyncio.CancelledError:
                return
            except Exception as exc:  # noqa: BLE001
                self.log.warning(f"[RapidUpload] 连载定时同步轮询异常: {type(exc).__name__}: {exc}")

    @staticmethod
    def _extract_poll_meta(local: Any) -> Dict[str, Any]:
        """仅保留定时巡检需要的几十字节标量摘要，绝不在内存常驻数万条 ids 映射。"""
        if not isinstance(local, dict):
            return {"pollable": False}
        return {
            "pollable": _pollable(local),
            "drive_id": local.get("drive_id"),
            "is_series": bool(local.get("is_series")),
            "poll_interval": _poll_interval(local),
            "source_missing": bool(local.get("source_missing")),
            "sync_error": bool(local.get("sync_error")),
            "selection": bool(local.get("selection")),
            "last_poll_at": _int(local.get("last_poll_at")),
            "last_scan_at": _int(local.get("last_scan_at")),
        }

    def _poll_meta(self, gid: str, pid: str) -> Dict[str, Any]:
        """A3-2：用单次 os.stat 命中内存摘要缓存，未变化时 0 磁盘读取、0 JSON 解析。"""
        key = (gid, pid)
        stat_fn = getattr(self.svc.gstore, "stat_post_file", None)
        st = stat_fn(gid, SERIES, pid) if callable(stat_fn) else None
        if st is not None:
            cached = self._poll_meta_cache.get(key)
            if cached is not None and cached[0] == st[0] and cached[1] == st[1]:
                return cached[2]
        local = self._load(gid, pid)
        meta = self._extract_poll_meta(local)
        if st is not None:
            self._poll_meta_cache[key] = (st[0], st[1], meta)
        else:
            self._poll_meta_cache.pop(key, None)
        return meta

    async def _poll_tick(self) -> None:
        if self.closed or not self.poll_supported:
            return
        now = self.svc.clock()
        by_drive: Dict[int, List[Key]] = {}
        live_keys: Set[Key] = set()
        for gid, rec in list(self.svc.groups.items()):
            if rec.get("status") != "active":
                continue
            for pid in self.svc.gstore.list_post_files(gid, SERIES):
                key = (gid, pid)
                live_keys.add(key)
                if key in self._scanning:
                    continue
                wtask = self._watch_retry_tasks.get(key)
                if wtask is not None and not wtask.done():
                    continue
                meta = self._poll_meta(gid, pid)
                if not meta.get("pollable"):
                    continue
                due = self._poll_due_at(gid, pid, meta)
                if due > 0 and now >= due:
                    by_drive.setdefault(meta["drive_id"], []).append(key)
        for stale in list(self._poll_meta_cache):
            if stale not in live_keys:
                self._poll_meta_cache.pop(stale, None)
        if not by_drive:
            return
        await asyncio.gather(
            *(self._poll_drive_batch(did, keys) for did, keys in by_drive.items()),
            return_exceptions=True,
        )

    async def _poll_drive_batch(self, drive_id: int, keys: List[Key]) -> None:
        """同网盘串行错峰执行定时同步（锁序最外层：_drive_poll_locks -> _locks -> _write_locks）。"""
        lock = self._drive_poll_locks.setdefault(drive_id, asyncio.Lock())
        async with lock:
            for idx, (gid, pid) in enumerate(keys):
                if self.closed:
                    return
                if idx > 0 and POLL_STAGGER_SECONDS > 0:
                    await asyncio.sleep(POLL_STAGGER_SECONDS)
                    if self.closed:
                        return
                try:
                    await self.run_poll(gid, pid)
                except asyncio.CancelledError:
                    raise
                except Exception as exc:  # noqa: BLE001
                    self.log.warning(f"[RapidUpload] 群 {gid} 资源 {pid} 定时同步异常: {type(exc).__name__}: {exc}")

    async def run_poll(self, gid: str, pid: str) -> Dict[str, Any]:
        """执行单帖定时平铺同步（在单帖锁内与 Hook / 手动同步互斥）。"""
        key = (gid, pid)
        async with self._locks.setdefault(key, asyncio.Lock()):
            self._scanning.add(key)
            try:
                return await self._run_poll_locked(gid, pid)
            finally:
                # P0-R2-1 / P0-R3-1：无论定时同步成功（无变化、变更或 fallback_full）还是异常/取消，
                # 跨越本次扫描快照的同代次待执行 Hook 批均在重新调度前降级为至少 Tier 2 实时列举核验
                fresh = self._load(gid, pid)
                self._demote_pending_batch(key, _source_epoch(fresh) if fresh is not None else None)
                self._scanning.discard(key)
                self._after_scan(key)

    async def _fetch_base_rev(
        self, gid: str, pid: str, republish_fn: Any,
    ) -> Tuple[Optional[int], Optional[List[Dict[str, Any]]], Dict[str, Any], bool]:
        """获取发布基准 revision（冷缓存先拉取 Relay 权威版本，绝不信派生保种版本）。"""
        try:
            rparams = inspect.signature(republish_fn).parameters
        except (TypeError, ValueError):
            rparams = {}
        accepts_expected_rev = "expected_revision" in rparams
        cached_pre = self.svc.gstore.load_post_file(gid, "manifests", pid)
        cached_pre_rev = (
            cached_pre.get("revision")
            if isinstance(cached_pre, dict) and rc.is_int(cached_pre.get("revision")) and cached_pre["revision"] > 0
            else 0
        )
        known_pre_rev = self._known_rev(gid, pid)
        base_rev: Optional[int] = max(cached_pre_rev, known_pre_rev) or None
        live_base_items: Optional[List[Dict[str, Any]]] = None
        if accepts_expected_rev and base_rev is None and callable(getattr(self.svc, "load_manifest", None)):
            info, live_cur = await self.svc.load_manifest(gid, pid)
            if rc.is_int(info.get("revision")) and info["revision"] > 0:
                base_rev = info["revision"]
                live_base_items = list(live_cur.get("items") or [])
            if base_rev is None:
                raise UserError("无法获取连载当前基准版本，稍后重试", 502)
        return base_rev, live_base_items, dict(rparams), accepts_expected_rev

    @staticmethod
    def _known_root_names(local: Dict[str, Any]) -> Dict[str, str]:
        """按选中项 ID 收集上次已知的顶层名称（用于识别根目录改名）。"""
        out: Dict[str, str] = {}
        for _, _, wid, root in _watch_entries(local):
            if wid and root:
                out[wid] = root
        for rel, did in (local.get("dir_ids") or {}).items():
            if isinstance(rel, str) and rel and "/" not in rel and did not in (None, ""):
                out.setdefault(str(did), rel)
        return out

    async def _scan_flat_source(self, local: Dict[str, Any]) -> Dict[str, Any]:
        """方案 B：get_ancestors 前后归属校验 + list_files_flat 平铺拉取，直接拼装候选清单。

        返回字典：
        - {"fallback_full": True}：遇到根目录改名、多选同名根、或原始条目触及宽容上限时回退安全全扫；
        - {"source_missing": True}：全部选中项均已确定移出/消失；
        - {"files": ..., "empty_dirs": ..., "skipped": ..., "dir_ids": ..., "root_names": ..., "changed": ...}。
        """
        selection = [i for i in local.get("selection") or [] if isinstance(i, dict) and i.get("id")]
        if not selection:
            return {"source_missing": True}
        default = str(local.get("parent_id") or "0")
        old_dir_ids = {
            k: str(v) for k, v in (local.get("dir_ids") or {}).items()
            if isinstance(k, str) and k and v not in (None, "")
        }
        old_roots = self._known_root_names(local)
        watch_dir_by_id = {wid: is_dir for _, is_dir, wid, _ in _watch_entries(local) if wid}
        dir_id_vals = set(old_dir_ids.values())

        try:
            drive = await self.svc.ctx.get_drive(local["drive_id"])
            get_ancestors = host_method(drive, "get_ancestors")
            list_files_flat = host_method(drive, "list_files_flat")
            list_files = host_method(drive, "list_files")
            has_flat_detail = optional_host_method(drive, "list_files_flat_detail") is not None
            has_detail = optional_host_method(drive, "list_files_detail") is not None

            # 1) 父目录状态缓存：新宿主（has_flat_detail）懒校验，单目录定时检查从 4 次压至 1 次；
            # 中间宿主保持先批量核验非根父目录链
            parent_ok: Dict[str, bool] = {"0": True}
            if not has_flat_detail:
                for parent in {str(i.get("parent_id") or default) for i in selection}:
                    if parent == "0":
                        parent_ok[parent] = True
                    else:
                        p_items = _chain_items(await get_ancestors(parent))
                        parent_ok[parent] = bool(p_items and p_items[-1][0] == parent)

            listings: Dict[str, Dict[str, Any]] = {}
            verified_single_parents: Set[str] = set()

            async def _ensure_parent_ok(parent_id: str) -> bool:
                if parent_id in parent_ok:
                    return parent_ok[parent_id]
                if has_detail:
                    try:
                        await _list_parent_verified(parent_id)
                        parent_ok[parent_id] = True
                    except UserError as exc:
                        if getattr(exc, "status", 0) != 502:
                            raise
                        parent_ok[parent_id] = False
                    return parent_ok[parent_id]
                p_items = _chain_items(await get_ancestors(parent_id))
                parent_ok[parent_id] = bool(p_items and p_items[-1][0] == parent_id)
                return parent_ok[parent_id]

            async def _list_parent_verified(parent_id: str) -> Dict[str, Any]:
                if parent_id not in listings:
                    if has_detail:
                        try:
                            rows, _anc = await list_with_ancestors(drive, parent_id, strict_ancestors=True)
                        except UserError:
                            parent_ok[parent_id] = False
                            raise
                        except Exception as exc:  # noqa: BLE001
                            if is_auth_error(exc) or is_rate_limit_error(exc):
                                raise
                            if parent_id != "0":
                                parent_ok[parent_id] = False
                                raise UserError(EMPTY_CHAIN, 502) from None
                            raise
                        parent_ok[parent_id] = True
                        if parent_id != "0":
                            verified_single_parents.add(parent_id)
                        listings[parent_id] = {str(getattr(f, "id", "")): f for f in rows}
                    else:
                        if parent_id != "0" and not parent_ok.get(parent_id, False):
                            raise UserError(EMPTY_CHAIN, 502)
                        rows = await list_files(parent_id)
                        if parent_id != "0":
                            p_post = _chain_items(await get_ancestors(parent_id))
                            if not p_post or p_post[-1][0] != parent_id:
                                raise UserError(EMPTY_CHAIN, 502)
                            verified_single_parents.add(parent_id)
                        listings[parent_id] = {str(getattr(f, "id", "")): f for f in rows}
                return listings[parent_id]

            # 2) 遍历选中项：新宿主 1 次 list_files_flat_detail 原子完成归属校验与平铺拉取；
            # 中间宿主保持前置归属核验 + list_files_flat + 后置归属核验
            seen_ids: Set[str] = set()
            found_existing = 0
            healthy_dirs: List[Tuple[str, str, str, List[Any]]] = []
            healthy_files: List[Tuple[Any, str]] = []
            skipped: List[Dict[str, str]] = []
            scanned_roots: Dict[str, str] = {}
            seen_root_names: Set[str] = set()
            any_multi_page = False
            flat_cap = min(max(rc.MAX_ITEMS * 2, 10000), HOST_FLAT_MAX_ITEMS)
            total_raw_seen = 0

            for entry in selection:
                eid = str(entry["id"]).strip()
                if not eid or eid in seen_ids:
                    continue
                seen_ids.add(eid)
                parent = str(entry.get("parent_id") or default)
                label = str(entry.get("name") or eid)
                if eid == "0":
                    skipped.append({"path": label, "reason": "不能直接选择网盘根目录，已跳过"})
                    continue

                # 兼容旧记录 selection 缺 is_dir 字段，并防止旧记录/外部请求误标 is_dir=False 导致目录被跳过（P1-6）
                is_dir: Optional[bool] = entry["is_dir"] if isinstance(entry.get("is_dir"), bool) else None
                if is_dir is None and eid in watch_dir_by_id:
                    is_dir = watch_dir_by_id[eid]
                if is_dir is None and eid in dir_id_vals:
                    is_dir = True
                resolved_info: Any = None
                if is_dir is not True:
                    if await _ensure_parent_ok(parent):
                        resolved_info = (await _list_parent_verified(parent)).get(eid)
                        if resolved_info is None:
                            skipped.append({"path": label, "reason": "在所在目录中找不到，已跳过"})
                            continue
                        is_dir = bool(getattr(resolved_info, "is_dir", False))
                    else:
                        # 父目录失效：未知类型且自身完整链证明是已移出目录则跳过，显式单文件直接报 502
                        if is_dir is None:
                            probe = _chain_items(await get_ancestors(eid))
                            if probe and probe[-1][0] == eid:
                                act_p = probe[-2][0] if len(probe) >= 2 else "0"
                                if act_p != parent:
                                    skipped.append({"path": label, "reason": "目录已移出原上级目录，已跳过"})
                                    continue
                        raise UserError(EMPTY_CHAIN, 502)

                if is_dir and has_flat_detail:
                    # 新宿主快路径：1 次 list_files_flat_detail 原子校验归属 + 拉取平铺列表
                    try:
                        raw_files, r_items = await list_flat_with_ancestors(
                            drive, eid, max_items=flat_cap, strict_ancestors=True,
                        )
                    except (HostTooOld, asyncio.CancelledError):
                        raise
                    except Exception as exc:  # noqa: BLE001
                        if is_auth_error(exc):
                            raise UserError("115 登录已失效，请重新登录后再试", 401) from None
                        if is_rate_limit_error(exc):
                            raise UserError(str(exc) or "115 接口触发频率限制，请稍等几分钟再试", 429) from None
                        if is_list_limit_error(exc):
                            r_chk = _chain_items(await get_ancestors(eid))
                            act_chk = r_chk[-2][0] if len(r_chk) >= 2 else "0"
                            if not r_chk or r_chk[-1][0] != eid:
                                raise UserError(EMPTY_CHAIN, 502) from None
                            if act_chk != parent:
                                skipped.append({"path": label, "reason": "目录已移出原上级目录，已跳过"})
                                continue
                            return {"fallback_full": True}
                        # 平铺失败（如目录已删除回落根盘）：核实父目录确认删除/移出/文件误标
                        if await _ensure_parent_ok(parent):
                            resolved_info = (await _list_parent_verified(parent)).get(eid)
                            if resolved_info is None:
                                skipped.append({"path": label, "reason": "在所在目录中找不到，已跳过"})
                                continue
                            if not getattr(resolved_info, "is_dir", False):
                                found_existing += 1
                                fname = str(getattr(resolved_info, "name", "") or "")
                                if fname and not rc.segment_error(fname):
                                    scanned_roots[eid] = fname
                                healthy_files.append((resolved_info, parent))
                                continue
                        else:
                            probe = _chain_items(await get_ancestors(eid))
                            if probe and probe[-1][0] == eid:
                                act_p = probe[-2][0] if len(probe) >= 2 else "0"
                                if act_p != parent:
                                    skipped.append({"path": label, "reason": "目录已移出原上级目录，已跳过"})
                                    continue
                        if isinstance(exc, UserError):
                            raise
                        raise UserError(f"平铺读取连载目录失败：{exc}", 502) from None
                    if not r_items or r_items[-1][0] != eid:
                        raise UserError(EMPTY_CHAIN, 502)
                    actual_parent = r_items[-2][0] if len(r_items) >= 2 else "0"
                    if actual_parent != parent:
                        skipped.append({"path": label, "reason": "目录已移出原上级目录，已跳过"})
                        continue
                    parent_ok[parent] = True
                    found_existing += 1
                    root_name = r_items[-1][1]
                    err = rc.segment_error(root_name)
                    if err:
                        skipped.append({"path": root_name, "reason": f"名称不支持（{err}）"})
                        continue
                    perr = rc.path_limit_error(root_name)
                    if perr:
                        raise UserError(
                            f"无法同步：目录「{rc.short_path(root_name, 200)}」{perr}，请缩短名称或减少层级"
                        )
                    if root_name in seen_root_names:
                        return {"fallback_full": True}
                    seen_root_names.add(root_name)
                    prev_root = old_roots.get(eid)
                    if prev_root and prev_root != root_name:
                        return {"fallback_full": True}
                    if len(raw_files) >= POLL_MULTI_PAGE_THRESHOLD:
                        any_multi_page = True
                    total_raw_seen += len(raw_files)
                    if total_raw_seen > flat_cap:
                        return {"fallback_full": True}
                    scanned_roots[eid] = root_name
                    healthy_dirs.append((eid, parent, root_name, raw_files))
                elif is_dir:
                    r_items = _chain_items(await get_ancestors(eid))
                    if not r_items or r_items[-1][0] != eid:
                        raise UserError(EMPTY_CHAIN, 502)
                    actual_parent = r_items[-2][0] if len(r_items) >= 2 else "0"
                    if actual_parent != parent:
                        skipped.append({"path": label, "reason": "目录已移出原上级目录，已跳过"})
                        continue
                    if parent != "0" and not parent_ok.get(parent, False):
                        raise UserError(EMPTY_CHAIN, 502)
                    found_existing += 1
                    root_name = r_items[-1][1]
                    err = rc.segment_error(root_name)
                    if err:
                        skipped.append({"path": root_name, "reason": f"名称不支持（{err}）"})
                        continue
                    perr = rc.path_limit_error(root_name)
                    if perr:
                        raise UserError(
                            f"无法同步：目录「{rc.short_path(root_name, 200)}」{perr}，请缩短名称或减少层级"
                        )
                    if root_name in seen_root_names:
                        return {"fallback_full": True}
                    seen_root_names.add(root_name)
                    prev_root = old_roots.get(eid)
                    if prev_root and prev_root != root_name:
                        return {"fallback_full": True}
                    try:
                        raw_files = await list_files_flat(eid, max_items=flat_cap)
                    except Exception as exc:  # noqa: BLE001
                        if is_auth_error(exc):
                            raise UserError("115 登录已失效，请重新登录后再试", 401) from None
                        if is_rate_limit_error(exc):
                            raise UserError(str(exc) or "115 接口触发频率限制，请稍等几分钟再试", 429) from None
                        if is_list_limit_error(exc):
                            # 先复核根目录未失效回落；确认为真实超大目录再回退全扫精确计有效文件数
                            r_chk = _chain_items(await get_ancestors(eid))
                            act_chk = r_chk[-2][0] if len(r_chk) >= 2 else "0"
                            if not r_chk or r_chk[-1][0] != eid or act_chk != parent or r_chk[-1][1] != root_name:
                                raise UserError(EMPTY_CHAIN, 502) from None
                            return {"fallback_full": True}
                        raise UserError(f"平铺读取连载目录失败：{exc}", 502) from None
                    # 后置归属复核：防止翻页期间根目录被删/移走/改名导致越界发布
                    r_post = _chain_items(await get_ancestors(eid))
                    if not r_post or r_post[-1][0] != eid:
                        raise UserError(EMPTY_CHAIN, 502)
                    post_parent = r_post[-2][0] if len(r_post) >= 2 else "0"
                    if post_parent != parent or r_post[-1][1] != root_name:
                        raise UserError(
                            f"定时扫描期间目录「{rc.short_path(root_name, 200)}」的位置已变化，请稍后重试", 502
                        )
                    if len(raw_files) >= POLL_MULTI_PAGE_THRESHOLD:
                        any_multi_page = True
                    total_raw_seen += len(raw_files)
                    if total_raw_seen > flat_cap:
                        return {"fallback_full": True}
                    scanned_roots[eid] = root_name
                    healthy_dirs.append((eid, parent, root_name, raw_files))
                else:
                    info = resolved_info if resolved_info is not None else (await _list_parent_verified(parent)).get(eid)
                    if info is None:
                        skipped.append({"path": label, "reason": "在所在目录中找不到，已跳过"})
                        continue
                    found_existing += 1
                    fname = str(getattr(info, "name", "") or "")
                    if fname and not rc.segment_error(fname):
                        scanned_roots[eid] = fname
                    healthy_files.append((info, parent))

            if not found_existing:
                return {"source_missing": True}
            if not healthy_dirs and not healthy_files:
                # P1-5：源存在但名称不支持（不可发布），绝不误标永久 source_missing=True
                return {
                    "files": [], "empty_dirs": [], "skipped": skipped,
                    "dir_ids": {}, "root_names": scanned_roots,
                }

            # 3) 按健康根目录还原相对路径：复用 old_dir_ids 缓存，未知 cid 补查 1 次完整祖先链
            root_meta_by_id: Dict[str, Tuple[str, str]] = {}
            dir_cid_to_rel: Dict[str, Dict[str, str]] = {}
            verified_cids: Set[str] = set()
            healthy_root_names = {rn for _, _, rn, _ in healthy_dirs}
            new_dir_ids: Dict[str, str] = {
                k: v for k, v in old_dir_ids.items()
                if k.split("/", 1)[0] in healthy_root_names
            }

            def _apply_rel_rename(rid: str, cid: str, new_rel: str) -> bool:
                """P1-3：目录路径发生改名/移动时，同步修正该目录及受影响后代的缓存路径。"""
                cmap = dir_cid_to_rel[rid]
                old_rel = cmap.get(cid)
                if not old_rel or old_rel == new_rel:
                    cmap[cid] = new_rel
                    new_dir_ids[new_rel] = cid
                    return False
                old_prefix = old_rel + "/"
                if new_dir_ids.get(old_rel) == cid:
                    new_dir_ids.pop(old_rel, None)
                cmap[cid] = new_rel
                new_dir_ids[new_rel] = cid
                for d_cid, d_rel in list(cmap.items()):
                    if d_cid != cid and d_cid not in verified_cids and d_rel.startswith(old_prefix):
                        migrated = new_rel + "/" + d_rel[len(old_prefix):]
                        if new_dir_ids.get(d_rel) == d_cid:
                            new_dir_ids.pop(d_rel, None)
                        cmap[d_cid] = migrated
                        new_dir_ids[migrated] = d_cid
                for k_rel, k_cid in list(new_dir_ids.items()):
                    if k_rel.startswith(old_prefix) and k_cid not in verified_cids:
                        migrated = new_rel + "/" + k_rel[len(old_prefix):]
                        new_dir_ids.pop(k_rel, None)
                        new_dir_ids.setdefault(migrated, k_cid)
                return True

            def _sync_verified_chain(rid: str, c_items: List[Tuple[str, str]]) -> bool:
                root_idx = next(i for i, (c, _) in enumerate(c_items) if c == rid)
                changed = False
                for k in range(root_idx + 1, len(c_items)):
                    anc_cid = c_items[k][0]
                    anc_rel = "/".join(name for _, name in c_items[root_idx:k + 1])
                    if _apply_rel_rename(rid, anc_cid, anc_rel):
                        changed = True
                    verified_cids.add(anc_cid)
                return changed

            for root_id, expected_parent, root_name, raw_files in healthy_dirs:
                root_meta_by_id[root_id] = (expected_parent, root_name)
                cid_to_rel: Dict[str, str] = {root_id: root_name}
                dir_cid_to_rel[root_id] = cid_to_rel
                new_dir_ids[root_name] = root_id
                verified_cids.add(root_id)
                for rel, did in old_dir_ids.items():
                    if rel.startswith(root_name + "/") and did != root_id:
                        cid_to_rel.setdefault(did, rel)
                unknown_cids: Set[str] = set()
                for f in raw_files:
                    dcid = str(getattr(f, "parent_id", "") or "").strip()
                    if not dcid:
                        raise UserError("网盘返回了缺少直属目录 ID 的文件记录，稍后重试", 502)
                    if dcid not in cid_to_rel:
                        unknown_cids.add(dcid)
                for ucid in sorted(unknown_cids):
                    c_items = _chain_items(await get_ancestors(ucid))
                    if c_items:
                        r_idx_u = next((i for i, (cid, _) in enumerate(c_items) if cid == root_id), -1)
                        if r_idx_u >= 0 and any(rc.segment_error(name) for _, name in c_items[r_idx_u:]):
                            return {"fallback_full": True}
                    rel_dir = self._resolve_verified_subpath(
                        c_items, ucid, root_id, expected_parent, root_name, new_dir_ids,
                    )
                    cid_to_rel[ucid] = rel_dir
                    _sync_verified_chain(root_id, c_items)

            def _build_files() -> Optional[Tuple[List[Dict[str, Any]], List[Dict[str, str]]]]:
                built: List[Dict[str, Any]] = []
                local_skipped = list(skipped)
                used: Dict[str, str] = {}
                for _, _, root_name, _ in healthy_dirs:
                    used[root_name] = "dir"
                for root_id, _, _, raw_files in healthy_dirs:
                    cmap = dir_cid_to_rel[root_id]
                    for f in raw_files:
                        rel_dir = cmap.get(str(getattr(f, "parent_id", "") or "").strip())
                        if rel_dir:
                            segs = rel_dir.split("/")
                            for k in range(1, len(segs) + 1):
                                used["/".join(segs[:k])] = "dir"
                candidates: List[Tuple[str, str, Any, str]] = []
                seen_cand_paths: Set[str] = set()
                for root_id, _, _, raw_files in healthy_dirs:
                    cmap = dir_cid_to_rel[root_id]
                    for f in raw_files:
                        dcid = str(getattr(f, "parent_id", "") or "").strip()
                        rel_dir = cmap[dcid]
                        fname = str(getattr(f, "name", "") or "")
                        rel_path = f"{rel_dir}/{fname}"
                        if rel_path in seen_cand_paths:
                            return None                # P2-3：出现同名文件冲突时回退全扫，与 scan_selection 规则完全一致
                        seen_cand_paths.add(rel_path)
                        candidates.append((rel_path, str(getattr(f, "id", "") or ""), f, dcid))
                for info, parent in healthy_files:
                    fname = str(getattr(info, "name", "") or "")
                    if fname in seen_cand_paths:
                        return None                    # P2-3：顶层跨目录同名文件冲突，回退全扫保持原选择顺序
                    seen_cand_paths.add(fname)
                    candidates.append((fname, str(getattr(info, "id", "") or ""), info, parent))
                candidates.sort(key=lambda item: (item[0], item[1]))
                for rel_path, fid_str, info, dcid in candidates:
                    fname = str(getattr(info, "name", "") or "")
                    serr = rc.segment_error(fname)
                    if serr:
                        local_skipped.append({"path": rel_path, "reason": f"名称不支持（{serr}）"})
                        continue
                    if used.get(rel_path):
                        local_skipped.append({"path": rel_path, "reason": "同名冲突，已跳过"})
                        continue
                    sha1 = file_sha1(info)
                    if not sha1:
                        local_skipped.append({"path": rel_path, "reason": "缺少 SHA1"})
                        continue
                    pickcode = file_pickcode(info)
                    if not pickcode:
                        local_skipped.append({"path": rel_path, "reason": "缺少 pickcode"})
                        continue
                    size = getattr(info, "size", 0)
                    if not isinstance(size, int) or isinstance(size, bool) or size < 0:
                        local_skipped.append({"path": rel_path, "reason": "文件大小异常"})
                        continue
                    perr = rc.path_limit_error(rel_path)
                    if perr:
                        raise UserError(
                            f"无法创建分享：文件「{rc.short_path(rel_path, 200)}」{perr}（接收方会拒绝这样的清单），"
                            "请缩短名称 / 减少目录层级，或不选这个文件",
                            extra={"path": rel_path},
                        )
                    if len(built) >= rc.MAX_ITEMS:
                        raise UserError(f"文件数超过单个分享 {rc.MAX_ITEMS} 个的上限，请分批创建")
                    used[rel_path] = "file"
                    built.append({
                        "path": rel_path, "size": size, "sha1": sha1, "pickcode": pickcode,
                        "name": fname, "file_id": fid_str, "parent_id": dcid,
                    })
                return built, local_skipped

            built_res = _build_files()
            if built_res is None:
                return {"fallback_full": True}
            files, built_skipped = built_res
            current = _content(v for v in (local.get("ids") or {}).values() if isinstance(v, dict))
            scanned = _content(files)

            # 4) 仅在发生变更时：多页删除防漂移复核 + 变动子目录顺手纠偏
            if scanned != current:
                removed = current - scanned
                if any_multi_page and removed:
                    removed_by_dir: Dict[str, Set[Tuple[str, int, str]]] = {}
                    for rpath, rsize, rsha1 in removed:
                        rdir, _, rname = rpath.rpartition("/")
                        if not rdir:
                            continue
                        removed_by_dir.setdefault(rdir, set()).add((rname, rsize, rsha1))
                    if len(removed_by_dir) > MAX_POLL_MISSING_DIRS:
                        return {"fallback_full": True}
                    root_by_name = {rn: (rid, ep) for rid, ep, rn, _ in healthy_dirs}
                    for rdir, missing_sigs in removed_by_dir.items():
                        top_name = rdir.split("/", 1)[0]
                        if top_name not in root_by_name:
                            continue
                        rid, ep = root_by_name[top_name]
                        dcid = old_dir_ids.get(rdir) or (rid if rdir == top_name else None)
                        if not dcid:
                            return {"fallback_full": True}
                        if has_detail:
                            try:
                                live_children, anc_detail = await list_with_ancestors(
                                    drive, dcid, strict_ancestors=True,
                                )
                            except Exception as exc:  # noqa: BLE001
                                if is_auth_error(exc):
                                    raise UserError("115 登录已失效，请重新登录后再试", 401) from None
                                if is_rate_limit_error(exc):
                                    raise UserError(str(exc) or "115 接口触发频率限制，请稍等几分钟再试", 429) from None
                                return {"fallback_full": True}
                            pre_c = anc_detail or []
                            if not pre_c or pre_c[-1][0] != dcid:
                                return {"fallback_full": True}
                            r_idx = next((i for i, (c, _) in enumerate(pre_c) if c == rid), -1)
                            if r_idx < 0 or (pre_c[r_idx - 1][0] if r_idx > 0 else "0") != ep:
                                continue
                            actual_rel_pre = "/".join(name for _, name in pre_c[r_idx:])
                            if actual_rel_pre != rdir:
                                effective_missing = {
                                    (rn, rs, rh) for rn, rs, rh in missing_sigs
                                    if (f"{actual_rel_pre}/{rn}", rs, rh) not in scanned
                                }
                                if not effective_missing:
                                    continue
                            else:
                                effective_missing = missing_sigs
                        else:
                            pre_c = _chain_items(await get_ancestors(dcid))
                            if not pre_c or pre_c[-1][0] != dcid:
                                # P1-2：历史子目录可能已被整目录删除，绝不永久卡 502，回退安全全扫确认真实删除或临时异常
                                return {"fallback_full": True}
                            # 若该目录本身已移出 root_id，文件确实已离开
                            r_idx = next((i for i, (c, _) in enumerate(pre_c) if c == rid), -1)
                            if r_idx < 0 or (pre_c[r_idx - 1][0] if r_idx > 0 else "0") != ep:
                                continue
                            # P1-R2-1：若历史子目录已改名/迁移到新相对路径（例如同轮新增未知下级目录已发现改名），
                            # 已出现在 scanned 新路径下的文件并非丢失，只核对迁移后仍缺失的条目
                            actual_rel_pre = "/".join(name for _, name in pre_c[r_idx:])
                            if actual_rel_pre != rdir:
                                effective_missing = {
                                    (rn, rs, rh) for rn, rs, rh in missing_sigs
                                    if (f"{actual_rel_pre}/{rn}", rs, rh) not in scanned
                                }
                                if not effective_missing:
                                    continue
                            else:
                                effective_missing = missing_sigs
                            live_children = await list_files(dcid)
                            post_c = _chain_items(await get_ancestors(dcid))
                            if not post_c or post_c[-1][0] != dcid:
                                return {"fallback_full": True}
                            p_idx = next((i for i, (c, _) in enumerate(post_c) if c == rid), -1)
                            if p_idx < 0 or (post_c[p_idx - 1][0] if p_idx > 0 else "0") != ep:
                                continue
                            actual_rel_post = "/".join(name for _, name in post_c[p_idx:])
                            if actual_rel_post != actual_rel_pre:
                                return {"fallback_full": True}
                        for child in live_children:
                            if getattr(child, "is_dir", False):
                                continue
                            csig = (str(getattr(child, "name", "") or ""),
                                    getattr(child, "size", 0), file_sha1(child))
                            if csig in effective_missing:
                                raise UserError("定时平铺翻页期间目录发生并发变动，稍后重试", 502)

                # P1-3：变动目录顺手复核（覆盖新增文件所在目录 + 发生删除目录树下仍有残留文件的目录）
                added_paths = {p for p, _, _ in (scanned - current)}
                removed_dirs = {p.rpartition("/")[0] for p, _, _ in removed if "/" in p}

                def _under_removed_dir(fdir: str) -> bool:
                    cur = fdir
                    while cur:
                        if cur in removed_dirs:
                            return True
                        cur = cur.rpartition("/")[0]
                    return False

                touched_by_root: Dict[str, Set[str]] = {}
                for f in files:
                    fdir = f["path"].rpartition("/")[0]
                    if f["path"] not in added_paths and not _under_removed_dir(fdir):
                        continue
                    dcid = f["parent_id"]
                    if dcid in verified_cids:
                        continue
                    top_name = f["path"].split("/", 1)[0]
                    for rid, _, rn, _ in healthy_dirs:
                        if rn == top_name and dcid in dir_cid_to_rel[rid]:
                            touched_by_root.setdefault(rid, set()).add(dcid)
                            break
                total_touched = sum(len(s) for s in touched_by_root.values())
                if total_touched > MAX_POLL_VERIFY_DIRS:
                    # P1-3：超过顺手纠偏预算时绝不静默跳过，回退安全全扫
                    return {"fallback_full": True}
                rebuilt_needed = False
                if total_touched > 0:
                    for rid, tcids in touched_by_root.items():
                        ep, rn = root_meta_by_id[rid]
                        for tcid in sorted(tcids):
                            c_items = _chain_items(await get_ancestors(tcid))
                            if c_items:
                                r_idx_t = next((i for i, (cid, _) in enumerate(c_items) if cid == rid), -1)
                                if r_idx_t >= 0 and any(rc.segment_error(name) for _, name in c_items[r_idx_t:]):
                                    return {"fallback_full": True}
                            self._resolve_verified_subpath(
                                c_items, tcid, rid, ep, rn, new_dir_ids,
                            )
                            if _sync_verified_chain(rid, c_items):
                                rebuilt_needed = True
                if rebuilt_needed:
                    built_res2 = _build_files()
                    if built_res2 is None:
                        return {"fallback_full": True}
                    files, built_skipped = built_res2

            # P0-R2-1：仅保留本轮快照中实际有文件存在的目录及健康根目录，剔除已移出/消失内部子目录的旧 cid
            active_dir_ids: Dict[str, str] = {}
            for root_id, _, root_name, _ in healthy_dirs:
                active_dir_ids[root_name] = root_id
            for f in files:
                fdir = f["path"].rpartition("/")[0]
                if not fdir:
                    continue
                if fdir in new_dir_ids:
                    active_dir_ids[fdir] = new_dir_ids[fdir]
                elif f.get("parent_id"):
                    active_dir_ids[fdir] = str(f["parent_id"])
                cur_d = fdir.rpartition("/")[0]
                while cur_d:
                    if cur_d in new_dir_ids:
                        active_dir_ids[cur_d] = new_dir_ids[cur_d]
                    cur_d = cur_d.rpartition("/")[0]

            cached_manifest = self.svc.gstore.load_post_file(local.get("_gid", ""), "manifests", local.get("_pid", ""))
            if "empty_dirs" in local:
                old_empty = list(local.get("empty_dirs") or [])
            elif isinstance(cached_manifest, dict) and isinstance(cached_manifest.get("manifest"), dict):
                old_empty = list(cached_manifest["manifest"].get("empty_dirs") or [])
            else:
                old_empty = []
            kept_empty = [
                d for d in old_empty
                if isinstance(d, str) and d and d.split("/", 1)[0] in healthy_root_names
            ]
            empty_dirs = _empty_dirs_after(kept_empty, files)
            return {
                "files": files,
                "empty_dirs": empty_dirs,
                "skipped": built_skipped,
                "dir_ids": active_dir_ids,
                "root_names": scanned_roots,
            }
        except (UserError, asyncio.CancelledError):
            raise
        except HostTooOld as exc:
            raise UserError(exc.message) from None
        except Exception as exc:  # noqa: BLE001
            if is_auth_error(exc):
                raise UserError("115 登录已失效，请重新登录后再试", 401) from None
            if is_rate_limit_error(exc):
                raise UserError(str(exc) or "115 接口触发频率限制，请稍等几分钟再试", 429) from None
            raise UserError(f"定时读取连载目录失败：{exc}", 502) from None

    @staticmethod
    def _resolve_verified_subpath(
        c_items: List[Tuple[str, str]], target_cid: str,
        root_id: str, expected_parent: str, root_name: str,
        dir_ids_out: Dict[str, str],
    ) -> str:
        """校验子目录完整祖先链（expected_parent -> root_id -> ... -> target_cid），返回相对路径并写入 dir_ids_out。"""
        if not c_items or c_items[-1][0] != target_cid:
            raise UserError(f"无法校验子目录（cid={target_cid}）的归属，请稍后重试", 502)
        idx = next((i for i, (cid, _) in enumerate(c_items) if cid == root_id), -1)
        if idx < 0:
            raise UserError(f"子目录（cid={target_cid}）已不在原连载根目录内，请稍后重试", 502)
        actual_root_parent = c_items[idx - 1][0] if idx > 0 else "0"
        if actual_root_parent != expected_parent or c_items[idx][1] != root_name:
            raise UserError(f"子目录（cid={target_cid}）所属根目录位置或名称已变化，请稍后重试", 502)
        sub_segs = [name for _, name in c_items[idx:]]
        for seg in sub_segs:
            serr = rc.segment_error(seg)
            if serr:
                raise UserError(f"目录「{rc.short_path('/'.join(sub_segs), 200)}」名称不支持（{serr}）")
        rel_dir = "/".join(sub_segs)
        perr = rc.path_limit_error(rel_dir)
        if perr:
            raise UserError(f"无法创建分享：目录「{rc.short_path(rel_dir, 200)}」{perr}，请缩短名称 / 减少目录层级")
        for k in range(idx, len(c_items)):
            prefix = "/".join(name for _, name in c_items[idx:k + 1])
            dir_ids_out[prefix] = c_items[k][0]
        return rel_dir

    async def _run_poll_locked(self, gid: str, pid: str) -> Dict[str, Any]:
        key = (gid, pid)
        local = self._load(gid, pid)
        if local is None or not _pollable(local) or self.svc.groups.get(gid, {}).get("status") != "active":
            self._clear_poll_failures(key)
            return {"changed": False, "skipped": True}
        now = int(self.svc.clock())
        base_epoch = _source_epoch(local)
        base_sig = _source_sig(local)
        # 存在未完成的监听补偿（auto_sync=True 场景）或多选同名根时，直接走持锁内部全扫（不重入单帖锁）
        if ((local.get("auto_sync") and (local.get("watch_dirty") or local.get("needs_resync")))
                or local.get("needs_resync")
                or _has_duplicate_roots(local)):
            return await self._run_full_locked(
                gid, pid, local=local, auto=True, now=now, batch=None,
                cancel_covered=lambda: None, is_poll=True, use_flat=False,
            )

        republish_fn = self.svc.publisher.republish
        try:
            base_rev, live_base_items, rparams, accepts_expected_rev = await self._fetch_base_rev(
                gid, pid, republish_fn,
            )
        except UserError as exc:
            status = getattr(exc, "status", 0)
            if status not in TEMP_STATUSES and (_is_limit(exc) or status in (403, 404)):
                self._stop(gid, pid, base_sig, exc, now)
                return {"changed": False, "error": str(exc), "stopped": True}
            return self._poll_temp_fail(gid, pid, base_sig, exc, now)

        probe_local = {**local, "_gid": gid, "_pid": pid}
        try:
            res = await self._scan_flat_source(probe_local)
        except UserError as exc:
            if getattr(exc, "status", 0) not in TEMP_STATUSES and _is_limit(exc):
                self._stop(gid, pid, base_sig, exc, now)
                return {"changed": False, "error": str(exc), "stopped": True}
            return self._poll_temp_fail(gid, pid, base_sig, exc, now)

        if res.get("fallback_full"):
            return await self._run_full_locked(
                gid, pid, local=local, auto=True, now=now, batch=None,
                cancel_covered=lambda: None, is_poll=True, use_flat=False,
            )
        if res.get("source_missing"):
            self._clear_retries(key)
            self._clear_poll_failures(key)
            fresh = self._fresh_if_same_source(gid, pid, base_sig)
            if fresh is None:
                return {"changed": False, "skipped": True}
            fresh.update(source_missing=True, last_scan_at=now, last_poll_at=now)
            self._save(gid, pid, fresh)
            self._alert(gid, pid, "连载源目录已不存在（可能被移动或删除），已停止自动同步")
            return {"changed": False, "source_missing": True}

        files = res["files"]
        empty_dirs = res["empty_dirs"]
        skipped = res["skipped"]
        new_dir_ids = res["dir_ids"]
        scanned_roots = res["root_names"]
        # P0-R2-1：提交前即按已核验快照收敛失效监听根与已移出内部子目录缓存，即使后续空清单或发布 502 也不放行旧 Hook
        self._prune_stale_scope_before_publish(
            gid, pid, base_sig, set(scanned_roots.keys()), new_dir_ids,
        )
        current = _content(v for v in (local.get("ids") or {}).values() if isinstance(v, dict))
        scanned = _content(files)

        if scanned == current:
            fresh = self._fresh_if_same_source(gid, pid, base_sig)
            if fresh is None:
                self._clear_poll_failures(key)
                return {"changed": False, "skipped": True}
            known_rev = self._known_rev(gid, pid)
            fresh_content = _content(v for v in (fresh.get("ids") or {}).values() if isinstance(v, dict))
            if (base_rev is not None and known_rev > base_rev) or fresh_content != current:
                return self._poll_temp_fail(
                    gid, pid, base_sig, UserError("资源在定时同步期间已被更新，稍后重试", 409), now,
                )
            cached_manifest = self.svc.gstore.load_post_file(gid, "manifests", pid)
            rev: Optional[int] = None
            m_items: List[Dict[str, Any]] = []
            if live_base_items is not None and base_rev is not None:
                rev = base_rev
                m_items = list(live_base_items)
            elif isinstance(cached_manifest, dict) and isinstance(cached_manifest.get("manifest"), dict):
                r = cached_manifest.get("revision")
                if rc.is_int(r) and r > 0 and r >= known_rev:
                    rev = r
                    m_items = list(cached_manifest["manifest"].get("items") or [])
            if (not fresh.get("seed_stopped") and rev is None and known_rev > 0
                    and callable(getattr(self.svc, "load_manifest", None))):
                try:
                    info, live_manifest = await self.svc.load_manifest(gid, pid)
                    if rc.is_int(info.get("revision")) and info["revision"] > 0:
                        rev = info["revision"]
                        m_items = list(live_manifest.get("items") or [])
                except UserError as exc:
                    return self._poll_temp_fail(gid, pid, base_sig, exc, now)
            fresh = self._fresh_if_same_source(gid, pid, base_sig)
            if fresh is None:
                self._clear_poll_failures(key)
                return {"changed": False, "skipped": True}
            latest_known = self._known_rev(gid, pid)
            fresh_content = _content(v for v in (fresh.get("ids") or {}).values() if isinstance(v, dict))
            if (fresh_content != current
                    or (base_rev is not None and latest_known > base_rev)
                    or (rev is not None and latest_known > rev)
                    or (base_rev is not None and rev is not None and rev != base_rev)):
                return self._poll_temp_fail(
                    gid, pid, base_sig, UserError("资源在定时同步期间已被更新，稍后重试", 409), now,
                )
            if rev is not None and m_items:
                fresh_by_path = {f["path"]: f for f in files if isinstance(f, dict) and f.get("path")}
                self._refresh_seeding_coords(gid, pid, base_sig, rev, m_items, fresh_by_path, full=True)
            self._clear_poll_failures(key)
            fresh["last_poll_at"] = now
            fresh["last_scan_at"] = now
            if scanned_roots:
                self._prune_inactive_watches(gid, pid, fresh, set(scanned_roots.keys()))
                active_names = set(scanned_roots.values())
                merged_dirs = {
                    k: str(v) for k, v in (fresh.get("dir_ids") or {}).items()
                    if isinstance(k, str) and k and v not in (None, "")
                    and k.split("/", 1)[0] in active_names
                }
                merged_dirs.update(new_dir_ids)
                fresh["dir_ids"] = merged_dirs
            elif new_dir_ids:
                merged_dirs = {
                    k: str(v) for k, v in (fresh.get("dir_ids") or {}).items()
                    if isinstance(k, str) and k and v not in (None, "")
                }
                merged_dirs.update(new_dir_ids)
                fresh["dir_ids"] = merged_dirs
            self._save(gid, pid, fresh)
            return {"changed": False}

        if not files:
            return self._poll_temp_fail(
                gid, pid, base_sig,
                UserError("没有可发布的文件（目录为空，或文件缺少 SHA1 / pickcode）", 400), now,
            )

        added, removed = len(scanned - current), len(current - scanned)
        summary = f"定时同步：新增 {added} 个文件" + (f"、移除 {removed} 个" if removed else "")
        if not added and not removed:
            summary = "定时同步：更新文件清单"
        republish_kwargs: Dict[str, Any] = {
            "change_summary": summary,
            "scanned": (files, empty_dirs, skipped),
            "dir_ids": new_dir_ids,
            "expected_source_epoch": base_epoch,
        }
        if base_rev is not None and accepts_expected_rev:
            republish_kwargs["expected_revision"] = base_rev
        if scanned_roots and "root_names" in rparams:
            republish_kwargs["root_names"] = scanned_roots
        if "is_full_scan" in rparams:
            republish_kwargs["is_full_scan"] = False
        if "update_last_poll" in rparams:
            republish_kwargs["update_last_poll"] = True
        try:
            result = await republish_fn(gid, pid, **republish_kwargs)
        except UserError as exc:
            status = getattr(exc, "status", 0)
            if status == 409 and "发布源已变更" in str(exc):
                self._clear_poll_failures(key)
                return {"changed": False, "skipped": True}
            temporary = status in TEMP_STATUSES or status == 409
            if not temporary and _is_limit(exc):
                self._stop(gid, pid, base_sig, exc, now)
                return {"changed": False, "error": str(exc), "stopped": True}
            return self._poll_temp_fail(gid, pid, base_sig, exc, now)
        finally:
            cur_after = self._fresh_if_same_source(gid, pid, base_sig)
            if cur_after is not None and cur_after.get("auto_sync") and _needs_prepare(cur_after):
                self.schedule_watch_retry(gid, pid)
        self._clear_poll_failures(key)
        self.invalidate()
        return {"changed": True, **result}

    async def run_sync(self, gid: str, pid: str, *, auto: bool) -> Dict[str, Any]:
        key = (gid, pid)
        async with self._locks.setdefault(key, asyncio.Lock()):
            self._scanning.add(key)
            try:
                return await self._run_locked(gid, pid, auto=auto)
            finally:
                self._scanning.discard(key)
                self._after_scan(key)

    async def _run_locked(self, gid: str, pid: str, *, auto: bool) -> Dict[str, Any]:
        key = (gid, pid)
        pre_pending = self._pending.get(key) if not auto else None
        batch = self._batches.pop(key, None)
        retry_due = self._retry_due.pop(key, None)
        local = self._load(gid, pid)
        if local is None:
            self._clear_retries(key)
            raise UserError("只能在发布这个资源的设备上同步（本机没有它的发布记录）", 404)
        base_epoch = _source_epoch(local)
        base_sig = _source_sig(local)
        if auto and (not _watchable(local) or self.svc.groups.get(gid, {}).get("status") != "active"):
            self._clear_retries(key)
            return {"changed": False, "skipped": True}
        if auto and batch is not None and batch.source_epoch < base_epoch:
            self._clear_retries(key)
            return {"changed": False, "skipped": True} # P0-2：换源前的旧批直接丢弃

        # P2-3：手动全扫成功且扫描期间没有新事件到达时，作废已被本次全扫覆盖的旧防抖调度
        def _cancel_covered_pending() -> None:
            if (not auto and key not in self._dirty and key not in self._batches
                    and pre_pending is not None and self._pending.get(key) is pre_pending
                    and not pre_pending.done() and pre_pending is not asyncio.current_task()):
                self._pending.pop(key, None)
                pre_pending.cancel()

        # P1-4 / P0-R3-1 / P0-1 / P0-R2-2：手动同步期间若失败 / 取消 / 冲突，恢复仍有效（非空）的自动 Hook 批，
        # 同时将受影响批次降级为至少 Tier 2（核验目录完整归属链 + 单层实时列举），防止已移出目录或单文件越界发布
        def _restore_manual_pending() -> None:
            fresh_cur = self._load(gid, pid)
            if fresh_cur is None:
                return
            cur_epoch = _source_epoch(fresh_cur)
            self._demote_pending_batch(key, cur_epoch)
            if auto:
                return
            if batch is None or (not batch.full and not batch.files and not batch.dirs):
                return
            if cur_epoch != batch.source_epoch:
                return
            batch.demote_files_to_dirs()
            self._restore_batch(key, batch)
            if retry_due is not None and key not in self._retry_due:
                self._retry_due[key] = retry_due
            self._dirty.add(key)

        try:
            now = int(self.svc.clock())
            if auto:
                if retry_due is not None:
                    if self.svc.clock() < retry_due:
                        self._retry_due[key] = retry_due
                        if batch is not None:
                            self._restore_batch(key, batch)
                        self._dirty.add(key)
                        return {"changed": False, "deferred": True}
                elif now - _int(local.get("last_scan_at")) < MIN_SCAN_INTERVAL:
                    if batch is not None:
                        self._restore_batch(key, batch)
                    self._dirty.add(key)       # 锁内统一执行最小间隔：到点后保留批信息补扫
                    return {"changed": False, "deferred": True}
            # 六轮 P1-3：磁盘存在未完成的补偿全扫责任（needs_resync）且本批并非无缺口实时重放时，
            # 强制走全扫以补齐此前遗漏的文件，绝不让普通 Tier 1 增量提前清除 needs_resync
            if auto and local.get("needs_resync") and batch is not None and not batch.live_replay:
                batch.mark_full()
            if auto and batch is not None and not batch.full and (batch.files or batch.dirs):
                try:
                    targeted = await self._run_targeted(gid, pid, local, batch, now)
                    if targeted is not None:
                        self._clear_retries(key)
                        if batch.live_replay:
                            self._clear_resync(gid, pid, base_sig)
                        return targeted
                    batch.mark_full()          # 定点已决定回退全扫：后续若遇临时失败重试时直接全扫
                except UserError as exc:
                    status = getattr(exc, "status", 0)
                    if status == 409 and "发布源已变更" in str(exc):
                        self._clear_retries(key)
                        return {"changed": False, "skipped": True}
                    if status in TEMP_STATUSES or status == 409:
                        return self._temp_fail(gid, pid, base_sig, exc, now, batch=batch)
                    if _is_limit(exc) or status in (403, 404):
                        self._stop(gid, pid, base_sig, exc, now)
                        return {"changed": False, "error": str(exc), "stopped": True}
                    return self._temp_fail(gid, pid, base_sig, exc, now, batch=batch)

            return await self._run_full_locked(
                gid, pid, local=local, auto=auto, now=now, batch=batch,
                cancel_covered=_cancel_covered_pending, is_poll=False,
            )
        except BaseException as exc:
            # P1-4：手动同步遇到非 source_missing 的异常/取消时，恢复尚未执行的自动 Hook 批次
            if not (isinstance(exc, UserError) and getattr(exc, "status", 0) == 404 and "已不存在" in str(exc)):
                _restore_manual_pending()
            raise

    async def _run_full_locked(
        self, gid: str, pid: str, *, local: Dict[str, Any], auto: bool, now: int,
        batch: Optional[_Batch], cancel_covered: Any, is_poll: bool = False,
        use_flat: bool = False,
    ) -> Dict[str, Any]:
        """持单帖锁执行完整安全全扫并提交（Hook 回退全扫 / 手动同步 / 定时平铺回退全扫共用，绝不重入锁）。

        默认 use_flat=False 强制独立递归走盘（一致性回退绝不环回平铺），同时在新宿主上自动经由
        list_files_detail 单次获取目录内容与祖先链，并将 _source_missing 合并为单遍三态扫描。"""
        key = (gid, pid)
        base_epoch = _source_epoch(local)
        base_sig = _source_sig(local)

        def _handle_temp(exc: UserError, retry_batch: Optional[_Batch]) -> Dict[str, Any]:
            if is_poll:
                return self._poll_temp_fail(gid, pid, base_sig, exc, now)
            return self._temp_fail(gid, pid, base_sig, exc, now, batch=retry_batch)

        def _clear_ok() -> None:
            if is_poll:
                self._clear_poll_failures(key)
            else:
                self._clear_retries(key)
                self._clear_poll_failures(key)

        republish_fn = self.svc.publisher.republish
        try:
            base_rev, live_base_items, rparams, accepts_expected_rev = await self._fetch_base_rev(
                gid, pid, republish_fn,
            )
        except UserError as exc:
            status = getattr(exc, "status", 0)
            if not auto:
                raise
            if status in TEMP_STATUSES or status == 409:
                rb = batch if batch is not None else _Batch(base_epoch)
                rb.mark_full()
                return _handle_temp(exc, rb)
            if _is_limit(exc) or status in (403, 404):
                self._stop(gid, pid, base_sig, exc, now)
                return {"changed": False, "error": str(exc), "stopped": True}
            return _handle_temp(exc, batch)

        scanned_dirs: Dict[str, str] = {}
        scanned_roots: Dict[str, str] = {}
        scanned_types: Dict[str, bool] = {}
        scan_status: Dict[str, Any] = {}
        # 四轮 P1-3：仅在开启 Hook 实时同步时开启过渡态事件缓冲，避免仅定时模式写入无效 watch_dirty
        scan_refresh_token: Optional[int] = (
            self.begin_source_refresh(gid, pid, drive_id=local["drive_id"])
            if local.get("is_series") and local.get("auto_sync") and rc.is_int(local.get("drive_id")) else None
        )
        scan_replay = False
        scan_needs_retry = False
        detected_root_renamed = False
        try:
            try:
                if not [i for i in local.get("selection") or [] if isinstance(i, dict) and i.get("id")]:
                    missing = True
                    files, empty_dirs, skipped = [], [], []
                else:
                    files, empty_dirs, skipped = await self._scan_source(
                        local, scanned_dirs, scanned_roots,
                        resolved_types_out=scanned_types,
                        scan_status_out=scan_status,
                        use_flat=use_flat,
                        allow_empty=True,
                    )
                    missing = scan_status.get("status") == "confirmed_missing"
                    if not missing and not files:
                        raise UserError(
                            "没有可发布的文件（目录为空，或文件缺少 SHA1 / pickcode）",
                            extra={"skipped": skipped},
                        )
                if not missing:
                    detected_root_renamed = bool(
                        local.get("is_series")
                        and callable(getattr(self.svc.publisher, "_root_renamed", None))
                        and self.svc.publisher._root_renamed(
                            local.get("watch_paths"), files, scanned_dirs, scanned_roots)
                    )
            except UserError as exc:
                # P0-R3-1：全扫已完整执行并确认目录无有效文件（status=400）时，报错前先收敛目录缓存与暂存批，
                # 防止手动同步异常恢复旧 Hook 批后仍命中陈旧 dir_ids 将已移出子目录越界发布
                if (getattr(exc, "status", 0) == 400 and "没有可发布的文件" in str(exc)
                        and (scanned_roots or scanned_dirs)):
                    self._prune_stale_scope_before_publish(
                        gid, pid, base_sig, set(scanned_roots.keys()), scanned_dirs, extra_batch=batch,
                    )
                if getattr(exc, "status", 0) not in TEMP_STATUSES and _is_limit(exc):
                    self._stop(gid, pid, base_sig, exc, now)
                    if auto:
                        return {"changed": False, "error": str(exc), "stopped": True}
                    raise
                if not auto:
                    raise
                return _handle_temp(exc, batch)
            if missing:
                self._clear_retries(key)
                self._clear_poll_failures(key)
                # P1-3：写回 source_missing 前校验发布源未被并发更换，绝不用旧 local 覆盖新源
                fresh = self._fresh_if_same_source(gid, pid, base_sig)
                if fresh is None:
                    if auto:
                        return {"changed": False, "skipped": True}
                    raise UserError("连载发布源已变更，请重试", 409)
                fresh.update(source_missing=True, last_scan_at=now, last_poll_at=now)
                self._save(gid, pid, fresh)
                self._alert(gid, pid, "连载源目录已不存在（可能被移动或删除），已停止自动同步")
                if auto:
                    return {"changed": False, "source_missing": True}
                raise UserError("连载源目录已不存在（可能被移动或删除），请重新选择要发布的文件", 404)
            current = _content(v for v in (local.get("ids") or {}).values() if isinstance(v, dict))
            scanned = _content(files)
            cached_manifest = self.svc.gstore.load_post_file(gid, "manifests", pid)
            if "empty_dirs" in local:
                old_empty = set(local.get("empty_dirs") or [])
            elif isinstance(cached_manifest, dict) and isinstance(cached_manifest.get("manifest"), dict):
                old_empty = set(cached_manifest["manifest"].get("empty_dirs") or [])
            else:
                old_empty = set()
            if scanned == current and set(empty_dirs) == old_empty:
                # P1-3 / P1-1：写回本地前确认发布源未变更且无并发新版本
                fresh = self._fresh_if_same_source(gid, pid, base_sig)
                if fresh is None:
                    _clear_ok()
                    if auto:
                        return {"changed": False, "skipped": True}
                    raise UserError("连载发布源已变更，请重试", 409)
                known_rev = self._known_rev(gid, pid)
                fresh_content = _content(v for v in (fresh.get("ids") or {}).values() if isinstance(v, dict))
                if (base_rev is not None and known_rev > base_rev) or fresh_content != current:
                    conflict = UserError("资源在同步期间已被更新，需要重新同步", 409)
                    if not auto:
                        raise conflict
                    rb = batch if batch is not None else _Batch(base_epoch)
                    rb.mark_full()
                    return _handle_temp(conflict, rb)
                # P1-5 / P1-7 / P2-1：清单内容未变时，若保种缺失/落后或 pickcode 变化，用最新有效 revision 就地修复
                rev: Optional[int] = None
                m_items: List[Dict[str, Any]] = []
                if live_base_items is not None and base_rev is not None:
                    rev = base_rev
                    m_items = list(live_base_items)
                elif isinstance(cached_manifest, dict) and isinstance(cached_manifest.get("manifest"), dict):
                    r = cached_manifest.get("revision")
                    # P2-1：已知缓存落后于 known_rev 时绝不使用过期缓存修复映射
                    if rc.is_int(r) and r > 0 and r >= known_rev:
                        rev = r
                        m_items = list(cached_manifest["manifest"].get("items") or [])
                if (not fresh.get("seed_stopped") and rev is None and known_rev > 0
                        and callable(getattr(self.svc, "load_manifest", None))):
                    try:
                        info, live_manifest = await self.svc.load_manifest(gid, pid)
                        if rc.is_int(info.get("revision")) and info["revision"] > 0:
                            rev = info["revision"]
                            m_items = list(live_manifest.get("items") or [])
                    except UserError as exc:
                        if not auto:
                            raise
                        rb = batch if batch is not None else _Batch(base_epoch)
                        rb.mark_full()
                        return _handle_temp(exc, rb)
                # P1-2：最后一次异步请求结束后同步复核全部不变量（源签名、known_rev、返回 revision、最新 ids）
                fresh = self._fresh_if_same_source(gid, pid, base_sig)
                if fresh is None:
                    _clear_ok()
                    if auto:
                        return {"changed": False, "skipped": True}
                    raise UserError("连载发布源已变更，请重试", 409)
                latest_known = self._known_rev(gid, pid)
                fresh_content = _content(v for v in (fresh.get("ids") or {}).values() if isinstance(v, dict))
                if (fresh_content != current
                        or (base_rev is not None and latest_known > base_rev)
                        or (rev is not None and latest_known > rev)
                        or (base_rev is not None and rev is not None and rev != base_rev)):
                    conflict = UserError("资源在同步期间已被更新，需要重新同步", 409)
                    if not auto:
                        raise conflict
                    rb = batch if batch is not None else _Batch(base_epoch)
                    rb.mark_full()
                    return _handle_temp(conflict, rb)
                if rev is not None and m_items:
                    fresh_by_path = {f["path"]: f for f in files if isinstance(f, dict) and f.get("path")}
                    self._refresh_seeding_coords(gid, pid, base_sig, rev, m_items, fresh_by_path, full=True)
                _clear_ok()
                has_auto_sync = bool(fresh.get("auto_sync"))
                root_renamed = (
                    fresh.get("is_series")
                    and callable(getattr(self.svc.publisher, "_root_renamed", None))
                    and self.svc.publisher._root_renamed(
                        fresh.get("watch_paths"), files, scanned_dirs, scanned_roots)
                )
                if not root_renamed and scanned_roots:
                    self._prune_inactive_watches(gid, pid, fresh, set(scanned_roots.keys()))
                fresh["last_scan_at"] = now
                fresh["last_poll_at"] = now
                fresh["empty_dirs"] = list(empty_dirs)
                # P2-2：无内容变化时也刷新完整 dir_ids 缓存
                fresh["dir_ids"] = self.svc.publisher._collect_dir_ids(
                    files, scanned_dirs, None if root_renamed else fresh.get("watch_paths"))
                if root_renamed and has_auto_sync:
                    fresh["watch_dirty"] = True
                    fresh["needs_resync"] = True
                elif root_renamed and not has_auto_sync:
                    fresh.pop("watch_paths", None)
                    fresh.pop("cached_path", None)
                    fresh.pop("watch_dirty", None)
                    fresh.pop("needs_resync", None)
                elif not has_auto_sync:
                    fresh.pop("watch_dirty", None)
                    fresh.pop("needs_resync", None)
                elif not fresh.get("watch_dirty"):
                    fresh.pop("needs_resync", None)
                self._save(gid, pid, fresh)
                # P2-1 / 四轮 P1-3：无内容变化但选中根目录互换/改名时刷新监听，并重放刷新期间到达的新路径事件
                if root_renamed and has_auto_sync:
                    scan_needs_retry = True
                    if await self.refresh_watch(gid, pid, clear_resync=False):
                        scan_needs_retry = False
                        scan_replay = True
                cancel_covered()
                return {"changed": False}
            added, removed = len(scanned - current), len(current - scanned)
            prefix = "定时同步" if is_poll else "自动同步"
            if added or removed:
                summary = f"{prefix}：新增 {added} 个文件" + (f"、移除 {removed} 个" if removed else "")
            else:
                summary = f"{prefix}：更新目录结构"
            republish_kwargs: Dict[str, Any] = {
                "change_summary": summary,
                "scanned": (files, empty_dirs, skipped),
                "dir_ids": scanned_dirs,
                "expected_source_epoch": base_epoch,
            }
            if base_rev is not None and accepts_expected_rev:
                republish_kwargs["expected_revision"] = base_rev
            if scanned_roots and "root_names" in rparams:
                republish_kwargs["root_names"] = scanned_roots
            if scanned_roots or scanned_dirs:
                self._prune_stale_scope_before_publish(
                    gid, pid, base_sig, set(scanned_roots.keys()),
                    scanned_dirs if scanned_dirs else None, extra_batch=batch,
                )
            root_renamed_changed = (
                local.get("is_series")
                and local.get("auto_sync")
                and callable(getattr(self.svc.publisher, "_root_renamed", None))
                and self.svc.publisher._root_renamed(
                    local.get("watch_paths"), files, scanned_dirs, scanned_roots)
            )
            try:
                result = await republish_fn(gid, pid, **republish_kwargs)
            except UserError as exc:
                status = getattr(exc, "status", 0)
                if status == 409 and "发布源已变更" in str(exc):
                    _clear_ok()
                    if auto:
                        return {"changed": False, "skipped": True}
                    raise
                temporary = status in TEMP_STATUSES or status == 409
                if not temporary and (auto or _is_limit(exc)):
                    self._stop(gid, pid, base_sig, exc, now)    # 超限等：停止自动推送与定时同步，等用户处理
                    if auto:
                        return {"changed": False, "error": str(exc), "stopped": True}
                if not auto:
                    raise
                rb = batch
                if status == 409:
                    rb = batch if batch is not None else _Batch(base_epoch)
                    rb.mark_full()
                return _handle_temp(exc, rb)
            if root_renamed_changed:
                latest_after = self._load(gid, pid)
                if latest_after is not None and _watchable(latest_after) and not latest_after.get("watch_dirty"):
                    scan_replay = True
                elif latest_after is not None and (latest_after.get("watch_dirty") or latest_after.get("needs_resync")):
                    scan_needs_retry = True
            _clear_ok()
            cancel_covered()
            self.invalidate()
            return {"changed": True, **result}
        finally:
            if scan_refresh_token is not None:
                self.end_source_refresh(
                    gid, pid, scan_refresh_token, replay=scan_replay,
                    clear_resync=scan_replay, expected_sig=base_sig,
                )
                # 五轮 P1-2 / 六轮 & 七轮 P2-1：不依赖正常返回；若提交已落盘或已读到新根名（含深层递归期间取消），
                # 立即持久化 watch_dirty / needs_resync 并安排监听恢复（仅 auto_sync=True 时）
                if not scan_replay:
                    cur = self._fresh_if_same_source(gid, pid, base_sig)
                    if cur is not None and cur.get("auto_sync"):
                        renamed = detected_root_renamed or bool(
                            scanned_roots and cur.get("is_series")
                            and callable(getattr(self.svc.publisher, "_root_renamed", None))
                            and self.svc.publisher._root_renamed(
                                cur.get("watch_paths"), [], scanned_dirs, scanned_roots)
                        )
                        if renamed and not cur.get("watch_dirty"):
                            cur["watch_dirty"] = True
                            cur["needs_resync"] = True
                            self._save(gid, pid, cur)
                        if scan_needs_retry or _needs_prepare(cur):
                            self.schedule_watch_retry(gid, pid)
            # P0-R3-1：任何在完整全扫执行期间累积的待执行 Hook 批均降级至至少 Tier 2 实时核验
            fresh_end = self._load(gid, pid)
            if fresh_end is not None:
                self._demote_pending_batch(key, _source_epoch(fresh_end))

    async def sync_now(self, gid: str, pid: str) -> Dict[str, Any]:
        """手动「同步更新」：清除 sync_error / source_missing 后立即扫描（不受最小间隔限制）；
        仅在同步成功后才清掉自动同步的待处理批次与重试计数（P1-4）。"""
        local = self._load(gid, pid)
        if local is None:
            raise UserError("只能在发布这个资源的设备上同步（本机没有它的发布记录）", 404)
        if local.pop("sync_error", None) is not None or local.get("source_missing"):
            local["source_missing"] = False
            self._save(gid, pid, local)
        return await self.run_sync(gid, pid, auto=False)

    async def set_sync_config(
        self, gid: str, pid: str, *,
        auto_sync: Optional[bool] = None,
        poll_interval: Optional[int] = None,
    ) -> Dict[str, Any]:
        """原子更新连载的双独立同步开关（事件实时同步 auto_sync + 定时平铺同步 poll_interval）。"""
        if auto_sync is None and poll_interval is None:
            raise UserError("请至少提供一项同步设置", 400)
        local = self._load(gid, pid)
        if local is None:
            raise UserError("只能在发布这个资源的设备上设置自动同步", 404)
        if not local.get("is_series"):
            raise UserError("只有连载资源支持同步设置", 409)

        # 原子前置校验：全部字段均合法才继续，绝不半提交
        new_poll = validate_poll_interval(poll_interval) if poll_interval is not None else _poll_interval(local)
        if auto_sync is True and not self.supported:
            raise UserError("当前 DriveCat 版本没有事件总线，无法自动同步，请升级后再开启（仍可手动同步）", 409)
        if poll_interval is not None and new_poll > 0 and not self.poll_supported:
            raise UserError("当前 DriveCat 版本不支持定时平铺同步，请先升级 DriveCat", 409)
        if (auto_sync is True or (poll_interval is not None and new_poll > 0)) and not local.get("selection"):
            raise UserError("这个连载缺少源目录记录（例如从分享复用发布），请先「更换文件」后再开启自动同步", 409)

        key = (gid, pid)
        base_sig = _source_sig(local)
        cfg_gen = self._config_gen.get(key, 0) + 1
        self._config_gen[key] = cfg_gen
        # P1-4 / P1-R2-2：需要建立监听时先 prepare() 再落盘配置；prepare 失败或并发关闭时不改磁盘配置
        if auto_sync is True and _needs_prepare(local):
            expected_gen = self._prepare_gen.get(key, 0) + 1
            await self.prepare(gid, pid, clear_resync=False)
            fresh = self._fresh_if_same_source(gid, pid, base_sig)
            if fresh is None:
                raise UserError("连载发布源已变更或资源已删除，请重试", 409)
            if self._config_gen.get(key) != cfg_gen or self._prepare_applied_gen.get(key) != expected_gen:
                raise UserError("连载监听状态正在变更，请稍后重试", 409)
        else:
            fresh = local

        prev_poll = _poll_interval(fresh)
        now = int(self.svc.clock())
        if auto_sync is not None:
            fresh["auto_sync"] = bool(auto_sync)
        if poll_interval is not None:
            fresh["poll_interval"] = new_poll
        if auto_sync is True or (poll_interval is not None and new_poll > 0):
            fresh.pop("sync_error", None)
        if auto_sync is False:
            # P1-R2-2：递增 _prepare_gen，使任何在途的并发开启/后台 prepare 返回后自动放弃写回
            self._prepare_gen[key] = self._prepare_gen.get(key, 0) + 1
            self._clear_retries(key)
            wtask = self._watch_retry_tasks.pop(key, None)
            if wtask is not None and not wtask.done():
                wtask.cancel()
            # P1-R2-3：_pending 仅含仍在防抖休眠的任务（进入 run_sync 后已移出 _pending），可安全取消
            ptask = self._pending.get(key)
            if ptask is not None and not ptask.done() and ptask is not asyncio.current_task():
                self._pending.pop(key, None)
                ptask.cancel()
            self._batches.pop(key, None)
            self._dirty.discard(key)
            # P1-5：关闭 Hook 时清除 watch_paths / cached_path / watch_dirty（保留 needs_resync 让下轮补偿全扫后回到平铺）
            fresh.pop("watch_paths", None)
            fresh.pop("cached_path", None)
            fresh.pop("watch_dirty", None)
        if poll_interval is not None:
            self._clear_poll_failures(key)
            if new_poll > 0 and prev_poll == 0:
                fresh["last_poll_at"] = now
        self._save(gid, pid, fresh)
        if auto_sync is True and fresh.get("needs_resync") and _watchable(fresh):
            self._batch_for(key, _source_epoch(fresh)).mark_full()
            self._schedule(key)
        return self.status(gid, pid)

    async def set_auto_sync(self, gid: str, pid: str, enabled: bool) -> Dict[str, Any]:
        """向后兼容旧路由 PUT /auto-sync?enabled=...（复用 set_sync_config 校验与原子语义，P2-1）。"""
        return await self.set_sync_config(gid, pid, auto_sync=bool(enabled))

    def status(self, gid: str, pid: str) -> Dict[str, Any]:
        local = self._load(gid, pid) or {}
        key = (gid, pid)
        task = self._pending.get(key)
        interval = _poll_interval(local)
        last_poll = _int(local.get("last_poll_at")) or None
        next_poll = self._poll_due_at(gid, pid, local) if (self.poll_supported and _pollable(local)) else None
        return {
            "supported": self.supported,
            "poll_supported": self.poll_supported,
            "is_series": bool(local.get("is_series")),
            "has_selection": bool(local.get("selection")),
            "auto_sync": bool(local.get("auto_sync")),
            "poll_interval": interval,
            "source_missing": bool(local.get("source_missing")),
            "sync_error": local.get("sync_error") or "",
            "last_scan_at": local.get("last_scan_at"),
            "last_poll_at": last_poll,
            "next_poll_at": next_poll,
            "last_error_at": local.get("last_error_at"),
            "watching": _watchable(local),
            "watch_count": len(_watch_paths(local)),
            "scan_pending": bool(task and not task.done()) or key in self._dirty,
            "scanning": key in self._scanning,
        }

    # ── 接收方：单资源自动追更 ──

    def _sha1_set(self, raw: Any, label: str = "") -> Set[str]:
        if raw is None:
            return set()
        if not isinstance(raw, (list, tuple, set)):
            self.log.warning(f"[RapidUpload] 台账字段 {label or 'sha1s'} 类型异常（{type(raw).__name__}），已忽略")
            return set()
        return {s for s in raw if rc.is_sha1_lower(s)}

    def set_auto_follow(self, gid: str, pid: str, enabled: bool) -> Dict[str, Any]:
        if self._live_saved_entry(gid, pid, include_sha1s=False) is None:
            raise UserError("请先秒存一次这个资源（追更会存到同一个目录），再开启追更", 409)
        loader_one = getattr(self.svc.gstore, "load_saved_entry", None)
        entry = (
            loader_one(gid, pid, include_sha1s=False)
            if callable(loader_one)
            else self.svc.gstore.load_saved().get(f"{gid}:{pid}")
        )
        if not isinstance(entry, dict) or not rc.is_int(entry.get("drive_id")):
            raise UserError("请先秒存一次这个资源（追更会存到同一个目录），再开启追更", 409)
        ledger = getattr(self.svc, "ledger", None)
        gen = ledger.next_intent_gen(gid, pid) if ledger is not None else (_int(entry.get("auto_follow_gen")) + 1)
        entry["auto_follow"] = bool(enabled)
        entry["auto_follow_gen"] = gen
        if enabled:
            entry.pop("auto_follow_disabled", None)
            entry.pop("cancelled_follow_revision", None)   # 用户显式主动重新开启追更，清除此前单次取消拦截
            # R4-P2-01：若旧追更任务历史仍在且状态为 cancelled，标记跳过该旧任务推导，确保保留/删除历史行为一致
            old_tid = entry.get("follow_task_id")
            receiver = getattr(self.svc, "receiver", None)
            ftask = receiver.tasks.get(old_tid) if (isinstance(old_tid, str) and receiver is not None) else None
            if isinstance(ftask, dict) and ftask.get("status") == "cancelled":
                entry["ignore_cancelled_task"] = old_tid
            else:
                entry.pop("ignore_cancelled_task", None)
        else:
            entry["auto_follow_disabled"] = True
            entry.pop("pending_revision", None)
        saver_one = getattr(self.svc.gstore, "save_saved_entry", None)
        if callable(saver_one):
            saver_one(gid, pid, entry, update_sha1s=False)
        else:
            saved = self.svc.gstore.load_saved()
            saved[f"{gid}:{pid}"] = entry
            self.svc.gstore.save_saved(saved)
        return {"auto_follow": entry["auto_follow"]}

    def _pending_rev(self, gid: str, pid: str) -> int:
        loader_one = getattr(self.svc.gstore, "load_saved_entry", None)
        entry = (
            loader_one(gid, pid, include_sha1s=False)
            if callable(loader_one)
            else self.svc.gstore.load_saved().get(f"{gid}:{pid}")
        )
        return _int(entry.get("pending_revision")) if isinstance(entry, dict) else 0

    def _mark_pending(self, gid: str, pid: str, rev: int) -> None:
        """2.13：持久化每帖最高待追更版本（插件重启后仍会补追）。"""
        loader_one = getattr(self.svc.gstore, "load_saved_entry", None)
        entry = (
            loader_one(gid, pid, include_sha1s=False)
            if callable(loader_one)
            else self.svc.gstore.load_saved().get(f"{gid}:{pid}")
        )
        if isinstance(entry, dict) and rev > _int(entry.get("pending_revision")):
            entry["pending_revision"] = rev
            saver_one = getattr(self.svc.gstore, "save_saved_entry", None)
            if callable(saver_one):
                saver_one(gid, pid, entry, update_sha1s=False)
            else:
                saved = self.svc.gstore.load_saved()
                saved[f"{gid}:{pid}"] = entry
                self.svc.gstore.save_saved(saved)

    def _settle(self, gid: str, pid: str, handled: int, *, task_id: Optional[str] = None) -> None:
        """本轮追更处理到 handled 版本：清掉不再领先的 pending_revision，记录追更任务。"""
        loader_one = getattr(self.svc.gstore, "load_saved_entry", None)
        entry = (
            loader_one(gid, pid, include_sha1s=False)
            if callable(loader_one)
            else self.svc.gstore.load_saved().get(f"{gid}:{pid}")
        )
        if not isinstance(entry, dict):
            return
        if task_id is None:
            entry["saved_revision"] = max(_int(entry.get("saved_revision")), handled)
        else:
            entry["follow_task_id"] = task_id
            entry["follow_revision"] = handled
            entry.pop("ignore_cancelled_task", None)
        if _int(entry.get("pending_revision")) <= handled:
            entry.pop("pending_revision", None)
        saver_one = getattr(self.svc.gstore, "save_saved_entry", None)
        if callable(saver_one):
            saver_one(gid, pid, entry, update_sha1s=False)
        else:
            saved = self.svc.gstore.load_saved()
            saved[f"{gid}:{pid}"] = entry
            self.svc.gstore.save_saved(saved)

    def _live_saved_all(self, *, include_sha1s: bool = False) -> Dict[str, Dict[str, Any]]:
        ledger = getattr(self.svc, "ledger", None)
        if ledger is not None and hasattr(ledger, "live_saved"):
            try:
                return ledger.live_saved(include_sha1s=include_sha1s)
            except TypeError:
                return ledger.live_saved()
        loader = getattr(self.svc.gstore, "load_saved_summaries", None)
        if not include_sha1s and callable(loader):
            return loader()
        return self.svc.gstore.load_saved()

    def _live_saved_entry(self, gid: str, pid: str, *, include_sha1s: bool = True) -> Optional[Dict[str, Any]]:
        ledger = getattr(self.svc, "ledger", None)
        if ledger is not None and hasattr(ledger, "entry"):
            try:
                return ledger.entry(gid, pid, include_sha1s=include_sha1s)
            except TypeError:
                return ledger.entry(gid, pid)
        loader_one = getattr(self.svc.gstore, "load_saved_entry", None)
        entry = (
            loader_one(gid, pid, include_sha1s=include_sha1s)
            if callable(loader_one)
            else self.svc.gstore.load_saved().get(f"{gid}:{pid}")
        )
        return entry if isinstance(entry, dict) else None

    def _cancelled_follow_rev(self, entry: Dict[str, Any], receiver: Any) -> int:
        """R3-P1-03 / R4-P2-01：单帖当前生命周期内用户主动取消的最高追更版本（跨 Relay 全量重置 / 任务清理持久生效；
        显式重开追更后忽略已解除拦截的旧取消任务）。"""
        rev = _int(entry.get("cancelled_follow_revision"))
        follow_rev = _int(entry.get("follow_revision"))
        follow_tid = entry.get("follow_task_id")
        if (follow_rev > rev and isinstance(follow_tid, str) and follow_tid
                and follow_tid != entry.get("ignore_cancelled_task") and receiver is not None):
            ftask = receiver.tasks.get(follow_tid)
            if isinstance(ftask, dict) and ftask.get("status") == "cancelled":
                rev = follow_rev
        return rev

    def is_blocking_recoverable_manual_save(
        self, task: Any, *, gid: Optional[str] = None, pid: Optional[str] = None
    ) -> bool:
        """R5-P1-01 / R5-P1-02：判断一条 interrupted / auth_expired 手动部分保存任务是否仍承担未落账的跳过保护。

        供 _has_active_manual_save() 与 ReceiveService._prune() 共用，保持两处有效期口径完全一致：
        - 仅限有效群身份、当前 clear_gen、意图开启追更且携带有效 skipped_sha1s 的可恢复手动任务；
        - 若台账已有更新的 selection（skipped_gen > selection_gen），或声明跳过的 SHA1 已全部落入
          saved_sha1s ∪ skipped_sha1s，则该旧任务已失去阻塞资格，可正常参与历史池淘汰。"""
        if not isinstance(task, dict) or task.get("kind") != "group" or task.get("auto_follow"):
            return False
        if task.get("status") not in ("interrupted", "auth_expired"):
            return False
        src = task.get("source")
        if not isinstance(src, dict) or src.get("kind") != "group":
            return False
        sgid, spid = src.get("group_id"), src.get("post_id")
        if not isinstance(sgid, str) or not isinstance(spid, str):
            return False
        if (gid is not None and sgid != gid) or (pid is not None and spid != pid):
            return False
        if src.get("enable_auto_follow") is not True:
            return False
        # P0-2：外置跳过名单缺失或损坏时保守阻塞自动追更，避免误下载用户明确未勾选的文件
        if src.get("skipped_sha1s_external") and "skipped_sha1s" not in src:
            receiver = getattr(self.svc, "receiver", None)
            if receiver is not None and callable(getattr(receiver, "_hydrate_skipped", None)):
                receiver._hydrate_skipped(task)
        skipped_lost = bool(src.get("skipped_sha1s_lost")) or (
            bool(src.get("skipped_sha1s_external")) and "skipped_sha1s" not in src
        )
        src_skipped: Set[str] = set()
        if not skipped_lost:
            raw_skipped = src.get("skipped_sha1s")
            if not isinstance(raw_skipped, (list, tuple, set)):
                return False
            src_skipped = {s for s in raw_skipped if rc.is_sha1_lower(s)}
            if not src_skipped:
                return False
        groups = getattr(self.svc, "groups", None)
        if isinstance(groups, dict):
            rec = groups.get(sgid)
            if not isinstance(rec, dict) or rec.get("status") != "active":
                return False
        if hasattr(self.svc, "matches_identity") and not self.svc.matches_identity(src):
            return False
        ledger = getattr(self.svc, "ledger", None)
        cur_clear = ledger.clear_gen(sgid, spid) if ledger is not None else 0
        src_clear = src.get("clear_gen")
        if (src_clear is None and cur_clear > 0) or (
                src_clear is not None and (not rc.is_int(src_clear) or src_clear != cur_clear)):
            return False
        entry = self._live_saved_entry(sgid, spid)
        if isinstance(entry, dict):
            cur_skipped_gen = entry.get("skipped_gen") if rc.is_int(entry.get("skipped_gen")) else 0
            src_sel_gen = src.get("selection_gen")
            sel_gen_ok = (
                (src_sel_gen is None and cur_skipped_gen == 0)
                or (rc.is_int(src_sel_gen) and src_sel_gen >= cur_skipped_gen)
            )
            if not sel_gen_ok:
                return False
            if skipped_lost:
                add_alert = getattr(self.svc, "add_alert", None)
                if callable(add_alert):
                    try:
                        add_alert(
                            sgid, "skipped_sidecar_lost",
                            f"资源 {spid} 的跳过文件名单丢失或损坏，已暂停自动追更，请删除该中断任务后重新选择保存",
                            dedup_key=f"task_skip_lost:{task.get('id')}", post_id=spid,
                        )
                    except Exception:  # noqa: BLE001
                        pass
                return True
            covered: Set[str] = set()
            for field in ("saved_sha1s", "skipped_sha1s"):
                vals = entry.get(field)
                if isinstance(vals, (list, tuple, set)):
                    covered.update(s for s in vals if rc.is_sha1_lower(s))
            if src_skipped.issubset(covered):
                return False
        return True

    def _has_active_manual_save(self, receiver: Any, gid: str, pid: str) -> bool:
        """R3-P1-02 / R4-P1-02 / R5-P1-01：同帖存在未落账手动保存时延后自动追更计算，覆盖：
        1) 正在等待 load_manifest() 的手动创建请求（_inflight_manual_saves）；
        2) 已入队 / 运行中 / 终态收尾中的手动保存任务（queued / running / _finalizing）；
        3) 重启或登录失效后仍有效、尚未被新选择覆盖且存在未落账 skipped_sha1s 的可恢复手动任务。"""
        if receiver is None:
            return False
        inflight = getattr(receiver, "_inflight_manual_saves", None)
        if isinstance(inflight, dict) and inflight.get((gid, pid), 0) > 0:
            return True
        tasks = getattr(receiver, "tasks", None)
        if not isinstance(tasks, dict):
            return False
        finalizing = getattr(receiver, "_finalizing", ())
        for t in tasks.values():
            if not isinstance(t, dict) or t.get("auto_follow"):
                continue
            status = t.get("status")
            if status in ACTIVE or t.get("id") in finalizing or t.get("group_commit_pending"):
                src = t.get("source")
                if (isinstance(src, dict) and src.get("kind") == "group"
                        and src.get("group_id") == gid and src.get("post_id") == pid):
                    return True
            elif self.is_blocking_recoverable_manual_save(t, gid=gid, pid=pid):
                return True
        return False

    def schedule_pending_if_idle(self, gid: str, pid: str) -> None:
        """R4-P1-02：等待清单阶段的手动请求失败取消后，若期间已因追更延后记下 pending_revision，立即恢复补追。"""
        if self.closed or (gid, pid) in self._following:
            return
        entry = self._live_saved_entry(gid, pid)
        if not isinstance(entry, dict) or not entry.get("auto_follow"):
            return
        receiver = getattr(self.svc, "receiver", None)
        if self._has_active_manual_save(receiver, gid, pid):
            return
        skip_up_to = max(_int(entry.get("saved_revision")), self._cancelled_follow_rev(entry, receiver))
        if _int(entry.get("pending_revision")) > skip_up_to:
            try:
                self._background(self.on_posts_changed(gid, [pid]))
            except RuntimeError:
                pass

    async def recover_pending_follows(self, only_gid: Optional[str] = None) -> None:
        """2.13 / P1-07 / R2-P1-03 / R3-P1-03：插件启动 / 群认证成功时，复检领先已存版本的 pending_revision，
        以及已入队但因重启被标为 interrupted 的未完成追更任务（follow_revision > saved_revision）。
        绝不覆盖用户主动取消（cancelled）、登录失效（auth_expired）或已结束的任务；
        同 revision 被主动取消后即使存在同版 pending 或全量重置也不再重拉，但更高版本（如 r3）仍正常追新。"""
        if self.closed:
            return
        saved = self._live_saved_all()
        receiver = getattr(self.svc, "receiver", None)
        by_group: Dict[str, List[str]] = {}
        for key, entry in saved.items():
            if not isinstance(entry, dict) or not entry.get("auto_follow"):
                continue
            gid, sep, pid = key.partition(":")
            if not sep or (only_gid is not None and gid != only_gid):
                continue
            rec = self.svc.groups.get(gid)
            if not isinstance(rec, dict) or rec.get("status") != "active":
                continue
            base = _int(entry.get("saved_revision"))
            pending = _int(entry.get("pending_revision"))
            follow_rev = _int(entry.get("follow_revision"))
            follow_tid = entry.get("follow_task_id")
            ftask = (
                receiver.tasks.get(follow_tid)
                if isinstance(follow_tid, str) and follow_tid and receiver is not None
                else None
            )
            fstatus = ftask.get("status") if isinstance(ftask, dict) else None
            skip_up_to = max(base, self._cancelled_follow_rev(entry, receiver))
            unfinished_follow = follow_rev > skip_up_to and fstatus == "interrupted"
            has_pending = pending > skip_up_to
            if has_pending or unfinished_follow:
                if unfinished_follow and follow_rev > pending:
                    self._mark_pending(gid, pid, follow_rev)
                by_group.setdefault(gid, []).append(pid)
        for gid, pids in by_group.items():
            await self.on_posts_changed(gid, pids)

    async def on_posts_changed(self, gid: str, pids: Iterable[str]) -> None:
        """GroupService.sync_posts 发现新帖或 revision 变化后调用（也由追更任务结束 / 重启恢复复检调用）。"""
        saved = self._live_saved_all()
        receiver = getattr(self.svc, "receiver", None)
        for pid in pids:
            entry = saved.get(f"{gid}:{pid}")
            if not isinstance(entry, dict) or not entry.get("auto_follow"):
                continue
            skip_up_to = max(_int(entry.get("saved_revision")), self._cancelled_follow_rev(entry, receiver))
            latest = max(self.svc.known_revision(gid, pid), _int(entry.get("pending_revision")))
            key = (gid, pid)
            if latest <= skip_up_to:
                continue
            if key in self._following:
                self._mark_pending(gid, pid, latest)   # 本轮追更结束后会复检
                continue
            self._following.add(key)
            try:
                for _ in range(MAX_FOLLOW_ROUNDS):
                    handled = await self._follow(gid, pid)
                    if handled is None or self._pending_rev(gid, pid) <= handled:
                        break
            except UserError as exc:
                self.log.info(f"[RapidUpload] 群 {gid} 资源 {pid} 自动追更未完成: {exc}")
            finally:
                self._following.discard(key)

    def record_cancelled_follow(self, task: Dict[str, Any]) -> None:
        """P1-2 / R2-P1-03 / R3-P1-03：持久化主动取消追更的版本并清掉同版 pending_revision；
        由 GroupService._record_saved() 同步调用（写盘失败将向上抛出并保留 group_commit_pending 供重放）。"""
        if not isinstance(task, dict) or task.get("status") != "cancelled" or not task.get("auto_follow"):
            return
        source = task.get("source")
        if not isinstance(source, dict) or source.get("kind") != "group":
            return
        gid, pid, rev = source.get("group_id"), source.get("post_id"), _int(source.get("revision"))
        if not isinstance(gid, str) or not isinstance(pid, str):
            return
        ledger = getattr(self.svc, "ledger", None)
        if ledger is not None:
            cur_clear = ledger.clear_gen(gid, pid)
            src_clear = source.get("clear_gen")
            if (src_clear is None and cur_clear > 0) or (
                    src_clear is not None and (not rc.is_int(src_clear) or src_clear != cur_clear)):
                return
        loader_one = getattr(self.svc.gstore, "load_saved_entry", None)
        entry = (
            loader_one(gid, pid, include_sha1s=False)
            if callable(loader_one)
            else self.svc.gstore.load_saved().get(f"{gid}:{pid}")
        )
        if isinstance(entry, dict) and entry.get("follow_task_id") == task.get("id"):
            # P1-2：若用户在此取消任务待落账期间已显式重新开启追更（ignore_cancelled_task == task_id），
            # 尊重用户最新意图：绝不重新写入 cancelled_follow_revision 或清除 ignore_cancelled_task
            if entry.get("ignore_cancelled_task") == task.get("id"):
                return
            cancelled_up_to = max(rev, _int(entry.get("follow_revision")),
                                  _int(entry.get("cancelled_follow_revision")))
            changed = entry.get("cancelled_follow_revision") != cancelled_up_to
            entry["cancelled_follow_revision"] = cancelled_up_to
            if entry.pop("ignore_cancelled_task", None) is not None:
                changed = True
            if _int(entry.get("pending_revision")) <= cancelled_up_to and "pending_revision" in entry:
                entry.pop("pending_revision", None)
                changed = True
            if changed:
                saver_one = getattr(self.svc.gstore, "save_saved_entry", None)
                if callable(saver_one):
                    saver_one(gid, pid, entry, update_sha1s=False)
                else:
                    saved = self.svc.gstore.load_saved()
                    saved[f"{gid}:{pid}"] = entry
                    self.svc.gstore.save_saved(saved)

    def _on_task_done(self, task: Dict[str, Any], items: List[Dict[str, Any]]) -> None:
        """2.13：群来源任务结束（台账已由 record_saved 更新）：若期间出现了比该任务更新的版本，立即再追一次。"""
        if not isinstance(task, dict):
            return
        source = task.get("source")
        if not isinstance(source, dict) or source.get("kind") != "group" or self.closed:
            return
        gid, pid, rev = source.get("group_id"), source.get("post_id"), _int(source.get("revision"))
        if not isinstance(gid, str) or not isinstance(pid, str):
            return
        ledger = getattr(self.svc, "ledger", None)
        if ledger is not None:
            cur_clear = ledger.clear_gen(gid, pid)
            src_clear = source.get("clear_gen")
            if (src_clear is None and cur_clear > 0) or (
                    src_clear is not None and (not rc.is_int(src_clear) or src_clear != cur_clear)):
                return
        status = task.get("status")
        if status == "cancelled":
            self.record_cancelled_follow(task)
            # P1-2：若旧取消任务重放时已被后续显式 set_auto_follow(True) 忽略，在解除 pending 后补检待追版本
            if task.get("auto_follow"):
                entry = self._live_saved_entry(gid, pid, include_sha1s=False)
                if (isinstance(entry, dict) and entry.get("auto_follow")
                        and entry.get("ignore_cancelled_task") == task.get("id")):
                    want_rev = max(self.svc.known_revision(gid, pid), _int(entry.get("pending_revision")))
                    if want_rev > _int(entry.get("saved_revision")) and (gid, pid) not in self._following:
                        try:
                            self._background(self.on_posts_changed(gid, [pid]))
                        except RuntimeError:
                            pass
            return
        if status in ("interrupted", "auth_expired"):
            return
        entry = self._live_saved_entry(gid, pid, include_sha1s=False)
        if not isinstance(entry, dict) or not entry.get("auto_follow"):
            return
        receiver = getattr(self.svc, "receiver", None)
        # R3-P1-02：手动部分保存若因 0 成功未推进 saved_revision，或成功推进后仍有更新版本，均按最新台账重算补追
        saved_rev = _int(entry.get("saved_revision"))
        skip_up_to = max(saved_rev, self._cancelled_follow_rev(entry, receiver))
        pending_rev = _int(entry.get("pending_revision"))
        if pending_rev > skip_up_to and (gid, pid) not in self._following:
            try:
                self._background(self.on_posts_changed(gid, [pid]))
            except RuntimeError:               # 没有运行中的事件循环（测试 / 关闭期间）
                pass

    async def _follow(self, gid: str, pid: str) -> Optional[int]:
        """追一次：返回本轮处理到的 revision；上一轮追更或同帖手动保存未结束时登记 pending_revision 并延后。"""
        receiver = getattr(self.svc, "receiver", None)
        if receiver is None or self.closed or (self.svc.groups.get(gid) or {}).get("status") != "active":
            return None
        key = f"{gid}:{pid}"
        entry = self._live_saved_entry(gid, pid)
        if not isinstance(entry, dict) or not entry.get("auto_follow") or not rc.is_int(entry.get("drive_id")):
            return None
        if entry.get("sidecar_corrupt"):
            self.log.warning(f"[RapidUpload] 群 {gid} 资源 {pid} 的台账旁路文件损坏或缺失，已暂停自动追更")
            add_alert = getattr(self.svc, "add_alert", None)
            if callable(add_alert):
                try:
                    add_alert(
                        gid, "saved_sidecar_corrupt",
                        f"资源 {pid} 的已存/跳过名单旁路文件缺失或校验失败，已暂停自动追更，请检查或重新保存",
                        dedup_key=f"saved_corrupt:{pid}", post_id=pid,
                    )
                except Exception:  # noqa: BLE001
                    pass
            return None
        if self._has_active_manual_save(receiver, gid, pid):
            # R3-P1-02：同帖有未落账手动保存任务（可能含部分勾选跳过名单），先记 pending 等其落账后再按最新台账重算
            want_rev = max(self.svc.known_revision(gid, pid), _int(entry.get("pending_revision")))
            if want_rev > max(_int(entry.get("saved_revision")), self._cancelled_follow_rev(entry, receiver)):
                self._mark_pending(gid, pid, want_rev)
            return None
        finalizing = getattr(receiver, "_finalizing", ())
        old_tid = entry.get("follow_task_id")
        old = receiver.tasks.get(old_tid) if isinstance(old_tid, str) else None
        if old is not None and (old.get("status") in ACTIVE or old_tid in finalizing or old.get("group_commit_pending")):
            # R2-P1-03：仅当已知最新 revision 严格高于在途追更任务版本时才写 pending_revision，避免同版冗余 pending
            in_flight_rev = max(_int(entry.get("follow_revision")), _int((old.get("source") or {}).get("revision")))
            want_rev = self.svc.known_revision(gid, pid)
            if want_rev > in_flight_rev:
                self._mark_pending(gid, pid, want_rev)
            return None
        ident_snap = self.svc.identity_snapshot(gid) if hasattr(self.svc, "identity_snapshot") else None
        ledger = getattr(self.svc, "ledger", None)
        clear_gen_before = ledger.clear_gen(gid, pid) if ledger is not None else 0
        info, manifest = await self.svc.load_manifest(gid, pid)
        # P1-06：异步拉清单返回后重新读取台账与群状态，防止期间关闭追更 / 清除台账 / 换身份 / 新增跳过名单
        if self.closed or (self.svc.groups.get(gid) or {}).get("status") != "active":
            return None
        if ident_snap is not None and self.svc.identity_snapshot(gid) != ident_snap:
            return None
        if ledger is not None and ledger.clear_gen(gid, pid) != clear_gen_before:
            return None
        entry = self._live_saved_entry(gid, pid)
        if not isinstance(entry, dict) or not entry.get("auto_follow") or not rc.is_int(entry.get("drive_id")):
            return None
        if entry.get("sidecar_corrupt"):
            self.log.warning(f"[RapidUpload] 群 {gid} 资源 {pid} 的台账旁路文件损坏或缺失，已暂停自动追更")
            add_alert = getattr(self.svc, "add_alert", None)
            if callable(add_alert):
                try:
                    add_alert(
                        gid, "saved_sidecar_corrupt",
                        f"资源 {pid} 的已存/跳过名单旁路文件缺失或校验失败，已暂停自动追更，请检查或重新保存",
                        dedup_key=f"saved_corrupt:{pid}", post_id=pid,
                    )
                except Exception:  # noqa: BLE001
                    pass
            return None
        skip_up_to = max(_int(entry.get("saved_revision")), self._cancelled_follow_rev(entry, receiver))
        if _int(info.get("revision")) <= skip_up_to:
            return None
        if self._has_active_manual_save(receiver, gid, pid):
            want_rev = max(self.svc.known_revision(gid, pid), _int(info.get("revision")))
            if want_rev > skip_up_to:
                self._mark_pending(gid, pid, want_rev)
            return None
        old_tid = entry.get("follow_task_id")
        old = receiver.tasks.get(old_tid) if isinstance(old_tid, str) else None
        if old is not None and (old.get("status") in ACTIVE or old_tid in finalizing or old.get("group_commit_pending")):
            in_flight_rev = max(_int(entry.get("follow_revision")), _int((old.get("source") or {}).get("revision")))
            want_rev = max(self.svc.known_revision(gid, pid), _int(info.get("revision")))
            if want_rev > in_flight_rev:
                self._mark_pending(gid, pid, want_rev)
            return None
        seen = self._sha1_set(entry.get("saved_sha1s"), f"{key}.saved_sha1s")
        skipped = self._sha1_set(entry.get("skipped_sha1s"), f"{key}.skipped_sha1s")
        ignored = seen | skipped
        new_ids = [i["id"] for i in manifest["items"] if i["sha1"] not in ignored]
        if not new_ids:
            self._settle(gid, pid, info["revision"])
            return info["revision"]
        if old is not None:
            try:
                if callable(getattr(receiver, "delete_async", None)):
                    await receiver.delete_async(old_tid)       # 同一资源只保留一条追更记录
                else:
                    receiver.delete(old_tid)
            except UserError:
                pass
            # P0-R5：await delete_async 期间用户可能发起手动部分保存、更换目标目录或更新台账，
            # 必须重新核对群状态/身份/台账/手动任务并按最新台账重算 new_ids 与目标目录
            if self.closed or (self.svc.groups.get(gid) or {}).get("status") != "active":
                return None
            if ident_snap is not None and self.svc.identity_snapshot(gid) != ident_snap:
                return None
            if ledger is not None and ledger.clear_gen(gid, pid) != clear_gen_before:
                return None
            entry = self._live_saved_entry(gid, pid)
            if not isinstance(entry, dict) or not entry.get("auto_follow") or not rc.is_int(entry.get("drive_id")):
                return None
            if entry.get("sidecar_corrupt"):
                self.log.warning(f"[RapidUpload] 群 {gid} 资源 {pid} 的台账旁路文件损坏或缺失，已暂停自动追更")
                return None
            skip_up_to = max(_int(entry.get("saved_revision")), self._cancelled_follow_rev(entry, receiver))
            if _int(info.get("revision")) <= skip_up_to:
                return None
            if self._has_active_manual_save(receiver, gid, pid):
                want_rev = max(self.svc.known_revision(gid, pid), _int(info.get("revision")))
                if want_rev > skip_up_to:
                    self._mark_pending(gid, pid, want_rev)
                return None
            old_tid2 = entry.get("follow_task_id")
            old2 = receiver.tasks.get(old_tid2) if isinstance(old_tid2, str) else None
            if old2 is not None and (old2.get("status") in ACTIVE or old_tid2 in finalizing or old2.get("group_commit_pending")):
                in_flight_rev = max(_int(entry.get("follow_revision")), _int((old2.get("source") or {}).get("revision")))
                want_rev = max(self.svc.known_revision(gid, pid), _int(info.get("revision")))
                if want_rev > in_flight_rev:
                    self._mark_pending(gid, pid, want_rev)
                return None
            seen = self._sha1_set(entry.get("saved_sha1s"), f"{key}.saved_sha1s")
            skipped = self._sha1_set(entry.get("skipped_sha1s"), f"{key}.skipped_sha1s")
            ignored = seen | skipped
            new_ids = [i["id"] for i in manifest["items"] if i["sha1"] not in ignored]
            if not new_ids:
                self._settle(gid, pid, info["revision"])
                return info["revision"]
        target_snap = (
            entry["drive_id"],
            entry.get("parent_id", "0"),
            entry.get("target_label", ""),
            _int(entry.get("skipped_gen")),
        )
        task = await receiver.create_group_task(
            group_id=gid, post_id=pid, drive_id=entry["drive_id"], parent_id=entry.get("parent_id", "0"),
            target_label=entry.get("target_label", ""), selected_item_ids=new_ids,
            preloaded=(info, manifest), auto_follow=True)
        # 若 create_group_task 期间追更被关闭、台账被清除、手动保存介入或目标/选择代次变化，立刻撤销刚入队的自动任务
        cur_entry = self._live_saved_entry(gid, pid, include_sha1s=False)
        manual_started = self._has_active_manual_save(receiver, gid, pid)
        cur_target = (
            cur_entry.get("drive_id"),
            cur_entry.get("parent_id", "0"),
            cur_entry.get("target_label", ""),
            _int(cur_entry.get("skipped_gen")),
        ) if isinstance(cur_entry, dict) else None
        if (self.closed or (self.svc.groups.get(gid) or {}).get("status") != "active"
                or (ident_snap is not None and self.svc.identity_snapshot(gid) != ident_snap)
                or (ledger is not None and ledger.clear_gen(gid, pid) != clear_gen_before)
                or not isinstance(cur_entry, dict) or not cur_entry.get("auto_follow")
                or cur_entry.get("sidecar_corrupt")
                or manual_started or cur_target != target_snap):
            cancel_fn = getattr(receiver, "cancel", None)
            if callable(cancel_fn) and isinstance(task, dict) and isinstance(task.get("id"), str):
                try:
                    await cancel_fn(task["id"])
                except Exception:  # noqa: BLE001
                    pass
            if (isinstance(cur_entry, dict) and cur_entry.get("auto_follow") and not cur_entry.get("sidecar_corrupt")
                    and not self.closed and (self.svc.groups.get(gid) or {}).get("status") == "active"
                    and (ident_snap is None or self.svc.identity_snapshot(gid) == ident_snap)
                    and (ledger is None or ledger.clear_gen(gid, pid) == clear_gen_before)):
                cur_skip = max(_int(cur_entry.get("saved_revision")), self._cancelled_follow_rev(cur_entry, receiver))
                want_rev = max(self.svc.known_revision(gid, pid), _int(info.get("revision")))
                if want_rev > cur_skip:
                    self._mark_pending(gid, pid, want_rev)
            return None
        self._settle(gid, pid, info["revision"], task_id=task["id"])
        self.log.info(f"[RapidUpload] 群 {gid} 资源 {pid} 有新版本 r{info['revision']}，"
                      f"已自动追更 {len(new_ids)} 个新文件")
        return info["revision"]
