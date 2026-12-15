"""群组接收侧已存台账（group_saved.json）与远程秒存执行。

台账是纯本地的（设计 §6：不依赖 30 条任务历史上限、不额外扫 115、不做发布侧去重）。
写入时机仍是 GroupService.record_saved（群来源接收任务结束时，顺带补注册保种）；本模块负责：

- state / annotate：帖子上的「已存 / 已存 X/N / 有更新」与上次保存位置，供群组 Tab 与「隐藏已存」筛选；
  2.13：本地缓存了当前最新 revision 的已解密清单时，完整度按「清单条目 ∩ 已存 sha1」的实际交集计算
  （帖子删旧文件、加新文件、含重复副本、只存成功一部分都能准确区分），否则退回卡片 file_count 估算；
- mark / clear：手动标记已存（不扫 115，按当前 revision 记）/ 清除标记；
- save_incremental：一键增量秒存——只取 saved_sha1s 之外的文件（只增不删），默认存到上次位置；
- forget_group：删除群记录 / 群身份变化时清掉该群的全部台账；
- remote_save：群主 Bot 的 /save 经 §5.5 指令转来。on_group_cmd 已做完解密 / 时间窗 / 防重放 /
  remote_save_enabled 开关；这里只负责「默认目录 → 帖子存在 → 是否已存 → 入队」，返回 §5.6 回执码。
  2.16：同一帖子按 (gid, pid) 入队锁串行（并发多次点击产生不同 cmd_id 也不会重复建任务）；
  已拉取并验证的 (帖子信息, 清单) 直接交给 create_group_task（preloaded），不再二次请求 Relay，
  保证在 Relay 15 秒命令超时内返回回执。
"""

import asyncio
from typing import Any, Dict, Iterable, List, Optional, Set, Tuple

import rapid_crypto as rc
import rapid_group_crypto as gc
from rapid_common import UserError
from rapid_group_sync import ACTIVE

LOCATION_KEYS = ("drive_id", "drive_name", "parent_id", "target_label", "last_saved_at")
MANIFESTS = "manifests"                   # 与 rapid_groups.MANIFESTS 一致（不反向导入，避免循环）
SAVED_STATES = ("unsaved", "partial", "complete", "has_update")


def _key(gid: str, pid: str) -> str:
    return f"{gid}:{pid}"


def _sha1s(entry: Optional[Dict[str, Any]]) -> Set[str]:
    return {s for s in (entry or {}).get("saved_sha1s") or [] if rc.is_sha1_lower(s)}


def _rev(value: Any) -> int:
    return value if rc.is_int(value) and value > 0 else 0


def _http_status(exc: UserError) -> int:
    for attr in ("status", "status_code"):
        value = getattr(exc, attr, None)
        if rc.is_int(value):
            return value
    return 0


def _file_items(manifest: Any) -> Optional[List[Dict[str, Any]]]:
    items = manifest.get("items") if isinstance(manifest, dict) else None
    if not isinstance(items, list):
        return None
    return [i for i in items if isinstance(i, dict) and rc.is_sha1_lower(i.get("sha1"))]


class SavedLedger:
    def __init__(self, svc: Any):
        self.svc = svc
        self.log = svc.log
        self._remote: Dict[str, str] = {}      # "gid:pid" → 最近一次远程秒存的任务 ID（同帖合并）
        self._remote_locks: Dict[str, asyncio.Lock] = {}   # 2.16：按 (gid, pid) 的远程秒存入队锁

    # ── 台账读写 ──

    def _load(self) -> Dict[str, Dict[str, Any]]:
        return self.svc.gstore.load_saved()

    def _save(self, saved: Dict[str, Dict[str, Any]]) -> None:
        self.svc.gstore.save_saved(saved)

    def entry(self, gid: str, pid: str) -> Optional[Dict[str, Any]]:
        entry = self._load().get(_key(gid, pid))
        return entry if isinstance(entry, dict) else None

    def _post(self, gid: str, pid: str) -> Optional[Dict[str, Any]]:
        posts = self.svc.cache(gid).get("posts")
        post = posts.get(pid) if isinstance(posts, dict) else None
        return post if isinstance(post, dict) else None

    def _post_total(self, gid: str, pid: str) -> Optional[int]:
        card = (self._post(gid, pid) or {}).get("card")
        total = card.get("file_count") if isinstance(card, dict) else None
        return total if rc.is_int(total) else None

    def _title(self, gid: str, pid: str, fallback: str = "") -> str:
        card = (self._post(gid, pid) or {}).get("card")
        title = card.get("title") if isinstance(card, dict) else None
        return title if isinstance(title, str) and title else fallback

    def _current_items(self, gid: str, pid: str) -> Optional[List[Dict[str, Any]]]:
        """本地缓存的「当前最新 revision」清单文件条目；没有缓存或版本不是最新时返回 None。"""
        latest = self.svc.known_revision(gid, pid)
        if latest <= 0:
            return None
        try:
            cached = self.svc.gstore.load_post_file(gid, MANIFESTS, pid)
        except Exception:  # noqa: BLE001 - 缓存读不了就退回估算
            return None
        if not isinstance(cached, dict) or cached.get("revision") != latest:
            return None
        return _file_items(cached.get("manifest"))

    # ── 只读视图 ──

    def state(self, gid: str, pid: str, entry: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
        """帖子的已存状态。saved=False 表示本机从没存过 / 标记过。

        status ∈ unsaved / partial / complete / has_update；count_exact=True 表示数量按当前清单交集精确计算。"""
        entry = entry if entry is not None else self.entry(gid, pid)
        if not entry:
            return {"saved": False, "status": "unsaved"}
        seen = _sha1s(entry)
        saved_rev = _rev(entry.get("saved_revision"))
        latest = self.svc.known_revision(gid, pid)
        behind = bool(saved_rev) and latest > saved_rev
        manual = bool(entry.get("manual_marked"))
        items = self._current_items(gid, pid)
        exact = items is not None
        if exact:
            total: Optional[int] = len(items)
            count = sum(1 for i in items if i["sha1"] in seen)
        else:
            total = self._post_total(gid, pid)
            if total is None and rc.is_int(entry.get("total_items")):
                total = entry["total_items"]
            count = len(seen) if total is None else min(len(seen), total)

        if manual and not behind:
            complete = True                    # 手动标记：按标记时的 revision 视为已存
        elif exact:
            # 交集精确：当前清单全部文件都已存（新版本只删了文件也算完整）；空清单要求版本不落后
            complete = count >= total and (total > 0 or not behind)
        else:
            complete = total is not None and count >= total and not behind
        has_update = not complete and behind
        if complete:
            status = "complete"
        elif has_update:
            status = "has_update"
        elif count > 0 or manual:
            status = "partial"
        else:
            status = "unsaved"
        out = {
            "saved": True,
            "status": status,
            "complete": complete,
            "saved_count": count,
            "total": total,
            "count_exact": exact,
            "saved_revision": saved_rev,
            "has_update": has_update,
            "manual_marked": manual,
            "auto_follow": bool(entry.get("auto_follow")),
        }
        out.update({k: entry.get(k) for k in LOCATION_KEYS})
        return out

    def annotate(self, gid: str, posts: Iterable[Dict[str, Any]]) -> List[Dict[str, Any]]:
        """给帖子列表逐条加 saved 字段（只读一次台账文件）。"""
        saved = self._load()
        out = []
        for post in posts:
            pid = post.get("post_id")
            entry = saved.get(_key(gid, pid)) if isinstance(pid, str) else None
            state = self.state(gid, pid, entry) if isinstance(entry, dict) else {"saved": False, "status": "unsaved"}
            out.append({**post, "saved": state})
        return out

    # ── 手动标记 / 清除 / 清理 ──

    def mark(self, gid: str, pid: str) -> Dict[str, Any]:
        """手动标记为已存：按当前已知 revision 记，之后出新版本照常显示「有更新」。"""
        self.svc._require(gid, active=False)
        if not gc.is_ident(pid):
            raise UserError("帖子 ID 不合法")
        latest = self.svc.known_revision(gid, pid)
        if latest <= 0:
            raise UserError("群里没有这个资源（可能已被撤回）", 404)
        saved = self._load()
        key = _key(gid, pid)
        old = saved.get(key) if isinstance(saved.get(key), dict) else {}
        total = self._post_total(gid, pid)
        saved[key] = {
            **old,
            "saved_revision": max(_rev(old.get("saved_revision")), latest),
            "saved_sha1s": sorted(_sha1s(old)),
            "total_items": total if total is not None else old.get("total_items", 0),
            "last_saved_at": old.get("last_saved_at") or int(self.svc.clock()),
            "manual_marked": True,
            "auto_follow": bool(old.get("auto_follow")),
        }
        self._save(saved)
        return self.state(gid, pid, saved[key])

    def clear(self, gid: str, pid: str) -> Dict[str, Any]:
        """清除已存标记（连同追更开关和上次位置一起清掉；不动 115 里的文件）。"""
        self.svc._require(gid, active=False)
        saved = self._load()
        if saved.pop(_key(gid, pid), None) is not None:
            self._save(saved)
        self._remote.pop(_key(gid, pid), None)
        return {"saved": False, "status": "unsaved"}

    def forget_group(self, gid: str) -> int:
        prefix = f"{gid}:"
        saved = self._load()
        keys = [k for k in saved if k.startswith(prefix)]
        for k in keys:
            saved.pop(k, None)
        if keys:
            self._save(saved)
        for store in (self._remote, self._remote_locks):
            for k in [k for k in store if k.startswith(prefix)]:
                store.pop(k, None)
        return len(keys)

    # ── 增量秒存 ──

    def _receiver(self) -> Any:
        receiver = getattr(self.svc, "receiver", None)
        if receiver is None:
            raise UserError("接收服务未启动", 503)
        return receiver

    @staticmethod
    def _task_active(receiver: Any, task_id: Optional[str]) -> bool:
        task = receiver.tasks.get(task_id) if isinstance(task_id, str) else None
        return task is not None and task.get("status") in ACTIVE

    async def save_incremental(self, gid: str, pid: str, *, drive_id: Optional[int] = None,
                               parent_id: Optional[str] = None,
                               target_label: Optional[str] = None) -> Dict[str, Any]:
        """一键增量秒存：只存台账里没有的文件（只增不删）；不传目标时存到上次的位置。"""
        self.svc._require(gid)
        receiver = self._receiver()
        entry = self.entry(gid, pid) or {}
        if drive_id is None:
            drive_id = entry.get("drive_id")
        if not rc.is_int(drive_id):
            raise UserError("还没有存过这个资源，请先选择目录秒存一次", 409)
        parent = parent_id if parent_id is not None else entry.get("parent_id", "0")
        label = target_label if target_label is not None else entry.get("target_label", "")
        return await receiver.create_group_task(
            group_id=gid, post_id=pid, drive_id=drive_id, parent_id=str(parent or "0"),
            target_label=label or "", exclude_sha1s=_sha1s(entry))

    # ── 远程秒存（§5.5 save_post → §5.6 回执码） ──

    async def remote_save(self, gid: str, pid: str, cmd: Dict[str, Any]) -> Tuple[str, str]:
        """cmd 已通过 on_group_cmd 的全部校验；cmd['seq'] 只是 Bot 侧给帖子的展示序号，这里不依赖它。

        2.16：同帖入队锁内串行执行「是否已在队列 → 拉清单 → 建任务 → 记录任务 ID」，
        并发的第二条指令拿到锁时一定能看到第一条建好的任务，直接回 queued。"""
        key = _key(gid, pid)
        lock = self._remote_locks.get(key)
        if lock is None:
            lock = self._remote_locks[key] = asyncio.Lock()
        async with lock:
            return await self._remote_save_locked(gid, pid, key)

    async def _remote_save_locked(self, gid: str, pid: str, key: str) -> Tuple[str, str]:
        rec = self.svc.groups.get(gid)
        if rec is None or rec.get("status") != "active":
            return "error", "本机已不在这个群"
        receiver = getattr(self.svc, "receiver", None)
        if receiver is None:
            return "error", "接收服务未启动"
        drive_id = rec.get("default_drive_id")
        if not rc.is_int(drive_id):
            return "no_target", "对方还没设置这个群的默认秒存目录"
        parent = str(rec.get("default_parent_id") or "0")
        label = rec.get("default_target_label") or ""

        if self._task_active(receiver, self._remote.get(key)):
            return "queued", "这个资源已在秒存队列中"

        if self.svc.known_revision(gid, pid) <= 0:
            try:                               # 指令可能比 post_created 事件先到：补一次增量同步
                await self.svc.sync_posts(gid)
            except UserError as exc:
                self.log.info(f"[RapidUpload] 远程秒存前同步群 {gid} 失败: {exc}")
        if self.svc.known_revision(gid, pid) <= 0:
            return "post_not_found", "群里没有这个资源（可能已被撤回）"
        try:
            info, manifest = await self.svc.load_manifest(gid, pid)
        except UserError as exc:
            if _http_status(exc) == 404:
                return "post_not_found", "群里没有这个资源（可能已被撤回）"
            raise

        title = self._title(gid, pid, manifest.get("title", "") or pid)
        entry = self.entry(gid, pid)
        seen = _sha1s(entry)
        state = self.state(gid, pid, entry) if entry else {"saved": False}
        if entry and not seen and state.get("manual_marked") and not state.get("has_update"):
            return "already_saved", f"「{title}」已手动标记为已存"
        if seen and all(i["sha1"] in seen for i in manifest["items"]):
            return "already_saved", f"「{title}」已存过，没有新文件"

        kwargs: Dict[str, Any] = {"exclude_sha1s": seen} if seen else {}   # 首次存保留空目录
        try:
            # 2.16：复用刚验证过的 (info, manifest)，不再让接收引擎二次向 Relay 拉清单
            task = await receiver.create_group_task(group_id=gid, post_id=pid, drive_id=drive_id,
                                                    parent_id=parent, target_label=label,
                                                    preloaded=(info, manifest), **kwargs)
        except UserError as exc:
            if "没有需要秒存的文件" in str(exc):
                return "already_saved", f"「{title}」已存过，没有新文件"
            raise
        self._remote[key] = task["id"]
        where = label or task.get("target", {}).get("drive_name") or "默认目录"
        count = task.get("total", 0)
        self.log.info(f"[RapidUpload] 群 {gid} 远程秒存 {pid} r{info['revision']}：{count} 个文件入队")
        return "queued", f"已加入秒存队列：「{title}」{count} 个文件 → {where}"
