"""Plugin-owned SQLite state: task status, run summaries, item logs, sync watermarks, server health and the
实时刷新 queue (drive events → refresh windows).

All methods are blocking; callers run them through asyncio.to_thread with short-lived connections.
"""

import json
import os
import sqlite3
import time
from contextlib import contextmanager
from pathlib import Path

LEVELS = {"DEBUG": 10, "INFO": 20, "WARNING": 30, "ERROR": 40}
LOG_MAX_ROWS = 50_000
LOG_MAX_AGE = 7 * 86400
RUN_MAX_AGE = 30 * 86400
FAILED_WINDOW_MAX_AGE = 7 * 86400
DB_VERSION = 1
INBOX_TABLE = """CREATE TABLE IF NOT EXISTS refresh_inbox (
    id INTEGER PRIMARY KEY AUTOINCREMENT, received_at REAL NOT NULL, drive_id INTEGER NOT NULL,
    path TEXT NOT NULL, name TEXT NOT NULL DEFAULT '')"""


class State:
    def __init__(self, directory):
        self.directory = Path(directory)
        self.directory.mkdir(parents=True, exist_ok=True)
        os.chmod(self.directory, 0o700)
        self.path = self.directory / "state.sqlite3"
        # WAL (as the host's own database): readers never block the hook process recording an event.
        db = sqlite3.connect(self.path, timeout=5)
        try:
            db.execute("PRAGMA busy_timeout=5000")
            db.execute("PRAGMA journal_mode=WAL")
        finally:
            db.close()
        with self.connect(write=True) as db:
            version = db.execute("PRAGMA user_version").fetchone()[0]
            if version not in (0, DB_VERSION):
                raise RuntimeError("不支持的 PrettyServer 状态数据库版本")
            for statement in (
                """CREATE TABLE IF NOT EXISTS task_state (
                    task_key TEXT PRIMARY KEY, status TEXT NOT NULL, trigger TEXT NOT NULL DEFAULT '',
                    started_at REAL, finished_at REAL, duration_ms INTEGER, summary TEXT NOT NULL DEFAULT '',
                    error TEXT NOT NULL DEFAULT '')""",
                """CREATE TABLE IF NOT EXISTS task_runs (
                    id INTEGER PRIMARY KEY AUTOINCREMENT, task_key TEXT NOT NULL, task_type TEXT NOT NULL,
                    owner_id TEXT NOT NULL, owner_name TEXT NOT NULL, trigger TEXT NOT NULL, status TEXT NOT NULL,
                    started_at REAL NOT NULL, finished_at REAL, summary TEXT NOT NULL DEFAULT '',
                    counts TEXT NOT NULL DEFAULT '{}', error TEXT NOT NULL DEFAULT '')""",
                "CREATE INDEX IF NOT EXISTS runs_started ON task_runs(started_at)",
                "CREATE INDEX IF NOT EXISTS runs_key ON task_runs(task_key, started_at)",
                """CREATE TABLE IF NOT EXISTS run_logs (
                    id INTEGER PRIMARY KEY AUTOINCREMENT, created_at REAL NOT NULL, level TEXT NOT NULL,
                    level_no INTEGER NOT NULL, owner_id TEXT NOT NULL, owner_name TEXT NOT NULL,
                    task_key TEXT NOT NULL, task_type TEXT NOT NULL, message TEXT NOT NULL)""",
                "CREATE INDEX IF NOT EXISTS logs_created ON run_logs(created_at)",
                "CREATE INDEX IF NOT EXISTS logs_owner ON run_logs(owner_id, id)",
                "CREATE INDEX IF NOT EXISTS logs_type ON run_logs(task_type, id)",
                """CREATE TABLE IF NOT EXISTS sync_watermarks (
                    sync_id TEXT PRIMARY KEY, pair_key TEXT NOT NULL, data TEXT NOT NULL, updated_at REAL NOT NULL)""",
                """CREATE TABLE IF NOT EXISTS server_health (
                    server_id TEXT PRIMARY KEY, ok INTEGER NOT NULL, message TEXT NOT NULL, checked_at REAL NOT NULL)""",
                INBOX_TABLE,
                # One row per (server, folder) refresh window. phase: first → second (补刷) → deleted.
                # status: waiting / retry (both due at `due`) / failed (kept for a manual retry or cancel).
                # rule_key: the rule mapping + server endpoint the path was computed from (stale once they change).
                """CREATE TABLE IF NOT EXISTS refresh_windows (
                    id INTEGER PRIMARY KEY AUTOINCREMENT, server_id TEXT NOT NULL, rule_id TEXT NOT NULL,
                    rule_key TEXT NOT NULL,
                    path TEXT NOT NULL, delay INTEGER NOT NULL, files INTEGER NOT NULL, last_name TEXT NOT NULL,
                    first_at REAL NOT NULL, due REAL NOT NULL, phase TEXT NOT NULL, status TEXT NOT NULL,
                    attempts INTEGER NOT NULL DEFAULT 0, error TEXT NOT NULL DEFAULT '', updated_at REAL NOT NULL)""",
                "CREATE INDEX IF NOT EXISTS windows_due ON refresh_windows(status, due)",
                "CREATE INDEX IF NOT EXISTS windows_path ON refresh_windows(server_id, path)",
            ):
                db.execute(statement)
            db.execute(f"PRAGMA user_version={DB_VERSION}")
        os.chmod(self.path, 0o600)

    @contextmanager
    def connect(self, write=False):
        db = sqlite3.connect(self.path, timeout=5)
        db.row_factory = sqlite3.Row
        try:
            db.execute("PRAGMA busy_timeout=5000")
            if write:
                db.execute("BEGIN IMMEDIATE")
            with db:
                yield db
        finally:
            db.close()

    # ── task status ──

    def mark_interrupted(self, now=None):
        """Rows left as running by a crash/restart: memory is the only truth for running tasks (R10)."""
        now = now or time.time()
        with self.connect(write=True) as db:
            db.execute("UPDATE task_state SET status='interrupted', finished_at=?, error='插件重启或停用，任务被中断' "
                       "WHERE status='running'", (now,))
            db.execute("UPDATE task_runs SET status='interrupted', finished_at=?, error='插件重启或停用，任务被中断' "
                       "WHERE status='running'", (now,))

    def start_run(self, task_key, task_type, owner_id, owner_name, trigger, now=None):
        now = now or time.time()
        with self.connect(write=True) as db:
            db.execute(
                "INSERT INTO task_state(task_key, status, trigger, started_at, finished_at, duration_ms, summary, error) "
                "VALUES(?, 'running', ?, ?, NULL, NULL, '', '') ON CONFLICT(task_key) DO UPDATE SET status='running', "
                "trigger=excluded.trigger, started_at=excluded.started_at, finished_at=NULL, duration_ms=NULL, "
                "summary='', error=''", (task_key, trigger, now))
            cursor = db.execute(
                "INSERT INTO task_runs(task_key, task_type, owner_id, owner_name, trigger, status, started_at) "
                "VALUES(?, ?, ?, ?, ?, 'running', ?)", (task_key, task_type, owner_id, owner_name, trigger, now))
            return cursor.lastrowid

    def finish_run(self, run_id, task_key, status, summary, counts, error="", now=None):
        now = now or time.time()
        with self.connect(write=True) as db:
            row = db.execute("SELECT started_at FROM task_runs WHERE id=?", (run_id,)).fetchone()
            started = row["started_at"] if row else now
            duration = int(max(0, now - started) * 1000)
            db.execute("UPDATE task_runs SET status=?, finished_at=?, summary=?, counts=?, error=? WHERE id=?",
                       (status, now, summary, json.dumps(counts, ensure_ascii=False), error, run_id))
            db.execute("UPDATE task_state SET status=?, finished_at=?, duration_ms=?, summary=?, error=? "
                       "WHERE task_key=?", (status, now, duration, summary, error, task_key))
            db.execute("DELETE FROM task_runs WHERE started_at < ? AND status != 'running'", (now - RUN_MAX_AGE,))

    def record_idle(self, task_key, trigger, started, summary, now=None):
        """A scheduled check that found nothing to do: update the status line, keep the run history clean."""
        now = now or time.time()
        with self.connect(write=True) as db:
            db.execute(
                "INSERT INTO task_state(task_key, status, trigger, started_at, finished_at, duration_ms, summary, error) "
                "VALUES(?, 'success', ?, ?, ?, ?, ?, '') ON CONFLICT(task_key) DO UPDATE SET status='success', "
                "trigger=excluded.trigger, started_at=excluded.started_at, finished_at=excluded.finished_at, "
                "duration_ms=excluded.duration_ms, summary=excluded.summary, error=''",
                (task_key, trigger, started, now, int(max(0, now - started) * 1000), summary))

    def task_states(self):
        with self.connect() as db:
            return {row["task_key"]: dict(row) for row in db.execute("SELECT * FROM task_state")}

    def forget_tasks(self, prefix):
        with self.connect(write=True) as db:
            db.execute("DELETE FROM task_state WHERE task_key = ? OR task_key LIKE ?", (prefix, prefix + ":%"))

    def runs(self, owner_id=None, task_type=None, limit=50, offset=0):
        where, args = self._filters(owner_id=owner_id, task_type=task_type)
        with self.connect() as db:
            total = db.execute(f"SELECT COUNT(*) FROM task_runs {where}", args).fetchone()[0]
            rows = db.execute(f"SELECT * FROM task_runs {where} ORDER BY id DESC LIMIT ? OFFSET ?",
                              (*args, limit, offset)).fetchall()
        items = []
        for row in rows:
            item = dict(row)
            item["counts"] = json.loads(item["counts"] or "{}")
            items.append(item)
        return {"total": total, "items": items}

    # ── item logs (R9) ──

    def add_logs(self, rows, now=None):
        """rows: (created_at, level, owner_id, owner_name, task_key, task_type, message)."""
        if not rows:
            return
        now = now or time.time()
        with self.connect(write=True) as db:
            db.executemany(
                "INSERT INTO run_logs(created_at, level, level_no, owner_id, owner_name, task_key, task_type, message) "
                "VALUES(?, ?, ?, ?, ?, ?, ?, ?)",
                [(r[0], r[1], LEVELS.get(r[1], 20), *r[2:]) for r in rows])
            db.execute("DELETE FROM run_logs WHERE created_at < ?", (now - LOG_MAX_AGE,))
            newest = db.execute("SELECT MAX(id) FROM run_logs").fetchone()[0] or 0
            db.execute("DELETE FROM run_logs WHERE id <= ?", (newest - LOG_MAX_ROWS,))

    @staticmethod
    def _filters(owner_id=None, task_type=None, min_level=None):
        clauses, args = [], []
        if owner_id:
            clauses.append("owner_id=?")
            args.append(owner_id)
        if task_type:
            clauses.append("task_type=?")
            args.append(task_type)
        if min_level:
            clauses.append("level_no>=?")
            args.append(LEVELS.get(min_level, 0))
        return ("WHERE " + " AND ".join(clauses)) if clauses else "", args

    def logs(self, owner_id=None, task_type=None, level=None, limit=50, offset=0):
        where, args = self._filters(owner_id, task_type, level)
        with self.connect() as db:
            total = db.execute(f"SELECT COUNT(*) FROM run_logs {where}", args).fetchone()[0]
            rows = db.execute(f"SELECT id, created_at, level, owner_id, owner_name, task_key, task_type, message "
                              f"FROM run_logs {where} ORDER BY id DESC LIMIT ? OFFSET ?",
                              (*args, limit, offset)).fetchall()
        return {"total": total, "items": [dict(r) for r in rows]}

    def clear_logs(self):
        with self.connect(write=True) as db:
            db.execute("DELETE FROM run_logs")
            db.execute("DELETE FROM task_runs WHERE status != 'running'")

    # ── sync watermarks (R2) ──

    def watermark(self, sync_id, pair_key):
        with self.connect() as db:
            row = db.execute("SELECT pair_key, data FROM sync_watermarks WHERE sync_id=?", (sync_id,)).fetchone()
        if not row or row["pair_key"] != pair_key:
            return None
        return json.loads(row["data"])

    def save_watermark(self, sync_id, pair_key, data, now=None):
        with self.connect(write=True) as db:
            db.execute("INSERT INTO sync_watermarks(sync_id, pair_key, data, updated_at) VALUES(?, ?, ?, ?) "
                       "ON CONFLICT(sync_id) DO UPDATE SET pair_key=excluded.pair_key, data=excluded.data, "
                       "updated_at=excluded.updated_at", (sync_id, pair_key, json.dumps(data), now or time.time()))

    def watermark_times(self):
        """{sync_id: (pair_key, updated_at)} for the sync list view."""
        with self.connect() as db:
            return {r["sync_id"]: (r["pair_key"], r["updated_at"])
                    for r in db.execute("SELECT sync_id, pair_key, updated_at FROM sync_watermarks")}

    def drop_watermark(self, sync_id):
        with self.connect(write=True) as db:
            db.execute("DELETE FROM sync_watermarks WHERE sync_id=?", (sync_id,))

    # ── server health ──

    def set_health(self, server_id, ok, message, now=None):
        with self.connect(write=True) as db:
            db.execute("INSERT INTO server_health(server_id, ok, message, checked_at) VALUES(?, ?, ?, ?) "
                       "ON CONFLICT(server_id) DO UPDATE SET ok=excluded.ok, message=excluded.message, "
                       "checked_at=excluded.checked_at", (server_id, int(bool(ok)), message[:300], now or time.time()))

    def healths(self):
        with self.connect() as db:
            return {r["server_id"]: {"ok": bool(r["ok"]), "message": r["message"], "checked_at": r["checked_at"]}
                    for r in db.execute("SELECT * FROM server_health")}

    def forget_server(self, server_id):
        with self.connect(write=True) as db:
            db.execute("DELETE FROM server_health WHERE server_id=?", (server_id,))
            db.execute("DELETE FROM task_state WHERE task_key LIKE ?", (f"server:{server_id}:%",))

    # ── 实时刷新 queue ──

    def inbox(self, limit):
        with self.connect() as db:
            return [dict(r) for r in db.execute("SELECT * FROM refresh_inbox ORDER BY id LIMIT ?", (limit,))]

    def open_windows(self, entries, inbox_ids, now=None):
        """entries: (server_id, rule_id, rule_key, path, delay_seconds, received_at, name). A file joins the
        (server, path) window that is still counting down; otherwise it opens a new one due `delay` after it
        arrived."""
        now = now or time.time()
        with self.connect(write=True) as db:
            for server_id, rule_id, rule_key, path, delay, received, name in entries:
                row = db.execute("SELECT id FROM refresh_windows WHERE server_id=? AND path=? AND phase='first' "
                                 "AND status='waiting' AND due>? ORDER BY id DESC LIMIT 1",
                                 (server_id, path, received)).fetchone()
                if row:
                    db.execute("UPDATE refresh_windows SET files=files+1, last_name=?, updated_at=? WHERE id=?",
                               (name[:300], now, row["id"]))
                else:
                    db.execute("INSERT INTO refresh_windows(server_id, rule_id, rule_key, path, delay, files, "
                               "last_name, first_at, due, phase, status, attempts, error, updated_at) "
                               "VALUES(?, ?, ?, ?, ?, 1, ?, ?, ?, 'first', 'waiting', 0, '', ?)",
                               (server_id, rule_id, rule_key, path, delay, name[:300], received, received + delay,
                                now))
            db.executemany("DELETE FROM refresh_inbox WHERE id=?", [(i,) for i in inbox_ids])

    def due_windows(self, now, limit):
        with self.connect() as db:
            return [dict(r) for r in db.execute(
                "SELECT * FROM refresh_windows WHERE status IN ('waiting', 'retry') AND due<=? ORDER BY due, id "
                "LIMIT ?", (now, limit))]

    def window_sent(self, window_id, phase, now=None):
        """First refresh done → wait one more delay for the 补刷; 补刷 done → finished."""
        now = now or time.time()
        with self.connect(write=True) as db:
            if phase == "first":
                db.execute("UPDATE refresh_windows SET phase='second', status='waiting', due=?+delay, attempts=0, "
                           "error='', updated_at=? WHERE id=? AND phase='first'", (now, now, window_id))
            else:
                db.execute("DELETE FROM refresh_windows WHERE id=?", (window_id,))

    def window_failed(self, window_id, attempts, status, due, error, now=None):
        with self.connect(write=True) as db:
            db.execute("UPDATE refresh_windows SET status=?, attempts=?, due=?, error=?, updated_at=? WHERE id=?",
                       (status, attempts, due, error[:300], now or time.time(), window_id))

    def retry_window(self, window_id, now=None):
        now = now or time.time()
        with self.connect(write=True) as db:
            return db.execute("UPDATE refresh_windows SET status='retry', attempts=0, due=?, error='', updated_at=? "
                              "WHERE id=? AND status='failed'", (now, now, window_id)).rowcount

    def drop_windows(self, ids=(), server_id=None, rule_id=None):
        with self.connect(write=True) as db:
            count = 0
            if ids:
                count += sum(db.execute("DELETE FROM refresh_windows WHERE id=?", (i,)).rowcount for i in ids)
            if server_id:
                count += db.execute("DELETE FROM refresh_windows WHERE server_id=?", (server_id,)).rowcount
            if rule_id:
                count += db.execute("DELETE FROM refresh_windows WHERE rule_id=?", (rule_id,)).rowcount
            return count

    def prune_windows(self, now=None):
        now = now or time.time()
        with self.connect(write=True) as db:
            db.execute("DELETE FROM refresh_windows WHERE status='failed' AND updated_at<?",
                       (now - FAILED_WINDOW_MAX_AGE,))

    def windows(self, limit=200):
        """Queue view: failed first, then by due time."""
        with self.connect() as db:
            total = db.execute("SELECT COUNT(*) FROM refresh_windows").fetchone()[0]
            inbox = db.execute("SELECT COUNT(*) FROM refresh_inbox").fetchone()[0]
            rows = db.execute("SELECT * FROM refresh_windows ORDER BY status!='failed', due, id LIMIT ?",
                              (limit,)).fetchall()
        return {"total": total, "inbox": inbox, "items": [dict(r) for r in rows]}

    def size(self):
        try:
            return self.path.stat().st_size
        except OSError:
            return 0
