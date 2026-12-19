"""Plugin-owned durable state. No host database writes or shared connections.

The DriveCat hook sandbox (a separate process) and the monitor thread both write this database: every write
transaction starts with BEGIN IMMEDIATE and waits up to 15 seconds for the lock (well inside the 30 second hook
limit). The schema stays at user_version 1: file_inodes is purely additive, so v1.0.1 can still open it.
"""
import json
import os
import sqlite3
import stat as stat_module
import time
from contextlib import contextmanager
from pathlib import Path

from qb_cleanup import absolute_path

TERMINAL_STATUSES = ('completed', 'cancelled', 'removed_externally')
INODE_RETENTION_SECONDS = 30 * 86400
INODE_MAX_ROWS = 50000
_TERMINAL_SQL = "('completed','cancelled','removed_externally')"


def sqlite_int(value):
    """st_dev / st_ino are unsigned 64-bit (mergerfs hashed inodes, NFS fileids); SQLite INTEGER is signed."""
    return value - (1 << 64) if value >= (1 << 63) else value


def _version_key(local_path, file_size, file_mtime):
    """Host file version: (normalized local path, size, mtime) with exact equality, as DriveCat compares them."""
    if isinstance(file_size, bool) or not isinstance(file_size, int) or file_size < 0:
        return None
    if isinstance(file_mtime, bool) or not isinstance(file_mtime, (int, float)):
        return None
    try:
        return absolute_path(local_path), file_size, float(file_mtime)
    except ValueError:
        return None


class State:
    def __init__(self, directory, migrate=True, lock_timeout=15):
        self.path = Path(directory) / 'state.sqlite3'
        # Hook sandbox: on_load already created the schema; never run DDL per upload, never create a stray file.
        self.create = migrate
        # The host's 30 s hook timeout includes waiting in a process pool shared by every plugin: hooks pass a short
        # lock wait and skip the capture when the database is busy (polling captures it later).
        self.lock_timeout = lock_timeout
        if not migrate:
            return
        with self.connect(write=True) as db:
            version = db.execute('PRAGMA user_version').fetchone()[0]
            if version not in (0, 1):
                raise RuntimeError('不支持的状态数据库版本')
            db.execute('CREATE TABLE IF NOT EXISTS metadata (key TEXT PRIMARY KEY, value TEXT NOT NULL)')
            db.execute('''CREATE TABLE IF NOT EXISTS candidates (
                key TEXT PRIMARY KEY, status TEXT NOT NULL, updated REAL NOT NULL, data TEXT NOT NULL)''')
            db.execute('CREATE INDEX IF NOT EXISTS candidate_status ON candidates(status, updated)')
            # One row per host file version and inode: every upload target of that version shares it.
            db.execute('''CREATE TABLE IF NOT EXISTS file_inodes (
                local_path TEXT NOT NULL, file_size INTEGER NOT NULL, file_mtime REAL NOT NULL,
                dev INTEGER NOT NULL, ino INTEGER NOT NULL, nlink INTEGER NOT NULL,
                source TEXT NOT NULL, observed_at REAL NOT NULL,
                PRIMARY KEY (local_path, file_size, file_mtime, dev, ino))''')
            db.execute('CREATE INDEX IF NOT EXISTS file_inodes_dev_ino ON file_inodes(dev, ino)')
            db.execute('CREATE INDEX IF NOT EXISTS file_inodes_observed ON file_inodes(observed_at)')
            db.execute('PRAGMA user_version=1')
        self.path.chmod(0o600)

    @contextmanager
    def connect(self, write=False):
        if self.create:
            db = sqlite3.connect(self.path, timeout=self.lock_timeout)
        else:
            db = sqlite3.connect(self.path.resolve().as_uri() + '?mode=rw', uri=True, timeout=self.lock_timeout)
        try:
            db.execute(f'PRAGMA busy_timeout={int(self.lock_timeout * 1000)}')
            if write:
                db.execute('BEGIN IMMEDIATE')
            with db:
                yield db
        finally:
            db.close()

    def meta(self, key, default=None):
        with self.connect() as db:
            row = db.execute('SELECT value FROM metadata WHERE key=?', (key,)).fetchone()
            return json.loads(row[0]) if row else default

    def set_meta(self, key, value):
        with self.connect(write=True) as db:
            db.execute('INSERT OR REPLACE INTO metadata VALUES (?,?)', (key, json.dumps(value)))

    def get(self, key):
        with self.connect() as db:
            row = db.execute('SELECT data FROM candidates WHERE key=?', (key,)).fetchone()
            return json.loads(row[0]) if row else None

    def put(self, row):
        with self.connect(write=True) as db:
            db.execute('INSERT OR REPLACE INTO candidates VALUES (?,?,?,?)',
                       (row['key'], row['status'], row['updated'], json.dumps(row, ensure_ascii=False)))

    def rows(self, limit=100, offset=0, status=None):
        with self.connect() as db:
            where, args = ('WHERE status=?', [status]) if status else ('', [])
            rows = db.execute(f'SELECT data FROM candidates {where} ORDER BY updated DESC, key LIMIT ? OFFSET ?',
                              [*args, limit, offset]).fetchall()
            return [json.loads(row[0]) for row in rows]

    def active(self):
        offset = 0
        while True:
            with self.connect() as db:
                rows = db.execute(f"SELECT data FROM candidates WHERE status NOT IN {_TERMINAL_SQL} "
                                  "ORDER BY key LIMIT 100 OFFSET ?", (offset,)).fetchall()
            if not rows:
                return
            for row in rows:
                yield json.loads(row[0])
            offset += len(rows)

    def clear_completed(self):
        with self.connect(write=True) as db:
            db.execute("DELETE FROM candidates WHERE status IN ('completed','removed_externally')")

    # ── inode bindings ──

    def inode_versions(self):
        """{(local_path, file_size, file_mtime): {(dev, ino), ...}} loaded once per poll."""
        result = {}
        with self.connect() as db:
            for local, size, mtime, dev, ino in db.execute(
                    'SELECT local_path, file_size, file_mtime, dev, ino FROM file_inodes'):
                result.setdefault((local, size, mtime), set()).add((dev, ino))
        return result

    def inode_count(self):
        with self.connect() as db:
            return db.execute('SELECT COUNT(*) FROM file_inodes').fetchone()[0]

    @staticmethod
    def _store_inode(db, key, st, source, now):
        local, size, mtime = key
        db.execute('''INSERT INTO file_inodes VALUES (?,?,?,?,?,?,?,?)
            ON CONFLICT(local_path, file_size, file_mtime, dev, ino)
            DO UPDATE SET nlink=excluded.nlink, observed_at=excluded.observed_at''',
                   (local, size, mtime, sqlite_int(st.st_dev), sqlite_int(st.st_ino), st.st_nlink, source, now))

    def record_inodes(self, captured, source, now):
        """captured: [((local_path, file_size, file_mtime), stat_result), ...] written in one transaction."""
        if captured:
            with self.connect(write=True) as db:
                for key, st in captured:
                    self._store_inode(db, key, st, source, now)

    def hook_capture(self, data, now=None, stat_fn=os.lstat):
        """before_upload: bind the file version about to be uploaded to its inode; returns the outcome."""
        now = time.time() if now is None else now
        data = data if isinstance(data, dict) else {}
        reason, key, st = None, None, None
        local, size = data.get('local_path'), data.get('file_size')
        try:
            local = absolute_path(local)
        except ValueError:
            reason = 'invalid_path' if local else 'no_path'
        if reason is None:
            try:
                st = stat_fn(local)
            except FileNotFoundError:
                reason = 'not_found'
            except OSError:
                reason = 'stat_error'
        if reason is None:
            if not stat_module.S_ISREG(st.st_mode):
                reason = 'not_regular_file'
            elif isinstance(size, int) and not isinstance(size, bool) and size >= 0 and st.st_size != size:
                reason = 'size_mismatch'  # Replaced after the watcher saw it: this is not the task's version.
            else:
                key = (local, st.st_size, float(st.st_mtime))
        with self.connect(write=True) as db:
            row = db.execute("SELECT value FROM metadata WHERE key='hook_probe'").fetchone()
            probe = json.loads(row[0]) if row else {}
            probe = probe if isinstance(probe, dict) else {}
            probe['calls'] = int(probe.get('calls') or 0) + 1
            probe['last_at'] = now
            probe['last_keys'] = sorted(str(k) for k in data)[:20]
            if key is not None:
                self._store_inode(db, key, st, 'before_upload', now)
                probe['captured'] = int(probe.get('captured') or 0) + 1
                probe['last_captured_at'] = now
            else:
                probe['missed'] = int(probe.get('missed') or 0) + 1
                probe['last_miss_reason'] = reason
            db.execute('INSERT OR REPLACE INTO metadata VALUES (?,?)', ('hook_probe', json.dumps(probe)))
        return reason or 'captured'

    def _referenced_versions(self):
        """Versions still needed by non-terminal candidates: once the hardlink is gone they cannot be re-read."""
        refs = set()
        for row in self.active():
            for task in row.get('tasks') or []:
                key = _version_key(task.get('local_path'), task.get('file_size'), task.get('file_mtime'))
                if key is not None:
                    refs.add(key)
        return refs

    def prune(self, now=None):
        now = time.time() if now is None else now
        refs = self._referenced_versions()
        with self.connect(write=True) as db:
            for status in ('completed', 'removed_externally'):
                db.execute('DELETE FROM candidates WHERE status=? AND updated < ?', (status, now - 30*86400))
                db.execute('DELETE FROM candidates WHERE key IN (SELECT key FROM candidates WHERE status=? '
                           'ORDER BY updated DESC LIMIT -1 OFFSET 10000)', (status,))
            # Inactive snapshots are disposable; cancellation tombstones are not.
            db.execute("DELETE FROM candidates WHERE status='out_of_scope' AND updated < ?", (now - 7*86400,))
            rows = db.execute('SELECT local_path, file_size, file_mtime, dev, ino, observed_at FROM file_inodes '
                              'ORDER BY observed_at').fetchall()
            unreferenced = [r for r in rows if (r[0], r[1], r[2]) not in refs]
            doomed = [r for r in unreferenced if r[5] < now - INODE_RETENTION_SECONDS]
            excess = len(rows) - len(doomed) - INODE_MAX_ROWS
            if excess > 0:
                doomed += [r for r in unreferenced if r[5] >= now - INODE_RETENTION_SECONDS][:excess]
            db.executemany('DELETE FROM file_inodes WHERE local_path=? AND file_size=? AND file_mtime=? '
                           'AND dev=? AND ino=?', [r[:5] for r in doomed])

        # Reclaim large idle databases only after retention cleanup, never on every poll.
        with self.connect() as db:
            pages = db.execute('PRAGMA page_count').fetchone()[0]
            free = db.execute('PRAGMA freelist_count').fetchone()[0]
            if self.path.stat().st_size > 32 * 1024 * 1024 and free > pages // 2:
                db.execute('VACUUM')

    def stats(self):
        with self.connect() as db:
            counts = dict(db.execute('SELECT status, COUNT(*) FROM candidates GROUP BY status').fetchall())
        return {'bytes': self.path.stat().st_size, 'counts': counts}
