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
MAX_REMOTE_REPLY = 200                    # 与 rapid_groups.MAX_REPLY_MESSAGE 一致：截断标题/路径，保留固定后缀


def _key(gid: str, pid: str) -> str:
    return f"{gid}:{pid}"


def sha1_set(raw: Any, log: Any = None, label: str = "") -> Set[str]:
    """容错读取持久化 SHA1 集合：非列表/集合（如损坏的 int/str/dict）记警告并降级为空集，绝不抛 TypeError 或逐字符拆分。"""
    if raw is None:
        return set()
    if not isinstance(raw, (list, tuple, set)):
        if log is not None:
            log.warning(f"[RapidUpload] 台账字段 {label or 'sha1s'} 类型异常（{type(raw).__name__}），已忽略")
        return set()
    return {s for s in raw if rc.is_sha1_lower(s)}


def _sha1s(entry: Optional[Dict[str, Any]], log: Any = None, label: str = "") -> Set[str]:
    return sha1_set((entry or {}).get("saved_sha1s"), log, label)


def _format_remote_reply(title: str, count: int, where: str, suffix: str = "",
                         max_len: int = MAX_REMOTE_REPLY) -> str:
    """组装远程 /save 入队回执：总长度不超过 max_len，超长时优先截断标题与路径，确保固定 suffix 完整保留。"""
    head = "已加入秒存队列：「"
    mid = f"」{count} 个文件 → "
    full = f"{head}{title}{mid}{where}{suffix}"
    if len(full) <= max_len:
        return full
    fixed = len(head) + len(mid) + len(suffix)
    budget = max(0, max_len - fixed)
    if budget == 0:
        return (f"{head}{mid}{suffix}")[:max_len]
    t_budget = max(1, min(len(title), (budget * 2) // 3 or 1))
    w_budget = max(0, budget - t_budget)
    if len(where) < w_budget:
        t_budget = min(len(title), budget - len(where))
        w_budget = len(where)
    t_out = title if len(title) <= t_budget else (title[: max(1, t_budget - 1)] + "…" if t_budget > 1 else title[:1])
    w_out = where if len(where) <= w_budget else (where[: max(1, w_budget - 1)] + "…" if w_budget > 1 else where[:w_budget])
    return f"{head}{t_out}{mid}{w_out}{suffix}"[:max_len]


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
        self._inflight_remote: Dict[str, int] = {}         # R4-P2-02：等待锁 / 同步 / 拉清单中的同帖远程请求计数
        self._exact_cache: Dict[Tuple[Any, ...], Tuple[int, int]] = {}  # (gid, pid, latest_rev, saved_rev, saved_count, last_saved_at) → (count, total)
        self._sidecar_ok_cache: Dict[Tuple[Any, ...], bool] = {}       # (gid, pid, sidecar_file, sidecar_digest, stat) → bool

    # ── 台账读写 ──

    def _load(self) -> Dict[str, Dict[str, Any]]:
        return self.svc.gstore.load_saved()

    def _load_summaries(self) -> Dict[str, Dict[str, Any]]:
        loader = getattr(self.svc.gstore, "load_saved_summaries", None)
        return loader() if callable(loader) else self.svc.gstore.load_saved()

    def _load_one(self, gid: str, pid: str, *, include_sha1s: bool = True) -> Optional[Dict[str, Any]]:
        loader = getattr(self.svc.gstore, "load_saved_entry", None)
        if callable(loader):
            return loader(gid, pid, include_sha1s=include_sha1s)
        return self.svc.gstore.load_saved().get(_key(gid, pid))

    def _save_one(self, gid: str, pid: str, entry: Dict[str, Any], *, update_sha1s: bool = True) -> None:
        saver = getattr(self.svc.gstore, "save_saved_entry", None)
        if callable(saver):
            saver(gid, pid, entry, update_sha1s=update_sha1s)
            return
        saved = self._load()
        saved[_key(gid, pid)] = entry
        self._save(saved)

    def _delete_one(self, gid: str, pid: str) -> bool:
        deleter = getattr(self.svc.gstore, "delete_saved_entry", None)
        if callable(deleter):
            return deleter(gid, pid)
        saved = self._load()
        key = _key(gid, pid)
        if key in saved:
            saved.pop(key, None)
            self._save(saved)
            return True
        return False

    def _save(self, saved: Dict[str, Dict[str, Any]]) -> None:
        self.svc.gstore.save_saved(saved)

    def _load_meta(self) -> Dict[str, Dict[str, int]]:
        loader = getattr(self.svc.gstore, "load_saved_meta", None)
        return loader() if callable(loader) else {}

    def _save_meta(self, meta: Dict[str, Dict[str, int]]) -> None:
        saver = getattr(self.svc.gstore, "save_saved_meta", None)
        if callable(saver):
            saver(meta)

    def clear_gen(self, gid: str, pid: str) -> int:
        if not isinstance(gid, str) or not gc.is_ident(pid):
            return 0
        key = _key(gid, pid)
        meta_one = getattr(self.svc.gstore, "load_saved_meta_entry", None)
        rec = meta_one(gid, pid) if callable(meta_one) else self._load_meta().get(key)
        meta_cg = rec["clear_gen"] if isinstance(rec, dict) and rc.is_int(rec.get("clear_gen")) and rec["clear_gen"] >= 0 else 0
        raw = self._load_one(gid, pid, include_sha1s=False)
        ent_cg = raw.get("clear_gen") if isinstance(raw, dict) and rc.is_int(raw.get("clear_gen")) and raw["clear_gen"] >= 0 else 0
        return max(meta_cg, ent_cg)

    def _live_entry(self, key: str, raw: Any, meta: Optional[Dict[str, Dict[str, int]]] = None) -> Optional[Dict[str, Any]]:
        """R2-P2-02：识别 clear() 写入 meta 后、删 saved 前崩溃残留的幽灵条目。"""
        if not isinstance(raw, dict):
            return None
        if meta is not None:
            m = meta.get(key)
        else:
            meta_one = getattr(self.svc.gstore, "load_saved_meta_entry", None)
            gid, sep, pid = key.partition(":")
            m = meta_one(gid, pid) if (sep and callable(meta_one)) else self._load_meta().get(key)
        meta_cg = m["clear_gen"] if isinstance(m, dict) and rc.is_int(m.get("clear_gen")) and m["clear_gen"] >= 0 else 0
        ent_cg = raw.get("clear_gen") if rc.is_int(raw.get("clear_gen")) and raw["clear_gen"] >= 0 else 0
        if meta_cg > ent_cg:
            return None
        return raw

    def live_saved(self, *, include_sha1s: bool = True) -> Dict[str, Dict[str, Any]]:
        saved = self._load() if include_sha1s else self._load_summaries()
        meta = self._load_meta()
        out: Dict[str, Dict[str, Any]] = {}
        for key, raw in saved.items():
            live = self._live_entry(key, raw, meta)
            if live is not None:
                out[key] = live
        return out

    def next_intent_gen(self, gid: str, pid: str) -> int:
        """为该帖分配单调递增的追更/勾选/目标意图代次（同步执行，在任何 await 之前调用）。"""
        if not isinstance(gid, str) or not gc.is_ident(pid):
            return 0
        key = _key(gid, pid)
        meta = self._load_meta()
        rec = meta.get(key) or {"clear_gen": 0, "intent_gen": 0}
        entry = self._live_entry(key, self._load_summaries().get(key), meta) or {}
        e_follow = entry.get("auto_follow_gen") if rc.is_int(entry.get("auto_follow_gen")) else 0
        e_skip = entry.get("skipped_gen") if rc.is_int(entry.get("skipped_gen")) else 0
        e_target = entry.get("target_gen") if rc.is_int(entry.get("target_gen")) else 0
        cg = max(rec.get("clear_gen", 0), entry.get("clear_gen") if rc.is_int(entry.get("clear_gen")) else 0)
        nxt = max(rec.get("intent_gen", 0), e_follow, e_skip, e_target) + 1
        meta[key] = {"clear_gen": cg, "intent_gen": nxt}
        self._save_meta(meta)
        return nxt

    def _bump_clear(self, gid: str, pid: str) -> Tuple[int, int]:
        if not isinstance(gid, str) or not gc.is_ident(pid):
            return 0, 0
        key = _key(gid, pid)
        meta = self._load_meta()
        rec = meta.get(key) or {"clear_gen": 0, "intent_gen": 0}
        raw = self._load_summaries().get(key)
        entry = raw if isinstance(raw, dict) else {}
        e_follow = entry.get("auto_follow_gen") if rc.is_int(entry.get("auto_follow_gen")) else 0
        e_skip = entry.get("skipped_gen") if rc.is_int(entry.get("skipped_gen")) else 0
        e_target = entry.get("target_gen") if rc.is_int(entry.get("target_gen")) else 0
        e_clear = entry.get("clear_gen") if rc.is_int(entry.get("clear_gen")) and entry["clear_gen"] >= 0 else 0
        cg = max(rec.get("clear_gen", 0), e_clear) + 1
        ig = max(rec.get("intent_gen", 0), e_follow, e_skip, e_target) + 1
        meta[key] = {"clear_gen": cg, "intent_gen": ig}
        self._save_meta(meta)
        return cg, ig

    def _has_post_task(self, gid: str, pid: str) -> bool:
        receiver = getattr(self.svc, "receiver", None)
        tasks = getattr(receiver, "tasks", None) if receiver is not None else None
        if not isinstance(tasks, dict):
            return False
        for t in tasks.values():
            if not isinstance(t, dict):
                continue
            src = t.get("source")
            if isinstance(src, dict) and src.get("kind") == "group" and src.get("group_id") == gid and src.get("post_id") == pid:
                return True
        return False

    def _has_inflight_activity(self, gid: str, pid: str) -> bool:
        """R4-P1-03 / R4-P2-02：检查同帖是否存在尚未注册成任务的在途创建或远程秒存请求。"""
        if self._inflight_remote.get(_key(gid, pid), 0) > 0:
            return True
        receiver = getattr(self.svc, "receiver", None)
        inflight = getattr(receiver, "_inflight_creates", None) if receiver is not None else None
        return isinstance(inflight, dict) and inflight.get((gid, pid), 0) > 0

    def release_unused_intent(self, gid: str, pid: str, gen: int = 0) -> None:
        """R3-P2-02 / R4-P1-03 / R5-P2-01：建任务在 load_manifest 404 / 版本冲突等阶段失败时，安全回收刚新建且无其他依赖的元数据条目。
        绝不删除 clear_gen > 0、已有台账、有关联任务或仍有其他同帖在途请求的元数据；
        当同帖多个在途请求全部失败（含高代次先失败、低代次最后退出）时，由最后一个退出的在途请求统一安全回收。"""
        if not isinstance(gid, str) or not gc.is_ident(pid) or not rc.is_int(gen) or gen < 0:
            return
        key = _key(gid, pid)
        meta = self._load_meta()
        rec = meta.get(key)
        if not isinstance(rec, dict):
            return
        if rec.get("clear_gen", 0) != 0 or rec.get("intent_gen", 0) < gen:
            return
        if key in self._load_summaries() or self._has_post_task(gid, pid) or self._has_inflight_activity(gid, pid):
            return
        meta.pop(key, None)
        self._save_meta(meta)

    def entry(self, gid: str, pid: str, *, include_sha1s: bool = True) -> Optional[Dict[str, Any]]:
        key = _key(gid, pid)
        return self._live_entry(key, self._load_one(gid, pid, include_sha1s=include_sha1s))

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

    def _verify_sidecar_cached(self, gid: str, pid: str, entry: Dict[str, Any],
                               sidecar_stat: Optional[Tuple[int, int]]) -> bool:
        """P1-R4：按 (sidecar_file, sidecar_digest, stat) 缓存旁路完整性校验，manifest 过期后仍能捕获删改。"""
        if not entry.get("sha1s_external"):
            return True
        if sidecar_stat is None:
            return False
        skey = (gid, pid, entry.get("sidecar_file"), entry.get("sidecar_digest"), sidecar_stat)
        cached = self._sidecar_ok_cache.get(skey)
        if cached is not None:
            return cached
        full = self._load_one(gid, pid, include_sha1s=True)
        ok = isinstance(full, dict) and not full.get("sidecar_corrupt")
        if len(self._sidecar_ok_cache) >= 2048:
            self._sidecar_ok_cache.clear()
        self._sidecar_ok_cache[skey] = ok
        return ok

    def state(self, gid: str, pid: str, entry: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
        """帖子的已存状态。saved=False 表示本机从没存过 / 标记过。

        status ∈ unsaved / partial / complete / has_update；count_exact=True 表示数量按当前清单交集精确计算。"""
        entry = entry if entry is not None else self.entry(gid, pid, include_sha1s=False)
        if not entry:
            return {"saved": False, "status": "unsaved"}
        saved_rev = _rev(entry.get("saved_revision"))
        latest = self.svc.known_revision(gid, pid)
        behind = bool(saved_rev) and latest > saved_rev
        manual = bool(entry.get("manual_marked"))
        # 先检查本地是否有最新 revision 的清单缓存；若无则优先复用与 revision 绑定的持久化精确计数，0 旁路文件读取
        manifest_stat = None
        stat_fn = getattr(self.svc.gstore, "stat_post_file", None)
        if latest > 0 and callable(stat_fn):
            manifest_stat = stat_fn(gid, MANIFESTS, pid)
        sidecar_stat = None
        stat_sidecar = getattr(self.svc.gstore, "stat_saved_sidecar", None)
        has_sidecar_stat_fn = callable(stat_sidecar) or callable(stat_fn)
        if entry.get("sha1s_external"):
            if callable(stat_sidecar):
                sidecar_stat = stat_sidecar(gid, pid, entry)
            elif callable(stat_fn):
                sidecar_stat = stat_fn(gid, "saved", pid)

        exact = False
        sidecar_corrupt = bool(entry.get("sidecar_corrupt"))
        if not sidecar_corrupt and entry.get("sha1s_external") and has_sidecar_stat_fn:
            if not self._verify_sidecar_cached(gid, pid, entry, sidecar_stat):
                sidecar_corrupt = True
        count = 0
        total: Optional[int] = None
        if latest > 0 and not sidecar_corrupt and (manifest_stat is not None or not callable(stat_fn)):
            cache_key = (
                gid, pid, latest, saved_rev,
                entry.get("saved_count"), entry.get("last_saved_at"),
                entry.get("sidecar_digest"),
                manifest_stat, sidecar_stat,
                len(entry["saved_sha1s"]) if isinstance(entry.get("saved_sha1s"), list) else None,
            )
            cached_res = self._exact_cache.get(cache_key)
            if cached_res is not None:
                count, total = cached_res
                exact = True
            else:
                items = self._current_items(gid, pid)
                if items is not None:
                    full_entry = (
                        entry if not (entry.get("sha1s_external") and "saved_sha1s" not in entry)
                        else (self._load_one(gid, pid, include_sha1s=True) or entry)
                    )
                    if full_entry.get("sidecar_corrupt"):
                        sidecar_corrupt = True
                    else:
                        exact = True
                        seen = _sha1s(full_entry)
                        total = len(items)
                        count = sum(1 for i in items if i["sha1"] in seen)
                        if len(self._exact_cache) >= 2048:
                            self._exact_cache.clear()
                        self._exact_cache[cache_key] = (count, total)
        if not exact and not sidecar_corrupt:
            card_total = self._post_total(gid, pid)
            # P1-7：manifest 缓存 2h TTL 到期后，仅当存在与当前 revision 精确绑定的持久化计数才判为精确
            if (latest > 0
                    and entry.get("exact_revision") == latest
                    and rc.is_int(entry.get("exact_saved_count"))
                    and rc.is_int(entry.get("exact_total_items"))
                    and (card_total is None or entry["exact_total_items"] == card_total)):
                count = entry["exact_saved_count"]
                total = entry["exact_total_items"]
                exact = True
            else:
                total = card_total
                if total is None and rc.is_int(entry.get("total_items")):
                    total = entry["total_items"]
                if entry.get("sha1s_external") and "saved_sha1s" not in entry and rc.is_int(entry.get("saved_count")):
                    seen_len = entry["saved_count"]
                else:
                    seen_len = len(_sha1s(entry))
                count = seen_len if total is None else min(seen_len, total)
        elif sidecar_corrupt:
            total = self._post_total(gid, pid)
            if total is None and rc.is_int(entry.get("total_items")):
                total = entry["total_items"]
            count = entry["saved_count"] if rc.is_int(entry.get("saved_count")) else 0

        if sidecar_corrupt:
            complete = False
        elif manual and not behind:
            complete = True                    # 手动标记：按标记时的 revision 视为已存
        elif exact:
            # 交集精确：当前清单全部文件都已存（新版本只删了文件也算完整）；空清单要求版本不落后
            complete = count >= total and (total > 0 or not behind)
        else:
            # P1-7：无当前清单且无 revision 绑定的精确计数时，不把累计去重 SHA1 估算误判为“已全部保存”
            complete = False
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
        if sidecar_corrupt:
            out["sidecar_corrupt"] = True
        out.update({k: entry.get(k) for k in LOCATION_KEYS})
        return out

    def annotate(self, gid: str, posts: Iterable[Dict[str, Any]]) -> List[Dict[str, Any]]:
        """给帖子列表逐条加 saved 字段（只读一次轻量台账摘要与元数据文件）。"""
        saved = self._load_summaries()
        meta = self._load_meta()
        out = []
        for post in posts:
            pid = post.get("post_id")
            key = _key(gid, pid) if isinstance(pid, str) else ""
            entry = self._live_entry(key, saved.get(key), meta) if key else None
            state = self.state(gid, pid, entry) if entry is not None else {"saved": False, "status": "unsaved"}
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
        key = _key(gid, pid)
        cur_cg = self.clear_gen(gid, pid)
        old = self._live_entry(key, self._load_one(gid, pid, include_sha1s=True)) or {}
        if old.get("sidecar_corrupt"):
            raise UserError("该资源的本地已存名单文件缺失或损坏，无法覆盖标记；请先检查恢复或清除已存记录后重新保存")
        total = self._post_total(gid, pid)
        entry_new: Dict[str, Any] = {
            **old,
            "saved_revision": max(_rev(old.get("saved_revision")), latest),
            "saved_sha1s": sorted(_sha1s(old)),
            "total_items": total if total is not None else old.get("total_items", 0),
            "last_saved_at": old.get("last_saved_at") or int(self.svc.clock()),
            "manual_marked": True,
            "auto_follow": bool(old.get("auto_follow")),
        }
        if cur_cg > 0:
            entry_new["clear_gen"] = cur_cg
        self._save_one(gid, pid, entry_new, update_sha1s=True)
        return self.state(gid, pid, entry_new)

    def clear(self, gid: str, pid: str) -> Dict[str, Any]:
        """清除已存标记（连同追更开关和上次位置一起清掉；不动 115 里的文件）。
        P1-04：递增独立的单帖 clear_gen/intent_gen，阻止清除前已入队的旧任务回写复活台账；
        R3-P2-02：对不存在的帖子（无台账、无元数据、无已知帖子、无关联任务）不额外持久化无效元数据；
        若该帖仍有活动中的远程秒存任务，保留 _remote 去重映射直到任务结束，避免重复入队。"""
        self.svc._require(gid, active=False)
        if not gc.is_ident(pid):
            raise UserError("帖子 ID 不合法")
        key = _key(gid, pid)
        has_saved = key in self._load_summaries()
        has_meta = key in self._load_meta()
        has_known = self.svc.known_revision(gid, pid) > 0
        has_task = self._has_post_task(gid, pid)
        has_inflight = self._has_inflight_activity(gid, pid)
        if has_saved or has_meta or has_known or has_task or has_inflight:
            self._bump_clear(gid, pid)
        if has_saved:
            self._delete_one(gid, pid)
        self._exact_cache = {k: v for k, v in self._exact_cache.items() if (k[0], k[1]) != (gid, pid)}
        self._sidecar_ok_cache = {k: v for k, v in self._sidecar_ok_cache.items() if (k[0], k[1]) != (gid, pid)}
        receiver = getattr(self.svc, "receiver", None)
        if receiver is None or not self._task_active(receiver, self._remote.get(key)):
            self._remote.pop(key, None)
        return {"saved": False, "status": "unsaved"}

    def forget_group(self, gid: str) -> int:
        prefix = f"{gid}:"
        batch_del = getattr(self.svc.gstore, "delete_saved_group", None)
        if callable(batch_del):
            removed = batch_del(gid)
        else:
            saved = self._load_summaries()
            keys = [k for k in saved if k.startswith(prefix)]
            for k in keys:
                _, _, pid = k.partition(":")
                if gc.is_ident(pid):
                    self._delete_one(gid, pid)
                else:
                    saved.pop(k, None)
                    self._save(saved)
            removed = len(keys)
        self._exact_cache = {k: v for k, v in self._exact_cache.items() if k[0] != gid}
        self._sidecar_ok_cache = {k: v for k, v in self._sidecar_ok_cache.items() if k[0] != gid}
        meta = self._load_meta()
        mkeys = [k for k in meta if k.startswith(prefix)]
        if mkeys:
            for k in mkeys:
                meta.pop(k, None)
            self._save_meta(meta)
        for store in (self._remote, self._remote_locks):
            for k in [k for k in store if k.startswith(prefix)]:
                store.pop(k, None)
        return removed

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
        if entry.get("sidecar_corrupt"):
            raise UserError("该资源的本地已存名单文件缺失或损坏，无法执行增量秒存；请先检查恢复或打开详情重新全选保存", 409)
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
        并发的第二条指令拿到锁时一定能看到第一条建好的任务，直接回 queued。
        R2-P1-02：在等待锁、同步帖子及拉取清单之前同步捕获身份快照与单帖 clear_gen，
        入队前复核，防止等待期间 clear() / 换身份 / 换默认目录后仍按旧授权复活台账。"""
        if not isinstance(gid, str) or not gc.is_ident(pid):
            return "post_not_found", "帖子 ID 不合法"
        ident_snap = self.svc.identity_snapshot(gid) if hasattr(self.svc, "identity_snapshot") else None
        clear_gen0 = self.clear_gen(gid, pid)
        key = _key(gid, pid)
        self._inflight_remote[key] = self._inflight_remote.get(key, 0) + 1
        try:
            lock = self._remote_locks.get(key)
            if lock is None:
                lock = self._remote_locks[key] = asyncio.Lock()
            async with lock:
                return await self._remote_save_locked(gid, pid, key, ident_snap, clear_gen0)
        finally:
            rem = self._inflight_remote.get(key, 0) - 1
            if rem > 0:
                self._inflight_remote[key] = rem
            else:
                self._inflight_remote.pop(key, None)
                self.release_unused_intent(gid, pid, 0)

    async def _remote_save_locked(self, gid: str, pid: str, key: str,
                                  ident_snap: Optional[Dict[str, Any]], clear_gen0: int) -> Tuple[str, str]:
        rec = self.svc.groups.get(gid)
        if rec is None or rec.get("status") != "active":
            return "error", "本机已不在这个群"
        if ident_snap is not None and self.svc.identity_snapshot(gid) != ident_snap:
            return "error", "群身份已变化，本次远程秒存已取消"
        if self.clear_gen(gid, pid) != clear_gen0:
            return "error", "该资源的已存记录刚被清除，本次远程秒存已取消"
        if not rec.get("remote_save_enabled"):
            return "disabled", "对方关闭了远程秒存"
        receiver = getattr(self.svc, "receiver", None)
        if receiver is None:
            return "error", "接收服务未启动"
        if not rc.is_int(rec.get("default_drive_id")):
            return "no_target", "对方还没设置这个群的默认秒存目录"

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

        # R2-P1-02：异步拉清单返回后复核身份、clear_gen、群状态、远程开关及最新默认目录
        rec = self.svc.groups.get(gid)
        if rec is None or rec.get("status") != "active":
            return "error", "本机已不在这个群"
        if ident_snap is not None and self.svc.identity_snapshot(gid) != ident_snap:
            return "error", "群身份已变化，本次远程秒存已取消"
        if self.clear_gen(gid, pid) != clear_gen0:
            return "error", "该资源的已存记录刚被清除，本次远程秒存已取消"
        if not rec.get("remote_save_enabled"):
            return "disabled", "对方关闭了远程秒存"
        drive_id = rec.get("default_drive_id")
        if not rc.is_int(drive_id):
            return "no_target", "对方还没设置这个群的默认秒存目录"
        parent = str(rec.get("default_parent_id") or "0")
        label = rec.get("default_target_label") or ""
        if self._task_active(receiver, self._remote.get(key)):
            return "queued", "这个资源已在秒存队列中"

        title = self._title(gid, pid, manifest.get("title", "") or pid)
        entry = self.entry(gid, pid)
        if isinstance(entry, dict) and entry.get("sidecar_corrupt"):
            return "error", f"「{title}」本地已存/跳过名单文件缺失或损坏，已暂停远程秒存以免覆盖跳过名单，请在客户端检查或重新全选保存"
        seen = _sha1s(entry, self.log, f"{key}.saved_sha1s")
        state = self.state(gid, pid, entry) if entry else {"saved": False}
        if entry and not seen and state.get("manual_marked") and not state.get("has_update"):
            return "already_saved", f"「{title}」已手动标记为已存"
        if seen and all(i["sha1"] in seen for i in manifest["items"]):
            return "already_saved", f"「{title}」已存过，没有新文件"

        is_series = (info.get("card") or {}).get("is_series") is True
        want_follow: Optional[bool] = (
            True
            if (bool(rec.get("remote_save_auto_follow")) and is_series
                and not (entry and (entry.get("auto_follow") or entry.get("auto_follow_disabled"))))
            else None
        )
        kwargs: Dict[str, Any] = {"exclude_sha1s": seen} if seen else {}   # 首次存保留空目录
        kwargs["expected_clear_gen"] = clear_gen0
        if want_follow is not None:
            kwargs["enable_auto_follow"] = want_follow
            kwargs["remote_default_follow"] = True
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
        suffix = "（完成后自动追更）" if want_follow else ""
        self.log.info(f"[RapidUpload] 群 {gid} 远程秒存 {pid} r{info['revision']}：{count} 个文件入队{suffix}")
        return "queued", _format_remote_reply(title, count, where, suffix)
