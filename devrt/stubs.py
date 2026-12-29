"""
Plugin Dev Runtime — 插件 SDK 存根。

从 DriveCat app/plugin/base.py 精简提取，零外部依赖（不 import 任何 DriveCat 内部模块）。
插件 main.py 中 `from app.plugin.base import ...` 通过 sys.modules 注入指向本模块。
"""

import asyncio
import contextvars
import copy
import hashlib
import inspect
import itertools
import json
import logging
import re
import shutil
import threading
import time
from abc import ABC, abstractmethod
from datetime import date, datetime, timezone
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Union

from pydantic import BaseModel

_log = logging.getLogger("devrt")


# ── ID 派生 ──


def derive_plugin_id(source_url: str, name: str) -> str:
    """从 source_url + name 派生 plugin_id。"""
    raw = f"{source_url}:{name}"
    return hashlib.sha256(raw.encode()).hexdigest()[:16]


# ── 权限全集 / 能力探测（与宿主 app/plugin/permissions.py 一致） ──

KNOWN_PERMISSIONS = frozenset({
    "drive.config.list", "drive.list", "drive.rename", "drive.move", "drive.upload", "drive.download",
    "drive.delete", "drive.sync", "drive.status.read",
    "db.read", "db.write", "fs.read", "fs.write",
    "log.read",
    "task.read", "task.cancel", "task.retry", "transfer.create", "sync.run", "watcher.toggle",
    "scheduler.control",
    "plugin.read", "plugin.call", "plugin.manage",
})

HOST_API_VERSION = 3

HOST_CAPABILITIES = frozenset({
    "public_router", "events", "context_revocation",
    "drive.list_files_page", "drive.list_files_detail", "drive.list_files_flat", "drive.search_files", "drive.get_ancestors", "drive.move",
    "drives.health", "drives.daily_quota", "balance_rules.list", "logs.query",
    "tasks.progress", "tasks.activity", "tasks.cancel", "tasks.retry", "transfer.create",
    "sync.rules", "watcher.rules", "scheduler.jobs", "uninstall_purges_data",
    "plugins.read", "plugins.call", "plugins.manage", "events.plugin_emit",
})


def json_safe(value: Any) -> Any:
    """把 datetime / date 转成 ISO 字符串，递归处理 dict / list，其余原样返回。"""
    if isinstance(value, (datetime, date)):
        return value.isoformat()
    if isinstance(value, dict):
        return {str(k): json_safe(v) for k, v in value.items()}
    if isinstance(value, (list, tuple)):
        return [json_safe(v) for v in value]
    return value


def parse_batch_id(value: Any) -> int:
    """批次 id：接受 123 / "123" / "batch-123"，返回整数；格式不对抛 ValueError。"""
    text = str(value).strip()
    if text.startswith("batch-"):
        text = text[len("batch-"):]
    if not text.isdigit():
        raise ValueError(f"无效的批次 id：{value!r}（应为 batch-N 或整数 N）")
    return int(text)


# ── 数据模型 ──


class PluginUIHook(BaseModel):
    """描述插件在宿主中的一个 UI 挂载点。"""
    position: str
    label: str
    icon: str = ""
    match: Dict[str, Any] = {}
    entry: str = ""  # 可选，覆盖 PluginUIManifest.entry 实现多入口（与宿主一致）


class PluginUIManifest(BaseModel):
    """插件 UI 嵌入声明。"""
    mode: str = "iframe"
    entry: str = "ui/index.html"
    hooks: List[PluginUIHook] = []


class PluginMeta(BaseModel):
    """插件元信息（manifest.json 映射）。"""
    name: str
    version: str = "0.0.0"
    author: str = ""
    description: str = ""
    hooks: List[str] = []
    permissions: List[str] = []
    source: str = "community"
    entry: str = "main.Plugin"
    source_url: str = ""
    plugin_id: str = ""
    icon: str = ""
    ui: Optional[PluginUIManifest] = None


# ── 钩子上下文 ──


class HookContext(BaseModel):
    """传递给钩子 handler 的上下文载体。"""
    model_config = {"arbitrary_types_allowed": True}

    hook_name: str
    data: Dict[str, Any] = {}

    def get(self, key: str, default: Any = None) -> Any:
        return self.data.get(key, default)

    def set(self, key: str, value: Any) -> None:
        self.data[key] = value


class HookResult(BaseModel):
    """钩子分发的聚合结果。"""
    success: bool = True
    modified: bool = False
    data: Dict[str, Any] = {}
    errors: List[str] = []


# ── 文件信息 ──


class FileInfo:
    """精简版文件信息，兼容 DriveCat drives.base.FileInfo 接口。"""

    def __init__(
        self,
        id: str,
        name: str,
        size: int = 0,
        is_dir: bool = False,
        parent_id: str = "0",
        modified_time: Optional[str] = None,
        content_hash: Optional[str] = None,
        download_id: Optional[str] = None,
        location: Optional[str] = None,
    ):
        self.id = id
        self.name = name
        self.size = size
        self.is_dir = is_dir
        self.parent_id = parent_id
        # 宿主的 modified_at 是 epoch 秒（float）；modified_time 是 DevRT 旧名，保留兼容
        self.modified_time = modified_time
        self.modified_at = modified_time
        # 文件内容 SHA1（小写 40 位十六进制），目录 / 无哈希文件为 None
        self.content_hash = content_hash
        # 下载专用标识（如 115 pickcode），None 时回退到 id
        self.download_id = download_id
        # 搜索结果里的父目录名（search_files 才有）
        self.location = location


class ListResult:
    """list_files_page 的返回：files + next_page_token（None 表示没有下一页）。"""

    def __init__(self, files: List[FileInfo], next_page_token: Optional[str] = None):
        self.files = files
        self.next_page_token = next_page_token


class ListDetailResult(ListResult):
    """list_files_detail / list_files_flat_detail 的返回：files + ancestors。"""

    def __init__(
        self,
        files: List[FileInfo],
        ancestors: Optional[List[Dict[str, str]]] = None,
        next_page_token: Optional[str] = None,
    ):
        super().__init__(files=files, next_page_token=next_page_token)
        self.ancestors = list(ancestors) if ancestors is not None else []


# ── DriveProxy（与宿主一致：按权限暴露方法，context 吊销后一律 PermissionError） ──


class DriveProxy:
    PERMISSION_MAP: Dict[str, List[str]] = {
        "drive.list": [
            "list_files", "list_files_page", "list_files_detail",
            "list_files_flat", "list_files_flat_detail",
            "search_files", "get_ancestors", "resolve_path", "get_quota",
        ],
        "drive.rename": ["rename"],
        "drive.move": ["move"],
        "drive.upload": ["upload_file", "mkdir", "ensure_dir", "rapid_upload"],
        "drive.download": ["download_file", "hash_range"],
        "drive.delete": ["delete"],
        "drive.sync": ["get_changes_start_token", "list_changes"],
    }

    def __init__(self, drive: Any, allowed_permissions: List[str], is_revoked: Any = None):
        self._drive = drive
        self._is_revoked = is_revoked
        self._allowed_methods: set = set()
        for perm in allowed_permissions:
            self._allowed_methods.update(self.PERMISSION_MAP.get(perm, []))

    def __getattr__(self, name: str) -> Any:
        if name.startswith("_"):
            raise AttributeError(name)
        if self._is_revoked is not None and self._is_revoked():
            raise PermissionError("Plugin context has been revoked (plugin disabled or uninstalled)")
        if name in self._allowed_methods:
            return getattr(self._drive, name)
        raise PermissionError(f"Plugin does not have permission to call Drive.{name}()")


# ── FileProxy（完整实现，从 base.py 复制） ──


class FileProxy:
    """
    权限受限的文件系统代理。

    将所有文件操作限制在 plugin_data/{plugin_id}/ 目录内，
    通过 resolve() + is_relative_to 检查防止路径遍历攻击。

    权限：
        fs.read  → read_bytes / read_text / list_dir / exists
        fs.write → write_bytes / write_text / mkdir / delete
    """

    def __init__(self, root_dir: Path, can_read: bool, can_write: bool):
        self._root = root_dir.resolve()
        self._can_read = can_read
        self._can_write = can_write
        self._root.mkdir(parents=True, exist_ok=True)

    def _resolve(self, rel_path: str) -> Path:
        """将相对路径解析为绝对路径，并检查是否在允许的根目录内。"""
        if Path(rel_path).is_absolute():
            raise PermissionError(f"Absolute paths are not allowed: {rel_path}")
        target = (self._root / rel_path).resolve()
        if not target.is_relative_to(self._root):
            raise PermissionError(
                f"Path traversal blocked: '{rel_path}' escapes plugin data directory"
            )
        return target

    @property
    def root(self) -> str:
        """返回插件数据目录的绝对路径（只读）。"""
        return str(self._root)

    # ── 读操作 ──

    def read_bytes(self, path: str) -> bytes:
        if not self._can_read:
            raise PermissionError("Plugin does not have 'fs.read' permission")
        target = self._resolve(path)
        if not target.is_file():
            raise FileNotFoundError(f"File not found: {path}")
        return target.read_bytes()

    def read_text(self, path: str, encoding: str = "utf-8") -> str:
        if not self._can_read:
            raise PermissionError("Plugin does not have 'fs.read' permission")
        target = self._resolve(path)
        if not target.is_file():
            raise FileNotFoundError(f"File not found: {path}")
        return target.read_text(encoding=encoding)

    def list_dir(self, path: str = ".") -> List[str]:
        if not self._can_read:
            raise PermissionError("Plugin does not have 'fs.read' permission")
        target = self._resolve(path)
        if not target.is_dir():
            raise FileNotFoundError(f"Directory not found: {path}")
        return sorted([p.name for p in target.iterdir()])

    def exists(self, path: str) -> bool:
        if not self._can_read:
            raise PermissionError("Plugin does not have 'fs.read' permission")
        return self._resolve(path).exists()

    # ── 写操作 ──

    def write_bytes(self, path: str, data: bytes) -> None:
        if not self._can_write:
            raise PermissionError("Plugin does not have 'fs.write' permission")
        target = self._resolve(path)
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(data)

    def write_text(self, path: str, data: str, encoding: str = "utf-8") -> None:
        if not self._can_write:
            raise PermissionError("Plugin does not have 'fs.write' permission")
        target = self._resolve(path)
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(data, encoding=encoding)

    def mkdir(self, path: str) -> None:
        if not self._can_write:
            raise PermissionError("Plugin does not have 'fs.write' permission")
        self._resolve(path).mkdir(parents=True, exist_ok=True)

    def delete(self, path: str) -> None:
        if not self._can_write:
            raise PermissionError("Plugin does not have 'fs.write' permission")
        target = self._resolve(path)
        if target.is_dir():
            raise PermissionError("Cannot delete directories via FileProxy. Use delete_dir() instead.")
        if not target.exists():
            raise FileNotFoundError(f"File not found: {path}")
        target.unlink()

    def delete_dir(self, path: str) -> None:
        if not self._can_write:
            raise PermissionError("Plugin does not have 'fs.write' permission")
        target = self._resolve(path)
        if target == self._root:
            raise PermissionError("Cannot delete plugin data root directory")
        if not target.is_dir():
            raise FileNotFoundError(f"Directory not found: {path}")
        shutil.rmtree(target)


# ── 宿主表模型 + 极简查询引擎（DevRT 专用） ──
#
# 生产环境是 SQLAlchemy；DevRT 用一份内存替身，签名兼容到足够插件代码
# 走相同调用路径（query/filter/order_by/all/first），无需为 dev 写分支。


class _ColumnExpr:
    """列引用 + 比较运算符 → 生成谓词。"""

    def __init__(self, name: str):
        self.name = name

    def __eq__(self, other): return _Predicate(self.name, "eq", other)
    def __ne__(self, other): return _Predicate(self.name, "ne", other)
    def __ge__(self, other): return _Predicate(self.name, "ge", other)
    def __gt__(self, other): return _Predicate(self.name, "gt", other)
    def __le__(self, other): return _Predicate(self.name, "le", other)
    def __lt__(self, other): return _Predicate(self.name, "lt", other)

    def __hash__(self): return hash(self.name)


class _Predicate:
    __slots__ = ("col", "op", "val")

    def __init__(self, col: str, op: str, val: Any):
        self.col, self.op, self.val = col, op, val

    def __call__(self, row: Any) -> bool:
        actual = getattr(row, self.col, None)
        op = self.op
        if op == "eq": return actual == self.val
        if op == "ne": return actual != self.val
        if op == "ge": return actual is not None and actual >= self.val
        if op == "gt": return actual is not None and actual >  self.val
        if op == "le": return actual is not None and actual <= self.val
        if op == "lt": return actual is not None and actual <  self.val
        return False


class _Column:
    """描述符：类上访问 → _ColumnExpr；实例上访问 → 实际值。"""

    def __init__(self, name: str):
        self.name = name

    def __set_name__(self, owner, name: str):
        self.name = name

    def __get__(self, instance, owner):
        if instance is None:
            return _ColumnExpr(self.name)
        return instance.__dict__.get(self.name)

    def __set__(self, instance, value):
        instance.__dict__[self.name] = value


class _ModelBase:
    """所有宿主表模型的基类。__init__ 接受 kwargs 写入实例字典。"""

    def __init__(self, **kwargs):
        for k, v in kwargs.items():
            setattr(self, k, v)

    def __repr__(self):
        keys = [k for k in type(self).__dict__ if isinstance(type(self).__dict__[k], _Column)]
        vals = ", ".join(f"{k}={getattr(self, k)!r}" for k in keys)
        return f"{type(self).__name__}({vals})"


class QuotaUsage(_ModelBase):
    """`quota_usage` 表 — 每盘每日上传统计。"""

    id              = _Column("id")
    drive_config_id = _Column("drive_config_id")
    usage_date      = _Column("usage_date")
    bytes_used      = _Column("bytes_used")
    upload_count    = _Column("upload_count")
    failed_count    = _Column("failed_count")


class UploadTask(_ModelBase):
    """`upload_tasks` 表 — 单次上传任务（DevRT 仅占位，dashboard-stats 不直接用）。"""

    id                = _Column("id")
    watch_rule_id     = _Column("watch_rule_id")
    drive_config_id   = _Column("drive_config_id")
    upload_target_id  = _Column("upload_target_id")
    local_path        = _Column("local_path")
    remote_path       = _Column("remote_path")
    status            = _Column("status")
    file_size         = _Column("file_size")
    file_mtime        = _Column("file_mtime")
    quota_reserved    = _Column("quota_reserved")
    error_message     = _Column("error_message")
    retry_count       = _Column("retry_count")
    origin_type       = _Column("origin_type")
    created_at        = _Column("created_at")
    completed_at      = _Column("completed_at")


class WatchRule(_ModelBase):
    id = _Column("id")
    name = _Column("name")
    local_path = _Column("local_path")
    is_enabled = _Column("is_enabled")
    post_action = _Column("post_action")


class UploadTarget(_ModelBase):
    id = _Column("id")
    watch_rule_id = _Column("watch_rule_id")
    is_enabled = _Column("is_enabled")


class _Query:
    """极简链式查询。仅支持 filter / order_by / all / first / count。"""

    def __init__(self, rows: List[Any]):
        self._rows = list(rows)
        self._preds: List[_Predicate] = []
        self._order: Optional[str] = None
        self._limit = None

    def filter(self, *preds: _Predicate) -> "_Query":
        for p in preds:
            if not isinstance(p, _Predicate):
                raise TypeError(
                    f"MockDb filter() got non-predicate {p!r}; only `Column == val` style is supported"
                )
            self._preds.append(p)
        return self

    def order_by(self, expr: _ColumnExpr) -> "_Query":
        if not isinstance(expr, _ColumnExpr):
            raise TypeError(f"order_by expects a column expression, got {expr!r}")
        self._order = expr.name
        return self

    def limit(self, count: int) -> "_Query":
        self._limit = count
        return self

    def _materialize(self) -> List[Any]:
        out = [r for r in self._rows if all(p(r) for p in self._preds)]
        if self._order:
            out.sort(key=lambda r: getattr(r, self._order))
        return out[:self._limit] if self._limit is not None else out

    def all(self) -> List[Any]:
        return self._materialize()

    def first(self) -> Optional[Any]:
        rows = self._materialize()
        return rows[0] if rows else None

    def count(self) -> int:
        return len(self._materialize())


# 表级白名单 — 与生产 DbProxy 行为对齐
_ALLOWED_MODELS = {QuotaUsage, UploadTask, WatchRule, UploadTarget}


class MockDb:
    """
    内存替身 DbProxy。

    构造时接受 `{ModelClass: [rows]}` 映射；query(Model) 返回带过滤/排序的 _Query。
    add / commit / rollback / close 为 no-op，足够 dashboard 类只读插件。
    """

    def __init__(self, store: Dict[type, List[Any]], can_read: bool, can_write: bool):
        self._store = store
        self._can_read = can_read
        self._can_write = can_write

    def query(self, model: type) -> _Query:
        if not self._can_read:
            raise PermissionError("Plugin does not have 'db.read' permission")
        if model not in _ALLOWED_MODELS:
            raise PermissionError(
                f"DbProxy table whitelist: {model!r} is not in the allowed model list"
            )
        return _Query(self._store.get(model, []))

    def add(self, instance: Any) -> None:
        if not self._can_write:
            raise PermissionError("Plugin does not have 'db.write' permission")
        model = type(instance)
        if model not in _ALLOWED_MODELS:
            raise PermissionError(f"DbProxy table whitelist: {model!r} is not allowed")
        self._store.setdefault(model, []).append(instance)

    def delete(self, instance: Any) -> None:
        if not self._can_write:
            raise PermissionError("Plugin does not have 'db.write' permission")
        rows = self._store.get(type(instance), [])
        if instance in rows:
            rows.remove(instance)

    def commit(self) -> None: pass
    def rollback(self) -> None: pass
    def close(self) -> None: pass


# ── 静默钩子分发器 ──


class _SilentHookDispatcher:
    """接受 hook 注册，但不触发任何回调。DevRT 专用。"""

    def register(self, hook_name: str, callback: Any, plugin_id: str = None):
        pass

    def unregister_plugin(self, plugin_id: str):
        pass


# ── 事件总线（DevRT 版，语义对齐宿主 app/plugin/events.py） ──
#
# 信封 {name, ts, seq, dropped, data}；每个插件一个有界队列 + 消费协程；async handler 在事件循环上
# await，普通函数放进该插件独占的单线程执行器；单条超时 HANDLER_TIMEOUT 秒；data 每次深拷贝。
# DevRT 里没有真实的上传 / 同步，事件由 publish() / emit() 手动发出（server.py 的
# POST /devrt/events/{name}，或测试里直接调）。

EVENT_PERMISSIONS: Dict[str, List[List[str]]] = {
    "after_upload": [["drive.upload"], ["task.read"]],
    "after_transfer": [["drive.upload"], ["task.read"]],
    "after_folder_transfer": [["drive.upload"], ["task.read"]],
    "after_sync": [["drive.sync"], ["task.read"]],
    "on_error": [[]],
    "on_startup": [[]],
    "on_shutdown": [[]],
    "plugin_event": [["plugin.read"]],
}

# context.events.emit 的限制，同宿主：最多连发 EMIT_BURST 条，之后每 EMIT_REFILL_SECONDS 秒补 1 条
EMIT_BURST = 10
EMIT_REFILL_SECONDS = 10.0
EMIT_KIND = re.compile(r"[a-zA-Z0-9_.-]{1,64}")
EMIT_LEVELS = ("info", "warning", "error")
EMIT_SUMMARY_LIMIT = 300
EMIT_DATA_LIMIT = 8 * 1024


# 与宿主一致：每个插件最多容忍这么多个卡住未返回的同步 handler 线程，再多就跳过并记日志
MAX_STUCK_THREADS = 2


class _Skipped(Exception):
    pass


class _DevChannel:
    def __init__(self, bus: "DevEventBus", plugin_id: str):
        self.bus = bus
        self.plugin_id = plugin_id
        self.handlers: Dict[str, List[Callable]] = {}
        self.queue: asyncio.Queue = asyncio.Queue(maxsize=bus.queue_size)
        self.dropped = 0
        self.consumer: Optional[asyncio.Task] = None
        self.closed = False

    def wants(self, name: str) -> bool:
        return bool(self.handlers.get(name))

    def offer(self, event: dict) -> None:
        if self.closed:
            return
        if self.queue.full():
            try:
                self.queue.get_nowait()
                self.queue.task_done()
            except asyncio.QueueEmpty:
                pass
            self.dropped += 1
        self.queue.put_nowait(event)
        if self.consumer is None or self.consumer.done():
            self.consumer = asyncio.get_running_loop().create_task(
                self._consume(), context=contextvars.Context()
            )

    async def _consume(self) -> None:
        while not self.closed:
            event = await self.queue.get()
            try:
                for handler in list(self.handlers.get(event["name"], [])):
                    await self._call(handler, event)
            finally:
                self.queue.task_done()

    async def _call(self, handler: Callable, event: dict) -> None:
        timeout = self.bus.handler_timeout
        payload = dict(event, dropped=self.dropped, data=copy.deepcopy(event["data"]))
        try:
            if inspect.iscoroutinefunction(handler):
                await asyncio.wait_for(handler(payload), timeout)
                return

            async def run_sync() -> None:
                # 普通函数可能返回协程：线程里执行 + 等协程，两段共用同一个截止时间
                result = await self._run_in_thread(handler, payload, event["name"])
                if inspect.isawaitable(result):
                    await result

            await asyncio.wait_for(run_sync(), timeout)
        except _Skipped:
            pass
        except asyncio.TimeoutError:
            _log.warning("[DevRT] 插件 %s 处理事件 %s 超时", self.plugin_id, event["name"])
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            _log.warning("[DevRT] 插件 %s 处理事件 %s 出错: %r", self.plugin_id, event["name"], exc)

    async def _run_in_thread(self, handler: Callable, payload: dict, name: str) -> Any:
        """同宿主：临时起一个守护线程跑普通函数 handler（不拖住进程退出）；超时的线程只能放着让它
        自己结束，卡住的线程到 MAX_STUCK_THREADS 个就跳过新事件。"""
        bus = self.bus
        if not bus._acquire_thread(self.plugin_id):
            _log.warning("[DevRT] 插件 %s 已有 %d 个同步 handler 卡住未返回，跳过事件 %s",
                         self.plugin_id, MAX_STUCK_THREADS, name)
            raise _Skipped()
        loop = asyncio.get_running_loop()
        future = loop.create_future()

        def deliver(result: Any, error: Optional[BaseException]) -> None:
            if future.done():
                return
            if error is not None:
                future.set_exception(error)
            else:
                future.set_result(result)

        def run() -> None:
            result, error = None, None
            try:
                result = handler(payload)
            except Exception as exc:
                error = exc
            except BaseException as exc:
                error = RuntimeError(f"handler raised {exc!r}")
            finally:
                bus._release_thread(self.plugin_id)
            try:
                loop.call_soon_threadsafe(deliver, result, error)
            except RuntimeError:
                pass  # 事件循环已关闭

        thread = threading.Thread(target=run, name=f"devrt-events-{self.plugin_id}", daemon=True)
        try:
            thread.start()
        except Exception:
            bus._release_thread(self.plugin_id)  # 线程没起来（如系统线程数到顶）：这条事件跳过，名额归还
            raise
        return await future

    def close(self) -> None:
        self.closed = True
        self.handlers.clear()
        if self.consumer is not None and not self.consumer.done():
            self.consumer.cancel()
        self.consumer = None


class DevEventBus:
    """DevRT 的进程级事件总线（一个 DevRT 进程通常只有一个插件）。"""

    def __init__(self, queue_size: int = 1000, handler_timeout: float = 30.0):
        self.queue_size = queue_size
        self.handler_timeout = handler_timeout
        self._channels: Dict[str, _DevChannel] = {}
        self._loop: Optional[asyncio.AbstractEventLoop] = None
        self._seq = itertools.count(1)
        self._live_threads: Dict[str, int] = {}
        self._threads_lock = threading.Lock()
        self._emit_buckets: Dict[str, tuple] = {}  # plugin_id → (剩余条数, 上次计算的时间)

    def _acquire_thread(self, plugin_id: str) -> bool:
        with self._threads_lock:
            live = self._live_threads.get(plugin_id, 0)
            if live >= MAX_STUCK_THREADS:
                return False
            self._live_threads[plugin_id] = live + 1
            return True

    def _release_thread(self, plugin_id: str) -> None:
        with self._threads_lock:
            live = self._live_threads.get(plugin_id, 0) - 1
            if live > 0:
                self._live_threads[plugin_id] = live
            else:
                self._live_threads.pop(plugin_id, None)

    def bind_loop(self, loop: asyncio.AbstractEventLoop) -> None:
        """同宿主：启动时绑定主事件循环（DevRT server 在 on_load 之前调用）；之后从工作线程 / 临时循环订阅都行。"""
        self._loop = loop

    def live_sync_threads(self, plugin_id: str) -> int:
        """该插件还活着（多半是卡住）的同步 handler 线程数。"""
        with self._threads_lock:
            return self._live_threads.get(plugin_id, 0)

    def subscribe(self, plugin_id: str, permissions: List[str], event_name: str,
                  handler: Callable) -> Callable[[], None]:
        if not callable(handler):
            raise TypeError("handler must be callable")
        groups = EVENT_PERMISSIONS.get(event_name)
        if groups is None:
            raise ValueError(
                f"Unsupported event '{event_name}'. Supported: {', '.join(sorted(EVENT_PERMISSIONS))}"
            )
        declared = set(permissions or [])
        if not any(set(group) <= declared for group in groups):
            options = " or ".join("+".join(g) for g in groups)
            raise PermissionError(f"Subscribing to '{event_name}' requires permission: {options}")
        # 同宿主：只绑定一次主事件循环（没绑定或原循环已关闭时）。之后从别的线程 / 临时循环订阅只登记
        # handler，不改绑定——否则临时循环一关，所有事件都会被丢掉
        if self._loop is None or self._loop.is_closed():
            try:
                self._loop = asyncio.get_running_loop()
            except RuntimeError:
                raise RuntimeError(
                    "events.subscribe must first be called in the event loop (e.g. in on_load)"
                ) from None
        channel = self._channels.get(plugin_id)
        if channel is None:
            channel = self._channels[plugin_id] = _DevChannel(self, plugin_id)
        channel.handlers.setdefault(event_name, []).append(handler)

        def unsubscribe() -> None:
            handlers = channel.handlers.get(event_name) or []
            if handler in handlers:
                handlers.remove(handler)

        return unsubscribe

    def remove_plugin(self, plugin_id: str) -> None:
        channel = self._channels.pop(plugin_id, None)
        if channel is not None:
            channel.close()

    def has_subscribers(self, event_name: str) -> bool:
        return any(c.wants(event_name) for c in self._channels.values())

    def publish(self, event_name: str, data: Optional[Dict[str, Any]] = None) -> None:
        """发布事件（不等待处理）。可在任意线程调用；永不抛异常。"""
        try:
            if not self.has_subscribers(event_name):
                return
            event = {"name": event_name, "ts": datetime.now(timezone.utc).isoformat(),
                     "data": copy.deepcopy(dict(data or {}))}
            loop = self._loop
            if loop is None or loop.is_closed():
                return
            try:
                running = asyncio.get_running_loop()
            except RuntimeError:
                running = None
            if running is loop:
                self._deliver(event)
            else:
                loop.call_soon_threadsafe(self._deliver, event)
        except Exception as exc:
            _log.warning("[DevRT] 发布 %s 失败: %s", event_name, exc)

    def allow_emit(self, plugin_id: str) -> bool:
        """插件上报事件的频率上限，超出返回 False。"""
        now = time.monotonic()
        with self._threads_lock:
            tokens, updated = self._emit_buckets.get(plugin_id, (float(EMIT_BURST), now))
            tokens = min(EMIT_BURST, tokens + (now - updated) / EMIT_REFILL_SECONDS)
            allowed = tokens >= 1
            self._emit_buckets[plugin_id] = (tokens - 1 if allowed else tokens, now)
        if not allowed:
            _log.warning("[DevRT] 插件 %s 的 events.emit 太频繁，已丢弃 1 条", plugin_id)
        return allowed

    def _deliver(self, event: dict) -> None:
        event["seq"] = next(self._seq)
        # 同宿主：插件上报的事件不发回给它自己
        sender = event["data"].get("plugin_id") if event["name"] == "plugin_event" else None
        for channel in list(self._channels.values()):
            if channel.plugin_id != sender and channel.wants(event["name"]):
                channel.offer(event)

    async def emit(self, event_name: str, data: Optional[Dict[str, Any]] = None) -> None:
        """测试用：发布并等到已订阅插件把队列里的事件处理完。"""
        self.publish(event_name, data)
        await asyncio.sleep(0)
        await self.drain()

    async def drain(self, timeout: float = 5.0) -> None:
        joins = [c.queue.join() for c in self._channels.values() if c.consumer is not None]
        if joins:
            try:
                await asyncio.wait_for(asyncio.gather(*joins), timeout)
            except asyncio.TimeoutError:
                _log.warning("[DevRT] 等待插件处理事件超时")


def _one_line(text: str, limit: int) -> str:
    return "".join(ch for ch in " ".join(text.split()) if ch.isprintable())[:limit].strip()


class PluginEvents:
    """context.events：绑定到单个插件的订阅和上报入口（与宿主同名同签名）。"""

    def __init__(self, bus: DevEventBus, plugin_id: str, permissions: List[str],
                 is_revoked: Callable[[], bool], plugin_name: str = ""):
        self._bus = bus
        self._plugin_id = plugin_id
        self._plugin_name = _one_line(plugin_name, 100) or plugin_id
        self._permissions = list(permissions or [])
        self._is_revoked = is_revoked

    @property
    def supported_events(self) -> List[str]:
        return sorted(EVENT_PERMISSIONS)

    def subscribe(self, event_name: str, handler: Callable) -> Callable[[], None]:
        """订阅事件，返回退订函数。handler(event) 可以是 async 函数或普通函数。"""
        if self._is_revoked():
            raise PermissionError("Plugin context has been revoked (plugin disabled or uninstalled)")
        return self._bus.subscribe(self._plugin_id, self._permissions, event_name, handler)

    def emit(self, kind: str, summary: str, *, data: Optional[dict] = None, wake: Optional[bool] = None,
             level: str = "info") -> bool:
        """上报一条自己的事件，发给订阅了 "plugin_event" 的其他插件。参数和返回值同宿主：超过频率上限返回 False，
        参数不对抛 ValueError。DevRT 里通常没有别的插件，想看效果可以在测试里给同一个 event_bus 再建一个 context 订阅。"""
        if self._is_revoked():
            raise PermissionError("Plugin context has been revoked (plugin disabled or uninstalled)")
        if not isinstance(kind, str) or not EMIT_KIND.fullmatch(kind):
            raise ValueError("kind 只能用字母、数字和 _ . -，1 到 64 个字符")
        summary = _one_line(summary, EMIT_SUMMARY_LIMIT) if isinstance(summary, str) else ""
        if not summary:
            raise ValueError("summary 必须是非空字符串")
        if level not in EMIT_LEVELS:
            raise ValueError(f"level 只能是 {' / '.join(EMIT_LEVELS)}")
        if wake is not None and not isinstance(wake, bool):
            raise ValueError("wake 只能是 True、False 或 None")
        if data is not None:
            if not isinstance(data, dict):
                raise ValueError("data 必须是 dict")
            try:
                text = json.dumps(json_safe(data), ensure_ascii=False, allow_nan=False)
                size = len(text.encode("utf-8"))
            except (TypeError, ValueError, RecursionError) as exc:
                raise ValueError(f"data 不能转成 JSON：{exc}") from None
            if size > EMIT_DATA_LIMIT:
                raise ValueError(f"data 超过 {EMIT_DATA_LIMIT // 1024} KiB 上限")
            data = json.loads(text)
        if not self._bus.allow_emit(self._plugin_id):
            return False
        self._bus.publish("plugin_event", {
            "plugin_id": self._plugin_id, "plugin_name": self._plugin_name, "kind": kind, "summary": summary,
            "level": level, "wake": level != "info" if wake is None else wake, "data": data,
        })
        return True


# ── 插件上下文（DevRT 版） ──


class PluginContext:
    """
    DevRT 版 PluginContext（对齐宿主 api_version 3）。

    与生产版行为一致的能力：
        - get_fs()          → 真实 FileProxy 沙箱
        - register_router() → 真实 FastAPI 路由挂载（DevRT 没有登录层，public 不起作用）
        - get_drive()       → DriveProxy(MockDrive)，按 manifest 权限暴露方法
        - events            → DevEventBus（事件靠 publish / emit 手动发）
        - revoke()          → 之后能力方法一律 PermissionError、事件全部退订
        - 监控 / 控制 / 跨插件类 async 方法 → devrt/mock_host.py 的内存示例数据
    不可用的能力：
        - register_job()    → 静默忽略
    """

    api_version: int = HOST_API_VERSION
    capabilities = HOST_CAPABILITIES

    def __init__(
        self,
        plugin_id: str,
        permissions: List[str],
        app: Any,
        data_dir: str,
        logger: Any,
        mock_drive: Any,
        drives: Optional[List[Dict[str, Any]]] = None,
        db_store: Optional[Dict[type, List[Any]]] = None,
        host: Any = None,
        event_bus: Optional[DevEventBus] = None,
        mock_drives: Optional[Dict[int, Any]] = None,
        plugin_name: str = "",
    ):
        self.plugin_id = plugin_id
        self._plugin_name = plugin_name
        self.permissions = permissions
        self.logger = logger
        self.hooks = _SilentHookDispatcher()
        self._app = app
        self._data_dir = data_dir
        self._mock_drive = mock_drive
        self._mock_drives: Dict[int, Any] = {int(k): v for k, v in (mock_drives or {}).items()}
        self._drives = drives or []
        self._db_store = db_store or {}
        self._registered_routers: list = []
        self._registered_jobs: list = []
        self._revoked = False
        self._events: Optional[PluginEvents] = None
        self.event_bus = event_bus or DevEventBus()
        if host is None:
            from devrt.mock_host import MockHost

            host = MockHost(self._drives, self.drive_fs)
        self.host = host
        if getattr(host, "event_publisher", None) is None:
            host.event_publisher = self.event_bus.publish

    # ── 吊销与权限 ──

    @property
    def revoked(self) -> bool:
        return self._revoked

    def revoke(self) -> None:
        """模拟插件禁用 / 卸载：之后能力方法一律 PermissionError，事件订阅全部退订。"""
        self._revoked = True
        self.event_bus.remove_plugin(self.plugin_id)

    def _ensure_active(self) -> None:
        if self._revoked:
            raise PermissionError("Plugin context has been revoked (plugin disabled or uninstalled)")

    def _require(self, permission: str) -> None:
        self._ensure_active()
        if permission not in self.permissions:
            raise PermissionError(f"Plugin does not have '{permission}' permission")

    @property
    def events(self) -> PluginEvents:
        if self._events is None:
            self._events = PluginEvents(self.event_bus, self.plugin_id, self.permissions, lambda: self._revoked,
                                        plugin_name=self._plugin_name)
        return self._events

    # ── 基础能力 ──

    def get_fs(self) -> FileProxy:
        """获取权限受限的文件系统代理。"""
        self._ensure_active()
        can_read = "fs.read" in self.permissions
        can_write = "fs.write" in self.permissions
        if not can_read and not can_write:
            raise PermissionError("Plugin does not have 'fs.read' or 'fs.write' permission")
        data_dir = Path(self._data_dir) / self.plugin_id
        return FileProxy(data_dir, can_read, can_write)

    def register_router(self, router: Any, prefix: str = "", tags: Optional[List[str]] = None,
                        *, public: bool = False) -> None:
        """动态注册 API 路由。

        真实宿主默认要求登录（public=True 才免登录）；DevRT 没有鉴权层，不区分 public。
        有 plugin.call 权限的其他插件可以调用这里的非 public 接口；路由上写
        openapi_extra={"plugin_api": False} 的除外。
        """
        self._ensure_active()
        safe_prefix = f"/api/plugins/{self.plugin_id}{prefix}"
        final_tags = tags or [self.plugin_id]
        self._app.include_router(router, prefix=safe_prefix, tags=final_tags)
        self._registered_routers.append(safe_prefix)
        if self.logger:
            self.logger.info(f"[DevRT] Mounted routes: {safe_prefix}{' (public)' if public else ''}")

    def drive_fs(self, drive_config_id: int) -> Any:
        """该网盘的内存文件系统（DevRT 用）。每个网盘各一份、互不影响：第一个网盘用构造时传入的
        mock_drive，其余网盘第一次用到时各建一份默认示例；mock_drives={id: MockDrive(...)} 可逐个指定。
        没有网盘列表时所有 ID 都用 mock_drive。"""
        drive_id = int(drive_config_id)
        fs = self._mock_drives.get(drive_id)
        if fs is None:
            first = int(self._drives[0]["id"]) if self._drives else None
            if first is None or drive_id == first:
                fs = self._mock_drive
            else:
                from devrt.mock_drive import MockDrive

                fs = MockDrive()
            self._mock_drives[drive_id] = fs
        return fs

    async def get_drive(self, drive_config_id: int) -> DriveProxy:
        """返回该网盘的 DriveProxy(MockDrive)（每个网盘一份独立的文件，见 drive_fs）；不存在的网盘 ID 抛 ValueError。"""
        self._ensure_active()
        if self._drives and int(drive_config_id) not in {int(d["id"]) for d in self._drives}:
            raise ValueError(f"DriveConfig#{drive_config_id} not found")
        return DriveProxy(self.drive_fs(drive_config_id), self.permissions, lambda: self._revoked)

    def list_drives(self) -> List[Dict[str, Any]]:
        """枚举网盘配置（脱敏摘要）。需 `drive.config.list` 权限。"""
        self._require("drive.config.list")
        return [dict(d) for d in self._drives]

    def get_db(self) -> Any:
        """返回 MockDb（白名单表 + 极简查询）。需 `db.read` 或 `db.write` 权限。"""
        self._ensure_active()
        can_read = "db.read" in self.permissions
        can_write = "db.write" in self.permissions
        if not can_read and not can_write:
            raise PermissionError("Plugin does not have 'db.read' or 'db.write' permission")
        return MockDb(self._db_store, can_read, can_write)

    def register_job(self, *args, **kwargs) -> None:
        """静默忽略定时任务注册。"""
        self._ensure_active()

    def unregister_jobs(self) -> None:
        pass

    # ── drive.status.read ──

    async def get_drives_health(self, probe: bool = False) -> dict:
        self._require("drive.status.read")
        return self.host.drives_health()

    async def get_daily_quota_usage(self) -> dict:
        self._require("drive.status.read")
        return self.host.daily_quota()

    async def list_balance_rules(self) -> List[dict]:
        self._require("drive.status.read")
        return copy.deepcopy(self.host.balance_rules)

    # ── log.read ──

    async def query_logs(
        self,
        level: Union[str, List[str], None] = None,
        module: Optional[str] = None,
        keyword: Optional[str] = None,
        start_time: Optional[str] = None,
        end_time: Optional[str] = None,
        limit: int = 100,
        cursor: Optional[str] = None,
    ) -> dict:
        self._require("log.read")
        return self.host.query_logs(level=level, module=module, keyword=keyword, start_time=start_time,
                                    end_time=end_time, limit=limit, cursor=cursor)

    async def list_log_modules(self) -> List[str]:
        self._require("log.read")
        return self.host.log_modules()

    # ── task.read ──

    async def get_active_progress(self) -> List[dict]:
        self._require("task.read")
        return self.host.active_progress()

    async def list_activity(self, type: Optional[str] = None, status: Optional[str] = None, keyword: str = "",
                            limit: int = 50, cursor: Optional[str] = None) -> dict:
        self._require("task.read")
        keyword = (keyword or "").strip()
        if len(keyword) > 200:
            raise ValueError("keyword 不能超过 200 个字符")
        return self.host.list_activity(type=type, status=status, keyword=keyword, limit=limit, cursor=cursor)

    async def list_batch_items(self, batch_id: Union[int, str], status: Optional[str] = None, keyword: str = "",
                               offset: int = 0, limit: int = 50) -> dict:
        self._require("task.read")
        return self.host.list_batch_items(parse_batch_id(batch_id), status=status, keyword=(keyword or "").strip(),
                                          offset=max(0, int(offset)), limit=limit)

    # ── task.cancel / task.retry ──

    async def cancel_task(self, item_id: str) -> dict:
        self._require("task.cancel")
        return {"id": str(item_id), "status": self.host.cancel(str(item_id))}

    async def retry_task(self, item_id: str) -> dict:
        self._require("task.retry")
        self.host.retry(str(item_id))
        return {"id": str(item_id), "status": "quota_pending"}

    async def retry_batch_failed(self, batch_id: Union[int, str]) -> dict:
        self._require("task.retry")
        return self.host.retry_batch(parse_batch_id(batch_id))

    # ── transfer.create ──

    async def create_transfer(self, source_drive_id: int, target_drive_id: int, source_path: str,
                              target_path: str = "/", prefer_server_side_copy: bool = False) -> dict:
        self._require("transfer.create")
        return await self.host.create_transfer(source_drive_id, target_drive_id, source_path, target_path,
                                               label=f"插件:{self.plugin_id}")

    # ── sync.run ──

    async def list_sync_rules(self) -> List[dict]:
        self._require("sync.run")
        return copy.deepcopy(self.host.sync_rules)

    async def trigger_sync(self, rule_id: int, allow_disabled: bool = False) -> dict:
        self._require("sync.run")
        return self.host.trigger_sync(int(rule_id), bool(allow_disabled))

    # ── watcher.toggle ──

    async def get_watcher_status(self) -> dict:
        self._require("watcher.toggle")
        return self.host.watcher_status()

    async def list_watch_rules(self) -> List[dict]:
        self._require("watcher.toggle")
        return self.host.watch_rules_view()

    async def set_watch_rule_enabled(self, rule_id: int, enabled: bool) -> dict:
        self._require("watcher.toggle")
        return self.host.set_watch(int(rule_id), bool(enabled))

    # ── scheduler.control ──

    async def list_jobs(self) -> List[dict]:
        self._require("scheduler.control")
        return self.host.jobs_view()

    async def pause_job(self, job_id: str) -> dict:
        self._require("scheduler.control")
        return self.host.control_job(str(job_id), "pause")

    async def resume_job(self, job_id: str) -> dict:
        self._require("scheduler.control")
        return self.host.control_job(str(job_id), "resume")

    async def trigger_job(self, job_id: str) -> dict:
        self._require("scheduler.control")
        return self.host.control_job(str(job_id), "trigger")

    # ── plugin.read / plugin.call / plugin.manage ──

    async def list_plugins(self) -> List[dict]:
        self._require("plugin.read")
        return self.host.plugins_view(self.plugin_id, self._plugin_name)

    async def list_plugin_routes(self, plugin_id: str, *, path: Optional[str] = None) -> List[dict]:
        self._require("plugin.read")
        if str(plugin_id) == self.plugin_id:
            return []  # DevRT 不展开自己的接口；真实宿主会列出来
        return self.host.plugin_routes_view(str(plugin_id), path)

    async def call_plugin_api(self, plugin_id: str, method: str, path: str, *, query: Optional[Dict[str, Any]] = None,
                              body: Any = None, timeout: float = 30.0) -> dict:
        self._require("plugin.call")
        if str(plugin_id) == self.plugin_id:
            raise PermissionError("插件不能调用自己的接口")
        return self.host.call_plugin_api(str(plugin_id), str(method).upper(), path, query, body, timeout)

    async def set_plugin_enabled(self, plugin_id: str, enabled: bool) -> dict:
        self._require("plugin.manage")
        is_self = str(plugin_id) == self.plugin_id
        if is_self and not enabled:
            raise PermissionError("插件不能停用自己")
        run = _hook_run.get()
        if run is not None and run["active"]:
            raise RuntimeError("on_load / on_unload 执行期间不能启停插件，请等它结束后再操作")
        if is_self:
            return {"plugin_id": self.plugin_id, "is_enabled": True, "is_loaded": True, "changed": False}
        return self.host.set_plugin_enabled(str(plugin_id), bool(enabled))


# 正在执行的 on_load / on_unload；钩子里创建的后台任务会继承它，钩子结束后 active=False，不再受限
_hook_run: contextvars.ContextVar = contextvars.ContextVar("devrt_hook_run", default=None)


async def run_lifecycle_hook(hook: Callable, *args: Any) -> None:
    """执行 on_load / on_unload。同宿主：期间不能启停插件。"""
    run = {"active": True}
    _hook_run.set(run)
    try:
        await hook(*args)
    finally:
        run["active"] = False


# ── 插件接口 ──


class PluginInterface(ABC):
    """
    所有插件必须实现的接口。

    生命周期:
        1. __init__()        — 框架实例化
        2. on_load(context)  — 启用时调用，注册钩子
        3. on_unload()       — 禁用/卸载时调用，清理资源
    """

    @abstractmethod
    def get_meta(self) -> PluginMeta:
        """返回插件元信息。"""
        ...

    @abstractmethod
    async def on_load(self, context: PluginContext) -> None:
        """插件启用时调用。在此注册钩子、初始化资源。"""
        ...

    @abstractmethod
    async def on_unload(self) -> None:
        """插件禁用/卸载时调用。在此注销钩子、释放资源。"""
        ...
