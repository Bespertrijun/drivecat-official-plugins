"""事件：宿主事件总线（context.events）→ SQLite 环形表 → 长轮询 GET /v1/events。

- 订阅在主进程（宿主 EventBus），async handler 在主事件循环上执行：分类、脱敏、截断后放到线程里写库，
  写完唤醒挂起的长轮询（asyncio.Event 只在事件循环线程上操作）。
- 表用 AUTOINCREMENT 主键做游标：id 单调、重启后继续递增；只保留最近 MAX_ROWS 条。
- plugin_event 是其他插件用 context.events.emit 上报的事件，来源由宿主填写；每个插件每小时最多唤醒 Agent 几次，
  超出的照常记录、不唤醒。没有「查看插件」权限的密钥拿不到附加数据，也不会被唤醒。
- gap：游标之后有事件被环形表淘汰，或宿主队列溢出（信封 dropped 变大）。
- reset：游标比最新 id 还大（插件数据被清空 / 重装），从最旧开始返回。
"""

import asyncio
import json
import sqlite3
import threading
import time
from collections import deque
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable, Deque, Dict, Iterable, List, Optional, Tuple

from mcpbridge_common import dumps, fit_payload, redact

MAX_ROWS = 2000
MAX_EVENT_DATA_CHARS = 4000
AI_WINDOW_SECONDS = 1800
# 每个插件上报的事件，滚动 1 小时内最多唤醒 Agent 这么多次
PLUGIN_WAKES_PER_HOUR = 3

# 可订阅的事件与默认开关（默认记录 5 类低频关键事件；on_startup 只记录不唤醒）
EVENT_DEFAULTS = {
    "on_error": True,
    "after_sync": True,
    "after_folder_transfer": True,
    "on_startup": True,
    "plugin_event": True,
    "after_upload": False,
    "after_transfer": False,
    "on_shutdown": False,
}

EVENT_LABELS = {
    "on_error": "错误 / 失败",
    "after_sync": "同步一轮完成",
    "after_folder_transfer": "文件夹转存完成",
    "on_startup": "DriveCat 启动（只记录）",
    "plugin_event": "其他插件上报的事件",
    "after_upload": "单个文件上传完成（量大，只记录不唤醒）",
    "after_transfer": "单个文件转存完成（量大，只记录不唤醒）",
    "on_shutdown": "DriveCat 关闭（只记录）",
}


def _s(data: Dict[str, Any], key: str, default: str = "?") -> str:
    value = data.get(key)
    return default if value in (None, "") else str(value)


def classify(name: str, data: Dict[str, Any]) -> Tuple[str, bool, str]:
    """事件 → (kind, wake, summary)。"""
    data = data or {}
    if name == "on_error":
        source = _s(data, "source", "unknown")
        message = _s(data, "message", "")
        if source == "upload":
            summary = f"上传失败：{_s(data, 'filename')} → {_s(data, 'drive_name')}：{message}"
            wake = not data.get("batch_id")
        elif source == "transfer":
            summary = (f"转存失败：{_s(data, 'filename')}（{_s(data, 'source_drive_name')} → "
                       f"{_s(data, 'target_drive_name')}）：{message}")
            # 文件夹 / 同步批次里的单个文件：只记录，整批结束另有批次级事件
            wake = not data.get("batch_id")
        elif source == "folder_transfer":
            summary = f"文件夹转存「{_s(data, 'name')}」结束：{message}"
            wake = True
        elif source == "sync_run":
            summary = f"同步「{_s(data, 'name')}」本轮结束：{message}"
            wake = True
        elif source == "sync":
            summary = f"同步规则「{_s(data, 'rule_name', _s(data, 'sync_rule_id'))}」中止：{message}"
            wake = True
        elif source == "drive_auth":
            summary = f"网盘「{_s(data, 'drive_name')}」凭证失效：{message}"
            wake = True
        else:
            summary = f"错误（{source}）：{message}"
            wake = True
        return source, wake, summary
    if name == "after_sync":
        return name, True, (f"同步「{_s(data, 'name')}」完成：成功 {_s(data, 'success_count', '0')} 个"
                            + (f"，顺延 {data['deferred_count']} 个" if data.get("deferred_count") else ""))
    if name == "after_folder_transfer":
        return name, True, f"文件夹转存「{_s(data, 'name')}」完成：成功 {_s(data, 'success_count', '0')} 个"
    if name == "on_startup":
        return name, False, f"DriveCat 已启动（版本 {_s(data, 'version')}）"
    if name == "on_shutdown":
        return name, False, "DriveCat 正在关闭"
    if name == "plugin_event":
        plugin_id = _s(data, "plugin_id")
        return (f"plugin:{plugin_id}:{_s(data, 'kind')}", bool(data.get("wake", False)),
                f"[{_s(data, 'plugin_name', plugin_id)}] {_s(data, 'summary', '')}")
    if name == "after_upload":
        return name, False, f"上传完成：{_s(data, 'filename')} → {_s(data, 'drive_name')}"
    if name == "after_transfer":
        return name, False, f"转存完成：{_s(data, 'filename')}"
    return name, False, name


def events_for_key(key: Dict[str, Any], events: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
    """没有「查看插件」权限的密钥（含升级前建的）：其他插件上报的事件去掉附加数据，也不唤醒 Agent。"""
    if (key.get("tiers") or {}).get("plugin_read"):
        return events
    return [{**e, "data": {}, "wake": False} if e["name"] == "plugin_event" else e for e in events]


def wake_filter(key: Dict[str, Any]) -> str:
    """只查会唤醒这把密钥的事件时用的 SQL 条件，与 events_for_key 一致。必须在查询时过滤：查出来再去掉，
    LIMIT 会先被去掉的那些占满，真正的错误反而查不到。"""
    if (key.get("tiers") or {}).get("plugin_read"):
        return "wake = 1"
    return "wake = 1 AND name != 'plugin_event'"


class AiActions:
    """最近 30 分钟内由 AI（本插件工具）发起的操作，用来给事件打 ai_related 标记（不改宿主）。"""

    def __init__(self, clock: Callable[[], float] = time.monotonic):
        self._clock = clock
        self._items: List[Tuple[float, str, str, str]] = []  # (时间, 字段, 值, 说明)

    def _prune(self) -> None:
        now = self._clock()
        self._items = [i for i in self._items if now - i[0] <= AI_WINDOW_SECONDS][-500:]

    def record(self, note: str, **refs: Any) -> List[Tuple[float, str, str, str]]:
        """refs：sync_rule_id / batch_id / task_id / upload_task_id / plugin_id 等，与事件 data 里的字段同名。
        返回登记的条目，操作最后没有执行时交给 forget 撤回。"""
        self._prune()
        now = self._clock()
        added = [(now, field, _norm_ref(field, value), note) for field, value in refs.items() if value is not None]
        self._items += added
        return added

    def forget(self, added: List[Tuple[float, str, str, str]]) -> None:
        self._items = [i for i in self._items if not any(i is item for item in added)]

    def match(self, data: Dict[str, Any]) -> Optional[str]:
        self._prune()
        for _, field, value, note in reversed(self._items):
            if field in data and data.get(field) is not None and _norm_ref(field, data[field]) == value:
                return note
        return None


def _norm_ref(field: str, value: Any) -> str:
    text = str(value)
    for prefix in ("batch-", "transfer-", "upload-"):
        if text.startswith(prefix):
            return text[len(prefix):]
    return text


class EventStore:
    """SQLite 环形事件表。所有方法同步执行（调用方放进线程），内部一把锁。"""

    def __init__(self, path: Path, max_rows: int = MAX_ROWS):
        self._path = Path(path)
        self._max_rows = max_rows
        self._lock = threading.Lock()
        self._conn: Optional[sqlite3.Connection] = None
        self._closed = False

    def open(self) -> None:
        with self._lock:
            if self._conn is not None or self._closed:
                return
            conn = sqlite3.connect(str(self._path), check_same_thread=False, timeout=10)
            try:
                conn.execute("PRAGMA journal_mode=WAL")
            except sqlite3.DatabaseError:
                pass  # 网络文件系统等不支持 WAL 时退回默认日志模式
            conn.execute(
                "CREATE TABLE IF NOT EXISTS events ("
                " id INTEGER PRIMARY KEY AUTOINCREMENT, name TEXT NOT NULL, ts TEXT, kind TEXT,"
                " wake INTEGER NOT NULL DEFAULT 0, ai_note TEXT, summary TEXT, data TEXT,"
                " gap_before INTEGER NOT NULL DEFAULT 0)"
            )
            conn.commit()
            self._conn = conn

    def request_close(self) -> None:
        """非阻塞标记关闭，防止尚未进锁的 open() 再打开连接。"""
        self._closed = True

    def close(self) -> None:
        self._closed = True
        with self._lock:
            self._closed = True
            if self._conn is not None:
                try:
                    self._conn.close()
                finally:
                    self._conn = None

    @property
    def is_open(self) -> bool:
        return self._conn is not None

    def insert(self, row: Dict[str, Any]) -> int:
        with self._lock:
            if self._conn is None:
                raise RuntimeError("event store closed")
            cur = self._conn.execute(
                "INSERT INTO events (name, ts, kind, wake, ai_note, summary, data, gap_before)"
                " VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                (row["name"], row.get("ts"), row.get("kind"), int(bool(row.get("wake"))), row.get("ai_note"),
                 row.get("summary"), dumps(row.get("data") or {}), int(bool(row.get("gap_before")))),
            )
            new_id = int(cur.lastrowid)
            self._conn.execute("DELETE FROM events WHERE id <= ?", (new_id - self._max_rows,))
            self._conn.commit()
            return new_id

    def bounds(self) -> Tuple[int, int]:
        """(最旧 id, 最新 id)；表空时最新 id 取 sqlite_sequence（淘汰 / 删空后游标仍单调）。"""
        with self._lock:
            if self._conn is None:
                return 0, 0
            lo, hi = self._conn.execute("SELECT MIN(id), MAX(id) FROM events").fetchone()
            if hi is None:
                seq = self._conn.execute("SELECT seq FROM sqlite_sequence WHERE name='events'").fetchone()
                last = int(seq[0]) if seq else 0
                return last + 1, last
            return int(lo), int(hi)

    def _rows(self, sql: str, params: Iterable[Any]) -> List[Dict[str, Any]]:
        with self._lock:
            if self._conn is None:
                return []
            rows = self._conn.execute(sql, tuple(params)).fetchall()
        result = []
        for r in rows:
            try:
                data = json.loads(r[7]) if r[7] else {}
            except ValueError:
                data = {}
            result.append({
                "id": r[0], "name": r[1], "ts": r[2], "kind": r[3], "wake": bool(r[4]),
                "ai_related": bool(r[5]), "ai_note": r[5], "summary": r[6], "data": data,
                "gap_before": bool(r[8]),
            })
        return result

    _COLS = "id, name, ts, kind, wake, ai_note, summary, data, gap_before"

    # where：附加的 SQL 条件（代码里的常量，见 wake_filter）

    def after(self, after_id: int, limit: int, where: str = "1") -> List[Dict[str, Any]]:
        return self._rows(f"SELECT {self._COLS} FROM events WHERE id > ? AND {where} ORDER BY id LIMIT ?",
                          (after_id, limit))

    def latest(self, limit: int, where: str = "1") -> List[Dict[str, Any]]:
        rows = self._rows(f"SELECT {self._COLS} FROM events WHERE {where} ORDER BY id DESC LIMIT ?", (limit,))
        return list(reversed(rows))

    def by_ids(self, ids: List[int], where: str = "1") -> List[Dict[str, Any]]:
        ids = [int(i) for i in ids][:100]
        if not ids:
            return []
        marks = ",".join("?" for _ in ids)
        return self._rows(f"SELECT {self._COLS} FROM events WHERE id IN ({marks}) AND {where} ORDER BY id", ids)


class EventHub:
    """接收宿主事件、写库、唤醒长轮询；管理订阅开关。"""

    def __init__(self, store: EventStore, ai: AiActions, logger: Any = None,
                 clock: Callable[[], float] = time.monotonic):
        self.store = store
        self.ai = ai
        self.logger = logger
        self.closed = False
        self._clock = clock
        self._plugin_wakes: Dict[str, Deque[float]] = {}  # plugin_id → 最近 1 小时内唤醒的时间
        self._signal = asyncio.Event()
        self._last_dropped = 0
        self._lost_writes = False  # 有事件没写进库：下一条写成功的事件标 gap_before
        self._unsubscribers: Dict[str, Callable[[], None]] = {}
        self._events_api: Any = None
        self._unsupported: Tuple[str, ...] = ()

    # ── 订阅 ──

    def attach(self, events_api: Any, toggles: Dict[str, bool], unsupported: Iterable[str] = ()) -> List[str]:
        """绑定宿主的 context.events 并按开关订阅，返回订阅失败的说明。unsupported：当前宿主没有的事件，直接跳过。"""
        self._events_api = events_api
        self._unsupported = tuple(unsupported)
        return self.apply(toggles)

    def apply(self, toggles: Dict[str, bool]) -> List[str]:
        problems = []
        if self._events_api is None or self.closed:
            return problems
        for name in EVENT_DEFAULTS:
            if name in self._unsupported:
                continue
            want = bool(toggles.get(name, EVENT_DEFAULTS[name]))
            has = name in self._unsubscribers
            if want and not has:
                try:
                    self._unsubscribers[name] = self._events_api.subscribe(name, self.handle)
                except Exception as exc:
                    problems.append(f"{name}: {exc}")
            elif has and not want:
                unsubscribe = self._unsubscribers.pop(name)
                try:
                    unsubscribe()
                except Exception:
                    pass
        return problems

    @property
    def subscribed(self) -> List[str]:
        return sorted(self._unsubscribers)

    # ── 接收 ──

    def restore_wakes(self) -> None:
        """唤醒次数接着重启前的算：最近 1 小时内唤醒过的事件仍占名额。订阅之前调用（读库，放在线程里）。"""
        now, clock = datetime.now(timezone.utc), self._clock()
        for row in self.store.latest(MAX_ROWS, "wake = 1 AND name = 'plugin_event'"):
            try:
                age = (now - datetime.fromisoformat(row["ts"])).total_seconds()
            except (TypeError, ValueError):
                continue
            if 0 <= age < 3600:
                self._plugin_wakes.setdefault(str(row["data"].get("plugin_id")), deque()).append(clock - age)

    def _allow_plugin_wake(self, plugin_id: str) -> bool:
        now = self._clock()
        wakes = self._plugin_wakes.setdefault(plugin_id, deque())
        while wakes and now - wakes[0] >= 3600:
            wakes.popleft()
        if len(wakes) >= PLUGIN_WAKES_PER_HOUR:
            return False
        wakes.append(now)
        return True

    @staticmethod
    def _clean_data(name: str, data: Dict[str, Any]) -> Dict[str, Any]:
        """脱敏并裁剪到 MAX_EVENT_DATA_CHARS。plugin_event 只裁插件自己带的 data，来源、类型、级别始终完整。"""
        if name != "plugin_event":
            return fit_payload(redact(data), MAX_EVENT_DATA_CHARS)
        outer = redact({k: v for k, v in data.items() if k != "data"})
        room = MAX_EVENT_DATA_CHARS - len(dumps(outer)) - 20
        return {**outer, "data": fit_payload(redact(data.get("data")), room)}

    async def handle(self, event: Dict[str, Any]) -> None:
        """宿主 EventBus 的 async handler（主事件循环）。"""
        if self.closed:
            return
        name = str(event.get("name") or "")
        data = event.get("data") if isinstance(event.get("data"), dict) else {}
        dropped = event.get("dropped") or 0
        if not isinstance(dropped, int):
            dropped = self._last_dropped
        gap_before = dropped > self._last_dropped or self._lost_writes
        kind, wake, summary = classify(name, data)
        if name == "plugin_event" and wake:
            wake = self._allow_plugin_wake(str(data.get("plugin_id")))
        row = {
            "name": name,
            "ts": event.get("ts"),
            "kind": kind,
            "wake": wake,
            "ai_note": redact(self.ai.match(data)),
            "summary": redact(summary)[:500],
            "data": self._clean_data(name, data),
            "gap_before": gap_before,
        }
        try:
            await asyncio.to_thread(self.store.insert, row)
        except Exception as exc:
            # 宿主报的丢失数先不记为已知，连同这条一起由下一条写成功的事件标出来
            self._lost_writes = True
            if self.logger:
                self.logger.warning(f"[MCP桥接] 事件写入失败（{name}）：{exc}")
            return
        self._last_dropped = max(self._last_dropped, dropped)
        self._lost_writes = False
        self.notify()

    def notify(self) -> None:
        signal, self._signal = self._signal, asyncio.Event()
        signal.set()

    # ── 拉取 ──

    async def poll(self, after: Optional[int], wait: float, limit: int) -> Dict[str, Any]:
        """长轮询：after 之后没有事件时最多等 wait 秒。"""
        oldest, latest = await asyncio.to_thread(self.store.bounds)
        if after is None:
            return {"events": [], "next_after": latest, "gap": False, "reset": False,
                    "oldest_id": oldest, "latest_id": latest}
        reset = after > latest
        if reset:
            after = 0
        deadline = time.monotonic() + max(0.0, wait)
        while True:
            signal = self._signal  # 先取信号再查库：查完到等待之间来的事件也会唤醒
            rows = await asyncio.to_thread(self.store.after, after, limit)
            remaining = deadline - time.monotonic()
            if rows or remaining <= 0 or self.closed:
                break
            try:
                await asyncio.wait_for(signal.wait(), timeout=remaining)
            except asyncio.TimeoutError:
                pass
        oldest, latest = await asyncio.to_thread(self.store.bounds)
        # 空库里 oldest 为 1、latest 为 0，不会误报；after=0 而最老一条已不是 1 号同样算丢失
        gap = reset or (latest > 0 and oldest > after + 1) or any(r["gap_before"] for r in rows)
        events = [{k: v for k, v in r.items() if k != "gap_before"} for r in rows]
        return {
            "events": events,
            # 没查到事件就停在本次查询的位置（reset 时为 0）：查完到读 bounds 之间新写入的事件下次还能拉到
            "next_after": events[-1]["id"] if events else after,
            "gap": bool(gap),
            "reset": reset,
            "oldest_id": oldest,
            "latest_id": latest,
        }

    async def close(self) -> None:
        self.close_now()

    def close_now(self) -> None:
        """同 close，但不需要 await（on_load 失败 / 被取消时的清理用）。"""
        self.closed = True
        for unsubscribe in list(self._unsubscribers.values()):
            try:
                unsubscribe()
            except Exception:
                pass
        self._unsubscribers.clear()
        self.notify()
