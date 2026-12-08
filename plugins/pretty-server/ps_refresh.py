"""实时刷新: drive events → per-folder windows → partial library refresh on Plex / Emby / Jellyfin.

The host hook only records the event (capture, in the hook sandbox process). The 30-second tick turns new events
into windows: the first file for a (server, folder) opens a window that ends `delay` later, files arriving
meanwhile share it. At the end the folder is refreshed, and once more (补刷) after another delay, for files
the mount had not shown yet. Events and windows live in state.sqlite3, so pending refreshes survive restarts.
"""

import asyncio
import hashlib
import json
import posixpath
import sqlite3
import time
from pathlib import Path

import ps_paths
from ps_client import MediaError, make_client
from ps_config import config_path, server_identity
from ps_state import INBOX_TABLE, LEVELS

TASK_TYPE = "refresh"
RETRY_DELAYS = (30, 120, 600)
INBOX_BATCH = 1000
DUE_BATCH = 200
REQUEST_CAP = 120  # seconds for one server call: aiohttp's read timeout resets on every byte


# ── hook side (runs in the host's hook sandbox; must be quick and never raise to the caller) ──

def event_from_hook(hook_name, data):
    """(drive_id, folder, file name) of a finished upload / transfer, or None."""
    if not isinstance(data, dict):
        return None
    if hook_name == "after_upload":
        drive_id, remote = data.get("drive_config_id"), data.get("remote_path")
        if not isinstance(remote, str):
            return None
        folder, name = posixpath.dirname(remote), data.get("filename") or posixpath.basename(remote)
    elif hook_name == "after_transfer":
        drive_id, folder, name = data.get("target_drive_id"), data.get("target_path"), data.get("filename")
    else:
        return None
    if isinstance(drive_id, bool) or not isinstance(drive_id, int) or not isinstance(folder, str):
        return None
    try:
        folder = ps_paths.event_folder(folder)
    except ValueError:
        return None
    return drive_id, folder, str(name or "")


def _watched(directory, drive_id, folder):
    """Whether an enabled rule covers this folder; read straight from config.json (no models in the sandbox)."""
    try:
        rules = json.loads(config_path(directory).read_text(encoding="utf-8")).get("refresh_rules") or []
    except (OSError, ValueError, AttributeError):
        return False
    for rule in rules:
        if (isinstance(rule, dict) and rule.get("enabled") and rule.get("drive_id") == drive_id
                and isinstance(rule.get("drive_path"), str) and ps_paths.relative(rule["drive_path"], folder) is not None):
            return True
    return False


def capture(directory, hook_name, data, now=None):
    """Record one finished file for the tick to pick up. Returns whether it was recorded."""
    event = event_from_hook(hook_name, data)
    if event is None or not _watched(directory, event[0], event[1]):
        return False
    path = Path(directory) / "state.sqlite3"
    if not path.exists():  # created (with its permissions) by the plugin on load, never here
        return False
    db = sqlite3.connect(path, timeout=5)
    try:
        db.execute("PRAGMA busy_timeout=5000")
        with db:
            db.execute(INBOX_TABLE)
            db.execute("INSERT INTO refresh_inbox(received_at, drive_id, path, name) VALUES(?, ?, ?, ?)",
                       (now or time.time(), event[0], event[1], event[2][:300]))
    finally:
        db.close()
    return True


# ── matching ──

def rule_key(rule, server):
    """What a window's path was computed from: the rule's mapping and the server endpoint. A window whose key
    no longer matches is stale (the rule was edited or the server re-pointed) and is dropped, not sent."""
    raw = repr((rule.drive_id, rule.drive_path, rule.server_id, rule.server_path, server_identity(server)))
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()[:16]


def match(config, drive_id, folder):
    """{server_id: (rule, server folder)}: per server, the enabled rule with the longest drive path wins."""
    best = {}
    for rule in config.refresh_rules:
        if not rule.enabled or rule.drive_id != drive_id or config.server(rule.server_id) is None:
            continue
        rel = ps_paths.relative(rule.drive_path, folder)
        if rel is None:
            continue
        current = best.get(rule.server_id)
        if current is None or len(rule.drive_path) > len(current[0].drive_path):
            best[rule.server_id] = (rule, ps_paths.join(rule.server_path, rel))
    return best


def libraries_for(locations, path):
    """Libraries whose folders contain path; None when the folders are unknown (Emby without admin)."""
    if locations is None:
        return None
    return [lib for lib in locations if any(ps_paths.within(path, p) for p in lib["paths"])]


def retryable(exc):
    """Network errors, timeouts, 5xx and 429 are worth another try; 4xx (auth, not found) are not."""
    return exc.status is None or exc.status >= 500 or exc.status == 429


async def _bounded(awaitable):
    try:
        return await asyncio.wait_for(awaitable, REQUEST_CAP)
    except asyncio.TimeoutError:
        raise MediaError(f"请求超时（超过 {REQUEST_CAP} 秒）") from None


def _unexpected(exc):
    """A bug or an unrecognisable answer: fail the folder (no retry) instead of stalling the whole queue."""
    return MediaError(f"处理失败（{type(exc).__name__}），服务器返回的内容可能无法识别", 0)


async def send(client, server, path, locations):
    """Refresh one folder. Returns the libraries it went to ([] = outside every library, nothing sent)."""
    libraries = libraries_for(locations, path)
    if libraries == []:
        return []
    if server.type == "plex":
        for lib in libraries:
            await client.refresh_path(path, lib["id"])
    else:
        await client.refresh_path(path)
    return libraries


class Refresher:
    def __init__(self, runtime, clock=time.time):
        self.runtime = runtime
        self.clock = clock

    async def run(self):
        state = self.runtime.state
        await self._absorb()
        now = self.clock()
        windows = await asyncio.to_thread(state.due_windows, now, DUE_BATCH)
        groups = {}
        for window in windows:
            groups.setdefault(window["server_id"], []).append(window)
        for server_id, items in groups.items():
            try:
                await self._server(server_id, items)
            except Exception as exc:  # noqa: BLE001 - e.g. a locked database: the other servers still go
                server = self.runtime.config.server(server_id)
                self.runtime.log("error", f"实时刷新「{server.name if server else server_id}」异常：{type(exc).__name__}")
        await asyncio.to_thread(state.prune_windows, self.clock())

    async def _absorb(self):
        """Move new events into windows, in batches, consuming each event exactly once."""
        state = self.runtime.state
        while True:
            rows = await asyncio.to_thread(state.inbox, INBOX_BATCH)
            if not rows:
                return
            config = self.runtime.config
            entries = []
            for row in rows:
                for server_id, (rule, path) in match(config, row["drive_id"], row["path"]).items():
                    entries.append((server_id, rule.id, rule_key(rule, config.server(server_id)), path,
                                    rule.delay_minutes * 60, row["received_at"], row["name"]))
            await asyncio.to_thread(state.open_windows, entries, [r["id"] for r in rows], self.clock())
            if len(rows) < INBOX_BATCH:
                return

    async def _server(self, server_id, windows):
        state = self.runtime.state
        server = self.runtime.config.server(server_id)
        if server is None:
            await asyncio.to_thread(state.drop_windows, server_id=server_id)
            return
        logs = Logs(self.runtime, server)
        client = make_client(server)
        locations, loaded, blocked = None, False, None
        try:
            for window in windows:
                config = self.runtime.config  # re-read per folder: rules / servers may change mid-pass
                rule, current = config.refresh_rule(window["rule_id"]), config.server(server_id)
                if rule is None or not rule.enabled or current is None or window["rule_key"] != rule_key(rule, current):
                    await asyncio.to_thread(state.drop_windows, ids=[window["id"]])
                    logs.add("DEBUG", f"{window['path']}：规则已删除、停用或修改，不再刷新")
                    continue
                label = "补刷" if window["phase"] == "second" else "刷新"
                if blocked is not None:  # the server is unreachable: one timeout per run, not one per folder
                    await self._failed(window, blocked, logs, label)
                    continue
                if not loaded:
                    try:
                        locations, loaded = await _bounded(client.library_locations()), True
                    except Exception as exc:  # noqa: BLE001 - server-wide: every folder this run shares it
                        blocked = exc if isinstance(exc, MediaError) else _unexpected(exc)
                        await self._failed(window, blocked, logs, label)
                        continue
                try:
                    libraries = await _bounded(send(client, server, window["path"], locations))
                except Exception as exc:  # noqa: BLE001 - see _unexpected
                    error = exc if isinstance(exc, MediaError) else _unexpected(exc)
                    if retryable(error):
                        blocked = error
                    await self._failed(window, error, logs, label)
                    continue
                if libraries == []:
                    await asyncio.to_thread(state.drop_windows, ids=[window["id"]])
                    logs.add("WARNING", f"{window['path']} 不在任何媒体库的文件夹中，未刷新。请检查实时刷新规则的服务器路径")
                    continue
                await asyncio.to_thread(state.window_sent, window["id"], window["phase"], self.clock())
                where = "、".join(lib["name"] for lib in libraries or []) or "媒体库"
                files = f"（{window['files']} 个文件）" if window["phase"] == "first" else ""
                logs.add("INFO", f"已通知{where}{label} {window['path']}{files}")
        finally:
            await client.close()
            await logs.flush()

    async def _failed(self, window, exc, logs, label):
        attempts = window["attempts"] + 1
        now = self.clock()
        if retryable(exc) and attempts <= len(RETRY_DELAYS):
            wait = RETRY_DELAYS[attempts - 1]
            await asyncio.to_thread(self.runtime.state.window_failed, window["id"], attempts, "retry", now + wait,
                                    str(exc), now)
            logs.add("WARNING", f"{label} {window['path']} 失败：{exc}；{_seconds(wait)}后重试（第 {attempts} 次）")
            return
        await asyncio.to_thread(self.runtime.state.window_failed, window["id"], attempts, "failed", now, str(exc), now)
        logs.add("ERROR", f"{label} {window['path']} 失败：{exc}。可在「实时刷新」中重试", host=True)


def _seconds(value):
    return f"{value // 60} 分钟" if value >= 60 else f"{value} 秒"


class Logs:
    """Item logs for one server's refreshes (task type 实时刷新), filtered by the configured level."""

    def __init__(self, runtime, server):
        self.runtime = runtime
        self.server = server
        self.rows = []

    def add(self, level, message, host=False):
        if host:
            self.runtime.log(level.lower(), f"实时刷新「{self.server.name}」：{message}")
        if LEVELS[level] >= LEVELS.get(self.runtime.config.env.log_level, LEVELS["WARNING"]):
            self.rows.append((time.time(), level, self.server.id, self.server.name, f"server:{self.server.id}:refresh",
                              TASK_TYPE, message[:1000]))

    async def flush(self):
        rows, self.rows = self.rows, []
        if not rows:
            return
        try:
            await asyncio.to_thread(self.runtime.state.add_logs, rows)
        except Exception as exc:  # noqa: BLE001 - losing item logs must not stop refreshing
            self.runtime.log("warning", f"写入运行日志失败：{type(exc).__name__}")

