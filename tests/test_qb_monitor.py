"""Deletion authorization tests: clocks and external systems are controlled."""
import copy
import os
import sqlite3
import sys
import tempfile
import time
import unittest
from pathlib import Path
from types import SimpleNamespace

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'plugins/qb-cleanup'))
from qb_cleanup import QbError
from qb_monitor import Monitor, expected_remote_path
from qb_state import State

HASH = 'a' * 40
CONFIG = dict(enabled=True, base_url='http://qb', username='u', password='p',
              timeout_seconds=5, watcher_ids=[1], poll_seconds=10, quiet_seconds=60,
              path_mappings=[dict(local_path='/local', qb_path='/data')])


def task(id=1, **kw):
    value = dict(dict(id=id, watch_rule_id=1, upload_target_id=1, local_path='/local/a.mkv',
                      file_size=100, file_mtime=150, status='success', created_at=200,
                      origin_type='watcher'), **kw)
    value.setdefault('drive_config_id', value['upload_target_id'])  # Fixture targets: target N on drive N.
    value.setdefault('remote_path', expected_remote_path(value['local_path'], '/local', '/'))  # Targets upload to /.
    return value


class Client:
    def __init__(self):
        self.torrents = [dict(hash=HASH, added_on=100, save_path='/data', progress=1,
                              amount_left=0, state='stalledUP', name='demo')]
        self.files = [dict(name='a.mkv', size=100), dict(name='extra.nfo', size=10)]
        self.removed = []
        self.error = None
        self.on_info = None

    def login(self):
        if self.error:
            raise self.error

    def json(self, endpoint, query=None):
        if self.error:
            raise self.error
        if endpoint == 'torrents/info':
            if self.on_info:
                self.on_info()
            return copy.deepcopy(self.torrents)
        return copy.deepcopy(self.files)

    def remove(self, hashes):
        self.removed += hashes
        self.torrents = [t for t in self.torrents if t['hash'] not in hashes]


class MonitorTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.state = State(self.tmp.name)
        self.config = copy.deepcopy(CONFIG)
        self.client = Client()
        self.data = dict(watchers=[dict(id=1, is_enabled=True, post_action='delete', local_path='/local')],
                         targets=[dict(id=1, watch_rule_id=1, is_enabled=True, target_type='drive', drive_config_id=1, remote_path='/')], tasks=[task()])
        self.now = 1000
        self.mono = 0
        self.monitor = self.make_monitor()

    def make_monitor(self):
        return Monitor(self.state, lambda: copy.deepcopy(self.data), lambda: self.config,
                       client_factory=lambda c: self.client, wall=lambda: self.now,
                       monotonic=lambda: self.mono)

    def tick(self, seconds=10, **kw):
        self.now += seconds
        self.mono += seconds
        self.monitor.run(**kw)

    def wait(self, seconds=60):
        for _ in range(seconds // 10):
            self.tick()

    def test_quiet_period_allows_unwatched_leftovers(self):
        self.tick(0)
        self.wait(50)
        self.tick(9)
        self.assertEqual(self.client.removed, [])
        self.tick(1)
        self.assertEqual(self.client.removed, [HASH])
        self.assertEqual(self.state.rows()[0]['status'], 'completed')

    def test_no_tasks_or_invalid_watcher_never_delete(self):
        for modify in [lambda: self.data.update(tasks=[]),
                       lambda: self.data['watchers'][0].update(post_action='keep'),
                       lambda: self.config.update(watcher_ids=[2]),
                       lambda: self.data['watchers'][0].update(is_enabled=False)]:
            with self.subTest(modify=modify):
                modify()
                self.tick(0)
                self.wait()
                self.assertEqual(self.client.removed, [])

    def test_non_success_states_block(self):
        for status in ['pending', 'running', 'failed', 'retry', 'cancelled', 'unknown']:
            self.data['tasks'][0]['status'] = status
            self.tick()
            self.wait()
            self.assertEqual(self.client.removed, [])

    def test_missing_target_blocks(self):
        self.data['targets'].append(dict(id=2, watch_rule_id=1, is_enabled=True, target_type='drive', drive_config_id=2, remote_path='/'))
        self.tick(0)
        self.wait()
        self.assertEqual(self.client.removed, [])
        self.data['tasks'].append(task(2, upload_target_id=2))
        self.tick()
        self.wait()
        self.assertEqual(self.client.removed, [HASH])

    def test_reused_target_id_on_another_drive_does_not_count(self):
        # The rule's targets were rebuilt and SQLite reused id 1 for a target on drive 2 (host: target_rows).
        self.data['targets'][0]['drive_config_id'] = 2
        self.tick(0)
        self.wait()
        self.assertEqual(self.client.removed, [])
        self.assertIn('有效上传目标尚未全部成功', self.state.rows()[0]['reason'])
        self.data['tasks'].append(task(2, drive_config_id=2))
        self.tick()
        self.wait()
        self.assertEqual(self.client.removed, [HASH])

    def test_changed_remote_directory_needs_a_new_upload(self):
        self.data['targets'][0]['remote_path'] = '/new'  # Same target id and drive, other remote directory.
        self.tick(0)
        self.wait()
        self.assertEqual(self.client.removed, [])
        self.assertIn('有效上传目标尚未全部成功', self.state.rows()[0]['reason'])
        self.data['tasks'].append(task(2, remote_path='/new/a.mkv'))
        self.tick()
        self.wait()
        self.assertEqual(self.client.removed, [HASH])

    def test_rebuilt_target_on_the_same_drive_and_path_is_already_uploaded(self):
        # DriveCat itself skips re-uploading here (de-duplication by drive + remote path), so must we.
        self.data['targets'][0]['id'] = 5
        self.tick(0)
        self.wait()
        self.assertEqual(self.client.removed, [HASH])

    def test_balance_group_success_must_be_on_a_current_member(self):
        self.data['targets'][0].update(target_type='balance_group', drive_config_id=None, balance_rule_id=7,
                                       members=[3, 4])
        for drive in (5, None):
            with self.subTest(drive=drive):
                self.data['tasks'][0]['drive_config_id'] = drive
                self.tick(0)
                self.wait()
                self.assertEqual(self.client.removed, [])
        self.data['tasks'][0]['drive_config_id'] = 4
        self.tick()
        self.wait()
        self.assertEqual(self.client.removed, [HASH])

    def test_new_already_successful_task_resets(self):
        self.tick(0)
        self.wait(50)
        self.data['tasks'].append(task(2))
        self.tick()
        self.wait(50)
        self.assertEqual(self.client.removed, [])
        self.tick()
        self.assertEqual(self.client.removed, [HASH])

    def test_new_pending_task_resets_until_success(self):
        self.tick(0)
        self.wait(20)
        self.data['tasks'].append(task(2, status='pending'))
        self.tick()
        self.wait()
        self.data['tasks'][1]['status'] = 'success'
        self.tick()
        self.wait(50)
        self.assertEqual(self.client.removed, [])
        self.tick()
        self.assertEqual(self.client.removed, [HASH])

    def test_downloading_or_checking_blocks(self):
        for status in ['downloading', 'checkingUP', 'moving', 'unknown']:
            self.client.torrents[0]['state'] = status
            self.tick()
            self.wait()
            self.assertEqual(self.client.removed, [])

    def test_restart_and_wall_clock_jump(self):
        self.tick(0)
        self.wait(50)
        self.monitor = self.make_monitor()
        self.now += 100000
        self.tick()
        self.wait(50)
        self.assertEqual(self.client.removed, [])
        self.tick()
        self.assertEqual(self.client.removed, [HASH])

    def test_connection_outage_retry_is_persistent_and_resets_quiet(self):
        self.tick(0)
        self.wait(50)
        self.client.error = QbError('offline')
        self.tick()
        retry = self.state.meta('retry')
        self.assertGreater(retry['next_retry_at'], self.now)
        self.monitor = self.make_monitor()
        self.client.error = None
        self.tick()
        self.assertEqual(self.client.removed, [])
        self.tick(force=True)
        self.wait(50)
        self.assertEqual(self.client.removed, [])
        self.tick()
        self.assertEqual(self.client.removed, [HASH])

    def test_final_recheck_new_task(self):
        self.tick(0)
        self.wait(50)
        calls = 0
        def read():
            nonlocal calls
            calls += 1
            if calls == 2:
                self.data['tasks'].append(task(2, status='pending'))
            return copy.deepcopy(self.data)
        self.monitor.read_host = read
        self.tick()
        self.assertEqual(self.client.removed, [])

    def test_old_generation_or_conflicting_versions_block(self):
        self.data['tasks'][0]['created_at'] = 90
        self.tick(0)
        self.wait()
        self.assertEqual(self.client.removed, [])
        self.data['tasks'][0]['created_at'] = 200
        self.data['tasks'].append(task(2, file_mtime=160))
        self.tick()
        self.wait()
        self.assertEqual(self.client.removed, [])

    def test_shared_file_torrents_independently_complete(self):
        self.client.torrents.append({**self.client.torrents[0], 'hash': 'b'*40})
        self.tick(0)
        self.wait()
        self.assertEqual(set(self.client.removed), {HASH, 'b'*40})

    def test_lost_delete_response_confirmed_on_recovery(self):
        remove = self.client.remove
        def uncertain(hashes):
            remove(hashes)
            raise QbError('response lost')
        self.client.remove = uncertain
        self.tick(0)
        self.wait()
        self.assertEqual(self.state.rows()[0]['status'], 'deleting')
        self.monitor = self.make_monitor()
        self.tick(force=True)
        self.assertEqual(self.state.rows()[0]['status'], 'completed')
        self.assertEqual(self.client.removed, [HASH])

    def test_cancel_persists_and_clearing_history_does_not_unlock(self):
        self.tick(0)
        key = self.state.rows()[0]['key']
        self.monitor.cancel(key)
        self.state.clear_completed()
        self.monitor = self.make_monitor()
        self.wait(120)
        self.assertEqual(self.client.removed, [])

    def test_storage_failure_prevents_delete(self):
        self.tick(0)
        self.wait(50)
        put = self.state.put
        def fail(row):
            if row['status'] == 'deleting':
                raise OSError('disk full')
            put(row)
        self.state.put = fail
        self.tick()
        self.assertEqual(self.client.removed, [])
        self.assertTrue(self.monitor.error)

    def test_db_failure_resets_observation(self):
        self.tick(0)
        self.wait(50)
        read = self.monitor.read_host
        def fail():
            raise PermissionError('denied')
        self.monitor.read_host = fail
        self.tick()
        self.monitor.read_host = read
        self.tick(force=True)
        self.wait(50)
        self.assertEqual(self.client.removed, [])
        self.tick()
        self.assertEqual(self.client.removed, [HASH])

    def test_permanent_auth_error_waits_for_manual_retry(self):
        self.client.error = QbError('bad credentials', permanent=True)
        self.tick(0)
        self.assertTrue(self.state.meta('retry')['paused'])
        self.client.error = None
        self.wait(120)
        self.assertEqual(self.client.removed, [])
        self.tick(force=True)
        self.wait()
        self.assertEqual(self.client.removed, [HASH])

    def test_observation_gap_restarts_full_wait(self):
        self.tick(0)
        self.wait(50)
        self.tick(120)
        self.wait(50)
        self.assertEqual(self.client.removed, [])
        self.tick()
        self.assertEqual(self.client.removed, [HASH])

    def test_stop_prevents_new_network_operations(self):
        self.tick(0)
        self.monitor.stopped.set()
        self.wait(120)
        self.assertEqual(self.client.removed, [])

    def test_disable_enable_restarts(self):
        self.tick(0)
        self.wait(50)
        self.config['enabled'] = False
        self.tick()
        self.config['enabled'] = True
        self.tick()
        self.wait(50)
        self.assertEqual(self.client.removed, [])
        self.tick()
        self.assertEqual(self.client.removed, [HASH])

    def test_configuration_and_file_list_change_restart(self):
        self.tick(0)
        self.wait(50)
        self.config['quiet_seconds'] = 70
        self.tick()
        self.wait(60)
        self.assertEqual(self.client.removed, [])
        self.client.files.append(dict(name='another.nfo', size=15))
        self.tick()
        self.wait(60)
        self.assertEqual(self.client.removed, [])
        self.tick()
        self.assertEqual(self.client.removed, [HASH])

    def test_readded_torrent_does_not_reuse_old_success(self):
        self.tick(0)
        self.wait(50)
        self.client.torrents[0]['added_on'] = 300
        self.tick()
        self.wait(120)
        self.assertEqual(self.client.removed, [])

    def test_history_disappearance_is_not_success(self):
        self.data['tasks'].append(task(2, status='failed'))
        self.tick(0)
        self.data['tasks'].pop()
        self.tick()
        self.wait(120)
        self.assertEqual(self.client.removed, [])
        self.assertTrue(self.state.rows()[0]['evidence_lost'])

    def test_mapping_aliases_block(self):
        self.config['path_mappings'].append(dict(local_path='/local/alias', qb_path='/data'))
        self.data['tasks'].append(task(2, local_path='/local/alias/a.mkv'))
        self.tick(0)
        self.wait()
        self.assertEqual(self.client.removed, [])

    def test_wall_clock_jump_without_restart_does_not_skip_wait(self):
        self.tick(0)
        self.now += 999999
        self.tick()
        self.assertEqual(self.client.removed, [])
        self.wait(50)
        self.assertEqual(self.client.removed, [HASH])

    def test_confirmed_retry_does_not_delete_readded_generation(self):
        def uncertain(hashes):
            self.client.removed += hashes
            self.client.torrents[0]['added_on'] = 300
            raise QbError('response lost')
        self.client.remove = uncertain
        self.tick(0)
        self.wait()
        self.tick(force=True)
        self.wait(120)
        self.assertEqual(self.client.removed, [HASH])

    def test_corrupt_database_is_not_rebuilt(self):
        self.state.path.write_bytes(b'corrupt state')
        self.tick()
        self.assertIn('数据库', self.monitor.error)
        self.assertEqual(self.client.removed, [])
        with self.assertRaises(Exception):
            State(self.tmp.name)
        self.assertEqual(self.state.path.read_bytes(), b'corrupt state')

    def test_completed_retention_preserves_pending_and_cancelled(self):
        self.tick(0)
        row = self.state.rows()[0]
        self.state.put({**row, 'key': 'complete', 'status': 'completed', 'updated': -40*86400})
        self.state.put({**row, 'key': 'cancel', 'status': 'cancelled', 'updated': -40*86400})
        self.state.prune(self.now)
        self.assertIsNone(self.state.get('complete'))
        self.assertIsNotNone(self.state.get('cancel'))
        self.assertIsNotNone(self.state.get(row['key']))

    def test_live_peer_availability_does_not_reset_file_identity(self):
        self.tick(0)
        for i in range(6):
            self.client.files[0]['availability'] = i + 1
            self.tick()
        self.assertEqual(self.client.removed, [HASH])

    def test_batch_cursor_rotates_candidates_without_starvation(self):
        self.monitor.BATCH = 1
        self.client.torrents = [{**self.client.torrents[0], 'hash': format(i, '040x')} for i in range(1, 5)]
        self.tick(0)
        self.wait(120)
        self.assertEqual(len(self.client.removed), 4)

    def test_concurrent_check_does_not_overlap(self):
        import threading
        entered = threading.Event()
        released = threading.Event()
        read = self.monitor.read_host
        calls = []
        def blocked():
            calls.append(1)
            entered.set()
            released.wait(5)
            return read()
        self.monitor.read_host = blocked
        thread = threading.Thread(target=self.monitor.run)
        thread.start()
        try:
            self.assertTrue(entered.wait(5))
            self.monitor.run(force=True)
            self.assertEqual(len(calls), 1)
        finally:
            released.set()
            thread.join(5)
        self.assertFalse(thread.is_alive())

    def test_watcher_temporarily_disabled_does_not_mean_history_lost(self):
        self.tick(0)
        self.wait(50)
        self.data['watchers'][0]['is_enabled'] = False
        self.tick()
        self.data['watchers'][0]['is_enabled'] = True
        self.tick()
        self.wait(50)
        self.assertEqual(self.client.removed, [])
        self.tick()
        self.assertEqual(self.client.removed, [HASH])



HASH_B = 'b' * 40


class QbFake:
    """Multi-torrent qB with per-hash file lists that records deleteFiles requests."""

    def __init__(self):
        self.torrents, self.files, self.removed, self.flags = [], {}, [], []
        self.fail_files, self.vanished, self.calls, self.on_files = set(), set(), [], None
        self.on_info_hashes = None

    def login(self):
        pass

    def add(self, hash_value, files, save_path='/data', **kw):
        self.torrents.append(dict(dict(hash=hash_value, added_on=100, save_path=save_path, progress=1, amount_left=0,
                                       state='stalledUP', name=hash_value[:4], tags=''), **kw))
        self.files[hash_value] = files

    def json(self, endpoint, query=None):
        self.calls.append((endpoint, query))
        if endpoint == 'torrents/info':
            wanted = (query or {}).get('hashes')
            result = copy.deepcopy([t for t in self.torrents if wanted is None or t['hash'] == wanted])
            return self.on_info_hashes(result) if wanted and self.on_info_hashes else result
        if query['hash'] in self.fail_files:
            raise QbError('offline')
        if query['hash'] in self.vanished:
            raise QbError('qB 返回 HTTP 404', permanent=True, status=404)
        if self.on_files:
            self.on_files(query['hash'])
        return copy.deepcopy(self.files[query['hash']])

    def deleting(self, hash_value):
        """True once the final recheck started (only it queries torrents/info for a single hash)."""
        return ('torrents/info', {'hashes': hash_value}) in self.calls

    def remove(self, hashes, delete_files=False):
        self.removed += hashes
        self.flags += [delete_files] * len(hashes)
        self.torrents = [t for t in self.torrents if t['hash'] not in hashes]


class InodeMonitorTests(unittest.TestCase):
    """Hardlink flow with real files: qB data in dl/, renamed hardlinks in hlink/ watched by DriveCat."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        root = Path(self.tmp.name)
        self.dl, self.hlink, state_dir = root / 'dl', root / 'hlink', root / 'state'
        for directory in (self.dl, self.hlink, state_dir):
            directory.mkdir()
        self.state = State(state_dir)
        self.config = dict(copy.deepcopy(CONFIG), enable_inode=True,
                           path_mappings=[dict(local_path=str(self.dl), qb_path='/data')])
        self.client = QbFake()
        self.data = dict(watchers=[dict(id=1, is_enabled=True, post_action='delete', local_path=str(self.hlink),
                                        exclude_patterns=None)],
                         targets=[dict(id=1, watch_rule_id=1, is_enabled=True, target_type='drive', drive_config_id=1, remote_path='/')], tasks=[])
        self.now, self.mono = 1000, 0
        self.stat_fn = os.lstat
        self.monitor = self.make_monitor()

    def make_monitor(self):
        return Monitor(self.state, lambda: copy.deepcopy(self.data), lambda: self.config,
                       client_factory=lambda c: self.client, wall=lambda: self.now,
                       monotonic=lambda: self.mono, stat_fn=lambda p: self.stat_fn(p))

    def tick(self, seconds=10, **kw):
        self.now += seconds
        self.mono += seconds
        self.monitor.run(**kw)

    def wait(self, seconds=60):
        for _ in range(seconds // 10):
            self.tick()

    def settle(self):
        self.tick(0)
        self.wait(70)

    def make(self, rel, size, mtime):
        path = self.dl / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(b'x' * size)
        os.utime(path, (mtime, mtime))
        return path

    def link(self, source, rel):
        path = self.hlink / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        os.link(source, path)
        return path

    def add_task(self, path, id, **kw):
        st = os.stat(path) if os.path.exists(path) else None
        task = dict(id=id, watch_rule_id=1, upload_target_id=1, local_path=str(path),
                    file_size=st.st_size if st else kw.pop('file_size'),
                    file_mtime=st.st_mtime if st else kw.pop('file_mtime'), status='success', created_at=200,
                    origin_type='watcher')
        task.update(kw)
        task.setdefault('drive_config_id', task['upload_target_id'])
        watcher = next(w for w in self.data['watchers'] if w['id'] == task['watch_rule_id'])
        task.setdefault('remote_path', expected_remote_path(task['local_path'], watcher['local_path'], '/'))
        self.data['tasks'].append(task)
        return task

    def hook(self, path):
        return self.state.hook_capture({'local_path': str(path), 'remote_path': '/x', 'filename': Path(path).name,
                                        'drive_config_id': 1, 'drive_name': '115', 'drive_type': '115',
                                        'file_size': os.stat(path).st_size}, self.now)

    def episode(self, name='Show/Show.S01E01.mkv', size=100, mtime=1500, hlink='剧(2023)/Season 1/S01E01.mkv',
                id=1, capture=True):
        """qB file + renamed hardlink + successful task; the hook captures, then post-action deletes the link."""
        source = self.make(name, size, mtime)
        linked = self.link(source, hlink)
        task = self.add_task(linked, id)
        if capture:
            self.hook(linked)
        linked.unlink()
        return dict(name=name, size=size)

    def row(self, hash_value=HASH):
        return next(r for r in self.state.rows() if r['hash'] == hash_value)

    def on_nth_files(self, hash_value, nth, action):
        """Run ``action`` during the nth torrents/files request for ``hash_value`` from now on."""
        seen = [0]
        def hook(requested):
            if requested == hash_value:
                seen[0] += 1
                if seen[0] == nth:
                    action()
        self.client.on_files = hook

    def until_due(self):
        """Observe until one tick before the quiet period ends."""
        self.tick(0)
        self.wait(50)

    def test_hook_capture_links_renamed_hardlink_after_post_action(self):
        f = self.episode()
        self.client.add(HASH, [f, dict(name='Show/info.nfo', size=10)])
        self.settle()
        self.assertEqual(self.client.removed, [HASH])
        self.assertEqual(self.client.flags, [False])
        probe = self.state.meta('hook_probe')
        self.assertEqual((probe['calls'], probe['captured']), (1, 1))
        self.assertIn('local_path', probe['last_keys'])

    def test_multi_target_tasks_share_one_version_binding(self):
        self.data['targets'].append(dict(id=2, watch_rule_id=1, is_enabled=True, target_type='drive', drive_config_id=2, remote_path='/'))
        source = self.make('Show/a.mkv', 100, 1500)
        linked = self.link(source, 'A/a.mkv')
        self.add_task(linked, 1)
        self.add_task(linked, 2, upload_target_id=2)
        self.hook(linked)
        self.hook(linked)  # Once per upload target, same version.
        linked.unlink()
        self.client.add(HASH, [dict(name='Show/a.mkv', size=100)])
        self.assertEqual(self.state.inode_count(), 1)
        self.tick(0)
        self.assertEqual([(t['id'], t['match_kind']) for t in self.row()['tasks']], [(1, 'inode'), (2, 'inode')])
        self.assertEqual(self.row()['status'], 'quiet')
        self.wait(70)
        self.assertEqual(self.client.removed, [HASH])

    def test_rewritten_or_reused_inode_never_matches(self):
        f = self.episode()
        os.utime(self.dl / f['name'], (1600, 1600))  # qB rewrote the data after the upload.
        self.client.add(HASH, [f])
        self.settle()
        self.assertEqual(self.client.removed, [])
        self.assertEqual(self.row()['status'], 'needs_inspection')
        # All links gone, inode number may be reused by an unrelated file of the same size: mtime differs.
        (self.dl / f['name']).unlink()
        self.make(f['name'], 100, 1700)
        self.tick()
        self.wait(120)
        self.assertEqual(self.client.removed, [])

    def test_fingerprint_fallback_without_inode_record(self):
        source = self.make('Show/a.mkv', 100, 1500.25)
        self.add_task(self.hlink / 'gone/a.mkv', 1, file_size=100, file_mtime=os.stat(source).st_mtime)
        self.client.add(HASH, [dict(name='Show/a.mkv', size=100)])
        self.tick(0)
        self.assertEqual(self.row()['tasks'][0]['match_kind'], 'fingerprint')
        self.wait(70)
        self.assertEqual(self.client.removed, [HASH])

    def test_fingerprint_collisions_are_ambiguous(self):
        source = self.make('Show/a.mkv', 100, 1500)
        mtime = os.stat(source).st_mtime
        self.add_task(self.hlink / 'one/a.mkv', 1, file_size=100, file_mtime=mtime)
        self.add_task(self.hlink / 'two/a.mkv', 2, file_size=100, file_mtime=mtime)
        self.client.add(HASH, [dict(name='Show/a.mkv', size=100)])
        self.settle()
        self.assertEqual(self.client.removed, [])
        self.assertIn('指纹不唯一', self.row()['reason'])
        # Two qB files with the same size and mtime inside one torrent are just as ambiguous.
        self.data['tasks'].pop()
        self.make('Show/b.mkv', 100, 1500)
        self.client.files[HASH].append(dict(name='Show/b.mkv', size=100))
        self.tick()
        self.wait(120)
        self.assertEqual(self.client.removed, [])
        self.assertIn('指纹不唯一', self.row()['reason'])

    def test_device_renumbering_falls_back_but_other_inode_blocks(self):
        source = self.make('Show/a.mkv', 100, 1500)
        st = os.stat(source)
        task = self.add_task(self.hlink / 'gone/a.mkv', 1, file_size=100, file_mtime=st.st_mtime)
        key = (task['local_path'], 100, st.st_mtime)
        fake = SimpleNamespace(st_dev=st.st_dev + 1, st_ino=st.st_ino, st_nlink=1)
        self.state.record_inodes([(key, fake)], 'before_upload', self.now)
        self.client.add(HASH, [dict(name='Show/a.mkv', size=100)])
        self.settle()
        self.assertEqual(self.client.removed, [HASH])
        # A different inode number was uploaded: the fingerprint must not override that evidence.
        (Path(self.tmp.name) / 'state2').mkdir()
        self.state = State(Path(self.tmp.name) / 'state2')
        self.monitor = self.make_monitor()
        self.client = QbFake()
        self.state.record_inodes([(key, SimpleNamespace(st_dev=st.st_dev, st_ino=st.st_ino + 99, st_nlink=1))],
                                 'before_upload', self.now)
        self.client.add(HASH, [dict(name='Show/a.mkv', size=100)])
        self.settle()
        self.assertEqual(self.client.removed, [])

    def test_device_renumbered_between_two_captures_is_one_inode(self):
        source = self.make('Show/a.mkv', 100, 1500)
        st = os.stat(source)
        task = self.add_task(self.hlink / 'gone/a.mkv', 1, file_size=100, file_mtime=st.st_mtime)
        key = (task['local_path'], 100, st.st_mtime)
        for dev in (st.st_dev + 1, st.st_dev + 2):  # Target 1 before, target 2 after a remount.
            self.state.record_inodes([(key, SimpleNamespace(st_dev=dev, st_ino=st.st_ino, st_nlink=1))],
                                     'before_upload', self.now)
        self.client.add(HASH, [dict(name='Show/a.mkv', size=100)])
        self.tick(0)
        self.assertEqual(self.row()['tasks'][0]['match_kind'], 'fingerprint')
        self.wait(70)
        self.assertEqual(self.client.removed, [HASH])

    def test_unsigned_64bit_inode_numbers_are_stored_and_matched(self):
        # mergerfs hybrid-hash / NFS fileids can exceed SQLite's signed INTEGER range.
        def big(path):
            st = os.lstat(path)
            return SimpleNamespace(st_mode=st.st_mode, st_size=st.st_size, st_mtime=st.st_mtime, st_nlink=st.st_nlink,
                                   st_dev=st.st_dev + (1 << 63), st_ino=st.st_ino + (1 << 63) + (1 << 62))
        self.stat_fn = big
        source = self.make('Show/a.mkv', 100, 1500)
        linked = self.link(source, 'A/a.mkv')
        self.add_task(linked, 1, status='running')
        self.client.add(HASH, [dict(name='Show/a.mkv', size=100)])
        self.tick(0)
        self.assertEqual(self.monitor.error, '')
        self.assertEqual(self.state.inode_count(), 1)
        linked2 = self.link(self.make('Show/b.mkv', 50, 1600), 'B/b.mkv')
        self.assertEqual(self.state.hook_capture({'local_path': str(linked2), 'file_size': 50}, self.now, stat_fn=big),
                         'captured')
        linked.unlink()
        self.data['tasks'][0]['status'] = 'success'
        self.tick()
        self.assertEqual(self.row()['tasks'][0]['match_kind'], 'inode')
        self.wait(70)
        self.assertEqual(self.client.removed, [HASH])

    def test_poll_captures_unfinished_tasks_while_hardlink_exists(self):
        source = self.make('Show/a.mkv', 100, 1500)
        linked = self.link(source, 'A/a.mkv')
        self.add_task(linked, 1, status='running')
        self.add_task(self.hlink / 'old/b.mkv', 2, file_size=5, file_mtime=5, created_at=-200000)
        self.client.add(HASH, [dict(name='Show/a.mkv', size=100)])
        seen = []
        self.stat_fn = lambda p: (seen.append(p), os.lstat(p))[1]
        self.tick(0)
        versions = self.state.inode_versions()
        self.assertIn((str(linked), 100, os.stat(linked).st_mtime), versions)
        self.assertNotIn(str(self.hlink / 'old/b.mkv'), seen)  # Old finished history is not re-scanned.
        linked.unlink()
        self.data['tasks'][0]['status'] = 'success'
        self.wait(80)
        self.assertEqual(self.client.removed, [HASH])
        self.assertEqual(self.client.flags, [False])

    def test_stat_errors_never_abort_the_poll(self):
        self.config['watcher_ids'] = [1, 2]
        self.data['watchers'].append(dict(id=2, is_enabled=True, post_action='delete', local_path=str(self.dl)))
        self.data['targets'].append(dict(id=2, watch_rule_id=2, is_enabled=True, target_type='drive', drive_config_id=2, remote_path='/'))
        self.episode(capture=False)
        self.client.add(HASH, [dict(name='Show/Show.S01E01.mkv', size=100)])
        direct = self.make('other/b.mkv', 50, 1500)
        self.add_task(direct, 2, watch_rule_id=2, upload_target_id=2)
        self.client.add(HASH_B, [dict(name='other/b.mkv', size=50)])
        def denied(path):
            raise PermissionError('denied')
        self.stat_fn = denied
        self.settle()
        self.assertEqual(self.monitor.error, '')
        self.assertEqual(self.client.removed, [HASH_B])
        self.assertEqual(self.row()['status'], 'needs_inspection')

    def test_replaced_file_with_identical_size_and_mtime_is_not_linked(self):
        f1 = self.episode()
        # New file created while the old one still exists (so a different inode), then renamed over it.
        replacement = self.make('Show/replacement.tmp', 100, 1500)
        os.replace(replacement, self.dl / f1['name'])
        self.client.add(HASH, [f1])
        self.settle()
        self.assertEqual(self.client.removed, [])
        self.assertEqual(self.row()['status'], 'needs_inspection')

    def test_poll_never_captures_after_the_upload_finished(self):
        source = self.make('Show/a.mkv', 100, 1500)
        linked = self.link(source, 'A/a.mkv')
        self.add_task(linked, 1, created_at=self.now)  # Successful and recent; the hook missed it.
        self.tick(0)
        self.assertEqual(self.state.inode_count(), 0)
        self.data['tasks'][0]['status'] = 'running'
        self.tick()
        self.assertEqual(self.state.inode_count(), 1)

    def test_fingerprint_shared_with_another_torrent_links_nothing(self):
        self.episode(name='A/a.mkv', capture=False)
        self.make('B/b.mkv', 100, 1500)  # Different file, same size and mtime, other torrent.
        self.client.add(HASH, [dict(name='A/a.mkv', size=100)])
        self.client.add(HASH_B, [dict(name='B/b.mkv', size=100)])
        self.settle()
        self.assertEqual(self.client.removed, [])
        self.assertIn('指纹不唯一', self.row(HASH)['reason'])

    def test_fingerprint_of_one_file_shared_by_cross_seeds_is_unique(self):
        f1 = self.episode(capture=False)
        self.client.add(HASH, [f1])
        self.client.add(HASH_B, [f1])  # Same physical file: not a collision.
        self.settle()
        self.assertEqual(sorted(self.client.removed), [HASH, HASH_B])

    def test_fingerprint_waits_until_every_torrent_is_indexed(self):
        self.monitor.BATCH = 1
        f1 = self.episode(capture=False)
        self.client.add(HASH, [f1])
        self.client.add(HASH_B, [dict(name='B/x.mkv', size=5)])
        self.client.add('c' * 40, [dict(name='C/y.mkv', size=6)])
        self.tick(0)
        self.assertIn('全局指纹索引尚未覆盖', self.row(HASH)['reason'])
        for _ in range(12):
            self.tick()
        self.assertEqual(self.client.removed, [HASH])

    def test_unreadable_file_keeps_earlier_links_as_evidence(self):
        self.episode(name='Show/a.mkv', hlink='A/a.mkv', id=1)
        self.episode(name='Show/b.mkv', size=120, mtime=1510, hlink='A/b.mkv', id=2)
        self.data['tasks'][1]['status'] = 'failed'
        self.client.add(HASH, [dict(name='Show/a.mkv', size=100), dict(name='Show/b.mkv', size=120)])
        self.tick(0)
        self.assertEqual((self.row()['status'], self.row()['task_count']), ('waiting_upload', 2))
        blocked = str(self.dl / 'Show/b.mkv')
        def denied(path):
            if str(path) == blocked:
                raise PermissionError('denied')
            return os.lstat(path)
        self.stat_fn = denied
        self.tick()
        self.assertEqual(self.row()['status'], 'needs_inspection')
        self.assertEqual([t['id'] for t in self.row()['tasks']], [1, 2])
        self.data['tasks'] = self.data['tasks'][:1]  # The failed task is cleared from DriveCat meanwhile.
        self.stat_fn = os.lstat
        self.settle()
        self.assertEqual(self.client.removed, [])
        self.assertIn('曾关联的任务历史已缺失', self.row()['reason'])

    def test_inode_mode_waits_for_download_even_without_tasks(self):
        self.client.add(HASH, [dict(name='Show/a.mkv', size=100)], progress=0.5, state='downloading', amount_left=10)
        self.tick(0)
        self.assertEqual(self.row()['status'], 'waiting_download')

    # ── delete_files: whole-torrent coverage (gate 1) ──

    def test_whole_torrent_must_be_uploaded_before_deleting_data(self):
        self.config['delete_files'] = True
        f1 = self.episode()
        source2 = self.make('Show/Show.S01E02.mkv', 120, 1510)
        self.client.add(HASH, [f1, dict(name='Show/Show.S01E02.mkv', size=120)])
        self.settle()
        self.assertEqual(self.client.removed, [])
        self.assertIn('仍有 1/2 个有效文件未上传完成', self.row()['reason'])
        self.assertEqual(self.row()['status'], 'waiting_upload')
        linked = self.link(source2, '剧(2023)/Season 1/S01E02.mkv')
        self.add_task(linked, 2)
        self.hook(linked)
        linked.unlink()
        self.settle()
        self.assertEqual(self.client.removed, [HASH])
        self.assertEqual(self.client.flags, [True])
        self.assertEqual(self.row()['status'], 'completed')
        self.assertTrue(self.row()['delete_files'])

    def test_exclude_patterns_follow_host_semantics(self):
        self.config['delete_files'] = True
        self.data['watchers'][0]['exclude_patterns'] = '*.mka, *Extras*,*.SUB'
        f1 = self.episode()
        files = [f1, dict(name='Show/track.mka', size=7), dict(name='Show/Extras/interview.mkv', size=8),
                 dict(name='Show/sub.sub', size=9)]
        self.client.add(HASH, files)
        self.settle()
        self.assertEqual(self.client.removed, [])
        # Basename only (Extras/ is a directory) and case-sensitive (*.SUB): both are still required.
        self.assertIn('仍有 2/3 个有效文件未上传完成', self.row()['reason'])

    def test_exclude_requires_every_relevant_watcher(self):
        self.config['delete_files'] = True
        self.config['watcher_ids'] = [1, 2]
        self.data['watchers'][0]['exclude_patterns'] = '*.mka'
        self.data['watchers'].append(dict(id=2, is_enabled=True, post_action='delete', local_path=str(self.dl),
                                          exclude_patterns=None))
        self.data['targets'].append(dict(id=2, watch_rule_id=2, is_enabled=True, target_type='drive', drive_config_id=2, remote_path='/'))
        f1 = self.episode()
        # The direct watcher (whose directory is qB's) uploaded the episode too: it owes every file it watches.
        self.add_task(self.dl / f1['name'], 2, watch_rule_id=2, upload_target_id=2)
        self.client.add(HASH, [f1, dict(name='Show/track.mka', size=7)])
        self.settle()
        self.assertEqual(self.client.removed, [])
        self.assertIn('track.mka', self.row()['reason'])  # The direct watcher would upload it.
        self.data['watchers'][1]['exclude_patterns'] = '*.mka'
        self.settle()
        # Excluded everywhere, but the hardlink watcher judges another name: torrent removed, data kept.
        self.assertEqual((self.client.removed, self.client.flags), ([HASH], [False]))

    def test_direct_watcher_must_upload_what_a_hardlink_watcher_already_did(self):
        self.config.update(delete_files=True, watcher_ids=[1, 2])
        self.data['watchers'].append(dict(id=2, is_enabled=True, post_action='delete', local_path=str(self.dl),
                                          exclude_patterns=None))
        self.data['targets'].append(dict(id=2, watch_rule_id=2, is_enabled=True, target_type='drive',
                                         drive_config_id=2, remote_path='/'))
        f1 = self.episode()  # Uploaded by the hardlink watcher to drive 1 only.
        self.client.add(HASH, [f1])
        self.settle()
        self.assertEqual(self.client.removed, [])
        self.assertIn('仍有 1/1 个有效文件未上传完成', self.row()['reason'])
        self.add_task(self.dl / f1['name'], 2, watch_rule_id=2, upload_target_id=2)
        self.settle()
        self.assertEqual((self.client.removed, self.client.flags), ([HASH], [True]))

    def test_subtitles_are_not_ignored_by_default(self):
        self.config['delete_files'] = True
        f1 = self.episode()
        self.client.add(HASH, [f1, dict(name='Show/a.ass', size=5), dict(name='Show/poster.JPG', size=5),
                               dict(name='Show/info.nfo', size=5)])
        self.settle()
        self.assertEqual(self.client.removed, [])
        self.assertIn('a.ass', self.row()['reason'])
        self.config['ignore_extensions'] = ['.nfo', '.jpg', '.ass']
        self.settle()
        self.assertEqual(self.client.flags, [True])

    def test_unselected_empty_and_padding_files_are_skipped(self):
        self.config['delete_files'] = True
        f1 = self.episode()
        self.client.add(HASH, [f1, dict(name='Show/skip.mkv', size=50, priority=0),
                               dict(name='Show/blank.mkv', size=0), dict(name='.pad/1024', size=1024),
                               dict(name='Show/_____padding_file_0_', size=16)])
        self.settle()
        self.assertEqual(self.client.flags, [True])

    def test_path_match_requires_the_uploaded_version_before_deleting_data(self):
        # Watcher directory is the qB directory itself (path linking): the task's file IS the qB file.
        self.config.update(enable_inode=False, delete_files=True)
        self.data['watchers'][0]['local_path'] = str(self.dl)
        path = self.make('Show/a.mkv', 100, 1500)
        self.add_task(path, 1)
        self.client.add(HASH, [dict(name='Show/a.mkv', size=100)])
        os.utime(path, (1600, 1600))  # Same size, replaced after the upload; DriveCat has no new task yet.
        self.settle()
        self.assertEqual(self.client.removed, [])
        self.assertIn('本地文件已被替换或修改', self.row()['reason'])
        path.unlink()  # The uploaded version was removed by DriveCat's post-action: nothing left to lose.
        self.settle()
        self.assertEqual((self.client.removed, self.client.flags), ([HASH], [True]))

    def test_fingerprint_match_removes_torrent_but_keeps_data(self):
        self.config['delete_files'] = True
        self.client.add(HASH, [self.episode(capture=False)])
        self.settle()
        self.assertEqual((self.client.removed, self.client.flags), ([HASH], [False]))
        self.assertFalse(self.row()['delete_files'])
        self.assertIn('指纹关联，已仅移除种子并保留下载数据', self.row()['reason'])

    def test_exclusion_seen_only_through_hardlink_keeps_data(self):
        # DriveCat judges exclude rules on the hardlink's name, which hlink may have renamed.
        self.config['delete_files'] = True
        self.data['watchers'][0]['exclude_patterns'] = '*sample*'
        self.client.add(HASH, [self.episode(), dict(name='Show/sample.mkv', size=30)])
        self.settle()
        self.assertEqual((self.client.removed, self.client.flags), ([HASH], [False]))
        self.assertIn('无法确认硬链接文件名（例如：sample.mkv）', self.row()['reason'])

    def test_exclusion_inside_the_watched_directory_is_trusted(self):
        self.config.update(enable_inode=False, delete_files=True)
        self.data['watchers'][0].update(local_path=str(self.dl), exclude_patterns='*sample*')
        path = self.make('Show/a.mkv', 100, 1500)
        self.add_task(path, 1)
        self.make('Show/sample.mkv', 30, 1500)
        self.client.add(HASH, [dict(name='Show/a.mkv', size=100), dict(name='Show/sample.mkv', size=30)])
        path.unlink()
        self.settle()
        self.assertEqual((self.client.removed, self.client.flags), ([HASH], [True]))

    def test_unselected_file_complete_on_disk_must_be_uploaded(self):
        # Complete on disk although unselected here (downloaded earlier, or written by another torrent with qB's
        # progress for this torrent still low): qB deleteFiles removes it, so it needs an upload too.
        self.config['delete_files'] = True
        f1 = self.episode()
        self.make('Show/Show.S01E02.mkv', 120, 1510)
        self.client.add(HASH, [f1, dict(name='Show/Show.S01E02.mkv', size=120, priority=0, progress=0.3),
                               dict(name='Show/partial.mkv', size=90, priority=0, progress=0.4)])
        self.settle()
        self.assertEqual(self.client.removed, [])
        self.assertIn('仍有 1/2 个有效文件未上传完成（例如：Show.S01E02.mkv）', self.row()['reason'])

    def test_real_file_under_a_pad_directory_is_not_padding(self):
        self.config['delete_files'] = True
        self.client.add(HASH, [self.episode(), dict(name='Show/.pad/bonus.mkv', size=40)])
        self.settle()
        self.assertEqual(self.client.removed, [])
        self.assertIn('bonus.mkv', self.row()['reason'])

    def test_unselected_file_change_restarts_the_quiet_period(self):
        # What the delete decision rests on (here: which files count) is part of the quiet-period identity.
        self.config['delete_files'] = True
        self.data['watchers'][0]['exclude_patterns'] = '*sample*'
        sample = self.make('Show/sample.mkv', 30, 1500)
        self.client.add(HASH, [self.episode(), dict(name='Show/sample.mkv', size=30, priority=0)])
        self.until_due()
        self.assertIn('保留下载数据', self.row()['reason'])
        sample.write_bytes(b'x' * 10)  # No longer a complete file: nothing to keep any more.
        self.tick()
        self.assertEqual(self.client.removed, [])
        self.settle()
        self.assertEqual((self.client.removed, self.client.flags), ([HASH], [True]))

    def test_excluded_name_with_an_inode_proven_upload_is_not_uncertain(self):
        self.config['delete_files'] = True
        self.data['watchers'][0]['exclude_patterns'] = '*sample*'
        f1 = self.episode()
        f2 = self.episode(name='Show/sample.mkv', size=30, mtime=1501, hlink='剧(2023)/extra.mkv', id=2)
        self.client.add(HASH, [f1, f2])
        self.settle()
        self.assertEqual((self.client.removed, self.client.flags), ([HASH], [True]))

    def test_path_alias_with_a_changed_version_blocks_data_deletion(self):
        # Two mappings for the same qB directory; the task's own view is gone, the other one shows a new version.
        alias = Path(self.tmp.name) / 'alias'
        alias.mkdir()
        self.config.update(enable_inode=False, delete_files=True,
                           path_mappings=[dict(local_path=str(alias), qb_path='/data'),
                                          dict(local_path=str(self.dl), qb_path='/data')])
        self.data['watchers'][0]['local_path'] = str(alias)
        self.add_task(alias / 'Show/a.mkv', 1, file_size=100, file_mtime=1500.0)
        self.make('Show/a.mkv', 100, 1600)
        self.client.add(HASH, [dict(name='Show/a.mkv', size=100)])
        self.settle()
        self.assertEqual(self.client.removed, [])
        self.assertIn('本地文件已被替换或修改', self.row()['reason'])

    def test_nested_mapping_reverse_lookup_must_round_trip(self):
        # /dl/special is its own mount (qB /extra): it is not qB's /data/special.
        special = self.dl / 'special'
        special.mkdir()
        self.config['path_mappings'].append(dict(local_path=str(special), qb_path='/extra'))
        self.config['delete_files'] = True
        f1 = self.episode(name='special/a.mkv')
        self.client.add(HASH, [f1])  # qB /data/special/a.mkv: no consistent local view, so no inode link.
        self.settle()
        self.assertEqual(self.client.removed, [])

    def test_nothing_to_verify_refuses_to_delete_data(self):
        self.config['delete_files'] = True
        self.config['ignore_extensions'] = ['.mkv']
        self.client.add(HASH, [self.episode()])
        self.settle()
        self.assertEqual(self.client.removed, [])
        self.assertIn('拒绝删除数据', self.row()['reason'])

    # ── delete_files: torrents sharing files (gate 3) ──

    def test_no_shared_files_deletes_data(self):
        self.config['delete_files'] = True
        self.client.add(HASH, [self.episode()])
        self.client.add(HASH_B, [dict(name='Other/x.mkv', size=5)], save_path='/elsewhere')
        self.settle()
        self.assertEqual((self.client.removed, self.client.flags), ([HASH], [True]))

    def test_fully_shared_torrent_keeps_data_and_last_one_deletes(self):
        self.config['delete_files'] = True
        f1 = self.episode()
        self.client.add(HASH, [f1])
        self.client.add(HASH_B, [f1])
        self.settle()
        self.assertEqual(self.client.removed, [HASH, HASH_B])
        self.assertEqual(self.client.flags, [False, True])
        self.assertIn('均被其他辅种共用', self.row(HASH)['reason'])

    def test_partially_shared_torrent_blocks_without_orphans(self):
        self.config['delete_files'] = True
        f1 = self.episode()
        source2 = self.make('Show/Show.S01E02.mkv', 120, 1510)
        linked = self.link(source2, '剧(2023)/Season 1/S01E02.mkv')
        self.add_task(linked, 2)
        self.hook(linked)
        linked.unlink()
        f2 = dict(name='Show/Show.S01E02.mkv', size=120)
        self.client.add(HASH, [f1, f2])          # season pack
        self.client.add(HASH_B, [f2])            # single-episode cross-seed
        self.settle()
        self.assertNotIn(HASH, self.client.removed)
        self.assertEqual(self.row(HASH)['status'], 'needs_inspection')
        self.assertEqual(self.row(HASH)['reason'], '与其他种子部分共用文件，需人工处理')
        self.assertEqual((self.client.removed, self.client.flags), ([HASH_B], [False]))
        self.wait(300)
        self.assertEqual(self.client.removed, [HASH_B])  # Block holds instead of re-checking every period.
        self.now += 900
        self.settle()
        self.assertEqual((self.client.removed, self.client.flags), ([HASH_B, HASH], [False, True]))

    def test_unselected_file_owned_by_peer_blocks_data_deletion(self):
        # qB deletes every file of the torrent on disk, priority 0 included: E02 here belongs to the peer.
        self.config['delete_files'] = True
        f1 = self.episode()
        f2 = dict(name='Show/Show.S01E02.mkv', size=120)
        self.make(f2['name'], 60, 1510)  # Unselected here; the peer is still downloading it.
        self.client.add(HASH, [f1, dict(f2, priority=0)])
        self.client.add(HASH_B, [f2], tags='', progress=0.5, state='downloading', amount_left=60)
        self.data['watchers'][0]['exclude_patterns'] = None
        self.settle()
        self.assertNotIn(HASH, self.client.removed)
        self.assertEqual(self.row(HASH)['reason'], '与其他种子部分共用文件，需人工处理')

    def test_nested_save_path_peer_is_detected(self):
        self.config['delete_files'] = True
        f1 = self.episode()
        self.client.add(HASH, [f1])
        self.client.add(HASH_B, [dict(name='Show.S01E01.mkv', size=100)], save_path='/data/Show')
        self.settle()
        self.assertEqual((self.client.removed, self.client.flags), ([HASH, HASH_B], [False, True]))

    def test_invalid_peer_file_list_aborts_deletion(self):
        self.config['delete_files'] = True
        self.client.add(HASH, [self.episode()])
        self.client.add(HASH_B, [dict(name='../escape.mkv', size=5)])
        self.settle()
        self.assertEqual(self.client.removed, [])
        self.assertIn('其他种子的文件清单无效', self.row(HASH)['reason'])

    def test_peer_query_failure_aborts_deletion(self):
        self.config['delete_files'] = True
        f1 = self.episode()
        self.client.add(HASH, [f1])
        self.client.add(HASH_B, [dict(name='Other/x.mkv', size=5)])
        def offline_during_scan(requested):
            if requested == HASH_B and self.client.deleting(HASH):
                raise QbError('offline')
        self.client.on_files = offline_during_scan
        self.settle()
        self.assertTrue(self.client.deleting(HASH))
        self.assertEqual(self.client.removed, [])
        self.assertTrue(self.state.meta('retry')['next_retry_at'])

    def test_cross_seed_without_our_padding_is_still_a_full_share(self):
        self.config['delete_files'] = True
        f1 = self.episode()
        self.client.add(HASH, [f1, dict(name='Show/_____padding_file_0_', size=16)])
        self.client.add(HASH_B, [f1])
        self.settle()
        self.assertEqual((self.client.removed, self.client.flags), ([HASH, HASH_B], [False, True]))

    def test_shared_padding_file_alone_blocks_data_deletion(self):
        # qB deletes padding files too: one shared with another torrent must not be removed under it.
        self.config['delete_files'] = True
        pad = dict(name='Show/_____padding_file_0_', size=16)
        self.client.add(HASH, [self.episode(), pad])
        self.client.add(HASH_B, [pad, dict(name='Show/other.mkv', size=9)])
        self.settle()
        self.assertNotIn(HASH, self.client.removed)
        self.assertEqual(self.row(HASH)['reason'], '与其他种子部分共用文件，需人工处理')

    def scan_changes(self, change, path_mode=False):
        """Something changes while the shared-file scan queries the peer: nothing may be deleted."""
        self.config['delete_files'] = True
        if path_mode:
            self.config['enable_inode'] = False
            self.data['watchers'][0]['local_path'] = str(self.dl)
            path = self.make('Show/a.mkv', 100, 1500)
            self.add_task(path, 1)
            self.client.add(HASH, [dict(name='Show/a.mkv', size=100)])
        else:
            self.client.add(HASH, [self.episode()])
        self.client.add(HASH_B, [dict(name='Other/x.mkv', size=5)])
        done = []
        def during_scan(requested):
            if requested == HASH_B and self.client.deleting(HASH) and not done:
                done.append(change())
        self.client.on_files = during_scan
        self.settle()
        self.assertTrue(done)
        self.assertEqual(self.client.removed, [])

    def test_local_file_replaced_during_peer_scan(self):
        self.scan_changes(lambda: os.utime(self.dl / 'Show/a.mkv', (1600, 1600)), path_mode=True)
        self.assertIn('本地文件已被替换或修改', self.row()['reason'])

    def test_download_restarted_during_peer_scan(self):
        self.scan_changes(lambda: self.client.torrents[0].update(progress=0.5, state='downloading', amount_left=50))
        self.assertEqual(self.row()['status'], 'waiting_download')

    def test_new_upload_task_during_peer_scan(self):
        def upload_again():
            first = self.data['tasks'][0]
            self.data['tasks'].append(dict(first, id=9, status='running', upload_target_id=1))
        self.scan_changes(upload_again)
        self.assertEqual(self.row()['status'], 'waiting_upload')

    def test_re_added_while_files_are_read_is_not_removed_without_delete_files(self):
        # Default mode (no data deletion) and keep-data paths re-check the generation right before removing too.
        for keep_data in (False, True):
            with self.subTest(keep_data=keep_data):
                self.setUp()
                self.config['delete_files'] = keep_data
                self.client.add(HASH, [self.episode(capture=not keep_data)])  # No capture: fingerprint, keep data.
                self.until_due()
                # Requests: this poll's listing, the first re-check, then the last re-check right before removal.
                self.on_nth_files(HASH, 3, lambda: self.client.torrents[0].update(
                    added_on=5000, state='downloading', tags='denied'))
                self.tick()
                self.assertEqual(self.client.removed, [])

    def test_tag_revoked_while_files_are_read_is_not_removed(self):
        self.config['required_tags'] = ['ok']
        self.client.add(HASH, [self.episode()], tags='ok')
        self.until_due()
        self.on_nth_files(HASH, 3, lambda: self.client.torrents[0].update(tags='other'))
        self.tick()
        self.assertEqual(self.client.removed, [])
        self.assertEqual(self.row()['status'], 'out_of_scope')

    def test_incomplete_identity_in_final_check_is_not_terminal(self):
        self.client.add(HASH, [self.episode()])
        self.until_due()
        answers = []
        def incomplete(result):
            answers.append(1)
            return [dict(t, added_on=0) for t in result] if len(answers) == 1 else result
        self.client.on_info_hashes = incomplete
        self.tick()
        self.assertEqual(self.client.removed, [])
        self.assertNotEqual(self.row()['status'], 'removed_externally')
        self.settle()
        self.assertEqual(self.client.removed, [HASH])

    def test_invalid_file_list_in_final_check_is_isolated(self):
        self.client.add(HASH, [self.episode()])
        self.until_due()
        good = copy.deepcopy(self.client.files[HASH])
        self.on_nth_files(HASH, 2, lambda: self.client.files.__setitem__(HASH, [dict(name='../bad', size=1)]))
        self.tick()
        self.assertEqual(self.client.removed, [])
        self.assertEqual((self.monitor.error, self.state.meta('retry')), ('', {}))
        self.assertIn('最终复核时种子清单或任务字段无效', [d['reason'] for d in self.state.meta('diagnostics')])
        self.client.files[HASH] = good
        self.settle()
        self.assertEqual(self.client.removed, [HASH])

    def test_slow_peer_scan_does_not_restart_the_quiet_period(self):
        # The re-checks of one deletion attempt are continuous watching, however long the scan takes.
        self.config['delete_files'] = True
        self.client.add(HASH, [self.episode()])
        self.client.add(HASH_B, [dict(name='Other/x.mkv', size=5)])
        self.until_due()
        slowed = []
        def slow(requested):
            if requested == HASH_B and self.client.deleting(HASH) and not slowed:
                slowed.append(1)  # This one scan takes two minutes.
                self.mono += 120
                self.now += 120
        self.client.on_files = slow
        self.tick()
        self.assertTrue(slowed)
        self.assertEqual((self.client.removed, self.client.flags), ([HASH], [True]))

    def test_slow_polls_still_finish_the_quiet_period(self):
        # Each poll takes 40 s (huge task history, slow NAS): still continuous observation, not a gap.
        def slow_host():
            self.mono += 40
            self.now += 40
            return copy.deepcopy(self.data)
        self.monitor.read_host = slow_host
        self.client.add(HASH, [self.episode()])
        for _ in range(6):
            self.tick()
        self.assertEqual(self.client.removed, [HASH])

    def test_torrent_added_inside_the_batch_does_not_hold_fingerprint_links(self):
        f1 = self.episode(capture=False)
        self.client.add(HASH, [f1])
        self.client.add(HASH_B, [dict(name='B/x.mkv', size=5)])  # The rotation cursor ends on HASH_B.
        self.until_due()
        self.client.add('ab' * 20, [dict(name='C/y.mkv', size=6)])  # Evaluated after HASH in the same batch.
        self.tick()
        self.assertEqual(self.client.removed, [HASH])

    def test_torrent_without_valid_identity_is_still_indexed(self):
        f1 = self.episode(capture=False)
        self.client.add(HASH, [f1])
        self.client.add(HASH_B, [dict(name='B/x.mkv', size=5)], added_on=0)  # Never evaluated, still indexed.
        self.settle()
        self.assertEqual(self.client.removed, [HASH])

    def test_poll_cost_does_not_grow_with_torrents_times_tasks(self):
        import qb_monitor
        for i in range(200):
            self.data['tasks'].append(dict(id=1000 + i, watch_rule_id=1, upload_target_id=1, drive_config_id=1,
                                           local_path=f'{self.hlink}/old/{i}.mkv', remote_path=f'/old/{i}.mkv',
                                           file_size=7000 + i, file_mtime=1.0, status='success', created_at=200,
                                           origin_type='watcher'))
        for i in range(30):
            self.client.add(f'{i:040x}', [dict(name=f'T{i}/x.mkv', size=10 + i)])
        calls = []
        original = qb_monitor.mapped_path
        def counted(*args):
            calls.append(1)
            return original(*args)
        qb_monitor.mapped_path = counted
        try:
            self.tick(0)
        finally:
            qb_monitor.mapped_path = original
        self.assertLess(len(calls), 400)  # Once per task, not once per task per torrent (6000).

    def test_same_hash_re_added_during_peer_scan_is_not_deleted(self):
        self.config['delete_files'] = True
        self.client.add(HASH, [self.episode()])
        self.client.add(HASH_B, [dict(name='Other/x.mkv', size=5)])

        def re_add(hash_value):
            if hash_value == HASH_B and self.client.deleting(HASH) and self.client.torrents[0]['added_on'] == 100:
                self.client.torrents[0].update(added_on=5000, save_path='/data/again')
        self.client.on_files = re_add
        self.settle()
        self.assertEqual(self.client.removed, [])
        self.assertTrue(self.client.deleting(HASH))
        self.assertIn('removed_externally', {r['status'] for r in self.state.rows() if r['hash'] == HASH})

    def test_torrents_vanishing_between_queries_never_pause_the_monitor(self):
        # qB answers 404 for a hash removed between torrents/info and torrents/files.
        self.config['delete_files'] = True
        self.client.add(HASH, [self.episode()])
        self.client.add(HASH_B, [dict(name='Other/x.mkv', size=5)])
        self.client.vanished.add(HASH_B)
        self.settle()
        self.assertEqual(self.client.removed, [])
        self.assertTrue(self.client.deleting(HASH))  # The peer scan hit the 404 and gave up this attempt.
        self.assertEqual((self.monitor.error, self.state.meta('retry')), ('', {}))
        self.assertIn('种子在查询期间已被移除，下轮重新核对', [d['reason'] for d in self.state.meta('diagnostics')])
        self.client.torrents = [t for t in self.client.torrents if t['hash'] != HASH_B]
        self.tick()
        self.assertEqual((self.client.removed, self.client.flags), ([HASH], [True]))

    # ── scope, terminal states, retention ──

    def test_tag_whitelist(self):
        self.config['required_tags'] = ['已链接-*']
        self.client.add(HASH, [self.episode()], tags='其他')
        self.tick(0)
        self.assertEqual(self.state.rows(), [])
        self.client.torrents[0]['tags'] = '已链接-沧元图, 其他'
        self.tick(0)
        self.wait(50)
        # Unrelated tag churn by other tools must not restart the quiet period.
        self.client.torrents[0]['tags'] = '已链接-沧元图, 刷流'
        self.tick()
        self.assertEqual(self.client.removed, [HASH])

    def test_tag_removed_moves_candidate_out_of_scope(self):
        self.config['required_tags'] = ['已链接-沧元图']
        self.client.add(HASH, [self.episode()], tags='已链接-沧元图')
        self.tick(0)
        self.client.torrents[0]['tags'] = ''
        self.tick()
        self.assertEqual(self.row()['status'], 'out_of_scope')
        self.wait(120)
        self.assertEqual(self.client.removed, [])

    def test_externally_removed_is_terminal_and_clearable(self):
        self.client.add(HASH, [self.episode()])
        self.tick(0)
        self.client.torrents = []
        self.tick()
        row = self.row()
        self.assertEqual(row['status'], 'removed_externally')
        self.assertEqual(list(self.state.active()), [])
        self.wait(60)
        self.assertEqual(self.row()['updated'], row['updated'])  # Not rewritten on every poll.
        self.assertEqual(self.state.stats()['counts'], {'removed_externally': 1})
        self.state.clear_completed()
        self.assertEqual(self.state.rows(), [])

    def test_invalid_identity_during_reconcile_is_isolated(self):
        self.client.add(HASH, [self.episode()])
        self.tick(0)
        self.client.torrents[0]['added_on'] = 0
        self.tick()
        self.assertEqual(self.monitor.error, '')
        self.assertEqual(self.state.meta('retry'), {})
        self.assertTrue(any(d['hash'] == HASH for d in self.state.meta('diagnostics')))

    def test_inode_retention_keeps_versions_of_active_candidates(self):
        self.client.add(HASH, [self.episode()])
        self.tick(0)
        task = self.row()['tasks'][0]
        st = SimpleNamespace(st_dev=1, st_ino=2, st_nlink=1)
        self.state.record_inodes([(('/gone/old.mkv', 1, 1.0), st)], 'poll', 0)
        with sqlite3.connect(self.state.path) as db:
            db.execute('UPDATE file_inodes SET observed_at=0')
        self.state.prune(100 * 86400)
        versions = self.state.inode_versions()
        self.assertIn((task['local_path'], task['file_size'], task['file_mtime']), versions)
        self.assertNotIn(('/gone/old.mkv', 1, 1.0), versions)

    def test_hook_waits_for_a_held_write_lock_and_never_creates_a_database(self):
        import threading
        source = self.make('Show/a.mkv', 100, 1500)
        db = sqlite3.connect(self.state.path, timeout=1, check_same_thread=False)
        db.execute('BEGIN IMMEDIATE')
        timer = threading.Timer(1.0, db.rollback)
        timer.start()
        try:
            self.assertEqual(self.state.hook_capture({'local_path': str(source), 'file_size': 100}, self.now), 'captured')
        finally:
            timer.join()
            db.close()
        db = sqlite3.connect(self.state.path, timeout=1)
        db.execute('BEGIN IMMEDIATE')
        try:
            started = time.monotonic()
            with self.assertRaises(sqlite3.OperationalError):
                State(self.state.path.parent, migrate=False, lock_timeout=0.3).hook_capture(
                    {'local_path': str(source), 'file_size': 100}, self.now)
            self.assertLess(time.monotonic() - started, 5)
        finally:
            db.close()
        empty = Path(self.tmp.name) / 'empty'
        empty.mkdir()
        with self.assertRaises(sqlite3.OperationalError):
            State(empty, migrate=False).hook_capture({'local_path': str(source), 'file_size': 100})
        self.assertEqual(list(empty.iterdir()), [])

    def test_schema_stays_version_one_and_upgrades_old_database(self):
        directory = Path(self.tmp.name) / 'old'
        directory.mkdir()
        with sqlite3.connect(directory / 'state.sqlite3') as db:
            db.execute('CREATE TABLE metadata (key TEXT PRIMARY KEY, value TEXT NOT NULL)')
            db.execute('CREATE TABLE candidates (key TEXT PRIMARY KEY, status TEXT NOT NULL, updated REAL NOT NULL, data TEXT NOT NULL)')
            db.execute("INSERT INTO candidates VALUES ('k', 'quiet', 1, '{\"key\": \"k\"}')")
            db.execute('PRAGMA user_version=1')
        state = State(directory)
        self.assertEqual(state.get('k'), {'key': 'k'})
        self.assertEqual(state.inode_count(), 0)
        with sqlite3.connect(state.path) as db:
            self.assertEqual(db.execute('PRAGMA user_version').fetchone()[0], 1)


if __name__ == '__main__':
    unittest.main()
