"""Path rules for 实时刷新: drive paths are POSIX; media-server paths may be POSIX or Windows (D:\\ / UNC)."""

import re

_CONTROL = re.compile(r"[\x00-\x1f\x7f]")
_DRIVE = re.compile(r"^[A-Za-z]:\Z")


def _parts(value, pattern):
    parts = [p for p in re.split(pattern, value) if p]
    if any(p in (".", "..") for p in parts):
        raise ValueError("不能包含 . 或 .. 目录")
    return parts


def normalize_drive_path(value):
    """A typed drive folder: absolute POSIX path without a trailing slash ("/" for the root)."""
    value = str(value or "").strip()
    if _CONTROL.search(value):
        raise ValueError("含有不可见字符")
    if not value.startswith("/"):
        raise ValueError("需以 / 开头")
    return "/" + "/".join(_parts(value, r"/+"))


def event_folder(value):
    """A folder reported by the host. Kept verbatim (a name may end in a space); the host does not insist on a
    leading slash (a sync rule saved as "影视/剧集"), and its drives resolve such paths from the root."""
    value = str(value)
    if _CONTROL.search(value):
        raise ValueError("含有不可见字符")
    return "/" + "/".join(_parts(value, r"/+"))


def is_windows(path):
    """D:\\..., D:/..., \\\\host\\share or //host/share. A POSIX path may contain backslashes in names."""
    return bool(re.match(r"^[A-Za-z]:", path)) or path.startswith(("\\", "//"))


def normalize_server_path(value):
    """Absolute path as the media server sees it: /media/tv, D:\\Media\\TV or \\\\nas\\share\\TV."""
    value = str(value or "").strip()
    if _CONTROL.search(value):
        raise ValueError("含有不可见字符")
    if not value:
        raise ValueError("请填写路径")
    if not is_windows(value):
        if not value.startswith("/"):
            raise ValueError("需为绝对路径，如 /media/tv 或 D:\\Media")
        return "/" + "/".join(_parts(value, r"/+"))
    parts = _parts(value, r"[\\/]+")
    if value.startswith(("\\\\", "//")):
        if len(parts) < 2:
            raise ValueError("网络路径需包含主机和共享名")
        return "\\\\" + "\\".join(parts)
    if not parts or not _DRIVE.match(parts[0]):
        raise ValueError("需为绝对路径，如 /media/tv 或 D:\\Media")
    return parts[0].upper() + "\\" + "\\".join(parts[1:])


def _key(path, windows):
    if windows:
        return re.sub(r"[\\/]+", "\\\\", path).rstrip("\\").lower(), "\\"
    return re.sub(r"/+", "/", path).rstrip("/"), "/"


def within(path, root):
    """path is root or inside it. The root decides the flavour: Windows roots compare case-insensitively with
    either separator, POSIX roots exactly (a backslash there is part of a name)."""
    windows = is_windows(root)
    if windows != is_windows(path):
        return False
    path_key, sep = _key(path, windows)
    root_key, _ = _key(root, windows)
    return path_key == root_key or path_key.startswith(root_key + sep)


def overlaps(a, b):
    return within(a, b) or within(b, a)


def relative(root, path):
    """POSIX drive path below root as "a/b" ("" for root itself), or None when it is not below it."""
    if path == root:
        return ""
    prefix = root.rstrip("/") + "/"
    return path[len(prefix):] if path.startswith(prefix) else None


def join(root, rel):
    """Server root + a POSIX relative path, using the root's separator."""
    if not rel:
        return root
    if is_windows(root):
        return root.rstrip("\\") + "\\" + rel.replace("/", "\\")
    return root.rstrip("/") + "/" + rel
