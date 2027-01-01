"""群保种（GROUPS_PROTOCOL.md §6、§7、§10）：本机保种映射、群 challenge 应答（7 步校验）、
攒批 group_register、本地认领补种、revision 升级后的自愈校对。

保种映射 groups/{gid}/seeding/{pid}.json：
  {revision, item_count, paused, updated_at,
   items: {item_id: {drive_id, pickcode, size, sha1, path, file_id, parent_id}}}
- item_count 是该 revision 清单的文件总数：持有全部文件时 group_register 声明 "all"，否则用区间编码。
- 只有「当前 revision」的映射会被注册；revision 升级后先按新清单逐项核对 (item_id, size, sha1) 再重新注册。
- 应答时源文件已不存在（hash 失败后核查所在目录找不到同 pickcode 的文件）→ 返回 not_found 并摘除该文件。
"""

import asyncio
import time
from typing import Any, Dict, List, Optional, Set, Tuple

import rapid_crypto as rc
import rapid_group_crypto as gc
from rapid_common import (
    UserError, file_pickcode, file_sha1, hash_item_range, host_method,
    is_auth_error, is_list_limit_error, is_rate_limit_error,
    optional_host_method, require_115_drive,
)

HASH_TIMEOUT = 25              # Relay 单个保种者最多等 12 秒、总共 28 秒；算不完的结果没有意义
MAX_RANGE_BYTES = 1024 * 1024
RANGE_WINDOW_SECONDS = 3600
VERIFY_INTERVAL = 600          # 同一文件两次「源文件是否还在」核查的最小间隔（秒）
MAX_CLAIM_DIRS = 5000          # 认领补种只扫用户选中的目录，且有上限，绝不全盘扫描
MAX_CLAIM_FILES = 50000
MAX_SEED_RANGES_BYTES = 58 * 1024  # 单帖保种区间字符预算：确保单帧 group_register < 60 KiB（Relay 64 KiB 帧上限）

Key = Tuple[str, str]          # (group_id, post_id)


def _fail(code: str, message: str) -> Dict[str, Any]:
    return {"ok": False, "code": code, "message": message}


def _valid_entry(entry: Any) -> bool:
    return (isinstance(entry, dict) and rc.is_int(entry.get("drive_id")) and isinstance(entry.get("pickcode"), str)
            and bool(entry["pickcode"]) and rc.is_int(entry.get("size")) and entry["size"] >= 0
            and rc.is_sha1_lower(entry.get("sha1")))


def _valid_seeding(data: Any) -> bool:
    if not isinstance(data, dict) or not rc.is_int(data.get("revision")) or data["revision"] < 1:
        return False
    items = data.get("items")
    return isinstance(items, dict) and all(gc.is_item_id(k) and _valid_entry(v) for k, v in items.items())


class SeedManager:
    """svc 是 rapid_groups.GroupService（提供 groups / gstore / ctx / hub / keys / settings / 清单读取）。"""

    def __init__(self, svc: Any):
        self.svc = svc
        self.log = svc.log
        self._cache: Dict[Key, Optional[Dict[str, Any]]] = {}
        self._listed: Set[str] = set()                 # 已从磁盘列过 seeding 目录的群
        self._dirty: Set[Key] = set()
        self._to_register: Set[Key] = set()
        self._ranges: Dict[Tuple[str, str, str], Dict[Tuple[int, int], float]] = {}
        self._verified: Dict[Tuple[str, str, str], float] = {}
        self._flush_lock = asyncio.Lock()
        self.pending = 0

    # ── 存储 ──

    def get(self, gid: str, pid: str) -> Optional[Dict[str, Any]]:
        key = (gid, pid)
        if key not in self._cache:
            data = self.svc.gstore.load_post_file(gid, "seeding", pid)
            if data is not None and not _valid_seeding(data):
                self.svc.gstore.store.quarantine(f"groups/{gid}/seeding/{pid}.json", "保种映射损坏")
                data = None
            self._cache[key] = data
        return self._cache[key]

    def posts(self, gid: str) -> List[str]:
        """本机在该群有保种映射的帖子（逐帖隔离读盘异常，单帖文件故障不中断整群枚举）。"""
        if gid not in self._listed:
            try:
                pids = self.svc.gstore.list_post_files(gid, "seeding")
            except Exception as exc:  # noqa: BLE001
                self.log.warning(f"[RapidUpload] 枚举群 {gid} 保种映射目录失败: {exc}")
                pids = []
            for pid in pids:
                try:
                    self.get(gid, pid)
                except Exception as exc:  # noqa: BLE001
                    self.log.warning(f"[RapidUpload] 读取群 {gid} 帖子 {pid} 保种映射失败，已跳过: {exc}")
            self._listed.add(gid)
        return sorted(pid for (g, pid), data in self._cache.items() if g == gid and data)

    def _put(self, gid: str, pid: str, data: Optional[Dict[str, Any]]) -> None:
        self._cache[(gid, pid)] = data
        self._dirty.add((gid, pid))

    def flush_files(self) -> None:
        """写出改动过的保种映射（失败的保留脏标记，下次重试）。"""
        error: Optional[BaseException] = None
        for key in list(self._dirty):
            gid, pid = key
            data = self._cache.get(key)
            try:
                if data:
                    self.svc.gstore.save_post_file(gid, "seeding", pid, data)
                else:
                    self.svc.gstore.delete_post_file(gid, "seeding", pid)
                self._dirty.discard(key)
            except Exception as exc:  # noqa: BLE001
                error = error or exc
        if error is not None:
            raise error

    def forget_group(self, gid: str) -> None:
        for key in [k for k in self._cache if k[0] == gid]:
            self._cache.pop(key, None)
            self._dirty.discard(key)
            self._to_register.discard(key)
        self._listed.discard(gid)

    def purge_group(self, gid: str) -> List[str]:
        """2.6：群身份 / 密钥 / Relay 变化时彻底清除该群的本机保种映射（含磁盘文件与限频记录）。

        返回被清除的 post_id 列表；Relay 侧旧路由由调用方按旧 Relay 发 group_unregister（整群释放），
        这里不登记待注销，避免 flush() 用新身份去注销旧身份的路由。"""
        pids = self.posts(gid)
        for pid in pids:
            try:
                self.svc.gstore.delete_post_file(gid, "seeding", pid)
            except Exception as exc:  # noqa: BLE001 - 删不掉的文件下次加载会因版本 / 身份不符被自愈摘除
                self.log.warning(f"[RapidUpload] 清除群 {gid} 的保种映射失败: {type(exc).__name__}")
        for key in [k for k in self._cache if k[0] == gid]:
            self._cache.pop(key, None)
            self._dirty.discard(key)
            self._to_register.discard(key)
        for store in (self._ranges, self._verified):
            for key in [k for k in store if k[0] == gid]:
                store.pop(key, None)
        self._listed.discard(gid)
        return pids

    # ── 修改映射 ──

    def upsert(self, gid: str, pid: str, revision: int, item_count: int,
               entries: Dict[str, Dict[str, Any]], *, replace: bool = False) -> Dict[str, Any]:
        """合并（replace=True 时整体替换）某个 revision 的保种条目。

        比本地映射旧的 revision 被忽略；revision 变化时旧条目一律丢弃——沿用旧条目必须先经过
        revalidate()（按新清单逐项核对 (item_id, size, sha1)）。"""
        data = self.get(gid, pid)
        if data is not None and not replace and data["revision"] > revision:
            return data
        if data is None or replace or data["revision"] != revision:
            data = {"revision": revision, "item_count": item_count, "paused": bool(data and data.get("paused")),
                    "items": {}, "updated_at": 0}
        data["item_count"] = item_count
        for item_id, entry in entries.items():
            if gc.is_item_id(item_id) and _valid_entry(entry):
                data["items"][item_id] = dict(entry)
        data["updated_at"] = int(time.time())
        self._put(gid, pid, data)
        self.mark_register(gid, pid)
        return data

    def remove(self, gid: str, pid: str) -> None:
        """停止保种某帖：删除映射并登记待注销（2.14：entry() 为 None 的帖子在 flush() 里归入 release，
        按群合并成 group_unregister，Relay 不再残留旧路由）。幂等：重复调用绝不撤回已登记的待注销项。"""
        if self.get(gid, pid) is not None:
            self._put(gid, pid, None)
            self.mark_register(gid, pid)
        for key in [k for k in self._ranges if k[0] == gid and k[1] == pid]:
            self._ranges.pop(key, None)
        for key in [k for k in self._verified if k[0] == gid and k[1] == pid]:
            self._verified.pop(key, None)

    @staticmethod
    def public_summary(gid: str, pid: str, data: Dict[str, Any]) -> Dict[str, Any]:
        """保种映射的脱敏摘要：绝不含 pickcode / sha1 / 路径 / 网盘标识（2.14）。"""
        items = data.get("items") if isinstance(data.get("items"), dict) else {}
        return {"group_id": gid, "post_id": pid, "revision": data.get("revision"),
                "paused": bool(data.get("paused")), "item_count": data.get("item_count", 0),
                "files": len(items),
                "size": sum(e.get("size", 0) for e in items.values() if isinstance(e, dict))}

    def set_paused(self, gid: str, pid: str, paused: bool) -> Dict[str, Any]:
        data = self.get(gid, pid)
        if data is None:
            raise UserError("本机没有保种这个资源", 404)
        data["paused"] = bool(paused)
        self._put(gid, pid, data)
        self.mark_register(gid, pid)
        return self.public_summary(gid, pid, data)

    def drop_item(self, gid: str, pid: str, item_id: str) -> None:
        data = self.get(gid, pid)
        if data is not None and data["items"].pop(item_id, None) is not None:
            self._put(gid, pid, data)
            self.mark_register(gid, pid)

    # ── 注册（攒批，M1：绝不逐文件发帧） ──

    def mark_register(self, gid: str, pid: str) -> None:
        self._to_register.add((gid, pid))

    def _safe_alert(self, gid: str, kind: str, message: str, **kwargs: Any) -> None:
        add_alert = getattr(self.svc, "add_alert", None)
        if not callable(add_alert):
            return
        try:
            add_alert(gid, kind, message, **kwargs)
        except Exception as exc:  # noqa: BLE001 - 告警写盘失败绝不能打断其他帖子保种注册
            self.log.warning(f"[RapidUpload] 写入群 {gid} 告警 {kind} 失败: {exc}")

    def entry(self, gid: str, pid: str) -> Optional[Dict[str, Any]]:
        data = self.get(gid, pid)
        if not data or data.get("paused") or not data["items"]:
            return None
        ids = list(data["items"])
        item_count = data.get("item_count")
        if rc.is_int(item_count) and item_count > 0 and item_count == len(ids):
            items = "all"
        else:
            items, truncated = gc.encode_ranges_bounded(
                ids, max_segments=gc.MAX_RANGE_SEGMENTS, max_chars=MAX_SEED_RANGES_BYTES,
            )
            if truncated:
                rev = data.get("revision")
                self.log.warning(
                    f"[RapidUpload] 群 {gid} 帖子 {pid} r{rev} 的部分保种区间超过协议帧限制，"
                    "已降级仅上报能容纳的真实持有区间（本地完整保种映射已保留）"
                )
                self._safe_alert(
                    gid, "seed_ranges_truncated",
                    f"资源 {pid} 部分保种碎片过多（超 5000 段或 60 KiB 帧上限），已仅声明部分持有区间",
                    dedup_key=f"seed_trunc:{pid}:{rev}", post_id=pid,
                )
        return {"post_id": pid, "revision": data["revision"], "items": items}

    def _safe_entry(self, gid: str, pid: str) -> Optional[Dict[str, Any]]:
        """逐帖隔离读取、编码、告警异常：单帖损坏或无法编码时记告警并回退为注销，绝不连累同批其他帖子。"""
        try:
            return self.entry(gid, pid)
        except Exception as exc:  # noqa: BLE001
            self.log.warning(f"[RapidUpload] 群 {gid} 帖子 {pid} 保种声明编码失败，已跳过注册: {exc}")
            self._safe_alert(
                gid, "seed_register_failed",
                f"资源 {pid} 保种声明编码失败，已暂不对外注册：{exc}",
                dedup_key=f"seed_err:{pid}", post_id=pid,
            )
            return None

    async def flush(self) -> None:
        """写盘 + 把攒下的注册变化按 Relay 合并成尽量少的 group_register / group_unregister 帧。"""
        async with self._flush_lock:
            try:
                self.flush_files()
            except Exception as exc:  # noqa: BLE001
                self.log.warning(f"[RapidUpload] 保存保种映射失败（稍后重试）: {exc}")
            # P1-4：先回收所有活跃群所在 Relay 上因异步补发失败残留的 _last_unsent_posts，避免空批次时漏重试
            pop_unsent = getattr(self.svc.hub, "pop_unsent_group_posts", None)
            if callable(pop_unsent):
                seen_relays = {
                    rec["relay"] for rec in self.svc.groups.values()
                    if isinstance(rec, dict) and rec.get("status") == "active" and isinstance(rec.get("relay"), str)
                }
                for relay in seen_relays:
                    unsent = pop_unsent(relay)
                    if unsent:
                        self._to_register.update(unsent)
            pending = sorted(self._to_register)
            self._to_register = set()
            register: Dict[str, Dict[str, List[Dict[str, Any]]]] = {}
            release: Dict[Tuple[str, str], List[str]] = {}
            pending_by_release: Dict[Tuple[str, str], List[Key]] = {}
            pending_by_relay: Dict[str, List[Key]] = {}
            for idx, (gid, pid) in enumerate(pending):
                try:
                    rec = self.svc.groups.get(gid)
                    if rec is None or rec.get("status") != "active":
                        continue
                    entry = self._safe_entry(gid, pid)
                    if entry is None:
                        rkey = (rec["relay"], gid)
                        release.setdefault(rkey, []).append(pid)
                        pending_by_release.setdefault(rkey, []).append((gid, pid))
                    else:
                        register.setdefault(rec["relay"], {}).setdefault(gid, []).append(entry)
                        pending_by_relay.setdefault(rec["relay"], []).append((gid, pid))
                except Exception as exc:  # noqa: BLE001 - 意外异常时保留剩余未处理项，绝不静默丢失
                    self._to_register.update(pending[idx:])
                    self.log.warning(f"[RapidUpload] 处理保种待注册项 ({gid}, {pid}) 异常: {exc}")
                    break
            unhandled_release = list(release.items())
            for r_idx, ((relay, gid), pids) in enumerate(unhandled_release):
                try:
                    ok = await self.svc.hub.group_unregister(relay, gid, pids)
                except BaseException:
                    for rem_key, _ in unhandled_release[r_idx:]:
                        self._to_register.update(pending_by_release.get(rem_key, ()))
                    for keys in pending_by_relay.values():
                        self._to_register.update(keys)
                    raise
                if ok is False:
                    self._to_register.update(pending_by_release.get((relay, gid), ()))
            unhandled_reg = list(register.items())
            pop_unsent = getattr(self.svc.hub, "pop_unsent_group_posts", None)
            for g_idx, (relay, groups) in enumerate(unhandled_reg):
                try:
                    await self.svc.hub.group_register(relay, list(groups.items()))
                except BaseException:
                    if callable(pop_unsent):
                        pop_unsent(relay)
                    for rem_relay, _ in unhandled_reg[g_idx:]:
                        self._to_register.update(pending_by_relay.get(rem_relay, ()))
                    raise
                if callable(pop_unsent):
                    unsent = pop_unsent(relay)
                    if unsent:
                        self._to_register.update(unsent)

    async def register_groups(self, relay: str, gids: List[str]) -> None:
        """group_auth 被接受后：一次性注册这些群里本机的全部保种帖子（逐帖隔离异常，按字节自动分块）。"""
        entries = []
        for gid in gids:
            pids_set: Set[str] = {pid for (g, pid), data in self._cache.items() if g == gid and data}
            try:
                pids_set.update(self.svc.gstore.list_post_files(gid, "seeding"))
            except Exception as exc:  # noqa: BLE001
                self.log.warning(f"[RapidUpload] 枚举群 {gid} 保种映射失败，已跳过磁盘加载: {exc}")
            posts = []
            for pid in sorted(pids_set):
                entry = self._safe_entry(gid, pid)
                if entry is not None:
                    posts.append(entry)
            if posts:
                entries.append((gid, posts))
        if entries:
            pop_unsent = getattr(self.svc.hub, "pop_unsent_group_posts", None)
            try:
                await self.svc.hub.group_register(relay, entries)
            except BaseException:
                if callable(pop_unsent):
                    pop_unsent(relay)
                for gid, posts in entries:
                    for post in posts:
                        pid = post.get("post_id")
                        if isinstance(pid, str):
                            self._to_register.add((gid, pid))
                raise
            if callable(pop_unsent):
                unsent = pop_unsent(relay)
                if unsent:
                    self._to_register.update(unsent)

    def on_register_ack(self, msg: Dict[str, Any]) -> List[Key]:
        """处理 group_register_ack：帖子已删 → 删除映射；revision 过期 → 返回待校对的帖子。

        2.5：回执条目由连接按本连接待确认集合过滤，并附上发送时登记的 revision；这里再核对本地映射的
        当前 revision 与之一致才处理。revision 缺失 / 不一致（旧 revision 的迟到回执）一律忽略，
        绝不删除映射、不清帖子缓存、不触发校对。"""
        stale: List[Key] = []
        for entry in msg.get("rejected") if isinstance(msg.get("rejected"), list) else []:
            if not isinstance(entry, dict):
                continue
            gid, pid, reason = entry.get("group_id"), entry.get("post_id"), entry.get("reason")
            if not (gc.is_ident(gid) and gc.is_ident(pid)):
                continue
            sent_revision = entry.get("revision")
            data = self.get(gid, pid)
            if data is None or not rc.is_int(sent_revision) or data.get("revision") != sent_revision:
                continue
            if reason == "not_found":
                self.remove(gid, pid)
                self.svc.forget_post(gid, pid)
            elif reason == "stale_revision":
                stale.append((gid, pid))
            elif reason in ("bad_items", "too_many_posts"):
                self.log.warning(f"[RapidUpload] Relay 拒绝了保种声明（{reason}）：群 {gid} 帖子 {pid}")
        return stale

    # ── revision 升级后的自愈校对 ──

    async def revalidate(self, gid: str, pid: str, *,
                         identity: Optional[Dict[str, Any]] = None) -> Optional[Dict[str, Any]]:
        """按当前 revision 的清单逐项核对本机映射：(item_id, size, sha1) 一致的沿用，其余摘除。

        2.6 ⑪：identity 为调用方的完整身份快照（未传则在入口捕获当前身份）。load_manifest 返回后、404 分支
        remove 之前、upsert / mark_register 之前都用 matches_identity() 复核；不匹配（退群 + forget + 重加同群
        换了 identity_id）立即返回，绝不修改新身份的保种映射或注册状态。"""
        snap = identity if identity is not None else self.svc.identity_snapshot(gid)
        if not self.svc.matches_identity(snap):
            return None
        data = self.get(gid, pid)
        if data is None:
            return None
        try:
            post, manifest = await self.svc.load_manifest(gid, pid)
        except UserError as exc:
            if exc.status == 404:
                if not self.svc.matches_identity(snap):
                    return None                  # 身份已变：旧身份的 404 绝不删除新身份的映射
                self.remove(gid, pid)
            raise
        if not self.svc.matches_identity(snap):
            return None                          # 身份已变：丢弃旧身份读到的清单
        if data["revision"] == post["revision"] and data.get("item_count") == len(manifest["items"]):
            self.mark_register(gid, pid)
            return data
        by_id = {item["id"]: item for item in manifest["items"]}
        kept: Dict[str, Dict[str, Any]] = {}
        for item_id, entry in data["items"].items():
            item = by_id.get(item_id)
            if item is not None and item["size"] == entry["size"] and item["sha1"] == entry["sha1"]:
                kept[item_id] = dict(entry, path=item["path"])
        dropped = len(data["items"]) - len(kept)
        data = self.upsert(gid, pid, post["revision"], len(manifest["items"]), kept, replace=True)
        if dropped:
            self.log.info(f"[RapidUpload] 群 {gid} 帖子 {pid} 升级到 revision {post['revision']}，"
                          f"有 {dropped} 个文件与新清单不一致，已停止保种这些文件")
        return data

    # ── 本地认领补种（只扫用户选中的目录） ──

    async def claim(self, gid: str, pid: str, drive_id: int, folder_id: str) -> Dict[str, Any]:
        # 2.19：认领补种只扫用户选中的具体目录，明确拒绝网盘根目录（防止全盘递归扫描）
        folder = str(folder_id if folder_id is not None else "").strip()
        if not folder or folder == "0":
            raise UserError("不能认领整个网盘根目录，请选择存放该资源的具体文件夹")
        if not rc.is_int(drive_id):
            raise UserError("网盘不合法")
        require_115_drive(self.svc.ctx, drive_id)
        folder_id = folder
        post, manifest = await self.svc.load_manifest(gid, pid)
        drive = await self.svc.ctx.get_drive(drive_id)
        try:
            list_files = host_method(drive, "list_files")
            host_method(drive, "hash_range")
        except Exception as exc:  # HostTooOld
            raise UserError(str(getattr(exc, "message", exc))) from None
        wanted = {(item["size"], item["sha1"]) for item in manifest["items"]}
        found: Dict[Tuple[int, str], Dict[str, Any]] = {}
        flat_fn = optional_host_method(drive, "list_files_flat")
        try:
            if flat_fn is not None:
                # 优先平铺读取（500 子目录 501→1 请求）；命中上限直接报错，绝不回退递归白扫
                for f in await flat_fn(folder_id, max_items=MAX_CLAIM_FILES):
                    if getattr(f, "is_dir", False):
                        continue
                    sha1, pickcode, size = file_sha1(f), file_pickcode(f), getattr(f, "size", None)
                    direct_pid = str(getattr(f, "parent_id", "") or "")
                    if sha1 and pickcode and rc.is_int(size) and (size, sha1) in wanted:
                        found.setdefault(
                            (size, sha1),
                            {"pickcode": pickcode, "file_id": str(f.id), "parent_id": direct_pid},
                        )
            else:
                stack, seen_dirs, seen_files = [str(folder_id or "0")], set(), 0
                while stack:
                    dir_id = stack.pop()
                    if dir_id in seen_dirs:
                        continue
                    seen_dirs.add(dir_id)
                    if len(seen_dirs) > MAX_CLAIM_DIRS:
                        raise UserError(f"所选目录下的子目录超过 {MAX_CLAIM_DIRS} 个，请选更小的目录")
                    for f in await list_files(dir_id):
                        if f.is_dir:
                            stack.append(str(f.id))
                            continue
                        seen_files += 1
                        if seen_files > MAX_CLAIM_FILES:
                            raise UserError(f"所选目录下的文件超过 {MAX_CLAIM_FILES} 个，请选更小的目录")
                        sha1, pickcode, size = file_sha1(f), file_pickcode(f), getattr(f, "size", None)
                        if sha1 and pickcode and rc.is_int(size) and (size, sha1) in wanted:
                            found.setdefault((size, sha1), {"pickcode": pickcode, "file_id": str(f.id), "parent_id": dir_id})
        except UserError:
            raise
        except Exception as exc:  # noqa: BLE001
            if is_auth_error(exc):
                raise UserError("115 登录已失效，请重新登录后再试") from None
            if is_rate_limit_error(exc):
                raise UserError(str(exc) or "115 接口触发频率限制，请稍等几分钟再试", 429) from None
            if is_list_limit_error(exc):
                raise UserError(f"所选目录下的文件超过 {MAX_CLAIM_FILES} 个，请选更小的目录") from None
            raise UserError(f"读取网盘目录失败：{exc}", 502) from None
        entries = {}
        for item in manifest["items"]:
            hit = found.get((item["size"], item["sha1"]))
            if hit:
                entries[item["id"]] = {"drive_id": drive_id, "size": item["size"], "sha1": item["sha1"],
                                       "path": item["path"], **hit}
        if entries:
            self.upsert(gid, pid, post["revision"], len(manifest["items"]), entries)
            await self.flush()
        # 2.1：seeding 为整型（匹配后本机保种条目数）；paused 显式给出当前保种记录是否处于暂停状态
        current = self.get(gid, pid) or {}
        items = current.get("items") if isinstance(current.get("items"), dict) else {}
        return {"matched": len(entries), "total": len(manifest["items"]),
                "seeding": len(items), "paused": bool(current.get("paused"))}

    # ── challenge 应答（GROUPS_PROTOCOL.md §6，顺序与返回码都不能变） ──

    async def answer(self, msg: Dict[str, Any]) -> Dict[str, Any]:
        settings = self.svc.get_settings()
        now = self.svc.clock()
        gid, pid, item_id = msg.get("group_id"), msg.get("post_id"), msg.get("item_id")
        start, end, ts, mac = msg.get("start"), msg.get("end"), msg.get("ts"), msg.get("mac")
        # 1. 帧格式
        if (not gc.is_ident(gid) or not gc.is_ident(pid) or not gc.is_item_id(item_id)
                or not all(rc.is_int(v) for v in (start, end, ts)) or not rc.is_hex64_lower(mac)):
            return _fail("bad_request", "malformed challenge")
        # 2. 本机在该群保种该帖且未暂停
        rec = self.svc.groups.get(gid)
        data = self.get(gid, pid)
        if rec is None or rec.get("status") != "active" or data is None or data.get("paused"):
            return _fail("not_found", "not seeding this post")
        # 3. 持有该 item 的当前映射
        entry = data["items"].get(item_id)
        known = self.svc.known_revision(gid, pid)
        if entry is None or (known and known != data["revision"]):
            return _fail("not_found", "item not found")
        # 4. 签名（常数时间）
        keys = self.svc.keys(gid)
        _, mac_key = keys.post_keys(gid, pid)
        if not gc.verify_group_challenge_mac(mac_key, gid, pid, item_id, start, end, ts, mac):
            return _fail("rejected", "bad signature")
        # 5. 时间窗：签名正确、只是时钟不一致 → clock_skew（Relay 会换下一个保种者）
        if abs(now - ts) > gc.CHALLENGE_TS_WINDOW:
            return _fail("clock_skew", "timestamp out of window")
        # 6. 区间形态
        size = entry["size"]
        if not 0 <= start <= end or end >= size or end - start + 1 > MAX_RANGE_BYTES:
            return _fail("bad_request", "invalid range")
        if end - start + 1 < settings["min_range_bytes"] and end != size - 1:
            return _fail("bad_request", "range too short")
        # 7. 本机限额
        if self.pending >= settings["provider_max_pending"]:
            return _fail("busy", "provider busy")
        window = self._ranges.setdefault((gid, pid, item_id), {})
        for key in [k for k, seen in window.items() if now - seen >= RANGE_WINDOW_SECONDS]:
            window.pop(key, None)
        if (start, end) not in window:
            if len(window) >= settings["item_ranges_per_hour"]:
                return _fail("limit_exceeded", "too many distinct ranges for this item")
            window[(start, end)] = now
        self.pending += 1
        try:
            result = await hash_item_range(self.svc.ctx, entry, start, end, self.log, HASH_TIMEOUT)
            if not result.get("ok") and result.get("code") in ("error", "bad_request") \
                    and await self._source_missing(gid, pid, item_id, entry):
                self.drop_item(gid, pid, item_id)
                self.log.info(f"[RapidUpload] 群 {gid} 帖子 {pid} 的保种文件 {entry.get('path', '')} 已不在网盘里，已停止保种它")
                asyncio.get_running_loop().create_task(self.flush())
                return _fail("not_found", "source file missing")
        finally:
            self.pending -= 1
        # 第 2 / 3 步的状态以应答时为准：计算期间被退群 / 暂停 / 升级，结果不能再交出去
        current = self.get(gid, pid)
        if (self.svc.groups.get(gid) or {}).get("status") != "active" or current is None or current.get("paused") \
                or current["revision"] != data["revision"] or item_id not in current["items"]:
            return _fail("not_found", "not seeding this post")
        return result

    async def _source_missing(self, gid: str, pid: str, item_id: str, entry: Dict[str, Any]) -> bool:
        """hash 失败后核查一次（限频）：列出文件所在目录，找不到同 pickcode 的文件 = 源文件已删除。"""
        parent_id = entry.get("parent_id")
        key = (gid, pid, item_id)
        now = time.monotonic()
        if not isinstance(parent_id, str) or not parent_id or now - self._verified.get(key, -1e9) < VERIFY_INTERVAL:
            return False
        self._verified[key] = now
        try:
            drive = await self.svc.ctx.get_drive(entry["drive_id"])
            files = await drive.list_files(parent_id)
        except Exception:  # noqa: BLE001 - 核查不了就不摘除（例如 115 掉登录）
            return False
        return not any(file_pickcode(f) == entry["pickcode"] for f in files)

    def prune(self) -> None:
        now = self.svc.clock()
        for key in [k for k, w in self._ranges.items() if not w or all(now - t >= RANGE_WINDOW_SECONDS for t in w.values())]:
            self._ranges.pop(key, None)
        cutoff = time.monotonic() - VERIFY_INTERVAL
        for key in [k for k, t in self._verified.items() if t < cutoff]:
            self._verified.pop(key, None)

    def summary(self) -> List[Dict[str, Any]]:
        """我的保种：每个群每个帖子的保种文件数。"""
        out = []
        for gid in self.svc.groups:
            for pid in self.posts(gid):
                data = self.get(gid, pid) or {}
                out.append({"group_id": gid, "post_id": pid, "revision": data.get("revision"),
                            "files": len(data.get("items", {})), "item_count": data.get("item_count", 0),
                            "paused": bool(data.get("paused")),
                            "size": sum(e.get("size", 0) for e in data.get("items", {}).values())})
        return out
