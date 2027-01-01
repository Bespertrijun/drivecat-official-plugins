"""分享 / 接收两侧共用的小工具：错误类型、宿主能力探测、网盘目录扫描、区间 SHA1 计算。"""

import asyncio
import re
from typing import Any, Dict, List, Optional, Set, Tuple

from rapid_crypto import MAX_EMPTY_DIRS, MAX_ITEMS, path_limit_error, segment_error, short_path

HOST_TOO_OLD = "DriveCat 宿主版本过旧，不支持 115 秒传分享，请先升级 DriveCat"
EMPTY_CHAIN_MSG = "无法校验源目录路径（网盘返回了空或不完整的路径链），请稍后重试"
MAX_SCAN_DIRS = 20000
HOST_FLAT_MAX_ITEMS = 100_000  # 宿主 drive_115_base 平铺硬顶（100 页 × 1000 条）
POLL_INTERVALS = (0, 3600, 21600, 43200, 86400)
DEFAULT_POLL_INTERVAL = 21600

_SHA1_RE = re.compile(r"[0-9a-fA-F]{40}")
_FALLBACK_RECURSIVE = object()


def validate_poll_interval(value: Any) -> int:
    """校验定时同步周期（秒）：仅允许关闭 / 1h / 6h / 12h / 24h。"""
    if isinstance(value, bool) or not isinstance(value, int) or value not in POLL_INTERVALS:
        raise UserError("定时同步周期不合法（仅支持关闭 / 1 小时 / 6 小时 / 12 小时 / 24 小时）", 400)
    return value


class UserError(Exception):
    """可直接展示给用户的错误（路由层转成 HTTP 响应）。"""

    def __init__(self, message: str, status: int = 400, extra: Optional[Dict[str, Any]] = None):
        super().__init__(message)
        self.message = message
        self.status = status
        self.extra = extra or {}


class HostTooOld(Exception):
    """宿主缺少 rapid_upload / ensure_dir / hash_range 新接口。"""

    def __init__(self, message: str = HOST_TOO_OLD):
        super().__init__(message)
        self.message = message


def is_auth_error(exc: BaseException) -> bool:
    """宿主 DriveAuthError（按类名识别，插件不 import app.drives）。"""
    return any(cls.__name__ == "DriveAuthError" for cls in type(exc).__mro__)


def is_rate_limit_error(exc: BaseException) -> bool:
    """宿主 DriveRateLimitError（按类名识别，路由与同步层统一透传为 HTTP 429）。"""
    return any(cls.__name__ == "DriveRateLimitError" for cls in type(exc).__mro__)


def is_list_limit_error(exc: BaseException) -> bool:
    """宿主平铺列举命中 max_items 上限：优先按结构化类名识别，兼容中间宿主文案。"""
    if any(cls.__name__ == "DriveListLimitError" for cls in type(exc).__mro__):
        return True
    return "安全上限" in str(exc)


def host_method(drive: Any, name: str) -> Any:
    """取 DriveProxy 上的方法；旧宿主权限表里没有它时会抛 PermissionError / AttributeError。"""
    try:
        method = getattr(drive, name)
    except (PermissionError, AttributeError):
        raise HostTooOld(f"{HOST_TOO_OLD}（缺少 {name}）") from None
    if not callable(method):
        raise HostTooOld(f"{HOST_TOO_OLD}（缺少 {name}）")
    return method


def optional_host_method(drive: Any, name: str) -> Optional[Any]:
    """安全探测 DriveProxy 上可选的新宿主方法；缺失或无权限返回 None。"""
    try:
        method = getattr(drive, name)
    except (PermissionError, AttributeError):
        return None
    return method if callable(method) else None


def file_sha1(info: Any) -> str:
    value = getattr(info, "content_hash", None)
    if isinstance(value, str) and _SHA1_RE.fullmatch(value):
        return value.lower()
    return ""


def file_pickcode(info: Any) -> str:
    value = getattr(info, "download_id", None)
    return value if isinstance(value, str) and value else ""


def require_115_drive(context: Any, drive_id: int) -> Dict[str, Any]:
    drives = context.list_drives()
    drive = next((d for d in drives if d.get("id") == drive_id), None)
    if drive is None:
        raise UserError("网盘不存在", 404)
    if str(drive.get("drive_type")) != "115":
        raise UserError("只支持 115 网盘")
    if not drive.get("is_active", True):
        raise UserError("该网盘已停用")
    return drive


def _hash_fail(code: str, message: str) -> Dict[str, Any]:
    return {"ok": False, "code": code, "message": message}


async def hash_item_range(context: Any, item: Dict[str, Any], start: int, end: int, logger: Any,
                          timeout: float) -> Dict[str, Any]:
    """用宿主 drive.hash_range 计算 item（{drive_id, pickcode, …}）闭区间 [start, end] 的 SHA1。

    返回 challenge_result 形状：{ok: True, sha1} 或 {ok: False, code, message}（busy / bad_request / error）。
    分享应答与群保种应答共用。"""
    try:
        drive = await context.get_drive(item["drive_id"])
    except Exception as exc:  # noqa: BLE001
        if is_auth_error(exc):
            return _hash_fail("error", "provider 115 login expired")
        return _hash_fail("error", "provider drive unavailable")
    try:
        hash_range = host_method(drive, "hash_range")
    except HostTooOld:
        return _hash_fail("error", "宿主版本过旧，不支持 hash_range")
    try:
        async with asyncio.timeout(timeout):
            digest = await hash_range(item["pickcode"], start, end)
    except TimeoutError:
        return _hash_fail("busy", "provider busy")
    except ValueError:
        return _hash_fail("bad_request", "invalid range")
    except NotImplementedError:
        return _hash_fail("error", "drive does not support hash_range")
    except PermissionError:
        return _hash_fail("error", "宿主版本过旧，不支持 hash_range")
    except asyncio.CancelledError:
        raise
    except Exception as exc:  # noqa: BLE001
        if is_auth_error(exc):
            logger.warning("[RapidUpload] 分享方 115 登录已失效，无法应答校验")
            return _hash_fail("error", "provider 115 login expired")
        logger.warning(f"[RapidUpload] hash_range 失败: {type(exc).__name__}: {exc}")
        return _hash_fail("error", "hash_range failed")
    if not isinstance(digest, str) or not _SHA1_RE.fullmatch(digest):
        return _hash_fail("error", "bad hash result")
    return {"ok": True, "sha1": digest.lower()}


def norm_rel_path(path: Any) -> str:
    """规范化相对路径（去首尾与多余斜杠，统一用 '/'）。"""
    return "/".join(p for p in str(path or "").replace("\\", "/").split("/") if p)


def chain_items(chain: Any) -> List[Tuple[str, str]]:
    """规范化祖先链 [(cid, raw_name), ...]（剔除根 '0'）。

    保留原始单级目录名（绝不把反斜杠转换成 '/'），并拒绝缺 ID、空名或重复/回环 cid。"""
    if not isinstance(chain, (list, tuple)):
        return []
    out: List[Tuple[str, str]] = []
    seen: Set[str] = set()
    for c in chain:
        raw_id = c.get("id") if isinstance(c, dict) else getattr(c, "id", "")
        raw_name = c.get("name") if isinstance(c, dict) else getattr(c, "name", "")
        if isinstance(raw_id, bool) or raw_id is None:
            return []
        cid = str(raw_id).strip()
        if not cid:
            return []
        if cid == "0":
            continue
        if cid in seen:
            return []
        seen.add(cid)
        if not isinstance(raw_name, str) or not raw_name.strip():
            return []
        out.append((cid, raw_name))
    return out


def _chain_ids(chain: Any) -> List[str]:
    """从 get_ancestors 返回值提取目录 ID 链；任一项缺 ID 或存在重复/回环返回空列表。"""
    out: List[str] = []
    seen: Set[str] = set()
    for c in chain or []:
        cid = str((c.get("id") if isinstance(c, dict) else getattr(c, "id", "")) or "").strip()
        if not cid or cid in seen:
            return []
        seen.add(cid)
        out.append(cid)
    return out


def build_watch_entry(
    *,
    entry_id: str,
    name: Any,
    is_dir: bool,
    parent_id: str,
    parent_path: str,
) -> Tuple[Optional[Dict[str, Any]], bool]:
    """构造单条连载监听项（scan_selection 与 SyncManager.prepare 共用，确保语义 100% 一致）。

    先对原始单级名称做 segment_error 校验，绝不把非法名称（如含反斜杠）规范化为多层路径。"""
    raw_name = name if isinstance(name, str) else ""
    if raw_name.strip():
        if segment_error(raw_name):
            return (None, True)
        path = f"{parent_path}/{raw_name}" if parent_path else raw_name
        return (
            {"path": path, "dir": bool(is_dir), "id": str(entry_id),
             "root": raw_name, "parent_id": str(parent_id)},
            False,
        )
    if parent_path:
        return ({"path": parent_path, "dir": True}, False)
    return (None, True)


def finalize_watch_out(
    watch_out: Dict[str, Any],
    entries: List[Tuple[str, Any, bool, str]],
    parent_paths: Dict[str, Optional[str]],
    default_parent_id: str,
    *,
    invalid_parents: Optional[Set[str]] = None,
) -> None:
    """汇总扫描阶段顺手生成的 watch_paths / cached_path；仅在全部健康项与默认父路径都完整解析时标 complete=True。"""
    watch: List[Dict[str, Any]] = []
    unwatchable = 0
    all_parents_resolved = True
    for eid, name, is_dir, parent in entries:
        p_path = parent_paths.get(parent)
        if p_path is None:
            if parent == "0":
                p_path = ""
            else:
                all_parents_resolved = False
                continue
        item, bad = build_watch_entry(
            entry_id=eid, name=name, is_dir=is_dir, parent_id=parent, parent_path=p_path,
        )
        if bad:
            unwatchable += 1
            continue
        if item is not None and item not in watch:
            watch.append(item)

    default = str(default_parent_id or "0")
    if default == "0":
        cached_path: Optional[str] = ""
    elif default in parent_paths and parent_paths[default] is not None:
        cached_path = parent_paths[default]
    elif invalid_parents and default in invalid_parents:
        cached_path = next((p for p in parent_paths.values() if p is not None), "")
    else:
        cached_path = None

    watch_out.clear()
    watch_out.update({
        "watch_paths": watch,
        "cached_path": cached_path if cached_path is not None else "",
        "unwatchable": unwatchable,
        "complete": bool(
            entries and all_parents_resolved and watch and cached_path is not None and unwatchable == 0
        ),
    })


def _require_ancestors_fn(drive: Any) -> Any:
    anc_fn = optional_host_method(drive, "get_ancestors")
    if anc_fn is None:
        raise HostTooOld(
            "当前 DriveCat 版本太旧或缺少目录路径校验能力（get_ancestors），无法安全校验源目录归属，请升级后重试"
        )
    return anc_fn


async def list_with_ancestors(
    drive: Any,
    dir_id: str,
    *,
    strict_ancestors: bool = False,
) -> Tuple[List[Any], Optional[List[Tuple[str, str]]]]:
    """向下兼容的目录列举：新宿主 1 次 list_files_detail 同时拿文件与祖先链；旧宿主回退 list_files + get_ancestors。"""
    did = str(dir_id or "0")
    detail_fn = optional_host_method(drive, "list_files_detail")
    if detail_fn is not None:
        res = await detail_fn(did)
        files = list(getattr(res, "files", None) or [])
        if did == "0":
            return files, []
        items = chain_items(getattr(res, "ancestors", None))
        if not items or items[-1][0] != did:
            raise UserError(EMPTY_CHAIN_MSG, 502)
        return files, items

    if did == "0":
        return list(await drive.list_files("0")), []
    if not strict_ancestors:
        return list(await drive.list_files(did)), None
    anc_fn = _require_ancestors_fn(drive)
    pre = chain_items(await anc_fn(did))
    if not pre or pre[-1][0] != did:
        raise UserError(EMPTY_CHAIN_MSG, 502)
    rows = list(await drive.list_files(did))
    post = chain_items(await anc_fn(did))
    if not post or post[-1][0] != did or post != pre:
        raise UserError(EMPTY_CHAIN_MSG, 502)
    return rows, post


async def list_flat_with_ancestors(
    drive: Any,
    folder_id: str,
    *,
    max_items: Optional[int] = None,
    strict_ancestors: bool = False,
) -> Tuple[List[Any], Optional[List[Tuple[str, str]]]]:
    """向下兼容的平铺列举：新宿主 1 次 list_files_flat_detail；中间宿主回退 get_ancestors + list_files_flat + get_ancestors。"""
    fid = str(folder_id or "0")
    flat_detail_fn = optional_host_method(drive, "list_files_flat_detail")
    if flat_detail_fn is not None:
        res = await flat_detail_fn(fid, max_items=max_items)
        files = list(getattr(res, "files", None) or [])
        if fid == "0":
            return files, []
        items = chain_items(getattr(res, "ancestors", None))
        if not items or items[-1][0] != fid:
            raise UserError(EMPTY_CHAIN_MSG, 502)
        return files, items

    flat_fn = optional_host_method(drive, "list_files_flat")
    if flat_fn is not None:
        if fid == "0":
            return list(await flat_fn("0", max_items=max_items)), []
        anc_fn = optional_host_method(drive, "get_ancestors")
        if anc_fn is None:
            if strict_ancestors:
                _require_ancestors_fn(drive)
            return list(await flat_fn(fid, max_items=max_items)), None
        pre = chain_items(await anc_fn(fid))
        if not pre or pre[-1][0] != fid:
            raise UserError(EMPTY_CHAIN_MSG, 502)
        rows = list(await flat_fn(fid, max_items=max_items))
        post = chain_items(await anc_fn(fid))
        if not post or post[-1][0] != fid or post != pre:
            raise UserError(EMPTY_CHAIN_MSG, 502)
        return rows, post

    raise HostTooOld(f"{HOST_TOO_OLD}（缺少 list_files_flat）")


async def _scan_selection_recursive(
    drive: Any,
    default_parent_id: str,
    selected: List[Dict[str, Any]],
    *,
    require_pickcode: bool,
    max_files: int,
    strict_limits: bool,
    dir_ids_out: Optional[Dict[str, str]],
    root_names_out: Optional[Dict[str, str]],
    resolved_types_out: Optional[Dict[str, bool]],
    watch_out: Optional[Dict[str, Any]],
    scan_status_out: Optional[Dict[str, Any]],
    strict_ancestors: bool,
) -> Tuple[List[Dict[str, Any]], List[str], List[Dict[str, str]]]:
    """完整递归扫描（旧宿主、平铺回退与强一致性场景的独立实现）。"""
    files: List[Dict[str, Any]] = []
    skipped: List[Dict[str, str]] = []
    used: Dict[str, str] = {}          # 相对路径 → "file" | "dir"
    dir_paths: List[str] = []
    listings: Dict[str, Dict[str, Any]] = {}
    parent_paths: Dict[str, Optional[str]] = {"0": ""}
    invalid_parents: Set[str] = set()
    budget_dirs: Set[str] = set()

    has_detail = optional_host_method(drive, "list_files_detail") is not None
    get_ancestors = optional_host_method(drive, "get_ancestors")
    verified_parents: Dict[str, bool] = {}

    def require_ancestors() -> Any:
        if get_ancestors is None:
            raise HostTooOld(
                "当前 DriveCat 版本太旧或缺少目录路径校验能力（get_ancestors），无法安全校验源目录归属，请升级后重试"
            )
        return get_ancestors

    async def check_parent(dir_id: str) -> bool:
        if dir_id == "0":
            return True
        if dir_id in verified_parents:
            return verified_parents[dir_id]
        # P0-2：非根父目录一律要求可信归属校验（list_files_detail 或 get_ancestors），防止普通分享/导出误扫失效回落根盘
        anc_fn = require_ancestors()
        items = chain_items(await anc_fn(str(dir_id)))
        ok = bool(items and items[-1][0] == str(dir_id))
        verified_parents[dir_id] = ok
        if ok:
            parent_paths[dir_id] = "/".join(name for _, name in items)
        else:
            invalid_parents.add(dir_id)
        return ok

    async def listing_of(dir_id: str) -> Dict[str, Any]:
        if dir_id not in listings:
            if has_detail:
                try:
                    rows, anc = await list_with_ancestors(drive, dir_id, strict_ancestors=True)
                except UserError as exc:
                    if getattr(exc, "status", 0) == 502:
                        invalid_parents.add(dir_id)
                    raise
                except Exception as exc:  # noqa: BLE001
                    if is_auth_error(exc) or is_rate_limit_error(exc):
                        raise
                    # list_files_detail 在非根失效 cid 时抛 DriveListError → 标为 invalid 以便按多选规则处理
                    if dir_id != "0":
                        invalid_parents.add(dir_id)
                        raise UserError(EMPTY_CHAIN_MSG, 502) from None
                    raise
                if anc is not None:
                    parent_paths[dir_id] = "/".join(name for _, name in anc)
                    verified_parents[dir_id] = True
                listings[dir_id] = {str(f.id): f for f in rows}
            else:
                if not await check_parent(dir_id):
                    raise UserError(EMPTY_CHAIN_MSG, 502)
                rows = await drive.list_files(dir_id)
                if dir_id != "0":
                    anc_fn = require_ancestors()
                    post_cids = _chain_ids(await anc_fn(str(dir_id)))
                    if not post_cids or post_cids[-1] != str(dir_id):
                        raise UserError(EMPTY_CHAIN_MSG, 502)
                listings[dir_id] = {str(f.id): f for f in rows}
        return listings[dir_id]

    def over_limit(path: str, kind: str) -> bool:
        err = path_limit_error(path)
        if not err:
            return False
        if strict_limits:
            raise UserError(
                f"无法创建分享：{kind}「{short_path(path, 200)}」{err}（接收方会拒绝这样的清单），"
                f"请缩短名称 / 减少目录层级，或不选这个{kind}",
                extra={"path": path},
            )
        skipped.append({"path": path, "reason": f"{err}，已跳过"})
        return True

    def add_file(info: Any, path: str, parent_id: str) -> None:
        if used.get(path):
            skipped.append({"path": path, "reason": "同名冲突，已跳过"})
            return
        sha1 = file_sha1(info)
        if not sha1:
            skipped.append({"path": path, "reason": "缺少 SHA1"})
            return
        pickcode = file_pickcode(info)
        if require_pickcode and not pickcode:
            skipped.append({"path": path, "reason": "缺少 pickcode"})
            return
        size = getattr(info, "size", 0)
        if not isinstance(size, int) or isinstance(size, bool) or size < 0:
            skipped.append({"path": path, "reason": "文件大小异常"})
            return
        if over_limit(path, "文件"):
            return
        if len(files) >= max_files:
            raise UserError(f"文件数超过单个分享 {max_files} 个的上限，请分批创建")
        used[path] = "file"
        files.append({"path": path, "size": size, "sha1": sha1, "pickcode": pickcode,
                      "name": getattr(info, "name", ""), "file_id": str(getattr(info, "id", "") or ""),
                      "parent_id": str(parent_id)})

    async def walk(root_id: str, root_path: str, root_parent: str) -> None:
        stack: List[Tuple[str, str, Tuple[str, ...]]] = [(root_id, root_path, (str(root_id),))]
        visited: Set[str] = set()
        while stack:
            dir_id, prefix, expected_chain = stack.pop()
            if dir_id in visited:
                continue
            visited.add(dir_id)
            if dir_ids_out is not None:
                dir_ids_out[prefix] = str(dir_id)
            budget_dirs.add(str(dir_id))
            if len(budget_dirs) > MAX_SCAN_DIRS:
                raise UserError(f"目录数超过 {MAX_SCAN_DIRS} 个，请缩小分享范围")

            if has_detail:
                raw_children, anc_items = await list_with_ancestors(
                    drive, dir_id, strict_ancestors=True,
                )
                children = sorted(raw_children, key=lambda f: (not f.is_dir, f.name))
                if anc_items is not None:
                    cids = [cid for cid, _ in anc_items]
                    need_len = len(expected_chain)
                    root_idx = len(cids) - need_len
                    actual_root_parent = cids[root_idx - 1] if root_idx > 0 else "0"
                    if (root_idx < 0 or tuple(cids[root_idx:]) != expected_chain
                            or actual_root_parent != str(root_parent)):
                        raise UserError(
                            f"扫描期间目录「{short_path(prefix, 200)}」的位置已变化，请稍后重试",
                            502,
                        )
            else:
                children = sorted(await drive.list_files(dir_id),
                                  key=lambda f: (not f.is_dir, f.name))
                # P0-2：即使普通分享/导出（strict_ancestors=False），旧宿主/中间宿主递归回退也必须校验完整目录归属链
                anc_fn = require_ancestors()
                cids = _chain_ids(await anc_fn(str(dir_id)))
                if not cids or cids[-1] != str(dir_id):
                    raise UserError(
                        f"无法校验目录「{short_path(prefix, 200)}」的归属（网盘返回了空或不完整的路径链），请稍后重试",
                        502,
                    )
                need_len = len(expected_chain)
                root_idx = len(cids) - need_len
                actual_root_parent = cids[root_idx - 1] if root_idx > 0 else "0"
                if (root_idx < 0 or tuple(cids[root_idx:]) != expected_chain
                        or actual_root_parent != str(root_parent)):
                    raise UserError(
                        f"扫描期间目录「{short_path(prefix, 200)}」的位置已变化，请稍后重试",
                        502,
                    )

            subdirs: List[Tuple[str, str, Tuple[str, ...]]] = []
            for child in children:
                rel = f"{prefix}/{child.name}"
                err = segment_error(child.name)
                if err:
                    skipped.append({"path": rel, "reason": f"名称不支持（{err}）"})
                    continue
                if child.is_dir:
                    if used.get(rel) == "file":
                        skipped.append({"path": rel, "reason": "与同名文件冲突，已跳过"})
                        continue
                    if over_limit(rel, "目录"):
                        continue
                    if rel not in used:
                        used[rel] = "dir"
                        dir_paths.append(rel)
                    subdirs.append((str(child.id), rel, expected_chain + (str(child.id),)))
                else:
                    add_file(child, rel, dir_id)
            stack.extend(reversed(subdirs))

    seen_ids: Set[str] = set()
    roots: List[Tuple[Any, str, str]] = []
    watch_entries: List[Tuple[str, Any, bool, str]] = []
    for entry in selected:
        file_id = str(entry.get("id", "")).strip()
        if not file_id or file_id in seen_ids:
            continue
        seen_ids.add(file_id)
        parent_id = str(entry.get("parent_id") or default_parent_id or "0")
        label = str(entry.get("name") or file_id)
        if file_id == "0":
            skipped.append({"path": label, "reason": "不能直接选择网盘根目录，请选择具体文件或文件夹"})
            continue

        # 先尝试列出/校验父目录；若非根父目录链无效，按完整祖先链探测选中项是否已确认移出
        try:
            if parent_id != "0" and not has_detail and not await check_parent(parent_id):
                raise UserError(EMPTY_CHAIN_MSG, 502)
            parent_map = await listing_of(parent_id)
        except UserError as exc:
            if getattr(exc, "status", 0) == 502 and parent_id != "0" and bool(entry.get("is_dir")) and get_ancestors is not None:
                cids = _chain_ids(await get_ancestors(file_id))
                if cids and cids[-1] == file_id:
                    actual_parent = cids[-2] if len(cids) >= 2 else "0"
                    if actual_parent != parent_id:
                        skipped.append({"path": label, "reason": "目录已移出原上级目录，已跳过"})
                        continue
            raise

        info = parent_map.get(file_id)
        if info is None:
            skipped.append({"path": label, "reason": "在所在目录中找不到，请刷新后重试"})
            continue
        if resolved_types_out is not None:
            resolved_types_out[file_id] = bool(info.is_dir)
        if info.is_dir:
            # P0-2：选中目录一律核实自身归属父目录（不因普通分享/导出跳过）
            anc_fn = require_ancestors()
            cids = _chain_ids(await anc_fn(file_id))
            if not cids or cids[-1] != file_id:
                raise UserError(
                    f"无法校验目录「{short_path(label, 200)}」的归属（网盘返回了空或不完整的路径链），请稍后重试", 502
                )
            actual_parent = cids[-2] if len(cids) >= 2 else "0"
            if actual_parent != parent_id:
                skipped.append({"path": label, "reason": "目录已移出原上级目录，已跳过"})
                continue
        roots.append((info, info.name, parent_id))
        # P1-5：仅名称合法的根目录才进入 watch_entries 与 root_names_out，防止非法名建立监听
        if info.name and not segment_error(info.name):
            watch_entries.append((file_id, info.name, bool(info.is_dir), parent_id))
            if root_names_out is not None:
                root_names_out[file_id] = str(info.name)
        elif not info.name:
            watch_entries.append((file_id, "", bool(info.is_dir), parent_id))

    if scan_status_out is not None:
        scan_status_out["status"] = "present" if roots else "confirmed_missing"
        scan_status_out["healthy_count"] = len(roots)

    # 目录先占名，同名文件让位（与目录内部的处理一致）
    roots.sort(key=lambda r: not r[0].is_dir)
    for info, name, root_parent in roots:
        err = segment_error(name)
        if err:
            skipped.append({"path": name, "reason": f"名称不支持（{err}）"})
            continue
        if info.is_dir:
            if used.get(name) == "file":
                skipped.append({"path": name, "reason": "与同名文件冲突，已跳过"})
                continue
            if over_limit(name, "目录"):
                continue
            if name not in used:
                used[name] = "dir"
                dir_paths.append(name)
            await walk(str(info.id), name, str(root_parent))
        else:
            add_file(info, name, root_parent)

    implied: Set[str] = set()
    for f in files:
        segs = f["path"].split("/")
        for i in range(1, len(segs)):
            implied.add("/".join(segs[:i]))
    candidates = [d for d in dir_paths if d not in implied]
    ancestors: Set[str] = set()
    for d in candidates:
        segs = d.split("/")
        for i in range(1, len(segs)):
            ancestors.add("/".join(segs[:i]))
    empty_dirs = [d for d in candidates if d not in ancestors]
    if strict_limits and len(empty_dirs) > MAX_EMPTY_DIRS:
        raise UserError(f"空目录数（{len(empty_dirs)}）超过单个分享 {MAX_EMPTY_DIRS} 个的上限，"
                        f"请缩小分享范围或分批创建")
    if watch_out is not None:
        finalize_watch_out(
            watch_out, watch_entries, parent_paths, default_parent_id, invalid_parents=invalid_parents,
        )
    return files, empty_dirs, skipped


async def _scan_selection_flat(
    drive: Any,
    default_parent_id: str,
    selected: List[Dict[str, Any]],
    *,
    require_pickcode: bool,
    max_files: int,
    strict_limits: bool,
    strict_ancestors: bool,
    dir_ids_out: Optional[Dict[str, str]],
    root_names_out: Optional[Dict[str, str]],
    resolved_types_out: Optional[Dict[str, bool]],
    watch_out: Optional[Dict[str, Any]],
    scan_status_out: Optional[Dict[str, Any]],
) -> Any:
    """平铺 + 自适应路径还原（浅宽目录逐层展开 frontier，深稀疏目录直接 get_ancestors）。

    遇到同名冲突、父子重复选、目录重复映射或超宽容上限时返回 _FALLBACK_RECURSIVE，
    由外层清空局部状态后交由独立递归实现 _scan_selection_recursive 兜底。"""
    get_ancestors = optional_host_method(drive, "get_ancestors")
    has_detail = optional_host_method(drive, "list_files_detail") is not None

    flat_cap = min(max(int(max_files) * 2, 10000), HOST_FLAT_MAX_ITEMS)
    total_raw_cap = flat_cap
    total_raw_seen = 0

    parent_listings: Dict[str, Dict[str, Any]] = {}
    parent_paths: Dict[str, Optional[str]] = {"0": ""}
    invalid_parents: Set[str] = set()
    budget_dirs: Set[str] = set()

    def count_budget(dir_id: str) -> None:
        budget_dirs.add(str(dir_id))
        if len(budget_dirs) > MAX_SCAN_DIRS:
            raise UserError(f"目录数超过 {MAX_SCAN_DIRS} 个，请缩小分享范围")

    async def load_parent(parent_id: str) -> Optional[Dict[str, Any]]:
        if parent_id in invalid_parents:
            return None
        if parent_id not in parent_listings:
            try:
                # P1-R2-1：中间宿主（有 get_ancestors 无 detail）的普通分享与导出同样强制非根父目录前后归属核验
                rows, anc = await list_with_ancestors(
                    drive, parent_id, strict_ancestors=True,
                )
            except UserError as exc:
                if getattr(exc, "status", 0) == 502 and parent_id != "0":
                    invalid_parents.add(parent_id)
                    return None
                raise
            except Exception as exc:  # noqa: BLE001
                if is_auth_error(exc) or is_rate_limit_error(exc):
                    raise
                if parent_id != "0":
                    invalid_parents.add(parent_id)
                    return None
                raise
            if anc is not None:
                parent_paths[parent_id] = "/".join(name for _, name in anc)
            parent_listings[parent_id] = {str(getattr(f, "id", "")): f for f in rows}
        return parent_listings[parent_id]

    seen_ids: Set[str] = set()
    skipped: List[Dict[str, str]] = []
    # (root_id, root_name, root_parent, flat_files, root_anc_items)
    dir_roots: List[Tuple[str, str, str, List[Any], List[Tuple[str, str]]]] = []
    file_roots: List[Tuple[Any, str, str]] = []
    local_resolved_types: Dict[str, bool] = {}
    local_root_names: Dict[str, str] = {}
    watch_entries: List[Tuple[str, Any, bool, str]] = []
    found_existing = 0

    for entry in selected:
        file_id = str(entry.get("id", "")).strip()
        if not file_id or file_id in seen_ids:
            continue
        seen_ids.add(file_id)
        parent_id = str(entry.get("parent_id") or default_parent_id or "0")
        label = str(entry.get("name") or file_id)
        if file_id == "0":
            skipped.append({"path": label, "reason": "不能直接选择网盘根目录，请选择具体文件或文件夹"})
            continue

        raw_is_dir = entry.get("is_dir") if isinstance(entry.get("is_dir"), bool) else None
        resolved_info: Any = None
        flat_res: Optional[Tuple[List[Any], Optional[List[Tuple[str, str]]]]] = None

        # 选中目录快捷通道：明确 is_dir=True 且非根目录时，跳过列举父目录直接平铺并校验内联祖先链
        if raw_is_dir is True:
            try:
                flat_res = await list_flat_with_ancestors(
                    drive, file_id, max_items=flat_cap, strict_ancestors=strict_ancestors,
                )
            except (HostTooOld, asyncio.CancelledError):
                raise
            except Exception as exc:  # noqa: BLE001
                if is_auth_error(exc) or is_rate_limit_error(exc):
                    raise
                if is_list_limit_error(exc):
                    if get_ancestors is not None:
                        chk = chain_items(await get_ancestors(file_id))
                        if not chk or chk[-1][0] != file_id:
                            raise UserError(EMPTY_CHAIN_MSG, 502) from None
                        act_p = chk[-2][0] if len(chk) >= 2 else "0"
                        if act_p != parent_id:
                            skipped.append({"path": label, "reason": "目录已移出原上级目录，已跳过"})
                            continue
                    return _FALLBACK_RECURSIVE
                # 平铺失败（可能是目录已被删除回落根盘，或前端误标文件为目录）：通过父目录核实是否存在
                pmap = await load_parent(parent_id)
                if pmap is None:
                    # 非根父目录链无效：若自身完整链证明已移出则跳过，否则 502
                    if get_ancestors is not None:
                        chk = chain_items(await get_ancestors(file_id))
                        if chk and chk[-1][0] == file_id:
                            act_p = chk[-2][0] if len(chk) >= 2 else "0"
                            if act_p != parent_id:
                                skipped.append({"path": label, "reason": "目录已移出原上级目录，已跳过"})
                                continue
                    raise UserError(EMPTY_CHAIN_MSG, 502) from None
                resolved_info = pmap.get(file_id)
                if resolved_info is None:
                    skipped.append({"path": label, "reason": "在所在目录中找不到，请刷新后重试"})
                    continue
                if bool(getattr(resolved_info, "is_dir", False)):
                    # 目录确实在父目录中，平铺却失败 → 按临时错误上抛（绝不静默跳过）
                    if isinstance(exc, UserError):
                        raise
                    raise UserError(f"平铺读取目录失败：{exc}", 502) from None
                raw_is_dir = False

        if raw_is_dir is not True:
            if resolved_info is None:
                pmap = await load_parent(parent_id)
                if pmap is None:
                    if bool(entry.get("is_dir")) and get_ancestors is not None:
                        chk = chain_items(await get_ancestors(file_id))
                        if chk and chk[-1][0] == file_id:
                            act_p = chk[-2][0] if len(chk) >= 2 else "0"
                            if act_p != parent_id:
                                skipped.append({"path": label, "reason": "目录已移出原上级目录，已跳过"})
                                continue
                    raise UserError(EMPTY_CHAIN_MSG, 502)
                resolved_info = pmap.get(file_id)
                if resolved_info is None:
                    skipped.append({"path": label, "reason": "在所在目录中找不到，请刷新后重试"})
                    continue
            actual_is_dir = bool(getattr(resolved_info, "is_dir", False))
            local_resolved_types[file_id] = actual_is_dir
            if not actual_is_dir:
                found_existing += 1
                fname = str(getattr(resolved_info, "name", "") or "")
                file_roots.append((resolved_info, fname, parent_id))
                # P1-5：仅名称合法的项才进入 watch_entries 与 local_root_names
                if fname and not segment_error(fname):
                    watch_entries.append((file_id, fname, False, parent_id))
                    local_root_names[file_id] = fname
                elif not fname:
                    watch_entries.append((file_id, "", False, parent_id))
                continue
            # 实际是目录（如调用方传 is_dir=False / None）：补拉平铺快照
            try:
                flat_res = await list_flat_with_ancestors(
                    drive, file_id, max_items=flat_cap, strict_ancestors=strict_ancestors,
                )
            except (HostTooOld, asyncio.CancelledError):
                raise
            except Exception as exc:  # noqa: BLE001
                if is_auth_error(exc) or is_rate_limit_error(exc):
                    raise
                if is_list_limit_error(exc):
                    return _FALLBACK_RECURSIVE
                if isinstance(exc, UserError):
                    raise
                raise UserError(f"平铺读取目录失败：{exc}", 502) from None

        assert flat_res is not None
        raw_files, anc = flat_res
        if anc is None or not anc or anc[-1][0] != file_id:
            raise UserError(EMPTY_CHAIN_MSG, 502)
        actual_parent = anc[-2][0] if len(anc) >= 2 else "0"
        if actual_parent != parent_id:
            skipped.append({"path": label, "reason": "目录已移出原上级目录，已跳过"})
            continue
        root_name = anc[-1][1]
        if resolved_info is not None:
            listed_name = str(getattr(resolved_info, "name", "") or "")
            if listed_name and listed_name != root_name:
                raise UserError(
                    f"扫描期间目录「{short_path(listed_name, 200)}」名称发生变化，请稍后重试", 502
                )
        found_existing += 1
        local_resolved_types[file_id] = True
        if parent_id != "0":
            # 祖先父路径同样保留原始段校验：仅当父链各段均无 '/' 或非法字符时记录 parent_paths
            if all(not segment_error(seg) for _, seg in anc[:-1]):
                parent_paths[parent_id] = "/".join(name for _, name in anc[:-1])
        # P1-5：先对原始根目录名做单级校验，非法名绝不进入 watch_entries / local_root_names / dir_roots
        rerr = segment_error(root_name)
        if rerr:
            skipped.append({"path": root_name, "reason": f"名称不支持（{rerr}）"})
            continue
        rperr = path_limit_error(root_name)
        if rperr:
            if strict_limits:
                raise UserError(
                    f"无法创建分享：目录「{short_path(root_name, 200)}」{rperr}（接收方会拒绝这样的清单），"
                    "请缩短名称 / 减少目录层级，或不选这个目录",
                    extra={"path": root_name},
                )
            skipped.append({"path": root_name, "reason": f"{rperr}，已跳过"})
            continue
        local_root_names[file_id] = root_name
        watch_entries.append((file_id, root_name, True, parent_id))
        total_raw_seen += len(raw_files)
        if total_raw_seen > total_raw_cap:
            return _FALLBACK_RECURSIVE
        dir_roots.append((file_id, root_name, parent_id, raw_files, anc))

    # 冲突预检：同名根（含目录与文件重名）或父子重复选择 → 完整交由递归模式处理
    top_names: Set[str] = set()
    dir_root_ids = {rid for rid, _, _, _, _ in dir_roots}
    for rid, rname, _, _, ranc in dir_roots:
        if rname in top_names:
            return _FALLBACK_RECURSIVE
        top_names.add(rname)
        if any(aid in dir_root_ids for aid, _ in ranc[:-1]):
            return _FALLBACK_RECURSIVE
    for _, fname, fparent in file_roots:
        if fname in top_names or fparent in dir_root_ids:
            return _FALLBACK_RECURSIVE
        top_names.add(fname)

    if not dir_roots and not file_roots:
        if resolved_types_out is not None:
            resolved_types_out.update(local_resolved_types)
        if root_names_out is not None:
            root_names_out.update(local_root_names)
        if scan_status_out is not None:
            # P1-5：源存在但全部因名称非法被跳过时仍为 present，绝不误判为 confirmed_missing
            scan_status_out["status"] = "present" if found_existing > 0 else "confirmed_missing"
            scan_status_out["healthy_count"] = found_existing
        if watch_out is not None:
            finalize_watch_out(
                watch_out, [], parent_paths, default_parent_id, invalid_parents=invalid_parents,
            )
        return [], [], skipped

    # 自适应路径还原：按每个健康目录还原出全量 {cid: raw_segments}
    dir_segs_by_root: Dict[str, Dict[str, Tuple[str, ...]]] = {}
    all_dir_rel_to_cid: Dict[str, str] = {}

    for root_id, root_name, root_parent, raw_files, _ranc in dir_roots:
        known_segs: Dict[str, Tuple[str, ...]] = {root_id: (root_name,)}
        rel_to_cid: Dict[str, str] = {root_name: root_id}
        expanded: Set[str] = set()
        unresolved: Set[str] = set()
        for f in raw_files:
            dcid = str(getattr(f, "parent_id", "") or "").strip()
            if not dcid:
                raise UserError("网盘返回了缺少直属目录 ID 的文件记录，请稍后重试", 502)
            if dcid != root_id:
                unresolved.add(dcid)

        frontier: List[Tuple[str, Tuple[str, ...], Tuple[str, ...]]] = [(root_id, (root_name,), (root_id,))]
        while unresolved:
            if frontier and len(frontier) < len(unresolved):
                next_frontier: List[Tuple[str, Tuple[str, ...], Tuple[str, ...]]] = []
                for did, segs, expected_chain in frontier:
                    if did in expanded:
                        continue
                    expanded.add(did)
                    rel = "/".join(segs)
                    count_budget(did)
                    # P1-R2-1：frontier 普通列举同样强制归属链核验，防止中间宿主失效目录回落根盘
                    children, anc = await list_with_ancestors(
                        drive, did, strict_ancestors=True,
                    )
                    if anc is not None:
                        cids = [cid for cid, _ in anc]
                        need_len = len(expected_chain)
                        root_idx = len(cids) - need_len
                        actual_rp = cids[root_idx - 1] if root_idx > 0 else "0"
                        actual_segs = tuple(name for _, name in anc[root_idx:]) if root_idx >= 0 else ()
                        if (root_idx < 0 or tuple(cids[root_idx:]) != expected_chain
                                or actual_rp != root_parent or actual_segs != segs):
                            raise UserError(
                                f"扫描期间目录「{short_path(rel, 200)}」的位置已变化，请稍后重试", 502
                            )
                    for child in children:
                        if not getattr(child, "is_dir", False):
                            continue
                        cid = str(getattr(child, "id", "") or "").strip()
                        cname = str(getattr(child, "name", "") or "")
                        if not cid:
                            continue
                        # P2-3：拒绝自引用与祖先回环
                        if cid in expected_chain:
                            raise UserError(f"检测到目录回环（cid={cid}），请稍后重试", 502)
                        sub_segs = segs + (cname,)
                        sub_rel = "/".join(sub_segs)
                        if cid in known_segs and known_segs[cid] != sub_segs:
                            return _FALLBACK_RECURSIVE    # P2-3：同 CID 出现不同路径，回退安全递归
                        prev_cid = rel_to_cid.get(sub_rel)
                        if prev_cid is not None and prev_cid != cid:
                            return _FALLBACK_RECURSIVE    # 同名目录冲突：交由递归模式按既定规则处理
                        known_segs[cid] = sub_segs
                        rel_to_cid[sub_rel] = cid
                        unresolved.discard(cid)
                        if cid not in expanded:
                            next_frontier.append((cid, sub_segs, expected_chain + (cid,)))
                frontier = next_frontier
                if not frontier:
                    continue
            else:
                anc_fn = _require_ancestors_fn(drive)
                for ucid in sorted(unresolved):
                    if ucid in known_segs:
                        continue
                    count_budget(ucid)
                    c_items = chain_items(await anc_fn(ucid))
                    if not c_items or c_items[-1][0] != ucid:
                        raise UserError(
                            f"无法校验目录（cid={ucid}）的归属（网盘返回了空或不完整的路径链），请稍后重试", 502
                        )
                    idx = next((i for i, (cid, _) in enumerate(c_items) if cid == root_id), -1)
                    actual_rp = c_items[idx - 1][0] if idx > 0 else "0"
                    if idx < 0 or actual_rp != root_parent or c_items[idx][1] != root_name:
                        raise UserError(
                            f"扫描期间目录「{short_path(root_name, 200)}」的位置已变化，请稍后重试", 502
                        )
                    for k in range(idx + 1, len(c_items)):
                        ac_cid = c_items[k][0]
                        ac_segs = tuple(name for _, name in c_items[idx:k + 1])
                        ac_rel = "/".join(ac_segs)
                        if ac_cid in known_segs and known_segs[ac_cid] != ac_segs:
                            return _FALLBACK_RECURSIVE
                        prev_cid = rel_to_cid.get(ac_rel)
                        if prev_cid is not None and prev_cid != ac_cid:
                            return _FALLBACK_RECURSIVE
                        known_segs[ac_cid] = ac_segs
                        rel_to_cid[ac_rel] = ac_cid
                        unresolved.discard(ac_cid)
                break

        dir_segs_by_root[root_id] = known_segs
        for drel, dcid in rel_to_cid.items():
            if drel in all_dir_rel_to_cid and all_dir_rel_to_cid[drel] != dcid:
                return _FALLBACK_RECURSIVE
            all_dir_rel_to_cid[drel] = dcid

    # 检查单文件是否落在任一已选中目录的子树内（父子重复选，O(1) 查找）
    all_dir_cids: Set[str] = {cid for cmap in dir_segs_by_root.values() for cid in cmap}
    for _, _, fparent in file_roots:
        if fparent in all_dir_cids:
            return _FALLBACK_RECURSIVE

    # 拼装文件清单并检测文件-文件 / 文件-目录冲突（按原始段列表校验，绝不把非法单级名拆成多层）
    all_dir_paths: Set[str] = set(all_dir_rel_to_cid.keys())
    seen_file_paths: Set[str] = set()
    candidates: List[Tuple[str, Tuple[str, ...], Any, str]] = []
    for root_id, _rname, _rp, raw_files, _ranc in dir_roots:
        cmap = dir_segs_by_root.get(root_id)
        if cmap is None:
            continue
        for f in raw_files:
            dcid = str(getattr(f, "parent_id", "") or "").strip()
            dir_segs = cmap.get(dcid)
            if not dir_segs:
                raise UserError("无法还原文件所在目录路径，请稍后重试", 502)
            fname = str(getattr(f, "name", "") or "")
            raw_segs = dir_segs + (fname,)
            rel_path = "/".join(raw_segs)
            if rel_path in seen_file_paths or rel_path in all_dir_paths:
                return _FALLBACK_RECURSIVE                # 重名或文件/目录冲突：交由递归模式保证选择顺序一致
            seen_file_paths.add(rel_path)
            candidates.append((rel_path, raw_segs, f, dcid))

    for info, fname, fparent in file_roots:
        if fname in seen_file_paths or fname in all_dir_paths:
            return _FALLBACK_RECURSIVE
        seen_file_paths.add(fname)
        candidates.append((fname, (fname,), info, fparent))

    candidates.sort(key=lambda item: item[0])

    files: List[Dict[str, Any]] = []
    for rel_path, raw_segs, info, parent_id in candidates:
        bad_seg_reason = None
        for seg in raw_segs:
            serr = segment_error(seg)
            if serr:
                bad_seg_reason = f"名称不支持（{serr}）"
                break
        if bad_seg_reason:
            skipped.append({"path": rel_path, "reason": bad_seg_reason})
            continue
        sha1 = file_sha1(info)
        if not sha1:
            skipped.append({"path": rel_path, "reason": "缺少 SHA1"})
            continue
        pickcode = file_pickcode(info)
        if require_pickcode and not pickcode:
            skipped.append({"path": rel_path, "reason": "缺少 pickcode"})
            continue
        size = getattr(info, "size", 0)
        if not isinstance(size, int) or isinstance(size, bool) or size < 0:
            skipped.append({"path": rel_path, "reason": "文件大小异常"})
            continue
        perr = path_limit_error(rel_path)
        if perr:
            if strict_limits:
                raise UserError(
                    f"无法创建分享：文件「{short_path(rel_path, 200)}」{perr}（接收方会拒绝这样的清单），"
                    "请缩短名称 / 减少目录层级，或不选这个文件",
                    extra={"path": rel_path},
                )
            skipped.append({"path": rel_path, "reason": f"{perr}，已跳过"})
            continue
        if len(files) >= max_files:
            raise UserError(f"文件数超过单个分享 {max_files} 个的上限，请分批创建")
        files.append({
            "path": rel_path, "size": size, "sha1": sha1, "pickcode": pickcode,
            "name": getattr(info, "name", ""), "file_id": str(getattr(info, "id", "") or ""),
            "parent_id": str(parent_id),
        })

    # P2-4：平铺模式忽略深层纯空子目录，但保留用户显式选中的空根目录（0 额外请求）
    implied_tops = {f["path"].split("/", 1)[0] for f in files}
    explicit_empty_dirs: List[str] = []
    seen_empty: Set[str] = set()
    for rid, rname, _, _, _ in dir_roots:
        if rid in dir_segs_by_root and rname not in implied_tops and rname not in seen_empty:
            seen_empty.add(rname)
            explicit_empty_dirs.append(rname)
    if strict_limits and len(explicit_empty_dirs) > MAX_EMPTY_DIRS:
        raise UserError(
            f"空目录数（{len(explicit_empty_dirs)}）超过单个分享 {MAX_EMPTY_DIRS} 个的上限，"
            "请缩小分享范围或分批创建"
        )

    # 仅保留健康根目录与本次有有效文件存在的活跃祖先目录（P0-R2-1）
    if dir_ids_out is not None:
        for rid, rname, _, _, _ in dir_roots:
            if rid in dir_segs_by_root:
                dir_ids_out[rname] = rid
        for f in files:
            cur = f["path"].rpartition("/")[0]
            while cur:
                cid = all_dir_rel_to_cid.get(cur)
                if cid:
                    dir_ids_out[cur] = cid
                cur = cur.rpartition("/")[0]
    if root_names_out is not None:
        root_names_out.update(local_root_names)
    if resolved_types_out is not None:
        resolved_types_out.update(local_resolved_types)
    if scan_status_out is not None:
        scan_status_out["status"] = "present"
        scan_status_out["healthy_count"] = found_existing
    if watch_out is not None:
        finalize_watch_out(
            watch_out, watch_entries, parent_paths, default_parent_id, invalid_parents=invalid_parents,
        )
    return files, explicit_empty_dirs, skipped


async def scan_selection(
    drive: Any,
    default_parent_id: str,
    selected: List[Dict[str, Any]],
    *,
    require_pickcode: bool,
    max_files: int = MAX_ITEMS,
    strict_limits: bool = True,
    dir_ids_out: Optional[Dict[str, str]] = None,
    root_names_out: Optional[Dict[str, str]] = None,
    resolved_types_out: Optional[Dict[str, bool]] = None,
    watch_out: Optional[Dict[str, Any]] = None,
    scan_status_out: Optional[Dict[str, Any]] = None,
    strict_ancestors: bool = False,
    use_flat: bool = True,
) -> Tuple[List[Dict[str, Any]], List[str], List[Dict[str, str]]]:
    """按网盘真实列表重新解析选中项并扫描目录（不信任前端传来的哈希 / pickcode）。

    - 新宿主（具备 list_files_flat_detail 或 list_files_flat + get_ancestors）且 use_flat=True 时，
      优先走平铺 + 自适应路径还原，将大目录请求数降低 90%~99.8%（忽略深层纯空子目录）；
    - 旧宿主、显式 use_flat=False 或命中同名冲突 / 超宽容上限时，自动清空局部状态并回退独立递归扫描。
    """
    has_flat_detail = optional_host_method(drive, "list_files_flat_detail") is not None
    has_flat = optional_host_method(drive, "list_files_flat") is not None
    has_ancestors = optional_host_method(drive, "get_ancestors") is not None
    can_flat = bool(use_flat and (has_flat_detail or (has_flat and has_ancestors)))

    if can_flat:
        res = await _scan_selection_flat(
            drive, default_parent_id, selected,
            require_pickcode=require_pickcode,
            max_files=max_files,
            strict_limits=strict_limits,
            strict_ancestors=strict_ancestors,
            dir_ids_out=dir_ids_out,
            root_names_out=root_names_out,
            resolved_types_out=resolved_types_out,
            watch_out=watch_out,
            scan_status_out=scan_status_out,
        )
        if res is not _FALLBACK_RECURSIVE:
            return res
        # 冲突/超限回退递归前清空所有输出容器，确保不残留平铺半截状态
        if dir_ids_out is not None:
            dir_ids_out.clear()
        if root_names_out is not None:
            root_names_out.clear()
        if resolved_types_out is not None:
            resolved_types_out.clear()
        if watch_out is not None:
            watch_out.clear()
        if scan_status_out is not None:
            scan_status_out.clear()

    return await _scan_selection_recursive(
        drive, default_parent_id, selected,
        require_pickcode=require_pickcode,
        max_files=max_files,
        strict_limits=strict_limits,
        dir_ids_out=dir_ids_out,
        root_names_out=root_names_out,
        resolved_types_out=resolved_types_out,
        watch_out=watch_out,
        scan_status_out=scan_status_out,
        strict_ancestors=strict_ancestors,
    )
