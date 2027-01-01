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
from typing import Any, Dict, Iterable, List, Optional, Set, Tuple

import rapid_crypto as rc
import rapid_group_crypto as gc
from rapid_common import (
    DEFAULT_POLL_INTERVAL, HostTooOld, UserError, host_method, is_auth_error,
    is_rate_limit_error, require_115_drive, scan_selection, validate_poll_interval,
)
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
    seen = set()
    for path in [f["path"] for f in files] + list(empty_dirs):
        head = path.split("/", 1)[0]
        if head not in seen:
            seen.add(head)
            top.append(head)
    title = "、".join(top[:3]) + (f" 等 {len(top)} 项" if len(top) > 3 else "")
    return title[:MAX_TITLE] or "未命名资源"


class PostManager:
    def __init__(self, svc: Any):
        self.svc = svc
        self.log = svc.log
        self._write_locks: Dict[Tuple[str, str], asyncio.Lock] = {}
        self._removed_gen: Dict[Tuple[str, str], int] = {}

    def _write_lock(self, gid: str, pid: str) -> asyncio.Lock:
        return self._write_locks.setdefault((gid, pid), asyncio.Lock())

    def _post_life_gen(self, gid: str, pid: str) -> Tuple[int, int]:
        """P1-7：组合 GroupService._deleted_gen 与本地删除/淘汰代次，拦截在途 _put 复活已删/已淘汰帖子。"""
        gen_map = getattr(self.svc, "_deleted_gen", None)
        svc_gen = gen_map.get((gid, pid), 0) if isinstance(gen_map, dict) else 0
        return (svc_gen, self._removed_gen.get((gid, pid), 0))

    @staticmethod
    def _selection_identity(selection: Any, default_parent: str) -> List[Tuple[str, str]]:
        """P1-R2-4：规范化选择项身份 [(id, effective_parent_id)]，忽略 is_dir 省略/补齐或展示名差异。"""
        out: List[Tuple[str, str]] = []
        for item in selection or []:
            if isinstance(item, dict) and item.get("id"):
                out.append((str(item["id"]), str(item.get("parent_id") or default_parent or "0")))
        return out

    @staticmethod
    def _normalize_selection(items: List[Dict[str, Any]], resolved_types: Dict[str, bool]) -> List[Dict[str, Any]]:
        """P1-6：以真实扫描解析出的 is_dir 持久化 selection，避免路由省略字段被误存或误判。"""
        out: List[Dict[str, Any]] = []
        for item in items:
            if not isinstance(item, dict):
                continue
            row = dict(item)
            fid = str(row.get("id") or "")
            if fid in resolved_types:
                row["is_dir"] = bool(resolved_types[fid])
            elif row.get("is_dir") is None:
                row.pop("is_dir", None)
            out.append(row)
        return out

    @staticmethod
    def _source_epoch(local: Dict[str, Any]) -> int:
        val = local.get("source_epoch")
        return val if rc.is_int(val) and val > 0 else 0

    @staticmethod
    def _root_renamed(watch_paths: Any, files: List[Dict[str, Any]],
                      scanned_dirs: Dict[str, str],
                      root_names: Optional[Dict[str, str]] = None) -> bool:
        """检查全量扫描得到的顶层项真实名称是否与 watch_paths 不一致（含改名及动态变成同名根，P1-8 / P2-4）。"""
        id_to_name: Dict[str, str] = {}
        for rel, did in (scanned_dirs or {}).items():
            if isinstance(rel, str) and rel and "/" not in rel and did not in (None, ""):
                id_to_name[str(did)] = rel
        for f in files:
            path = f.get("path")
            fid = f.get("file_id")
            if isinstance(path, str) and path and "/" not in path and fid not in (None, ""):
                id_to_name.setdefault(str(fid), path)
        # root_names 按选中项 ID 独立保存真实根名，绝不被同名根覆盖
        for rid, rname in (root_names or {}).items():
            if rid not in (None, "") and isinstance(rname, str) and rname:
                id_to_name[str(rid)] = rname
        for w in watch_paths or []:
            if not isinstance(w, dict) or not w.get("id") or not w.get("root"):
                continue
            wid = str(w["id"])
            actual = id_to_name.get(wid)
            if actual and actual != str(w["root"]):
                return True
        return False

    # ── 内部工具 ──

    async def _scan(self, drive_id: int, parent_id: str, items: List[Dict[str, Any]],
                    *, dir_ids_out: Optional[Dict[str, str]] = None,
                    root_names_out: Optional[Dict[str, str]] = None,
                    resolved_types_out: Optional[Dict[str, bool]] = None,
                    watch_out: Optional[Dict[str, Any]] = None,
                    scan_status_out: Optional[Dict[str, Any]] = None,
                    use_flat: bool = True,
                    allow_empty: bool = False):
        require_115_drive(self.svc.ctx, drive_id)
        try:
            drive = await self.svc.ctx.get_drive(drive_id)
            host_method(drive, "list_files")
            host_method(drive, "hash_range")           # 发帖人要保种：必须能应答区间校验
            files, empty_dirs, skipped = await scan_selection(
                drive, parent_id, items, require_pickcode=True,
                dir_ids_out=dir_ids_out, root_names_out=root_names_out,
                resolved_types_out=resolved_types_out,
                watch_out=watch_out, scan_status_out=scan_status_out,
                strict_ancestors=True, use_flat=use_flat)
        except (UserError, asyncio.CancelledError):
            raise
        except HostTooOld as exc:
            raise UserError(exc.message) from None
        except Exception as exc:  # noqa: BLE001
            if is_auth_error(exc):
                raise UserError("115 登录已失效，请重新登录后再试", 401) from None
            if is_rate_limit_error(exc):
                raise UserError(str(exc) or "115 接口触发频率限制，请稍等几分钟再试", 429) from None
            raise UserError(f"读取网盘目录失败：{exc}", 502) from None
        if not files and not allow_empty:
            raise UserError("没有可发布的文件（目录为空，或文件缺少 SHA1 / pickcode）", extra={"skipped": skipped})
        return files, empty_dirs, skipped

    @staticmethod
    def _collect_dir_ids(files: List[Dict[str, Any]],
                         extra: Optional[Dict[str, str]] = None,
                         watch_paths: Optional[List[Dict[str, Any]]] = None) -> Dict[str, str]:
        """从扫描结果与监听项提取 {相对目录路径: dir_id}，供连载事件定点更新复用。"""
        out: Dict[str, str] = {}
        for w in watch_paths or []:
            if isinstance(w, dict) and w.get("dir") and w.get("root") and w.get("id"):
                out[str(w["root"])] = str(w["id"])
        for f in files:
            path = f.get("path")
            parent_id = f.get("parent_id")
            if isinstance(path, str) and "/" in path and parent_id not in (None, ""):
                out[path.rpartition("/")[0]] = str(parent_id)
        if isinstance(extra, dict):
            for rel, did in extra.items():
                if isinstance(rel, str) and rel and did not in (None, ""):
                    out[rel] = str(did)
        return out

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
        sync = getattr(self.svc, "sync", None)
        for e in evicted:
            self._removed_gen[(gid, e)] = self._removed_gen.get((gid, e), 0) + 1
            self.svc.forget_post(gid, e, save=False)
            if self.svc.seed.get(gid, e) is not None:
                self.svc.seed.remove(gid, e)
            self.svc.gstore.delete_post_file(gid, SERIES, e)
            if sync is not None and callable(getattr(sync, "invalidate_post", None)):
                sync.invalidate_post(gid, e)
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
                      is_series: bool = False,
                      auto_sync: Optional[bool] = None,
                      poll_interval: Optional[int] = None) -> Dict[str, Any]:
        rec = self.svc._require(gid)
        sync = getattr(self.svc, "sync", None)
        hook_supported = bool(sync is not None and getattr(sync, "supported", False))
        poll_supported = bool(sync is not None and getattr(sync, "poll_supported", False))
        if not is_series:
            resolved_auto = False
            resolved_poll = 0
        else:
            if auto_sync is None:
                resolved_auto = hook_supported
            else:
                resolved_auto = bool(auto_sync)
                if resolved_auto and not hook_supported:
                    raise UserError("当前 DriveCat 版本没有事件总线，无法开启实时同步，请升级后再开启", 409)
            if poll_interval is None:
                resolved_poll = DEFAULT_POLL_INTERVAL if poll_supported else 0
            else:
                resolved_poll = validate_poll_interval(poll_interval)
                if resolved_poll > 0 and not poll_supported:
                    raise UserError("当前 DriveCat 版本不支持定时平铺同步，请先升级 DriveCat", 409)
        scanned_dirs: Dict[str, str] = {}
        resolved_types: Dict[str, bool] = {}
        scanned_watch: Dict[str, Any] = {}
        pub_buf_token: Optional[int] = (
            sync.begin_publish_buffer(drive_id)
            if is_series and resolved_auto and sync is not None
            and callable(getattr(sync, "begin_publish_buffer", None)) else None
        )
        pub_committed_pid: Optional[str] = None
        pub_watch_ready = False
        try:
            files, empty_dirs, skipped = await self._scan(
                drive_id, parent_id, items, dir_ids_out=scanned_dirs,
                resolved_types_out=resolved_types, watch_out=scanned_watch)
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
            rec_now = self.svc.groups.get(gid)
            if not isinstance(rec_now, dict) or rec_now.get("status") != "active" or rec_now.get("member_id") != author:
                raise UserError("群状态已变化，无法保存发布记录", 409)
            evicted = self._after_write(gid, pid, rev=1, author=author, card=card, manifest=manifest, data=data)
            saved_selection = self._normalize_selection(items, resolved_types)
            use_scanned_watch = bool(
                is_series and resolved_auto and scanned_watch.get("complete") is True
                and isinstance(scanned_watch.get("watch_paths"), list) and scanned_watch["watch_paths"]
            )
            watch_for_dirs = scanned_watch["watch_paths"] if use_scanned_watch else None
            series_rec: Dict[str, Any] = {
                "v": 1, "next_item_id": next_id, "source_epoch": 1, "seed_stopped": False,
                "ids": {i: {"path": f["path"], "size": f["size"], "sha1": f["sha1"]} for i, f in zip(ids, files)},
                "empty_dirs": list(empty_dirs),
                "drive_id": drive_id, "parent_id": str(parent_id or "0"), "selection": saved_selection,
                "dir_ids": self._collect_dir_ids(files, scanned_dirs, watch_for_dirs),
                "is_series": bool(is_series), "auto_sync": resolved_auto,
                "poll_interval": resolved_poll, "last_scan_at": now, "last_poll_at": now, "source_missing": False,
            }
            if use_scanned_watch:
                series_rec["watch_paths"] = list(scanned_watch["watch_paths"])
                series_rec["cached_path"] = str(scanned_watch.get("cached_path") or "")
            self.svc.gstore.save_post_file(gid, SERIES, pid, series_rec)
            # P1-R2-5 / P1-1：首次本地提交、复用监听与首次保种登记放在同一段无 await 的临界区
            self._seed_own(gid, pid, 1, self._mapping(drive_id, files, ids))
            pub_committed_pid = pid
            if use_scanned_watch:
                pub_watch_ready = True
                if sync is not None and callable(getattr(sync, "invalidate", None)):
                    sync.invalidate()
            elif is_series and resolved_auto and sync is not None and sync.supported:
                try:
                    await sync.prepare(gid, pid)       # 回退：旧宿主或扫描未拿到完整监听路径时单独补建
                    pub_watch_ready = True
                except UserError as exc:               # 帖子已发布成功：临时失败持久化恢复态并排退避重试（P1-4）
                    if callable(getattr(sync, "on_publish_prepare_failed", None)):
                        sync.on_publish_prepare_failed(gid, pid, exc)
                    else:
                        sync._alert(gid, pid, str(exc))
            self.log.info(f"[RapidUpload] 已在群 {gid} 发布资源 {pid}（{len(files)} 个文件）")
            return {**self.view(gid, pid), "skipped": skipped, "evicted_post_ids": evicted}
        finally:
            if pub_buf_token is not None and callable(getattr(sync, "end_publish_buffer", None)):
                sync.end_publish_buffer(
                    pub_buf_token, gid=gid, pid=pub_committed_pid, commit=pub_watch_ready,
                )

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
            if is_rate_limit_error(exc):
                raise UserError(str(exc) or "115 接口触发频率限制，请稍等几分钟再试", 429) from None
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
        rec_now = self.svc.groups.get(gid)
        if not isinstance(rec_now, dict) or rec_now.get("status") != "active" or rec_now.get("member_id") != author:
            raise UserError("群状态已变化，无法保存发布记录", 409)
        evicted = self._after_write(gid, pid, rev=1, author=author, card=card, manifest=manifest, data=data)
        # 发布记录：无选中项坐标（selection 为空）→ 不可自动同步；更换文件时需重新选择
        self.svc.gstore.save_post_file(gid, SERIES, pid, {
            "v": 1, "next_item_id": next_id, "source_epoch": 1, "seed_stopped": False,
            "ids": {i: {"path": f["path"], "size": f["size"], "sha1": f["sha1"]} for i, f in zip(ids, clean)},
            "empty_dirs": list(dirs),
            "drive_id": drive_id, "parent_id": "0", "selection": [],
            "is_series": bool(is_series), "auto_sync": False, "poll_interval": 0,
            "last_scan_at": now, "last_poll_at": now, "source_missing": False,
            "from_share": True,
        })
        self._seed_own(gid, pid, 1, self._mapping(drive_id, clean, ids))
        self.log.info(f"[RapidUpload] 已在群 {gid} 复用本机分享发布资源 {pid}（{len(clean)} 个文件）")
        return {**self.view(gid, pid), "skipped": [], "evicted_post_ids": evicted}

    async def _commit_revision(
        self, gid: str, pid: str, *, rec: Dict[str, Any], info: Dict[str, Any], current: Dict[str, Any],
        local: Dict[str, Any], files: List[Dict[str, Any]], empty_dirs: List[str],
        ids: List[str], next_id: int, change_summary: str, dir_ids: Dict[str, str],
        seeding_mapping: Optional[Dict[str, Dict[str, Any]]],
        drive_id: Optional[int] = None, parent_id: Optional[str] = None,
        selection: Optional[List[Dict[str, Any]]] = None,
        source_changed: bool = False, root_renamed: bool = False,
        skipped: Optional[List[Dict[str, str]]] = None,
        refresh_state: Optional[Dict[str, Any]] = None,
        is_full_scan: bool = False,
        update_last_poll: bool = False,
        active_root_ids: Optional[Set[str]] = None,
    ) -> Dict[str, Any]:
        """republish() 与 publish_incremental() 共用的加密发布、落盘与保种提交逻辑。"""
        previous = {i["id"]: {"path": i["path"], "size": i["size"], "sha1": i["sha1"]} for i in current["items"]}
        old = info["card"]
        now = int(self.svc.clock())
        manifest = self._manifest(old["title"], current["created_at"], files, ids, empty_dirs)
        card = self._card(manifest, title=old["title"], description=old["description"], tags=old["tags"],
                          is_series=old["is_series"], change_summary=(change_summary or "").strip(),
                          created_at=old["created_at"], updated_at=max(now, old["created_at"]))
        card, manifest = await self._checked(card, manifest)
        rev = info["revision"] + 1
        member_id = rec["member_id"]
        life_gen = self._post_life_gen(gid, pid)
        data = await self._put(gid, pid, rev, member_id, card, manifest)
        # P1-7 / P1-2 / P0-2：await _put() 返回后先核对帖子生命周期（防撤回 / 淘汰 / 退群后被旧响应复活缓存与清单），
        # 再写入缓存并重新加载最新 local，保留并发修改的 seed_stopped / auto_sync
        rec_now = self.svc.groups.get(gid)
        fresh = self.svc.gstore.load_post_file(gid, SERIES, pid)
        added = sum(1 for i in ids if i not in previous)
        removed = len(set(previous) - set(ids))
        if (not isinstance(rec_now, dict) or rec_now.get("status") != "active"
                or rec_now.get("member_id") != member_id
                or self._post_life_gen(gid, pid) != life_gen
                or not isinstance(fresh, dict) or not rc.is_int(fresh.get("next_item_id"))):
            return {**self.view(gid, pid), "skipped": list(skipped or []), "added": added, "removed": removed}
        self._after_write(gid, pid, rev=rev, author=member_id, card=card, manifest=manifest, data=data)
        has_auto_sync = bool(fresh.get("auto_sync"))
        # P0-1：按本轮已核验的健康根 ID 收敛 watch_paths，排除已移出的监听根（保留原始 selection 以便恢复后重新发现）
        pruned_watch_ids: Set[str] = set()
        restored_roots = False
        watch_paths: Optional[List[Dict[str, Any]]] = None
        if not (source_changed or root_renamed):
            cur_watches = fresh.get("watch_paths")
            if isinstance(cur_watches, list) and active_root_ids:
                kept_watches: List[Dict[str, Any]] = []
                watched_ids: Set[str] = set()
                for w in cur_watches:
                    if isinstance(w, dict) and w.get("id"):
                        wid = str(w["id"])
                        if wid not in active_root_ids:
                            pruned_watch_ids.add(wid)
                            continue
                        watched_ids.add(wid)
                    kept_watches.append(w)
                if pruned_watch_ids:
                    fresh["watch_paths"] = kept_watches
                    watch_paths = kept_watches
                else:
                    watch_paths = cur_watches
                if has_auto_sync and bool(fresh.get("is_series")) and (active_root_ids - watched_ids):
                    restored_roots = True
            else:
                watch_paths = cur_watches
        needs_watch_refresh = (source_changed or root_renamed or restored_roots) and bool(fresh.get("is_series")) and has_auto_sync
        if needs_watch_refresh:
            watch_paths = None
        updates: Dict[str, Any] = {
            "next_item_id": next_id,
            "last_scan_at": now,
            "source_missing": False,
            "empty_dirs": list(empty_dirs),
            "dir_ids": self._collect_dir_ids(files, dir_ids, watch_paths),
            "ids": {i: {"path": f["path"], "size": f["size"], "sha1": f["sha1"]} for i, f in zip(ids, files)},
        }
        if update_last_poll or is_full_scan or source_changed:
            updates["last_poll_at"] = now
        if drive_id is not None:
            updates["drive_id"] = drive_id
        if parent_id is not None:
            updates["parent_id"] = str(parent_id or "0")
        if selection is not None:
            updates["selection"] = list(selection)
        if source_changed:
            fresh.pop("watch_paths", None)
            fresh.pop("cached_path", None)
            fresh.pop("sync_error", None)              # P2-2：换源成功清除旧源产生的超限等永久错误
            updates["source_epoch"] = self._source_epoch(fresh) + 1
            updates["seed_stopped"] = False            # 手动换新文件源：重置主动停止保种标记
        elif root_renamed and not has_auto_sync:
            # 仅开定时、关 Hook 模式：清掉过期的监听路径且不写 watch_dirty / needs_resync，
            # 避免仅定时模式卡在监听恢复循环；若之后重新开 Hook，_needs_prepare 会自动重建监听
            fresh.pop("watch_paths", None)
            fresh.pop("cached_path", None)
        if needs_watch_refresh:
            # 五轮 P1-3：原子持久化 watch_dirty + needs_resync；重启、刷新失败或补偿扫描未完成前均保留责任
            updates["watch_dirty"] = True
            updates["needs_resync"] = True
        else:
            if not has_auto_sync:
                fresh.pop("watch_dirty", None)         # P1-5：关闭 Hook 后不留残留 watch_dirty
            if not has_auto_sync and (source_changed or root_renamed):
                fresh.pop("needs_resync", None)
            elif is_full_scan and (not fresh.get("watch_dirty") or not has_auto_sync):
                # 六轮 P1-3 / P1-5：完整全量扫描提交且监听已就绪（或已关闭 Hook）时清除 needs_resync
                fresh.pop("needs_resync", None)
        fresh.update(updates)
        self.svc.gstore.save_post_file(gid, SERIES, pid, fresh)
        sync = getattr(self.svc, "sync", None)
        if refresh_state is not None:
            refresh_state["committed"] = True
            refresh_state["needs_refresh"] = needs_watch_refresh
            if sync is not None and callable(getattr(sync, "source_sig", None)):
                refresh_state["committed_sig"] = sync.source_sig(fresh)
        # 决策 2-A / P1-2：与 fresh 落盘同一步（无 await）复核最新 seed_stopped，绝不复活并发停止的保种
        if seeding_mapping is not None and not fresh.get("seed_stopped"):
            self._seed_own(gid, pid, rev, seeding_mapping)
        if sync is not None:
            if pruned_watch_ids and callable(getattr(sync, "prune_watch_ids", None)):
                sync.prune_watch_ids(gid, pid, pruned_watch_ids)
            if source_changed:
                sync.invalidate_post(gid, pid)         # P0-2：立刻作废旧源防抖批 / 待扫任务
            if needs_watch_refresh:
                ok = await sync.refresh_watch(gid, pid, clear_resync=False)
                if refresh_state is not None:
                    refresh_state["refreshed"] = bool(ok)
                if not ok and refresh_state is None and callable(getattr(sync, "schedule_watch_retry", None)):
                    sync.schedule_watch_retry(gid, pid)
            else:
                sync.invalidate()
        return {**self.view(gid, pid), "skipped": list(skipped or []), "added": added, "removed": removed}

    async def republish(self, gid: str, pid: str, *, drive_id: Optional[int] = None,
                        parent_id: Optional[str] = None, items: Optional[List[Dict[str, Any]]] = None,
                        change_summary: str = "",
                        scanned: Optional[Tuple[List[Dict[str, Any]], List[str], List[Dict[str, str]]]] = None,
                        dir_ids: Optional[Dict[str, str]] = None,
                        root_names: Optional[Dict[str, str]] = None,
                        expected_source_epoch: Optional[int] = None,
                        expected_revision: Optional[int] = None,
                        is_full_scan: bool = True,
                        update_last_poll: bool = True) -> Dict[str, Any]:
        """重新扫描（换选择，或连载的「同步更新」）后发布新 revision。

        scanned 非空且未换选择时直接复用调用方刚扫完的结果，避免自动同步把整棵目录树连扫两遍。"""
        async with self._write_lock(gid, pid):
            local = self.svc.gstore.load_post_file(gid, SERIES, pid)
            if not isinstance(local, dict) or not rc.is_int(local.get("next_item_id")):
                raise UserError("只能在发布这个资源的设备上更新文件（本机没有它的发布记录）", 409)
            if expected_source_epoch is not None and self._source_epoch(local) != expected_source_epoch:
                raise UserError("连载发布源已变更，已放弃旧扫描结果", 409)
            rec, info, current = await self._current_as_author(gid, pid)
            if expected_revision is not None and info["revision"] != expected_revision:
                raise UserError("资源在同步期间已被更新，需要重新同步", 409)
            use_prescanned = scanned is not None and drive_id is None and parent_id is None and items is None
            drive_id = drive_id if drive_id is not None else local.get("drive_id")
            parent_id = parent_id if parent_id is not None else local.get("parent_id", "0")
            selection = items if items is not None else local.get("selection") or []
            if not rc.is_int(drive_id) or not selection:
                raise UserError("发布记录不完整，请重新选择要发布的文件")
            scanned_dirs: Dict[str, str] = dict(dir_ids) if isinstance(dir_ids, dict) else {}
            scanned_roots: Dict[str, str] = dict(root_names) if isinstance(root_names, dict) else {}
            old_parent = str(local.get("parent_id") or "0")
            new_parent = str(parent_id or "0")
            source_changed = (
                local.get("drive_id") != drive_id
                or old_parent != new_parent
                or self._selection_identity(local.get("selection"), old_parent)
                != self._selection_identity(selection, new_parent)
            )
            sync = getattr(self.svc, "sync", None)
            refresh_token: Optional[int] = None
            # 四轮 P1-2 / P1-3：任何非 prescanned 的连载重新发布（含换源与同源根改名）都在扫描前开启事件缓冲
            if (not use_prescanned and local.get("is_series") and local.get("auto_sync")
                    and sync is not None and callable(getattr(sync, "begin_source_refresh", None))):
                refresh_token = sync.begin_source_refresh(gid, pid, drive_id=drive_id)
            refresh_state: Dict[str, Any] = {
                "committed": False, "needs_refresh": False, "refreshed": False, "committed_sig": None,
            }
            try:
                resolved_types: Dict[str, bool] = {}
                if use_prescanned:
                    files, empty_dirs, skipped = scanned
                else:
                    files, empty_dirs, skipped = await self._scan(
                        drive_id, parent_id, selection, dir_ids_out=scanned_dirs,
                        root_names_out=scanned_roots, resolved_types_out=resolved_types)
                saved_selection = (
                    self._normalize_selection(selection, resolved_types)
                    if (not use_prescanned and resolved_types) else selection
                )
                previous = {i["id"]: {"path": i["path"], "size": i["size"], "sha1": i["sha1"]} for i in current["items"]}
                ids, next_id = assign_item_ids(previous, files, local["next_item_id"])
                root_renamed = (not source_changed) and self._root_renamed(
                    local.get("watch_paths"), files, scanned_dirs, scanned_roots)
                # 决策 2-A：未换源且用户主动停止过保种时，保持不保种（_commit_revision 落盘前还会再次复核最新状态）
                seed_stopped = bool(local.get("seed_stopped")) and not source_changed
                mapping = None if seed_stopped else self._mapping(drive_id, files, ids)
                active_root_ids = set(scanned_roots.keys()) if scanned_roots else None
                return await self._commit_revision(
                    gid, pid, rec=rec, info=info, current=current, local=local,
                    files=files, empty_dirs=empty_dirs, ids=ids, next_id=next_id,
                    change_summary=change_summary, dir_ids=scanned_dirs, seeding_mapping=mapping,
                    drive_id=drive_id, parent_id=parent_id, selection=saved_selection,
                    source_changed=source_changed, root_renamed=root_renamed, skipped=skipped,
                    refresh_state=refresh_state, is_full_scan=is_full_scan,
                    update_last_poll=update_last_poll, active_root_ids=active_root_ids,
                )
            finally:
                if refresh_token is not None and callable(getattr(sync, "end_source_refresh", None)):
                    if refresh_state["committed"] and refresh_state["needs_refresh"] and refresh_state["refreshed"]:
                        sync.end_source_refresh(
                            gid, pid, refresh_token, replay=True, clear_resync=True,
                            expected_sig=refresh_state["committed_sig"],
                        )
                    else:
                        sync.end_source_refresh(gid, pid, refresh_token, replay=False)
                        if (refresh_state["committed"] and refresh_state["needs_refresh"]
                                and not refresh_state["refreshed"]
                                and callable(getattr(sync, "schedule_watch_retry", None))):
                            # 四轮 P1-2：已提交但 refresh_watch 失败或被取消 → 保留磁盘 needs_resync 并安排恢复监听
                            sync.schedule_watch_retry(gid, pid)

    async def publish_incremental(self, gid: str, pid: str, *, files: List[Dict[str, Any]],
                                  empty_dirs: List[str], dir_ids: Dict[str, str],
                                  change_summary: str = "",
                                  expected_revision: Optional[int] = None,
                                  expected_source_epoch: Optional[int] = None) -> Dict[str, Any]:
        """连载事件定点增量发布新 revision：不重新扫描整棵目录树。

        绑定 expected_revision 与 expected_source_epoch（P0-2 / P1-2），单帖写锁内复核基准未变再提交。
        用户主动停止保种（seed_stopped=True）时跳过保种映射继承与注册。"""
        async with self._write_lock(gid, pid):
            local = self.svc.gstore.load_post_file(gid, SERIES, pid)
            if not isinstance(local, dict) or not rc.is_int(local.get("next_item_id")):
                raise UserError("只能在发布这个资源的设备上更新文件（本机没有它的发布记录）", 409)
            if expected_source_epoch is not None and self._source_epoch(local) != expected_source_epoch:
                raise UserError("连载发布源已变更，已放弃旧增量", 409)
            drive_id = local.get("drive_id")
            if not rc.is_int(drive_id):
                raise UserError("发布记录不完整，请重新选择要发布的文件")
            if not files:
                raise UserError("没有可发布的文件")
            rec, info, current = await self._current_as_author(gid, pid)
            if expected_revision is not None and info["revision"] != expected_revision:
                raise UserError("资源在同步期间已被更新，需要重新同步", 409)
            previous = {i["id"]: {"path": i["path"], "size": i["size"], "sha1": i["sha1"]} for i in current["items"]}
            ids, next_id = assign_item_ids(previous, files, local["next_item_id"])
            seed_stopped = bool(local.get("seed_stopped"))
            mapping: Optional[Dict[str, Dict[str, Any]]] = None
            if not seed_stopped:
                seeding = self.svc.seed.get(gid, pid)
                prev_seed = (seeding.get("items") or {}) if (
                    isinstance(seeding, dict) and seeding.get("revision") == info["revision"]
                ) else {}
                mapping = {}
                for item_id, f in zip(ids, files):
                    pickcode = f.get("pickcode")
                    if isinstance(pickcode, str) and pickcode:
                        file_id = f.get("file_id", f.get("id", ""))
                        parent_id = f.get("parent_id", "")
                        mapping[item_id] = {
                            "drive_id": drive_id, "pickcode": pickcode, "size": f["size"], "sha1": f["sha1"],
                            "path": f["path"],
                            "file_id": str(file_id) if file_id not in (None, "") else "",
                            "parent_id": str(parent_id) if parent_id not in (None, "") else "",
                        }
                    else:
                        kept = prev_seed.get(item_id)
                        if (not isinstance(kept, dict) or not kept.get("pickcode")
                                or kept.get("size") != f["size"] or kept.get("sha1") != f["sha1"]):
                            raise UserError("本机保种映射缺少已有文件信息，需要全量扫描", 409)
                        # P1-5：保留跨网盘认领条目的原始 drive_id 与全部物理坐标，仅更新清单路径
                        kept_drive = kept.get("drive_id") if rc.is_int(kept.get("drive_id")) else drive_id
                        mapping[item_id] = {**kept, "drive_id": kept_drive, "path": f["path"]}
            return await self._commit_revision(
                gid, pid, rec=rec, info=info, current=current, local=local,
                files=files, empty_dirs=empty_dirs, ids=ids, next_id=next_id,
                change_summary=change_summary, dir_ids=dir_ids, seeding_mapping=mapping,
            )

    async def edit_card(self, gid: str, pid: str, *, title: Optional[str] = None,
                        description: Optional[str] = None, tags: Optional[Iterable[str]] = None,
                        change_summary: Optional[str] = None) -> Dict[str, Any]:
        """只改卡片：清单内容不变，但两份密文都按新 revision 重新加密（§9.5）。"""
        async with self._write_lock(gid, pid):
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
            member_id = rec["member_id"]
            life_gen = self._post_life_gen(gid, pid)
            data = await self._put(gid, pid, rev, member_id, card, manifest)
            rec_now = self.svc.groups.get(gid)
            if (not isinstance(rec_now, dict) or rec_now.get("status") != "active"
                    or rec_now.get("member_id") != member_id
                    or self._post_life_gen(gid, pid) != life_gen):
                return self.view(gid, pid)
            self._after_write(gid, pid, rev=rev, author=member_id, card=card, manifest=manifest, data=data)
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
        async with self._write_lock(gid, pid):
            client = await self.svc.client(gid)
            await self.svc._relay(gid, client.delete_post(gid, pid))
            self._removed_gen[(gid, pid)] = self._removed_gen.get((gid, pid), 0) + 1
            self.svc.forget_post(gid, pid)
            if self.svc.seed.get(gid, pid) is not None:
                self.svc.seed.remove(gid, pid)
            self.svc.gstore.delete_post_file(gid, SERIES, pid)
            sync = getattr(self.svc, "sync", None)
            if sync is not None and callable(getattr(sync, "invalidate_post", None)):
                sync.invalidate_post(gid, pid)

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
