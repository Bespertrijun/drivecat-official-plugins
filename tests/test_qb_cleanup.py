import importlib.util
import json
import logging
import os
import sqlite3
import sys
import tempfile
import time
import types
import unittest
import urllib.error
import ssl
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from unittest.mock import MagicMock, patch
from urllib.parse import parse_qs

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / 'plugins/qb-cleanup'))
from qb_cleanup import (DEFAULT_IGNORE_EXTENSIONS, QbClient, QbError, absolute_path, mapped_path, parse_tags,
                        qb_to_local_paths, tag_matches, torrent_files, watcher_excludes, watcher_patterns)
from devrt import stubs
watch_models = types.ModuleType('app.models.watch')
watch_models.WatchRule = stubs.WatchRule
watch_models.UploadTarget = stubs.UploadTarget
watch_models.UploadTask = stubs.UploadTask
sys.modules['app.models.watch'] = watch_models

# Same SDK injection as devrt.server; no production host imports needed.
sys.modules.setdefault('app', types.ModuleType('app'))
sys.modules.setdefault('app.plugin', types.ModuleType('app.plugin'))
sys.modules['app.plugin.base'] = stubs
spec = importlib.util.spec_from_file_location('qb_plugin_test', ROOT / 'plugins/qb-cleanup/main.py')
plugin = importlib.util.module_from_spec(spec)
sys.modules[spec.name] = plugin
spec.loader.exec_module(plugin)

HASH = 'a' * 40
CONFIG = {'enabled': True, 'base_url': 'http://qb:8080', 'username': 'admin', 'password': 'secret',
          'watcher_ids': [1], 'poll_seconds': 10, 'quiet_seconds': 60, 'timeout_seconds': 5, 'path_mappings': [{'local_path': '/downloads', 'qb_path': '/data'}]}
EVENT = {'source': 'watcher', 'action': 'delete', 'success': True, 'local_path': '/downloads/show/one.mkv'}


class CleanupTests(unittest.TestCase):
    def test_http_login_cookie_lookup_and_delete(self):
        calls = []

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *args):
                pass

            def do_POST(self):
                body = parse_qs(self.rfile.read(int(self.headers['Content-Length'])).decode())
                calls.append((self.path, body, self.headers.get('Cookie')))
                self.send_response(200)
                if self.path.endswith('/login'):
                    self.send_header('Set-Cookie', 'SID=test-session; Path=/; HttpOnly')
                self.end_headers()
                self.wfile.write(b'Ok.' if self.path.endswith('/login') else b'')

            def do_GET(self):
                calls.append((self.path, None, self.headers.get('Cookie')))
                if self.path.endswith('/info'):
                    body = [{'hash': HASH, 'save_path': '/data', 'content_path': '/data/show'}]
                else:
                    body = [{'name': 'show/one.mkv'}, {'name': 'show/two.mkv'}]
                self.send_response(200)
                self.end_headers()
                self.wfile.write(json.dumps(body).encode())

        server = ThreadingHTTPServer(('127.0.0.1', 0), Handler)
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            config = {**CONFIG, 'base_url': f'http://127.0.0.1:{server.server_port}'}
            client = QbClient(config)
            client.login()
            self.assertEqual(client.json('torrents/info')[0]['hash'], HASH)
            client.remove([HASH])
        finally:
            server.shutdown()
            server.server_close()
            thread.join()
        self.assertEqual(calls[0][1], {'username': ['admin'], 'password': ['secret']})
        self.assertTrue(all(call[2] == 'SID=test-session' for call in calls[1:]))
        self.assertEqual(calls[-1][0], '/api/v2/torrents/delete')
        self.assertEqual(calls[-1][1], {'hashes': [HASH], 'deleteFiles': ['false']})

    def test_mapping_boundaries_and_longest_prefix(self):
        maps = CONFIG['path_mappings'] + [{'local_path': '/downloads/show', 'qb_path': '/special'}]
        self.assertEqual(mapped_path('/downloads/show/one.mkv', maps), '/special/one.mkv')
        self.assertIsNone(mapped_path('/downloads2/one.mkv', maps))
        self.assertEqual(mapped_path('/downloads/文件 空格.mkv', maps), '/data/文件 空格.mkv')
        for path in ['relative', '/downloads/../x', 'C:\\data', '/data\\x']:
            with self.assertRaises(ValueError):
                absolute_path(path)

    def test_file_paths_and_unsafe_names(self):
        self.assertEqual(torrent_files({'save_path': '/data'}, [{'name': '目录/a.mkv', 'size': 10}]), {'/data/目录/a.mkv': 10})
        for name in ['/data/a.mkv', '../a.mkv', 'x/../a.mkv']:
            with self.assertRaises(ValueError):
                torrent_files({'save_path': '/data'}, [{'name': name, 'size': 10}])

    def test_delete_is_form_post_and_never_deletes_data(self):
        client = QbClient(CONFIG)
        client.opener = MagicMock()
        client.opener.open.return_value.__enter__.return_value.read.return_value = b''
        client.remove([HASH])
        req = client.opener.open.call_args.args[0]
        self.assertEqual(req.get_method(), 'POST')
        self.assertEqual(req.full_url, 'http://qb:8080/api/v2/torrents/delete')
        self.assertEqual(parse_qs(req.data.decode()), {'hashes': [HASH], 'deleteFiles': ['false']})
        self.assertEqual(req.headers['Origin'], 'http://qb:8080')
        client.remove([])
        self.assertEqual(client.opener.open.call_count, 1)
        with self.assertRaises(QbError):
            client.remove(['all'])

    def test_delete_files_only_when_explicitly_true(self):
        client = QbClient(CONFIG)
        client.opener = MagicMock()
        client.opener.open.return_value.__enter__.return_value.read.return_value = b''
        for flag, expected in [(True, 'true'), (False, 'false'), ('yes', 'false'), (1, 'false')]:
            client.remove([HASH], delete_files=flag)
            req = client.opener.open.call_args.args[0]
            self.assertEqual(parse_qs(req.data.decode())['deleteFiles'], [expected])

    def test_reverse_mapping_longest_prefix_and_aliases(self):
        mappings = [{'local_path': '/watcher1/1', 'qb_path': '/download/1'},
                    {'local_path': '/watcher1/anime', 'qb_path': '/download/1/新番'}]
        self.assertEqual(qb_to_local_paths('/download/1/新番/a/b.mkv', mappings), ['/watcher1/anime/a/b.mkv'])
        self.assertEqual(qb_to_local_paths('/download/1/电影/c.mkv', mappings), ['/watcher1/1/电影/c.mkv'])
        self.assertEqual(qb_to_local_paths('/download/10/c.mkv', mappings), [])
        aliases = mappings + [{'local_path': '/other', 'qb_path': '/download/1'}]
        self.assertEqual(sorted(qb_to_local_paths('/download/1/x.mkv', aliases)), ['/other/x.mkv', '/watcher1/1/x.mkv'])
        # Nested local mount mapped elsewhere: /dl/special/a.mkv is qB's /extra/a.mkv, not /data/special/a.mkv.
        nested = [{'local_path': '/dl', 'qb_path': '/data'}, {'local_path': '/dl/special', 'qb_path': '/extra'}]
        self.assertEqual(qb_to_local_paths('/data/special/a.mkv', nested), [])
        self.assertEqual(qb_to_local_paths('/extra/a.mkv', nested), ['/dl/special/a.mkv'])
        self.assertEqual(qb_to_local_paths('/data/a.mkv', nested), ['/dl/a.mkv'])

    def test_host_exclude_semantics_and_tags(self):
        self.assertEqual(watcher_patterns(' *.nfo, ,*.jpg ,'), ['*.nfo', '*.jpg'])
        self.assertEqual(watcher_patterns('*.nfo\n*.mkv'), ['*.nfo\n*.mkv'])  # The host never splits on newlines.
        self.assertEqual(watcher_patterns(None), [])
        self.assertTrue(watcher_excludes('/d/Show/a.nfo', ['*.nfo']))
        self.assertFalse(watcher_excludes('/d/Show/Extras/a.mkv', ['*Extras*']))  # Basename only.
        self.assertFalse(watcher_excludes('/d/a.NFO', ['*.nfo']))  # Case-sensitive like the host on Linux.
        self.assertEqual(parse_tags('已链接-沧元图, 刷流,,'), ['已链接-沧元图', '刷流'])
        self.assertTrue(tag_matches(['已链接-沧元图'], ['已链接-*']))
        self.assertTrue(tag_matches(['a'], []))
        self.assertTrue(tag_matches(['b'], ['a', 'b']))
        self.assertFalse(tag_matches(['已链接'], ['已链接-*']))
        self.assertFalse(tag_matches([], ['*']))
        self.assertNotIn('.ass', DEFAULT_IGNORE_EXTENSIONS)
        self.assertNotIn('.srt', DEFAULT_IGNORE_EXTENSIONS)

    def test_failed_login(self):
        client = QbClient(CONFIG)
        with patch.object(client, 'request', return_value='Fails.'):
            with self.assertRaises(QbError):
                client.login()


    def test_session_expiry_reauthenticates_only_once(self):
        client = QbClient(CONFIG)
        response = MagicMock()
        response.__enter__.return_value.read.return_value = b'[]'
        client.opener.open = MagicMock(side_effect=[urllib.error.HTTPError('url', 403, 'expired', {}, None), response])
        client.login = MagicMock()
        self.assertEqual(client.json('torrents/info'), [])
        client.login.assert_called_once()
        client.opener.open = MagicMock(side_effect=urllib.error.HTTPError('url', 403, 'banned', {}, None))
        with self.assertRaises(QbError) as error:
            client.json('torrents/info')
        self.assertTrue(error.exception.permanent)
        self.assertEqual(client.opener.open.call_count, 2)

    def test_http_failure_classification(self):
        for code, permanent in [(302, True), (500, False), (503, False), (429, False), (404, True), (401, True)]:
            client = QbClient(CONFIG)
            client.opener.open = MagicMock(side_effect=urllib.error.HTTPError('url', code, 'error', {}, None))
            with self.assertRaises(QbError) as error:
                client.login()
            self.assertEqual(error.exception.permanent, permanent)
        client.opener.open = MagicMock(side_effect=urllib.error.URLError(ssl.SSLCertVerificationError('invalid')))
        with self.assertRaises(QbError) as error:
            client.login()
        self.assertTrue(error.exception.permanent)
        client.opener.open = MagicMock(side_effect=TimeoutError())
        with self.assertRaises(QbError) as error:
            client.login()
        self.assertFalse(error.exception.permanent)


class ConfigApiTests(unittest.TestCase):
    def setUp(self):
        from fastapi import FastAPI
        from fastapi.testclient import TestClient
        import asyncio
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.app = FastAPI()
        self.context = stubs.PluginContext('qb-test', ['fs.read', 'fs.write', 'db.read'], self.app,
                                           self.temp.name, logging.getLogger(__name__), None)
        self.context.hooks = MagicMock()
        self.instance = plugin.QbCleanupPlugin()
        self.context.register_job = MagicMock()
        asyncio.run(self.instance.on_load(self.context))
        self.client = TestClient(self.app)
        self.prefix = '/api/plugins/qb-test/qb-cleanup'

    def test_password_redacted_preserved_and_cleared(self):
        response = self.client.post(self.prefix + '/config', json=CONFIG)
        self.assertEqual(response.status_code, 200)
        self.assertNotIn('password', response.json()['config'])
        self.assertTrue(response.json()['config']['password_set'])
        for value in [None, '']:
            self.client.post(self.prefix + '/config', json={**CONFIG, 'password': value})
            stored = plugin.load_config(self.context.get_fs().root)
            self.assertEqual(stored['password'], 'secret' if value is None else '')
        self.assertNotIn('password', self.client.get(self.prefix + '/config').json()['config'])
        self.assertEqual((Path(self.context.get_fs().root) / 'config.json').stat().st_mode & 0o777, 0o600)

    def test_invalid_config_rejected(self):
        for update in [{'base_url': 'file:///etc/passwd'}, {'base_url': 'http://user:pw@host'},
                       {'timeout_seconds': 0}, {'path_mappings': []}, {'watcher_ids': []}, {'quiet_seconds': 0},
                       {'path_mappings': CONFIG['path_mappings'] * 2}]:
            self.assertEqual(self.client.post(self.prefix + '/config', json={**CONFIG, **update}).status_code, 422)

    def test_test_connection_never_deletes_or_saves(self):
        with patch.object(plugin, 'QbClient') as factory:
            factory.return_value.request.return_value = 'v5.0.0'
            response = self.client.post(self.prefix + '/test', json=CONFIG)
            self.assertEqual(response.json(), {'ok': True, 'version': 'v5.0.0'})
            factory.return_value.remove.assert_not_called()
        self.assertFalse((Path(self.context.get_fs().root) / 'config.json').exists())

    def test_existing_scheduler_registration_and_before_upload_hook(self):
        # The plugin no longer runs hook-free: before_upload captures hardlink inodes (user-approved change).
        self.context.hooks.register.assert_called_once()
        name, handler = self.context.hooks.register.call_args.args
        self.assertEqual(name, 'before_upload')
        self.assertIs(handler.func, plugin.before_upload)
        self.assertEqual(handler.args, (str(self.context.get_fs().root),))
        self.assertEqual(self.context.hooks.register.call_args.kwargs, {'plugin_id': 'qb-test'})
        self.context.register_job.assert_called_once()
        self.assertEqual(self.context.register_job.call_args.args[0], 'monitor')

    def test_trial_config_migrates_disabled(self):
        directory = self.context.get_fs().root
        old = {k: v for k, v in CONFIG.items() if k != 'watcher_ids'}
        (Path(directory) / 'config.json').write_text(json.dumps(old))
        self.assertFalse(plugin.load_config(directory)['enabled'])

    def test_status_and_history(self):
        self.assertEqual(self.client.get(self.prefix + '/status').status_code, 200)
        self.assertEqual(self.client.post(self.prefix + '/history/clear').status_code, 200)
        self.assertEqual(self.client.post(self.prefix + '/cancel/unknown').status_code, 404)

    def test_new_fields_default_for_old_config_and_validate(self):
        directory = self.context.get_fs().root
        (Path(directory) / 'config.json').write_text(json.dumps(CONFIG))
        loaded = plugin.load_config(directory)
        self.assertEqual((loaded['enable_inode'], loaded['delete_files'], loaded['required_tags']), (False, False, []))
        self.assertEqual(loaded['ignore_extensions'], list(DEFAULT_IGNORE_EXTENSIONS))
        body = {**CONFIG, 'ignore_extensions': ['NFO', ' .Jpg ', 'nfo', ''], 'required_tags': [' 已链接-* ', '已链接-*', '']}
        config = self.client.post(self.prefix + '/config', json=body).json()['config']
        self.assertEqual(config['ignore_extensions'], ['.nfo', '.jpg'])
        self.assertEqual(config['required_tags'], ['已链接-*'])
        duplicate = CONFIG['path_mappings'] + [{'local_path': '/other', 'qb_path': '/data'}]
        for update in [{'ignore_extensions': ['a/b']}, {'required_tags': ['a,b']},
                       {'enable_inode': True, 'path_mappings': duplicate}]:
            self.assertEqual(self.client.post(self.prefix + '/config', json={**CONFIG, **update}).status_code, 422)
        # Path-only mode keeps accepting aliases (the monitor blocks them as ambiguous instead).
        self.assertEqual(self.client.post(self.prefix + '/config', json={**CONFIG, 'path_mappings': duplicate}).status_code, 200)

    def test_save_returns_non_blocking_warnings(self):
        watchers = [{'id': 1, 'name': '新番', 'local_path': '/watcher1/hlink'}]
        with patch.object(plugin, 'host_snapshot', return_value={'watchers': watchers, 'targets': [], 'tasks': []}):
            warnings = self.client.post(self.prefix + '/config', json=CONFIG).json()['warnings']
            self.assertEqual(len(warnings), 1)
            self.assertIn('/watcher1/hlink', warnings[0])
            body = {**CONFIG, 'enable_inode': True, 'delete_files': True, 'ignore_extensions': []}
            warnings = self.client.post(self.prefix + '/config', json=body).json()['warnings']
            self.assertEqual(len(warnings), 1)
            self.assertIn('忽略后缀为空', warnings[0])
        with patch.object(plugin, 'host_snapshot', side_effect=RuntimeError('db')):
            response = self.client.post(self.prefix + '/config', json=CONFIG)
            self.assertEqual((response.status_code, response.json()['warnings']), (200, []))

    def test_mapping_check_samples_newest_eligible_tasks(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        dl = Path(temp.name) / 'dl'
        (dl / 'show').mkdir(parents=True)
        media = dl / 'show' / 'ep.mkv'
        media.write_bytes(b'x' * 20)
        os.utime(media, (1500, 1500))
        watchers = [{'id': 1, 'name': 'hlink', 'local_path': '/hlink', 'is_enabled': True, 'post_action': 'delete'},
                    {'id': 2, 'name': 'keep', 'local_path': '/hlink', 'is_enabled': True, 'post_action': 'keep'}]
        def task(i, **kw):
            return dict(dict(id=i, watch_rule_id=1, upload_target_id=1, local_path=f'/hlink/{i}.mkv', file_size=5,
                             file_mtime=10, status='success', created_at=200, origin_type='watcher'), **kw)
        tasks = [task(i) for i in range(1, 121)]
        tasks += [task(500, watch_rule_id=2), task(501, origin_type='manual'),
                  task(130, local_path='/hlink/renamed.mkv', file_size=20, file_mtime=1500.0)]
        host = {'watchers': watchers, 'targets': [], 'tasks': tasks}
        fake = MagicMock()
        torrents = [{'hash': HASH, 'save_path': '/data', 'name': 'ok'}, {'hash': 'c' * 40, 'save_path': '/data', 'name': 'bad'}]
        files = {HASH: [{'name': 'show/ep.mkv', 'size': 20}], 'c' * 40: [{'name': '../x', 'size': 1}]}
        fake.json.side_effect = lambda endpoint, query=None: torrents if endpoint == 'torrents/info' else files[query['hash']]
        config = {**CONFIG, 'watcher_ids': [1, 2], 'enable_inode': True,
                  'path_mappings': [{'local_path': str(dl), 'qb_path': '/data'}]}
        self.client.post(self.prefix + '/config', json=config)
        with patch.object(plugin, 'host_snapshot', return_value=host), patch.object(plugin, 'QbClient', return_value=fake):
            result = self.client.post(self.prefix + '/mapping/check').json()
        self.assertTrue(result['ok'], result)
        self.assertEqual(len(result['samples']), 100)
        self.assertTrue(result['partial'])
        first = result['samples'][0]
        self.assertEqual((first['local_path'], first['match_kind'], first['qb_path']),
                         ('/hlink/renamed.mkv', 'fingerprint', '/data/show/ep.mkv'))
        self.assertEqual(result['samples'][1]['local_path'], '/hlink/120.mkv')
        self.assertEqual(result['samples'][1]['match_kind'], 'no_inode')
        self.assertFalse(any(s['local_path'] in ('/hlink/500.mkv', '/hlink/501.mkv') for s in result['samples']))
        self.assertEqual([d['name'] for d in result['diagnostics']], ['bad'])
        self.assertIn('hook_probe', result)
        self.assertEqual(result['inode_count'], 0)


class HookTests(unittest.TestCase):
    """before_upload runs in the host sandbox process: it must never raise and never modify ctx.data."""

    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.directory = Path(self.temp.name) / 'data'
        self.directory.mkdir()
        self.state = plugin.State(self.directory)
        self.media = Path(self.temp.name) / 'hlink' / 'S01E01.mkv'
        self.media.parent.mkdir()
        self.media.write_bytes(b'x' * 64)
        self.payload = {'local_path': str(self.media), 'remote_path': '/影视/S01E01.mkv', 'filename': 'S01E01.mkv',
                        'drive_config_id': 1, 'drive_name': '115', 'drive_type': '115', 'file_size': 64}

    def write_config(self, **kw):
        (self.directory / 'config.json').write_text(json.dumps({**CONFIG, 'enable_inode': True, **kw}))

    def dispatch(self, data=None):
        ctx = stubs.HookContext(hook_name='before_upload', data=dict(data or self.payload))
        before = dict(ctx.data)
        self.assertIsNone(plugin.before_upload(str(self.directory), ctx))
        self.assertEqual(ctx.data, before)

    def test_captures_version_inode_from_host_payload(self):
        self.write_config()
        self.dispatch()
        self.dispatch()
        st = os.stat(self.media)
        self.assertEqual(self.state.inode_versions(), {(str(self.media), 64, st.st_mtime): {(st.st_dev, st.st_ino)}})
        probe = self.state.meta('hook_probe')
        self.assertEqual((probe['calls'], probe['captured'], probe.get('missed', 0)), (2, 2, 0))
        self.assertNotIn(str(self.media), json.dumps(probe))  # Keys and counts only, no paths.

    def test_skips_without_writing_when_not_enabled(self):
        self.dispatch()  # No config saved yet.
        self.write_config(enable_inode=False)
        self.dispatch()
        self.write_config(enabled=False)
        self.dispatch()
        old = {k: v for k, v in CONFIG.items() if k != 'watcher_ids'}
        (self.directory / 'config.json').write_text(json.dumps({**old, 'enable_inode': True}))
        self.dispatch()
        self.assertIsNone(self.state.meta('hook_probe'))
        self.assertEqual(self.state.inode_count(), 0)

    def test_busy_database_skips_capture_within_hook_budget(self):
        self.write_config()
        db = sqlite3.connect(self.state.path, timeout=1)
        db.execute('BEGIN IMMEDIATE')
        try:
            started = time.monotonic()
            self.dispatch()
            self.assertLess(time.monotonic() - started, 5)  # Far inside the host's 30 s hook budget.
        finally:
            db.close()
        self.assertEqual(self.state.inode_count(), 0)
        self.dispatch()  # Lock released: captured normally.
        self.assertEqual(self.state.inode_count(), 1)

    def test_misses_are_counted_and_errors_never_raise(self):
        self.write_config()
        self.dispatch({**self.payload, 'file_size': 65})
        self.dispatch({**self.payload, 'local_path': str(self.media) + '.gone'})
        self.dispatch({k: v for k, v in self.payload.items() if k != 'local_path'})
        self.dispatch({**self.payload, 'local_path': str(self.media.parent)})
        probe = self.state.meta('hook_probe')
        self.assertEqual((probe['calls'], probe.get('captured', 0), probe['missed']), (4, 0, 4))
        self.assertEqual(probe['last_miss_reason'], 'not_regular_file')
        self.assertEqual(self.state.inode_count(), 0)
        (self.directory / 'config.json').write_text('{broken')
        self.dispatch()
        self.write_config()
        with sqlite3.connect(self.state.path) as db:
            db.execute('DROP TABLE file_inodes')
        self.dispatch()  # Storage failure is logged, not raised (3 raises would auto-disable the plugin).


if __name__ == '__main__':
    unittest.main()
