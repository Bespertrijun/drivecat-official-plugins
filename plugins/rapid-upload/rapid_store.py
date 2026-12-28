"""插件本地持久化（全部在 FileProxy 沙箱 plugin_data/{plugin_id}/ 内）。

- settings.json             插件设置
- shares_index.json         我创建的分享（含 owner_secret、链接密钥、mac_key 等私密信息）
- shares/{share_id}.json    分享的私密映射 item_id → {drive_id, pickcode, size, sha1, path}
- receive_tasks.json        接收任务列表（摘要 + 重试所需的鉴权材料）
- receive_tasks/{id}.json   接收任务的逐文件明细

写入走"临时文件 + fsync + os.replace"，进程中途退出或掉电也不会留下半截 JSON。
读到损坏 / 类型不对的文件时不会静默当成空数据（否则下一次保存就会覆盖掉全部 owner_secret / 密钥），
而是把原文件改名为 `*.corrupt-<时间戳>` 留作人工恢复，并记警告日志。
"""

import json
import logging
import os
import re
import tempfile
import time
from pathlib import Path
from typing import Any, Dict, Optional

DEFAULT_SETTINGS: Dict[str, Any] = {
    "relay_url": "",
    "provider_max_pending": 20,
    "min_range_bytes": 4096,
    "item_ranges_per_hour": 8,
    "receiver_concurrency": 1,
    "receiver_interval_ms": 500,
    "group_create_token": "",
    "default_tab": "shares",
    "default_receive_drive_id": 0,
    "default_receive_parent_id": "0",
    "default_receive_target_label": "",
}

VALID_TABS = ("shares", "receive", "groups", "codes")

# (最小值, 最大值)
SETTING_BOUNDS: Dict[str, tuple] = {
    "provider_max_pending": (1, 200),
    "min_range_bytes": (1, 1024 * 1024),
    "item_ranges_per_hour": (1, 1000),
    "receiver_concurrency": (1, 5),
    "receiver_interval_ms": (0, 60000),
}

SETTING_LABELS = {
    "provider_max_pending": "同时处理的校验请求上限",
    "min_range_bytes": "最小校验区间",
    "item_ranges_per_hour": "单文件每小时不同区间数",
    "receiver_concurrency": "接收并发数",
    "receiver_interval_ms": "接收文件间隔",
}

_SAFE_NAME_RE = re.compile(r"[A-Za-z0-9_-]{1,64}")


def safe_name(name: str) -> str:
    """用作文件名的 ID 必须是安全字符，防路径穿越。"""
    if not isinstance(name, str) or not _SAFE_NAME_RE.fullmatch(name):
        raise ValueError(f"非法 ID: {name!r}")
    return name


class JsonStore:
    """基于 FileProxy 根目录的原子 JSON 读写。"""

    def __init__(self, fs: Any, logger: Any = None):
        self._fs = fs
        self.root = Path(fs.root)
        self.log = logger or logging.getLogger("rapid-upload.store")

    def _path(self, rel: str) -> Path:
        target = (self.root / rel).resolve()
        if not target.is_relative_to(self.root.resolve()):
            raise PermissionError(f"路径越界: {rel}")
        return target

    def read(self, rel: str, default: Any, expect: Optional[type] = None) -> Any:
        """读 JSON。文件不存在返回 default；内容损坏（空文件、半截 JSON、非 UTF-8）或顶层类型
        不是 expect 时，把文件隔离为 `*.corrupt-<时间戳>` 后返回 default。其他 I/O 错误照常抛出
        （读不到 ≠ 没有数据，不能让调用方随后用空数据覆盖它）。"""
        path = self._path(rel)
        if not path.is_file():
            return default
        try:
            raw = path.read_bytes()
        except FileNotFoundError:
            return default
        try:
            data = json.loads(raw.decode("utf-8"))
        except (UnicodeDecodeError, ValueError):
            self.quarantine(rel, "不是合法的 UTF-8 JSON")
            return default
        if expect is not None and not isinstance(data, expect):
            self.quarantine(rel, f"顶层不是 {expect.__name__}")
            return default
        return data

    def quarantine(self, rel: str, reason: str, *, keep_original: bool = False) -> Optional[Path]:
        """把损坏的文件留档为 `<名>.corrupt-<时间戳>`。keep_original=True 时复制而不是改名
        （文件里仍有可用数据、只是部分记录损坏时）。改名失败会抛出，避免随后覆盖原文件。"""
        path = self._path(rel)
        if not path.exists():
            return None
        stamp = time.strftime("%Y%m%d-%H%M%S")
        target = path.with_name(f"{path.name}.corrupt-{stamp}")
        n = 1
        while target.exists():
            n += 1
            target = path.with_name(f"{path.name}.corrupt-{stamp}-{n}")
        if keep_original:
            self.write_bytes_atomic(target, path.read_bytes())
        else:
            os.replace(path, target)
        self.log.warning(f"[RapidUpload] {rel} {reason}，已另存为 {target.name}，请检查后手动恢复")
        return target

    def write(self, rel: str, data: Any) -> None:
        self.write_text(rel, json.dumps(data, ensure_ascii=False, separators=(",", ":")))

    def write_text(self, rel: str, text: str) -> None:
        self.write_bytes_atomic(self._path(rel), text.encode("utf-8"))

    @staticmethod
    def write_bytes_atomic(path: Path, data: bytes) -> None:
        path.parent.mkdir(parents=True, exist_ok=True)
        fd, tmp = tempfile.mkstemp(prefix=".tmp-", dir=str(path.parent))
        try:
            with os.fdopen(fd, "wb") as fh:
                fh.write(data)
                fh.flush()
                os.fsync(fh.fileno())      # 先落盘再改名，掉电后不会得到空文件 / 半截文件
            os.replace(tmp, path)
        except BaseException:
            try:
                os.unlink(tmp)
            except OSError:
                pass
            raise
        _fsync_dir(path.parent)

    def delete(self, rel: str) -> None:
        try:
            self._path(rel).unlink()
        except FileNotFoundError:
            pass

    # ── 设置 ──

    def load_settings(self) -> Dict[str, Any]:
        stored = self.read("settings.json", {}, expect=dict)
        settings = dict(DEFAULT_SETTINGS)
        if isinstance(stored, dict):
            for key in DEFAULT_SETTINGS:
                if key in stored:
                    try:
                        settings[key] = coerce_setting(key, stored[key])
                    except ValueError:
                        pass
        return settings

    def save_settings(self, settings: Dict[str, Any]) -> None:
        self.write("settings.json", {k: settings[k] for k in DEFAULT_SETTINGS})


def _fsync_dir(directory: Path) -> None:
    """让改名本身也落盘（POSIX）；不支持对目录 fsync 的平台忽略。"""
    flags = getattr(os, "O_DIRECTORY", None)
    if flags is None:
        return
    try:
        fd = os.open(str(directory), os.O_RDONLY | flags)
    except OSError:
        return
    try:
        os.fsync(fd)
    except OSError:
        pass
    finally:
        os.close(fd)


def coerce_setting(key: str, value: Any) -> Any:
    """校验单项设置；非法抛 ValueError（中文说明）。relay_url 的格式校验由调用方完成。"""
    if key == "relay_url":
        if not isinstance(value, str):
            raise ValueError("Relay 地址必须是字符串")
        return value.strip()
    if key == "group_create_token":
        if value is None:
            return ""
        if not isinstance(value, str):
            raise ValueError("建群口令必须是字符串")
        value = value.strip()
        if len(value) > 256:
            raise ValueError("建群口令不能超过 256 个字符")
        if any(ord(c) < 0x20 or ord(c) == 0x7f for c in value):
            raise ValueError("建群口令不能包含控制字符")
        return value
    if key == "default_tab":
        if not isinstance(value, str) or value.strip() not in VALID_TABS:
            raise ValueError(f"默认打开页面必须是 {' / '.join(VALID_TABS)} 之一")
        return value.strip()
    if key == "default_receive_drive_id":
        if value is None or value == "":
            return 0
        if isinstance(value, bool) or not isinstance(value, (int, float)) or int(value) != value:
            raise ValueError("默认接收网盘 ID 必须是整数")
        value = int(value)
        if value < 0:
            raise ValueError("默认接收网盘 ID 不能为负数")
        return value
    if key == "default_receive_parent_id":
        if value is None:
            return "0"
        if not isinstance(value, str):
            raise ValueError("默认接收目录 ID 必须是字符串")
        value = value.strip() or "0"
        if len(value) > 200 or any(ord(c) < 0x20 or ord(c) == 0x7f for c in value):
            raise ValueError("默认接收目录 ID 格式不对")
        return value
    if key == "default_receive_target_label":
        if value is None:
            return ""
        if not isinstance(value, str):
            raise ValueError("默认接收目录名称必须是字符串")
        value = value.strip()
        if len(value) > 1000 or any(ord(c) < 0x20 or ord(c) == 0x7f for c in value):
            raise ValueError("默认接收目录名称格式不对")
        return value
    low, high = SETTING_BOUNDS[key]
    if isinstance(value, bool) or not isinstance(value, (int, float)) or int(value) != value:
        raise ValueError(f"{SETTING_LABELS[key]}必须是整数")
    value = int(value)
    if not low <= value <= high:
        raise ValueError(f"{SETTING_LABELS[key]}必须在 {low} ~ {high} 之间")
    return value
