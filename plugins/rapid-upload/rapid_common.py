"""分享 / 接收两侧共用的小工具：错误类型、宿主能力探测、网盘目录扫描、区间 SHA1 计算。"""

import asyncio
import re
from typing import Any, Dict, List, Optional, Tuple

from rapid_crypto import MAX_EMPTY_DIRS, MAX_ITEMS, path_limit_error, segment_error, short_path

HOST_TOO_OLD = "DriveCat 宿主版本过旧，不支持 115 秒传分享，请先升级 DriveCat"
MAX_SCAN_DIRS = 20000

_SHA1_RE = re.compile(r"[0-9a-fA-F]{40}")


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


def host_method(drive: Any, name: str) -> Any:
    """取 DriveProxy 上的方法；旧宿主权限表里没有它时会抛 PermissionError / AttributeError。"""
    try:
        method = getattr(drive, name)
    except (PermissionError, AttributeError):
        raise HostTooOld(f"{HOST_TOO_OLD}（缺少 {name}）") from None
    if not callable(method):
        raise HostTooOld(f"{HOST_TOO_OLD}（缺少 {name}）")
    return method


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


async def scan_selection(
    drive: Any,
    default_parent_id: str,
    selected: List[Dict[str, Any]],
    *,
    require_pickcode: bool,
    max_files: int = MAX_ITEMS,
    strict_limits: bool = True,
) -> Tuple[List[Dict[str, Any]], List[str], List[Dict[str, str]]]:
    """按网盘真实列表重新解析选中项并递归目录（不信任前端传来的哈希 / pickcode）。

    平铺顶层：每个选中文件放在清单根部，每个选中目录保留自身目录名。
    返回 (files, empty_dirs, skipped)：
      files:      [{path, size, sha1, pickcode, name}]
      empty_dirs: 不含任何可分享文件的叶子目录相对路径
      skipped:    [{path, reason}]（没有 SHA1 / pickcode、名称非法、同名冲突、找不到等）
    超过 max_files 个文件抛 UserError。

    路径超出 PROTOCOL.md §3.1 的深度 / 长度上限（32 层、每段 255 字符、整串 1024 字符）时：
    strict_limits=True（创建分享）抛 UserError 并指出是哪个路径——接收方会整体拒绝这样的清单；
    strict_limits=False（导出旧分享码）只跳过该文件 / 目录并写进 skipped。
    """
    files: List[Dict[str, Any]] = []
    skipped: List[Dict[str, str]] = []
    used: Dict[str, str] = {}          # 相对路径 → "file" | "dir"
    dir_paths: List[str] = []
    listings: Dict[str, Dict[str, Any]] = {}
    scanned_dirs = 0

    async def listing_of(dir_id: str) -> Dict[str, Any]:
        if dir_id not in listings:
            listings[dir_id] = {str(f.id): f for f in await drive.list_files(dir_id)}
        return listings[dir_id]

    def over_limit(path: str, kind: str) -> bool:
        """路径超出 §3.1 上限：严格模式抛错，否则记入 skipped 并返回 True。"""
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

    async def walk(root_id: str, root_path: str) -> None:
        nonlocal scanned_dirs
        stack: List[Tuple[str, str]] = [(root_id, root_path)]
        visited = set()
        while stack:
            dir_id, prefix = stack.pop()
            if dir_id in visited:
                continue
            visited.add(dir_id)
            scanned_dirs += 1
            if scanned_dirs > MAX_SCAN_DIRS:
                raise UserError(f"目录数超过 {MAX_SCAN_DIRS} 个，请缩小分享范围")
            children = sorted(await drive.list_files(dir_id),
                              key=lambda f: (not f.is_dir, f.name))
            subdirs: List[Tuple[str, str]] = []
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
                    subdirs.append((str(child.id), rel))
                else:
                    add_file(child, rel, dir_id)
            stack.extend(reversed(subdirs))

    seen_ids = set()
    roots: List[Tuple[Any, str, str]] = []
    for entry in selected:
        file_id = str(entry.get("id", ""))
        if not file_id or file_id in seen_ids:
            continue
        seen_ids.add(file_id)
        parent_id = str(entry.get("parent_id") or default_parent_id or "0")
        info = (await listing_of(parent_id)).get(file_id)
        label = str(entry.get("name") or file_id)
        if info is None:
            skipped.append({"path": label, "reason": "在所在目录中找不到，请刷新后重试"})
            continue
        roots.append((info, info.name, parent_id))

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
            await walk(str(info.id), name)
        else:
            add_file(info, name, root_parent)

    implied = set()
    for f in files:
        segs = f["path"].split("/")
        for i in range(1, len(segs)):
            implied.add("/".join(segs[:i]))
    candidates = [d for d in dir_paths if d not in implied]
    # 只保留叶子：建更深的目录时祖先会一并建出
    ancestors = set()
    for d in candidates:
        segs = d.split("/")
        for i in range(1, len(segs)):
            ancestors.add("/".join(segs[:i]))
    empty_dirs = [d for d in candidates if d not in ancestors]
    if strict_limits and len(empty_dirs) > MAX_EMPTY_DIRS:
        raise UserError(f"空目录数（{len(empty_dirs)}）超过单个分享 {MAX_EMPTY_DIRS} 个的上限，"
                        f"请缩小分享范围或分批创建")
    return files, empty_dirs, skipped
