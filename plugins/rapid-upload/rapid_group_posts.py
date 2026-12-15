"""群帖子（作者侧，GROUPS_PROTOCOL.md §5.3、§5.4、§9.5）：发布、重新发布（换选择 / 同步更新）、只改卡片、
撤回、失效反馈。

- 文件一律按网盘真实列表重新扫描（scan_selection，不信任前端传来的哈希 / pickcode），限制与普通分享相同。
- item_id 永久绑定 (size, sha1)（§5.4 作者侧不变量）：优先复用同 (path, sha1) 的旧 ID，其次复用唯一匹配
  (size, sha1) 的旧 ID，否则分配新 ID；next_item_id 只增不减，删掉的 ID 不复用，同内容多副本分到不同 ID。
- 作者本地记录 groups/{gid}/series/{pid}.json：{v, next_item_id, ids, drive_id, parent_id, selection,
  is_series, auto_sync, last_scan_at, source_missing}。重新发布只能在发帖的这台设备上做。
- 每次写入都把卡片与清单按新 revision 重新加密（AAD 绑定 author / revision）；发帖人自动成为保种者，
  保种注册仍按 M1 攒批发送。

由 rapid_groups.GroupService 持有（svc），本模块不反向导入 rapid_groups。
"""

import asyncio
from typing import Any, Dict, Iterable, List, Optional, Tuple

import rapid_crypto as rc
import rapid_group_crypto as gc
from rapid_common import HostTooOld, UserError, host_method, is_auth_error, require_115_drive, scan_selection
from rapid_group_relay import RelayError

SERIES = "series"
MANIFESTS = "manifests"
ID_RETRIES = 3
MAX_TITLE = 200


# ── 纯函数 ──


def assign_item_ids(previous: Dict[str, Dict[str, Any]], files: List[Dict[str, Any]],
                    next_id: int) -> Tuple[List[str], int]:
    """为 files 依次分配 item_id，返回 (ids, 新的 next_id)。previous：上一版 {item_id: {path, size, sha1}}。"""
    for key in previous:
        if gc.is_item_id(key):
            next_id = max(next_id, int(key) + 1)       # 新 ID 绝不与旧 ID 冲突
    ids: List[Optional[str]] = [None] * len(files)
    used = set()
    by_path = {(v["path"], v["sha1"]): k for k, v in previous.items()}
    for i, f in enumerate(files):
        k = by_path.get((f["path"], f["sha1"]))
        if k is not None and k not in used and previous[k]["size"] == f["size"]:
            ids[i] = k
            used.add(k)
    by_content: Dict[Tuple[int, str], List[str]] = {}
    for k, v in previous.items():
        if k not in used:
            by_content.setdefault((v["size"], v["sha1"]), []).append(k)
    waiting: Dict[Tuple[int, str], List[int]] = {}
    for i, f in enumerate(files):
        if ids[i] is None:
            waiting.setdefault((f["size"], f["sha1"]), []).append(i)
    for key, idx in waiting.items():
        candidates = by_content.get(key, [])
        if len(candidates) == 1 and len(idx) == 1:      # 只在一一对应时复用（改名 / 移动）
            ids[idx[0]] = candidates[0]
            used.add(candidates[0])
    for i in range(len(files)):
        if ids[i] is None:
            if next_id > gc.MAX_ITEM_ID:
                raise UserError("这个资源的文件编号已用完，请撤回后重新发布")
            ids[i] = str(next_id)
            next_id += 1
    return [str(x) for x in ids], next_id


def _validate(card: Dict[str, Any], manifest: Dict[str, Any]) -> Tuple[Dict[str, Any], Dict[str, Any]]:
    card = gc.validate_card(card)
    manifest = gc.validate_group_manifest(manifest)
    gc.check_card_matches_manifest(card, manifest)
    return card, manifest


def _seal_pair(enc_key: bytes, gid: str, pid: str, author: str, rev: int,
               card: Dict[str, Any], manifest: Dict[str, Any]) -> Tuple[str, str]:
    return (gc.seal("card", enc_key, gc.aad_card(gid, pid, author, rev), card),
            gc.seal("manifest", enc_key, gc.aad_manifest(gid, pid, author, rev), manifest))


def _crypto_error(exc: gc.GroupCryptoError) -> UserError:
    if exc.code == "too_large":
        return UserError("文件清单加密后超过上限（2 MiB），请减少文件数量或缩短路径")
    return UserError(f"无法发布：{exc}")


def _tags(tags: Optional[Iterable[str]]) -> List[str]:
    out: List[str] = []
    for tag in tags or []:
        tag = str(tag).strip(rc.ASCII_WS)              # 发送方先去空白（§5.3），接收方不做规范化
        if tag and tag not in out:
            out.append(tag)
    return out


def _default_title(files: List[Dict[str, Any]], empty_dirs: List[str]) -> str:
    top: List[str] = []
    for path in [f["path"] for f in files] + list(empty_dirs):
        head = path.split("/")[0]
        if head not in top:
            top.append(head)
    title = "、".join(top[:3]) + (f" 等 {len(top)} 项" if len(top) > 3 else "")
    return title[:MAX_TITLE] or "未命名资源"


class PostManager:
    def __init__(self, svc: Any):
        self.svc = svc
        self.log = svc.log

    # ── 内部工具 ──

    async def _scan(self, drive_id: int, parent_id: str, items: List[Dict[str, Any]]):
        require_115_drive(self.svc.ctx, drive_id)
        try:
            drive = await self.svc.ctx.get_drive(drive_id)
            host_method(drive, "list_files")
            host_method(drive, "hash_range")           # 发帖人要保种：必须能应答区间校验
            files, empty_dirs, skipped = await scan_selection(drive, parent_id, items, require_pickcode=True)
        except (UserError, asyncio.CancelledError):
            raise
        except HostTooOld as exc:
            raise UserError(exc.message) from None
        except Exception as exc:  # noqa: BLE001
            if is_auth_error(exc):
                raise UserError("115 登录已失效，请重新登录后再试", 401) from None
            raise UserError(f"读取网盘目录失败：{exc}", 502) from None
        if not files:
            raise UserError("没有可发布的文件（目录为空，或文件缺少 SHA1 / pickcode）", extra={"skipped": skipped})
        return files, empty_dirs, skipped

    @staticmethod
    def _manifest(title: str, created_at: int, files: List[Dict[str, Any]], ids: List[str],
                  empty_dirs: List[str]) -> Dict[str, Any]:
        return {"v": 1, "title": title[:MAX_TITLE], "created_at": created_at,
                "items": [{"id": i, "path": f["path"], "size": f["size"], "sha1": f["sha1"], "preid": ""}
                          for i, f in zip(ids, files)],
                "empty_dirs": list(empty_dirs)}

    @staticmethod
    def _card(manifest: Dict[str, Any], *, title: str, description: str, tags: List[str], is_series: bool,
              change_summary: str, created_at: int, updated_at: int) -> Dict[str, Any]:
        items = manifest["items"]
        return {"v": 1, "title": title, "description": description, "tags": tags,
                "file_count": len(items), "total_size": sum(i["size"] for i in items),
                "is_series": bool(is_series), "change_summary": change_summary,
                "created_at": created_at, "updated_at": updated_at}

    @staticmethod
    def _mapping(drive_id: int, files: List[Dict[str, Any]], ids: List[str]) -> Dict[str, Dict[str, Any]]:
        """作者侧保种映射。2.14：保留每条文件的 file_id / parent_id，作者删文件后 SeedManager._source_missing()
        能列出所在目录核实并自愈摘除失效条目（缺 parent_id 时它只能返回 False）。"""
        out: Dict[str, Dict[str, Any]] = {}
        for i, f in zip(ids, files):
            file_id = f.get("file_id", f.get("id", ""))
            parent_id = f.get("parent_id", "")
            out[i] = {"drive_id": drive_id, "pickcode": f["pickcode"], "size": f["size"], "sha1": f["sha1"],
                      "path": f["path"],
                      "file_id": str(file_id) if file_id not in (None, "") else "",
                      "parent_id": str(parent_id) if parent_id not in (None, "") else ""}
        return out

    async def _checked(self, card: Dict[str, Any], manifest: Dict[str, Any]):
        try:
            return await asyncio.to_thread(_validate, card, manifest)
        except gc.GroupCryptoError as exc:
            raise _crypto_error(exc) from None

    async def _sealed(self, gid: str, pid: str, author: str, rev: int, card: Dict[str, Any],
                      manifest: Dict[str, Any]) -> Tuple[str, str]:
        enc_key, _ = self.svc.keys(gid).post_keys(gid, pid)
        try:
            return await asyncio.to_thread(_seal_pair, enc_key, gid, pid, author, rev, card, manifest)
        except gc.GroupCryptoError as exc:
            raise _crypto_error(exc) from None

    def _after_write(self, gid: str, pid: str, *, rev: int, author: str, card: Dict[str, Any],
                     manifest: Dict[str, Any], data: Dict[str, Any]) -> List[str]:
        """写入成功后更新本地缓存（卡片 / 清单 / max_rev），处理被淘汰的帖子。返回被淘汰的帖子 ID。"""
        cache = self.svc.cache(gid)
        prev = cache["posts"].get(pid)
        prev = prev if isinstance(prev, dict) else {}
        now = int(self.svc.clock())
        cache["posts"][pid] = {
            **prev, "post_id": pid, "author_member_id": author, "revision": rev, "card": card,
            "seq": data.get("seq", prev.get("seq")), "change_ver": data.get("change_ver", prev.get("change_ver")),
            "created_at": prev.get("created_at", now), "updated_at": now,
            "invalid_reports": 0, "my_report": False,      # §9.5：更新帖子时清空失效反馈
        }
        cache["max_rev"][pid] = max(rev, cache["max_rev"].get(pid, 0))
        self.svc.gstore.save_post_file(gid, MANIFESTS, pid,
                                       {"revision": rev, "author_member_id": author, "manifest": manifest})
        self.svc._index_names(cache, pid, rev, manifest)      # 2.19：发布/更新后立即可按文件名搜索
        evicted = [e for e in data.get("evicted_post_ids") or [] if gc.is_ident(e) and e != pid]
        for e in evicted:
            self.svc.forget_post(gid, e, save=False)
            if self.svc.seed.get(gid, e) is not None:
                self.svc.seed.remove(gid, e)
            self.svc.gstore.delete_post_file(gid, SERIES, e)
        if evicted:
            self.log.info(f"[RapidUpload] 群 {gid} 帖子数或存储已满，Relay 淘汰了 {len(evicted)} 个最老的帖子")
        self.svc._save_cache(gid)
        return evicted

    def _seed_own(self, gid: str, pid: str, rev: int, mapping: Dict[str, Dict[str, Any]]) -> None:
        self.svc.seed.upsert(gid, pid, rev, len(mapping), mapping, replace=True)
        self.svc._spawn(self.svc.seed.flush())

    def view(self, gid: str, pid: str) -> Dict[str, Any]:
        cache = self.svc.cache(gid)
        entry = cache["posts"].get(pid) or {}
        return {k: entry.get(k) for k in ("post_id", "seq", "revision", "author_member_id", "card",
                                          "created_at", "updated_at")} | {
            "online_seeders": cache["online"].get(pid, 0)}

    async def _current_as_author(self, gid: str, pid: str):
        rec = self.svc._require(gid)
        info, manifest = await self.svc.load_manifest(gid, pid)
        if info["author_member_id"] != rec["member_id"]:
            raise UserError("只有发布者本人可以修改这个资源", 403)
        return rec, info, manifest

    async def _put(self, gid: str, pid: str, rev: int, author: str, card: Dict[str, Any],
                   manifest: Dict[str, Any]) -> Dict[str, Any]:
        enc_card, enc_manifest = await self._sealed(gid, pid, author, rev, card, manifest)
        client = await self.svc.client(gid)
        return await self.svc._relay(gid, client.update_post(
            gid, pid, {"revision": rev, "encrypted_card": enc_card, "encrypted_manifest": enc_manifest}))

    # ── 发布 ──

    async def publish(self, gid: str, *, drive_id: int, parent_id: str, items: List[Dict[str, Any]],
                      title: str = "", description: str = "", tags: Optional[Iterable[str]] = None,
                      is_series: bool = False) -> Dict[str, Any]:
        rec = self.svc._require(gid)
        files, empty_dirs, skipped = await self._scan(drive_id, parent_id, items)
        ids, next_id = assign_item_ids({}, files, 1)
        now = int(self.svc.clock())
        title = (title or "").strip() or _default_title(files, empty_dirs)
        manifest = self._manifest(title, now, files, ids, empty_dirs)
        card = self._card(manifest, title=title, description=description or "", tags=_tags(tags),
                          is_series=is_series, change_summary="", created_at=now, updated_at=now)
        card, manifest = await self._checked(card, manifest)
        author = rec["member_id"]
        client = await self.svc.client(gid)
        data: Dict[str, Any] = {}
        pid = ""
        for attempt in range(ID_RETRIES):
            pid = gc.new_ident()
            enc_card, enc_manifest = await self._sealed(gid, pid, author, 1, card, manifest)
            try:
                data = await client.create_post(gid, {"post_id": pid, "revision": 1, "encrypted_card": enc_card,
                                                      "encrypted_manifest": enc_manifest})
                break
            except RelayError as err:
                if err.code == "already_exists" and attempt + 1 < ID_RETRIES:
                    continue
                raise self.svc._user_error(gid, err) from None
        if data.get("post_id", pid) != pid:
            raise UserError("Relay 返回的发帖结果与请求不一致", 502)
        evicted = self._after_write(gid, pid, rev=1, author=author, card=card, manifest=manifest, data=data)
        self.svc.gstore.save_post_file(gid, SERIES, pid, {
            "v": 1, "next_item_id": next_id,
            "ids": {i: {"path": f["path"], "size": f["size"], "sha1": f["sha1"]} for i, f in zip(ids, files)},
            "drive_id": drive_id, "parent_id": str(parent_id or "0"), "selection": list(items),
            "is_series": bool(is_series), "auto_sync": bool(is_series), "last_scan_at": now, "source_missing": False,
        })
        sync = getattr(self.svc, "sync", None)
        if is_series and sync is not None and sync.supported:
            try:
                await sync.prepare(gid, pid)       # 记下源目录路径（事件过滤用）
            except UserError as exc:               # 帖子已发布成功：只提示自动同步没开起来
                sync._alert(gid, pid, str(exc))
        self._seed_own(gid, pid, 1, self._mapping(drive_id, files, ids))
        self.log.info(f"[RapidUpload] 已在群 {gid} 发布资源 {pid}（{len(files)} 个文件）")
        return {**self.view(gid, pid), "skipped": skipped, "evicted_post_ids": evicted}

    async def publish_files(self, gid: str, *, drive_id: int, files: List[Dict[str, Any]],
                            empty_dirs: Optional[List[str]] = None, title: str = "", description: str = "",
                            tags: Optional[Iterable[str]] = None, is_series: bool = False,
                            source_label: str = "") -> Dict[str, Any]:
        """2.19：用本机已有的文件记录（例如普通分享的 shares/{id}.json 映射）直接发布到群，不重新扫描网盘。

        files 每项需含 path / size / sha1 / pickcode（来自本机记录，不来自前端）；绝不接触分享密码 / token。
        没有选中项坐标，无法自动扫描：is_series 只写进卡片，不开启连载自动同步（之后可在原设备「更换文件」）。"""
        rec = self.svc._require(gid)
        require_115_drive(self.svc.ctx, drive_id)
        try:
            drive = await self.svc.ctx.get_drive(drive_id)
            host_method(drive, "hash_range")           # 发帖人要保种：必须能应答区间校验
        except HostTooOld as exc:
            raise UserError(exc.message) from None
        except UserError:
            raise
        except Exception as exc:  # noqa: BLE001
            if is_auth_error(exc):
                raise UserError("115 登录已失效，请重新登录后再试", 401) from None
            raise UserError(f"无法打开网盘：{exc}", 502) from None
        clean: List[Dict[str, Any]] = []
        seen_paths = set()
        for f in files or []:
            if not isinstance(f, dict):
                continue
            path, size, sha1, pickcode = f.get("path"), f.get("size"), f.get("sha1"), f.get("pickcode")
            if (not isinstance(path, str) or not path or path in seen_paths or not rc.is_int(size) or size < 0
                    or not rc.is_sha1_lower(sha1) or not isinstance(pickcode, str) or not pickcode):
                continue
            seen_paths.add(path)
            clean.append({"path": path, "size": size, "sha1": sha1, "pickcode": pickcode,
                          "file_id": str(f.get("file_id") or ""), "parent_id": str(f.get("parent_id") or "")})
        if not clean:
            raise UserError("这个分享里没有可发布的文件（记录缺少 SHA1 / pickcode）")
        clean.sort(key=lambda f: f["path"])
        dirs = [d for d in (empty_dirs or []) if isinstance(d, str) and d]
        ids, next_id = assign_item_ids({}, clean, 1)
        now = int(self.svc.clock())
        title = (title or "").strip() or (source_label or "").strip()[:MAX_TITLE] or _default_title(clean, dirs)
        manifest = self._manifest(title, now, clean, ids, dirs)
        card = self._card(manifest, title=title, description=description or "", tags=_tags(tags),
                          is_series=is_series, change_summary="", created_at=now, updated_at=now)
        card, manifest = await self._checked(card, manifest)
        author = rec["member_id"]
        client = await self.svc.client(gid)
        data: Dict[str, Any] = {}
        pid = ""
        for attempt in range(ID_RETRIES):
            pid = gc.new_ident()
            enc_card, enc_manifest = await self._sealed(gid, pid, author, 1, card, manifest)
            try:
                data = await client.create_post(gid, {"post_id": pid, "revision": 1, "encrypted_card": enc_card,
                                                      "encrypted_manifest": enc_manifest})
                break
            except RelayError as err:
                if err.code == "already_exists" and attempt + 1 < ID_RETRIES:
                    continue
                raise self.svc._user_error(gid, err) from None
        if data.get("post_id", pid) != pid:
            raise UserError("Relay 返回的发帖结果与请求不一致", 502)
        evicted = self._after_write(gid, pid, rev=1, author=author, card=card, manifest=manifest, data=data)
        # 发布记录：无选中项坐标（selection 为空）→ 不可自动同步；更换文件时需重新选择
        self.svc.gstore.save_post_file(gid, SERIES, pid, {
            "v": 1, "next_item_id": next_id,
            "ids": {i: {"path": f["path"], "size": f["size"], "sha1": f["sha1"]} for i, f in zip(ids, clean)},
            "drive_id": drive_id, "parent_id": "0", "selection": [],
            "is_series": bool(is_series), "auto_sync": False, "last_scan_at": now, "source_missing": False,
            "from_share": True,
        })
        self._seed_own(gid, pid, 1, self._mapping(drive_id, clean, ids))
        self.log.info(f"[RapidUpload] 已在群 {gid} 复用本机分享发布资源 {pid}（{len(clean)} 个文件）")
        return {**self.view(gid, pid), "skipped": [], "evicted_post_ids": evicted}

    async def republish(self, gid: str, pid: str, *, drive_id: Optional[int] = None,
                        parent_id: Optional[str] = None, items: Optional[List[Dict[str, Any]]] = None,
                        change_summary: str = "") -> Dict[str, Any]:
        """重新扫描（换选择，或连载的「同步更新」）后发布新 revision。"""
        local = self.svc.gstore.load_post_file(gid, SERIES, pid)
        if not isinstance(local, dict) or not rc.is_int(local.get("next_item_id")):
            raise UserError("只能在发布这个资源的设备上更新文件（本机没有它的发布记录）", 409)
        rec, info, current = await self._current_as_author(gid, pid)
        drive_id = drive_id if drive_id is not None else local.get("drive_id")
        parent_id = parent_id if parent_id is not None else local.get("parent_id", "0")
        selection = items if items is not None else local.get("selection") or []
        if not rc.is_int(drive_id) or not selection:
            raise UserError("发布记录不完整，请重新选择要发布的文件")
        files, empty_dirs, skipped = await self._scan(drive_id, parent_id, selection)
        previous = {i["id"]: {"path": i["path"], "size": i["size"], "sha1": i["sha1"]} for i in current["items"]}
        ids, next_id = assign_item_ids(previous, files, local["next_item_id"])
        old = info["card"]
        now = int(self.svc.clock())
        manifest = self._manifest(old["title"], current["created_at"], files, ids, empty_dirs)
        card = self._card(manifest, title=old["title"], description=old["description"], tags=old["tags"],
                          is_series=old["is_series"], change_summary=(change_summary or "").strip(),
                          created_at=old["created_at"], updated_at=max(now, old["created_at"]))
        card, manifest = await self._checked(card, manifest)
        rev = info["revision"] + 1
        data = await self._put(gid, pid, rev, rec["member_id"], card, manifest)
        self._after_write(gid, pid, rev=rev, author=rec["member_id"], card=card, manifest=manifest, data=data)
        source_changed = (local.get("drive_id") != drive_id
                          or str(local.get("parent_id") or "0") != str(parent_id or "0")
                          or list(local.get("selection") or []) != list(selection))
        local.update(next_item_id=next_id, drive_id=drive_id, parent_id=str(parent_id or "0"),
                     selection=list(selection), last_scan_at=now, source_missing=False,
                     ids={i: {"path": f["path"], "size": f["size"], "sha1": f["sha1"]} for i, f in zip(ids, files)})
        self.svc.gstore.save_post_file(gid, SERIES, pid, local)
        self._seed_own(gid, pid, rev, self._mapping(drive_id, files, ids))
        sync = getattr(self.svc, "sync", None)
        if source_changed and local.get("is_series") and sync is not None:
            # 2.12：换了文件源：同步刷新监听目录与 cached_path（失败时 refresh_watch 去掉旧监听并告警）
            await sync.refresh_watch(gid, pid)
        elif sync is not None:
            sync.invalidate()
        added = sum(1 for i in ids if i not in previous)
        removed = len(set(previous) - set(ids))
        return {**self.view(gid, pid), "skipped": skipped, "added": added, "removed": removed}

    async def edit_card(self, gid: str, pid: str, *, title: Optional[str] = None,
                        description: Optional[str] = None, tags: Optional[Iterable[str]] = None,
                        change_summary: Optional[str] = None) -> Dict[str, Any]:
        """只改卡片：清单内容不变，但两份密文都按新 revision 重新加密（§9.5）。"""
        rec, info, manifest = await self._current_as_author(gid, pid)
        old = info["card"]
        card = dict(old)
        if title is not None:
            card["title"] = title.strip()
        if description is not None:
            card["description"] = description
        if tags is not None:
            card["tags"] = _tags(tags)
        if change_summary is not None:
            card["change_summary"] = change_summary.strip()
        card["updated_at"] = max(int(self.svc.clock()), old["created_at"])
        manifest = {**manifest, "title": card["title"][:MAX_TITLE]}
        card, manifest = await self._checked(card, manifest)
        rev = info["revision"] + 1
        data = await self._put(gid, pid, rev, rec["member_id"], card, manifest)
        self._after_write(gid, pid, rev=rev, author=rec["member_id"], card=card, manifest=manifest, data=data)
        seeding = self.svc.seed.get(gid, pid)
        if seeding is not None:
            # 文件与 item_id 都没变：保种映射原样迁到新 revision（暂停状态由 upsert 保留）
            self.svc.seed.upsert(gid, pid, rev, len(manifest["items"]), seeding["items"], replace=True)
            self.svc._spawn(self.svc.seed.flush())
        return self.view(gid, pid)

    # ── 撤回与失效反馈 ──

    async def delete(self, gid: str, pid: str) -> None:
        """撤回（作者或群主；权限由 Relay 判断）。Relay 删帖时清除路由，这里只清本地。"""
        if not gc.is_ident(pid):
            raise UserError("资源 ID 不合法")
        client = await self.svc.client(gid)
        await self.svc._relay(gid, client.delete_post(gid, pid))
        self.svc.forget_post(gid, pid)
        if self.svc.seed.get(gid, pid) is not None:
            self.svc.seed.remove(gid, pid)
        self.svc.gstore.delete_post_file(gid, SERIES, pid)

    async def report_invalid(self, gid: str, pid: str, add: bool = True) -> Dict[str, Any]:
        """登记 / 撤销「115 已和谐（unavailable）」反馈（§9.5）。"""
        if not gc.is_ident(pid):
            raise UserError("资源 ID 不合法")
        client = await self.svc.client(gid)
        await self.svc._relay(gid, client.report_invalid(gid, pid, bool(add)))
        cache = self.svc.cache(gid)
        entry = cache["posts"].get(pid)
        if isinstance(entry, dict) and bool(entry.get("my_report")) != bool(add):
            count = entry.get("invalid_reports") if rc.is_int(entry.get("invalid_reports")) else 0
            entry["invalid_reports"] = max(0, count + (1 if add else -1))
            entry["my_report"] = bool(add)
            self.svc._save_cache(gid)
        return self.view(gid, pid)
