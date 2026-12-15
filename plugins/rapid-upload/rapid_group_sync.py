"""连载事件总线与单资源自动追更（设计 §4.2 第 6 条）。

发布方（源侧自动同步）：
- 仅当宿主声明 "events" 能力且 context.events 可用时订阅 after_upload / after_transfer；不改 manifest 权限表
  （插件已有 drive.upload），不加 drive.sync，不写 context.hooks 兜底。旧宿主 supported=False，只能手动同步。
- 事件只带路径（after_upload: drive_config_id + remote_path；after_transfer: target_drive_id + target_path），
  所以路径只做事件过滤；真正扫描一律按选中项 ID（scan_selection）执行——触发与扫描分离。
- 2.12：监听索引按「实际选中的每一项」建立 watch_paths = 上级目录路径 + 选中项名称：目录按前缀匹配，
  文件按完整路径（及其非根上级目录）匹配，绝不产生空前缀（选根目录下的连载文件夹不会让任意上传都触发扫描）。
  非根上级目录必须拿到完整的祖先路径链（drive_115_base 异常时返回 [] → 报错，不开启监听）。
  cached_path 仍记录发布时 parent_id 的路径（兼容旧记录与界面展示）。
- 源目录是否还在按选中项 ID 判断（115 对失效 cid 可能回落到根目录列表，按路径 / 列表非空判断会误扫根盘）；
  找不到 → source_missing = true，停止自动扫描。
- 首个命中事件后防抖 DEBOUNCE_SECONDS 合批；扫描进行中又收到事件 → 记待重扫标记（dirty），本轮结束后
  按防抖 / 最小间隔自动补扫，不丢事件。单帖锁内统一执行 MIN_SCAN_INTERVAL、失败时间记录与超限停用：
  任何一次扫描 / 发布触发 5000 文件、2 MiB 清单等上限 → 永久设置 sync_error 并写告警（手动同步时清除）。
- 事件总线队列满丢事件（dropped 增大）时，把全部可自动同步的连载排一次扫描。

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
import time
from typing import Any, Dict, Iterable, List, Optional, Set, Tuple

import rapid_crypto as rc
from rapid_common import HostTooOld, UserError, host_method, is_auth_error

SERIES = "series"
EVENTS = ("after_upload", "after_transfer")
DEBOUNCE_SECONDS = 45
MIN_SCAN_INTERVAL = 600
INDEX_TTL = 60                 # 连载索引缓存（秒）；发布 / 开关变化时主动失效
MAX_ALERTS = 50
ACTIVE = ("queued", "running")
MAX_FOLLOW_ROUNDS = 3          # 一次追更调用里因 pending_revision 连续补追的最多轮数
TEMP_STATUSES = (401, 429, 502, 503, 504)
LIMIT_MARKERS = ("上限", "超过")
EMPTY_CHAIN = "无法读取连载源目录的路径（网盘返回了空路径链），为避免误扫整个根目录，自动同步未开启"

Key = Tuple[str, str]
Watch = Tuple[str, str, int, str, bool]      # (gid, pid, drive_id, path, is_dir)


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


def _event_target(name: Any, data: Dict[str, Any]) -> Tuple[Any, str]:
    if name == "after_upload":
        return data.get("drive_config_id"), _norm(data.get("remote_path"))
    if name == "after_transfer":
        return data.get("target_drive_id"), _norm(data.get("target_path"))
    return None, ""


def _watch_paths(local: Any) -> List[Tuple[str, bool]]:
    raw = local.get("watch_paths") if isinstance(local, dict) else None
    out: List[Tuple[str, bool]] = []
    for w in raw if isinstance(raw, list) else []:
        if isinstance(w, dict) and isinstance(w.get("path"), str) and _norm(w["path"]):
            out.append((_norm(w["path"]), bool(w.get("dir"))))
    if not out and isinstance(local, dict) and "watch_paths" not in local:
        legacy = _norm(local.get("cached_path"))       # 旧记录：只有非空的上级目录路径才可监听
        if legacy:
            out.append((legacy, True))
    return out


def _watchable(local: Any) -> bool:
    return (isinstance(local, dict) and bool(local.get("is_series")) and bool(local.get("auto_sync"))
            and not local.get("source_missing") and not local.get("sync_error")
            and rc.is_int(local.get("drive_id")) and bool(_watch_paths(local)))


def _content(entries: Iterable[Dict[str, Any]]) -> Set[Tuple[str, int, str]]:
    return {(e["path"], e["size"], e["sha1"]) for e in entries}


def _is_limit(exc: UserError) -> bool:
    if getattr(exc, "status", 0) == 413 or getattr(exc, "code", "") == "too_large":
        return True
    text = str(exc)
    return any(m in text for m in LIMIT_MARKERS)


def _int(value: Any) -> int:
    return value if rc.is_int(value) and value > 0 else 0


class SyncManager:
    def __init__(self, svc: Any):
        self.svc = svc
        self.log = svc.log
        self.supported = False
        self.closed = False
        self._unsub: List[Any] = []
        self._index: Optional[List[Watch]] = None
        self._index_at = 0.0
        self._dropped = 0
        self._pending: Dict[Key, asyncio.Task] = {}
        self._locks: Dict[Key, asyncio.Lock] = {}
        self._scanning: Set[Key] = set()       # 2.12：正在扫描的帖子
        self._dirty: Set[Key] = set()          # 2.12：扫描期间收到新事件，结束后需要补扫
        self._following: Set[Key] = set()
        self._bg: Set[asyncio.Task] = set()
        listeners = getattr(svc, "task_listeners", None)
        if isinstance(listeners, list):
            listeners.append(self._on_task_done)   # 2.13：追更任务结束后复检 pending_revision

    # ── 生命周期（start 必须在事件循环里调用：宿主要求首次 subscribe 在 on_load 内） ──

    def start(self) -> None:
        ctx = self.svc.ctx
        caps = getattr(ctx, "capabilities", None) or ()
        events = getattr(ctx, "events", None) if "events" in caps else None
        if events is None:
            self.log.info("[RapidUpload] 宿主没有事件总线：连载只能手动「同步更新」（升级 DriveCat 后可自动同步）")
            return
        for name in EVENTS:
            try:
                self._unsub.append(events.subscribe(name, self._on_event))
            except Exception as exc:  # noqa: BLE001 - 订阅失败只降级为手动同步
                self.log.warning(f"[RapidUpload] 订阅 {name} 失败，连载自动同步不可用: {exc}")
        self.supported = bool(self._unsub)
        if self.supported:
            self._background(self._prepare_missing())

    async def close(self) -> None:
        self.closed = True
        for unsubscribe in self._unsub:
            try:
                unsubscribe()
            except Exception:  # noqa: BLE001
                pass
        self._unsub.clear()
        tasks = list(self._pending.values()) + list(self._bg)
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
        self._pending.clear()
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
        for store in (self._dirty, self._scanning, self._following):
            for key in [k for k in store if k[0] == gid]:
                store.discard(key)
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

    def _series(self) -> List[Watch]:
        now = time.monotonic()
        if self._index is None or now - self._index_at > INDEX_TTL:
            index: List[Watch] = []
            for gid, rec in list(self.svc.groups.items()):
                if rec.get("status") != "active":
                    continue
                for pid in self.svc.gstore.list_post_files(gid, SERIES):
                    local = self._load(gid, pid)
                    if _watchable(local):
                        for path, is_dir in _watch_paths(local):
                            index.append((gid, pid, local["drive_id"], path, is_dir))
            self._index, self._index_at = index, now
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
        """目录 ID → 相对网盘根的路径；根目录为 ""。非根目录拿到空 / 不完整的路径链一律报错（空祖先链保护）。"""
        if dir_id == "0":
            return ""
        chain = await get_ancestors(dir_id)
        names = [str((c.get("name") if isinstance(c, dict) else getattr(c, "name", "")) or "") for c in chain or []]
        if not names or not all(names):
            raise UserError(EMPTY_CHAIN, 502)
        return "/".join(names)

    async def prepare(self, gid: str, pid: str) -> str:
        """按实际选中项建立监听路径 watch_paths，并记下 parent_id 的路径 cached_path（返回值）。"""
        local = self._load(gid, pid)
        if local is None:
            raise UserError("本机没有这个资源的发布记录", 404)
        default = str(local.get("parent_id") or "0")
        selection = [i for i in local.get("selection") or [] if isinstance(i, dict) and i.get("id")]
        if not selection:
            raise UserError("连载没有选中的源文件或目录，自动同步未开启", 409)
        paths: Dict[str, str] = {}
        watch: List[Dict[str, Any]] = []
        found = 0
        unwatchable = 0
        try:
            drive = await self.svc.ctx.get_drive(local["drive_id"])
            list_files = host_method(drive, "list_files")
            get_ancestors = host_method(drive, "get_ancestors") if any(
                str(i.get("parent_id") or default) != "0" for i in selection) or default != "0" else None
            listings: Dict[str, Dict[str, Any]] = {}
            for entry in selection:
                parent = str(entry.get("parent_id") or default)
                if parent not in paths:
                    paths[parent] = await self._dir_path(get_ancestors, parent)
                if parent not in listings:
                    listings[parent] = {str(getattr(f, "id", "")): f for f in await list_files(parent)}
                info = listings[parent].get(str(entry["id"]))
                if info is None:
                    continue                   # 不在了：由扫描时的 source_missing 处理
                found += 1
                # 名称优先取网盘真实列表，其次取选中项自带的 name（只用于事件过滤，扫描仍按 ID）
                name = _norm(str(getattr(info, "name", "") or entry.get("name") or ""))
                if name:
                    path = f"{paths[parent]}/{name}" if paths[parent] else name
                    item = {"path": path, "dir": bool(getattr(info, "is_dir", entry.get("is_dir", False)))}
                elif paths[parent]:
                    item = {"path": paths[parent], "dir": True}   # 名称未知：退回监听非根上级目录（非空前缀）
                else:
                    unwatchable += 1           # 根目录下名称未知：无法安全监听，绝不生成空前缀
                    continue
                if item not in watch:
                    watch.append(item)
            if default not in paths:
                paths[default] = await self._dir_path(get_ancestors, default)
        except UserError:
            raise
        except HostTooOld as exc:
            raise UserError(exc.message) from None
        except Exception as exc:  # noqa: BLE001
            if is_auth_error(exc):
                raise UserError("115 登录已失效，请重新登录后再试", 401) from None
            raise UserError(f"读取连载源目录路径失败：{exc}", 502) from None
        if not found:
            raise UserError("在源目录里找不到连载选中的文件或目录，自动同步未开启", 404)
        if unwatchable:
            self._alert(gid, pid, f"有 {unwatchable} 个位于网盘根目录的连载选中项读不到名称，"
                                  "为避免误扫整个根目录，这些项不会自动同步（可手动同步）")
        local = self._load(gid, pid) or local
        local["watch_paths"] = watch
        local["cached_path"] = paths[default]
        self._save(gid, pid, local)
        return local["cached_path"]

    async def refresh_watch(self, gid: str, pid: str) -> bool:
        """2.12：republish() 换了 selection / drive_id / parent_id 后刷新监听路径与 cached_path。
        失败时去掉旧监听（绝不沿用指向旧源的路径）并写告警。返回是否成功。"""
        local = self._load(gid, pid)
        if local is None or not local.get("is_series"):
            return False
        try:
            await self.prepare(gid, pid)
            return True
        except UserError as exc:
            fresh = self._load(gid, pid) or local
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
                if local and local.get("is_series") and local.get("auto_sync") and "watch_paths" not in local:
                    try:
                        await self.prepare(gid, pid)
                    except UserError as exc:
                        self._alert(gid, pid, str(exc))

    # ── 事件 → 防抖调度 ──

    async def _on_event(self, event: Any) -> None:
        if self.closed or not isinstance(event, dict):
            return
        dropped = event.get("dropped")
        if rc.is_int(dropped) and dropped > self._dropped:
            self._dropped = dropped           # 中间丢过事件：所有连载都排一次扫描
            for gid, pid in {(w[0], w[1]) for w in self._series()}:
                self._schedule((gid, pid))
        data = event.get("data")
        if not isinstance(data, dict):
            return
        drive_id, path = _event_target(event.get("name"), data)
        if not rc.is_int(drive_id) or not path:
            return
        for gid, pid in {(g, p) for g, p, d, w, is_dir in self._series() if d == drive_id and _hit(path, w, is_dir)}:
            self._schedule((gid, pid))

    def _schedule(self, key: Key) -> None:
        if self.closed:
            return
        if key in self._scanning:
            self._dirty.add(key)               # 2.12：扫描进行中：记待重扫，本轮结束后补扫
            return
        task = self._pending.get(key)
        if task is not None and not task.done():
            return                             # 已在防抖窗口内：合批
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
        await self._guarded(self.run_sync(*key, auto=True))

    # ── 扫描与发布 ──

    async def _source_missing(self, local: Dict[str, Any]) -> bool:
        """选中项一个都不在各自的上级目录里 → 源已不存在。列表失败按临时错误抛出，不判定为丢失。"""
        selection = [i for i in local.get("selection") or [] if isinstance(i, dict) and i.get("id")]
        if not selection:
            return True
        default = str(local.get("parent_id") or "0")
        try:
            drive = await self.svc.ctx.get_drive(local["drive_id"])
            list_files = host_method(drive, "list_files")
            present: Set[str] = set()
            for parent in {str(i.get("parent_id") or default) for i in selection}:
                present |= {str(getattr(f, "id", "")) for f in await list_files(parent)}
        except HostTooOld as exc:
            raise UserError(exc.message) from None
        except Exception as exc:  # noqa: BLE001
            if is_auth_error(exc):
                raise UserError("115 登录已失效，请重新登录后再试", 401) from None
            raise UserError(f"读取连载源目录失败：{exc}", 502) from None
        return not any(str(i["id"]) in present for i in selection)

    def _stop(self, gid: str, pid: str, local: Dict[str, Any], exc: UserError, now: int) -> None:
        """超出 5000 文件 / 2 MiB 等上限：永久停用自动同步（手动同步时清除）并告警。"""
        fresh = self._load(gid, pid) or local
        fresh.update(sync_error=str(exc), last_scan_at=now, last_error_at=now)
        self._save(gid, pid, fresh)
        self._alert(gid, pid, f"自动同步已停止：{exc}")

    def _temp_fail(self, gid: str, pid: str, local: Dict[str, Any], exc: UserError, now: int) -> Dict[str, Any]:
        fresh = self._load(gid, pid) or local
        fresh.update(last_scan_at=now, last_error_at=now)     # 按最小间隔稍后再试，不连续重扫
        self._save(gid, pid, fresh)
        self.log.info(f"[RapidUpload] 连载自动同步失败（稍后重试）: {exc}")
        return {"changed": False, "error": str(exc)}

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
        local = self._load(gid, pid)
        if local is None:
            raise UserError("只能在发布这个资源的设备上同步（本机没有它的发布记录）", 404)
        if auto and (not _watchable(local) or self.svc.groups.get(gid, {}).get("status") != "active"):
            return {"changed": False, "skipped": True}
        now = int(self.svc.clock())
        if auto and now - _int(local.get("last_scan_at")) < MIN_SCAN_INTERVAL:
            self._dirty.add((gid, pid))        # 锁内统一执行最小间隔：到点后补扫
            return {"changed": False, "deferred": True}
        try:
            missing = await self._source_missing(local)
            files = [] if missing else (await self.svc.publisher._scan(
                local["drive_id"], local.get("parent_id", "0"), local.get("selection") or []))[0]
        except UserError as exc:
            if getattr(exc, "status", 0) not in TEMP_STATUSES and _is_limit(exc):
                self._stop(gid, pid, local, exc, now)
                if auto:
                    return {"changed": False, "error": str(exc), "stopped": True}
                raise
            if not auto:
                raise
            return self._temp_fail(gid, pid, local, exc, now)
        if missing:
            local.update(source_missing=True, last_scan_at=now)
            self._save(gid, pid, local)
            self._alert(gid, pid, "连载源目录已不存在（可能被移动或删除），已停止自动同步")
            if auto:
                return {"changed": False, "source_missing": True}
            raise UserError("连载源目录已不存在（可能被移动或删除），请重新选择要发布的文件", 404)
        current = _content(v for v in (local.get("ids") or {}).values() if isinstance(v, dict))
        scanned = _content(files)
        if scanned == current:
            local["last_scan_at"] = now
            self._save(gid, pid, local)
            return {"changed": False}
        added, removed = len(scanned - current), len(current - scanned)
        summary = f"自动同步：新增 {added} 个文件" + (f"、移除 {removed} 个" if removed else "")
        try:
            result = await self.svc.publisher.republish(gid, pid, change_summary=summary)
        except UserError as exc:
            temporary = getattr(exc, "status", 0) in TEMP_STATUSES
            if not temporary and (auto or _is_limit(exc)):
                self._stop(gid, pid, local, exc, now)    # 超限等：停止自动推送，等用户处理
                if auto:
                    return {"changed": False, "error": str(exc), "stopped": True}
            if not auto:
                raise
            return self._temp_fail(gid, pid, local, exc, now)
        self.invalidate()
        return {"changed": True, **result}

    async def sync_now(self, gid: str, pid: str) -> Dict[str, Any]:
        """手动「同步更新」：清除 sync_error / source_missing 后立即扫描（不受最小间隔限制）。"""
        local = self._load(gid, pid)
        if local is None:
            raise UserError("只能在发布这个资源的设备上同步（本机没有它的发布记录）", 404)
        if local.pop("sync_error", None) is not None or local.get("source_missing"):
            local["source_missing"] = False
            self._save(gid, pid, local)
        return await self.run_sync(gid, pid, auto=False)

    async def set_auto_sync(self, gid: str, pid: str, enabled: bool) -> Dict[str, Any]:
        local = self._load(gid, pid)
        if local is None:
            raise UserError("只能在发布这个资源的设备上设置自动同步", 404)
        if enabled and not self.supported:
            raise UserError("当前 DriveCat 版本没有事件总线，无法自动同步，请升级后再开启（仍可手动同步）", 409)
        local["auto_sync"] = bool(enabled)
        if enabled:
            local.pop("sync_error", None)
        self._save(gid, pid, local)
        if enabled and "watch_paths" not in local:
            await self.prepare(gid, pid)
        return self.status(gid, pid)

    def status(self, gid: str, pid: str) -> Dict[str, Any]:
        local = self._load(gid, pid) or {}
        key = (gid, pid)
        task = self._pending.get(key)
        return {"supported": self.supported, "is_series": bool(local.get("is_series")),
                "auto_sync": bool(local.get("auto_sync")), "source_missing": bool(local.get("source_missing")),
                "sync_error": local.get("sync_error") or "", "last_scan_at": local.get("last_scan_at"),
                "last_error_at": local.get("last_error_at"),
                "watching": _watchable(local), "watch_count": len(_watch_paths(local)),
                "scan_pending": bool(task and not task.done()) or key in self._dirty,
                "scanning": key in self._scanning}

    # ── 接收方：单资源自动追更 ──

    def set_auto_follow(self, gid: str, pid: str, enabled: bool) -> Dict[str, Any]:
        key = f"{gid}:{pid}"
        saved = self.svc.gstore.load_saved()
        entry = saved.get(key)
        if not isinstance(entry, dict) or not rc.is_int(entry.get("drive_id")):
            raise UserError("请先秒存一次这个资源（追更会存到同一个目录），再开启追更", 409)
        entry["auto_follow"] = bool(enabled)
        if not enabled:
            entry.pop("pending_revision", None)
        self.svc.gstore.save_saved(saved)
        return {"auto_follow": entry["auto_follow"]}

    def _pending_rev(self, gid: str, pid: str) -> int:
        entry = self.svc.gstore.load_saved().get(f"{gid}:{pid}")
        return _int(entry.get("pending_revision")) if isinstance(entry, dict) else 0

    def _mark_pending(self, gid: str, pid: str, rev: int) -> None:
        """2.13：持久化每帖最高待追更版本（插件重启后仍会补追）。"""
        key = f"{gid}:{pid}"
        saved = self.svc.gstore.load_saved()
        entry = saved.get(key)
        if isinstance(entry, dict) and rev > _int(entry.get("pending_revision")):
            entry["pending_revision"] = rev
            self.svc.gstore.save_saved(saved)

    def _settle(self, gid: str, pid: str, handled: int, *, task_id: Optional[str] = None) -> None:
        """本轮追更处理到 handled 版本：清掉不再领先的 pending_revision，记录追更任务。"""
        key = f"{gid}:{pid}"
        saved = self.svc.gstore.load_saved()
        entry = saved.get(key)
        if not isinstance(entry, dict):
            return
        if task_id is None:
            entry["saved_revision"] = max(_int(entry.get("saved_revision")), handled)
        else:
            entry["follow_task_id"] = task_id
            entry["follow_revision"] = handled
        if _int(entry.get("pending_revision")) <= handled:
            entry.pop("pending_revision", None)
        self.svc.gstore.save_saved(saved)

    async def recover_pending_follows(self, only_gid: Optional[str] = None) -> None:
        """2.13：插件启动 / 群认证成功时，复检已持久化且领先已存版本的 pending_revision（恢复重启中断的追更）。"""
        if self.closed:
            return
        saved = self.svc.gstore.load_saved()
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
            if pending > base:
                by_group.setdefault(gid, []).append(pid)
        for gid, pids in by_group.items():
            await self.on_posts_changed(gid, pids)

    async def on_posts_changed(self, gid: str, pids: Iterable[str]) -> None:
        """GroupService.sync_posts 发现新帖或 revision 变化后调用（也由追更任务结束 / 重启恢复复检调用）。"""
        saved = self.svc.gstore.load_saved()
        for pid in pids:
            entry = saved.get(f"{gid}:{pid}")
            if not isinstance(entry, dict) or not entry.get("auto_follow"):
                continue
            base = _int(entry.get("saved_revision"))
            latest = max(self.svc.known_revision(gid, pid), _int(entry.get("pending_revision")))
            key = (gid, pid)
            if latest <= base:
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

    def _on_task_done(self, task: Dict[str, Any], items: List[Dict[str, Any]]) -> None:
        """2.13：群来源任务结束（台账已由 record_saved 更新）：若期间出现了比该任务更新的版本，立即再追一次。"""
        source = task.get("source") if isinstance(task, dict) else None
        if not isinstance(source, dict) or source.get("kind") != "group" or self.closed:
            return
        gid, pid, rev = source.get("group_id"), source.get("post_id"), _int(source.get("revision"))
        if not isinstance(gid, str) or not isinstance(pid, str):
            return
        entry = self.svc.gstore.load_saved().get(f"{gid}:{pid}")
        if not isinstance(entry, dict) or not entry.get("auto_follow"):
            return
        if _int(entry.get("pending_revision")) > rev and (gid, pid) not in self._following:
            try:
                self._background(self.on_posts_changed(gid, [pid]))
            except RuntimeError:               # 没有运行中的事件循环（测试 / 关闭期间）
                pass

    async def _follow(self, gid: str, pid: str) -> Optional[int]:
        """追一次：返回本轮处理到的 revision；上一轮任务未结束时记 pending_revision 并返回 None。"""
        receiver = getattr(self.svc, "receiver", None)
        if receiver is None or (self.svc.groups.get(gid) or {}).get("status") != "active":
            return None
        key = f"{gid}:{pid}"
        entry = self.svc.gstore.load_saved().get(key) or {}
        old_tid = entry.get("follow_task_id")
        old = receiver.tasks.get(old_tid) if isinstance(old_tid, str) else None
        if old is not None and old.get("status") in ACTIVE:
            # 上一轮追更还没跑完：记下最高待追版本，任务结束回调里复检（2.13，不漏版本）
            self._mark_pending(gid, pid, self.svc.known_revision(gid, pid))
            return None
        info, manifest = await self.svc.load_manifest(gid, pid)
        seen = {s for s in entry.get("saved_sha1s") or [] if isinstance(s, str)}
        new_ids = [i["id"] for i in manifest["items"] if i["sha1"] not in seen]
        if not new_ids:
            self._settle(gid, pid, info["revision"])
            return info["revision"]
        if old is not None:
            try:
                receiver.delete(old_tid)       # 同一资源只保留一条追更记录
            except UserError:
                pass
        task = await receiver.create_group_task(
            group_id=gid, post_id=pid, drive_id=entry["drive_id"], parent_id=entry.get("parent_id", "0"),
            target_label=entry.get("target_label", ""), selected_item_ids=new_ids,
            preloaded=(info, manifest), auto_follow=True)
        self._settle(gid, pid, info["revision"], task_id=task["id"])
        self.log.info(f"[RapidUpload] 群 {gid} 资源 {pid} 有新版本 r{info['revision']}，"
                      f"已自动追更 {len(new_ids)} 个新文件")
        return info["revision"]
