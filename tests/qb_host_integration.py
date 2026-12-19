"""Run separately: python tests/qb_host_integration.py /path/to/DriveCat/backend.

Uses real host models/DbProxy and SQLAlchemyJobStore; only temporary databases. The before_upload hook is
dispatched through the real HookDispatcher + process PluginSandbox with the host's actual payload fields.
"""
import asyncio
import importlib.util
import json
import os
import shutil
import sys
import tempfile
from datetime import datetime, timezone
from pathlib import Path
from unittest.mock import MagicMock

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, sys.argv[1])
from fastapi import FastAPI
from sqlalchemy import create_engine, event
from sqlalchemy.orm import sessionmaker
from app.models.balance import BalanceRule, BalanceRuleMember
from app.models.watch import WatchRule, UploadTask, UploadTarget
from app.plugin.base import HookContext, PluginContext
from app.plugin.hooks import HookDispatcher
from app.plugin.sandbox import PluginSandbox
from app.core.scheduler import init_scheduler
from loguru import logger as host_logger



async def run():
    with tempfile.TemporaryDirectory() as directory:
        # Distribution builds inject version from the tag; emulate that packaging step only.
        package = Path(directory) / 'plugin'
        shutil.copytree(ROOT / 'plugins/qb-cleanup', package, ignore=shutil.ignore_patterns('__pycache__'))
        manifest = json.loads((package / 'manifest.json').read_text())
        (package / 'manifest.json').write_text(json.dumps({**manifest, 'version': '0.0.0'}))
        spec = importlib.util.spec_from_file_location('qb_host_integration_plugin', package / 'main.py')
        module = importlib.util.module_from_spec(spec)
        sys.modules[spec.name] = module
        spec.loader.exec_module(module)
        engine = create_engine('sqlite:///' + directory + '/host.sqlite3')
        for model in [WatchRule, UploadTarget, UploadTask, BalanceRule, BalanceRuleMember]:
            model.__table__.create(engine)
        factory = sessionmaker(bind=engine)
        with factory() as db:
            db.add(WatchRule(id=1, name='demo', local_path='/downloads', post_action='delete', is_enabled=True))
            db.add(UploadTarget(id=1, watch_rule_id=1, is_enabled=True, remote_path='/', target_type='drive',
                                drive_config_id=1))
            db.add(UploadTarget(id=2, watch_rule_id=1, is_enabled=True, remote_path='/', target_type='balance_group',
                                balance_rule_id=7))
            db.add(BalanceRule(id=7, name='group'))
            db.add(BalanceRule(id=8, name='other'))
            for member_id, (rule_id, drive_id) in enumerate([(7, 4), (7, 3), (8, 9)], 1):
                db.add(BalanceRuleMember(id=member_id, balance_rule_id=rule_id, drive_config_id=drive_id))
            for i in range(1, 1003):
                db.add(UploadTask(id=i, watch_rule_id=1, upload_target_id=1, drive_config_id=1,
                                  local_path=f'/downloads/{i}.mkv',
                                  file_size=100, file_mtime=100, status='success', origin_type='watcher',
                                  remote_path='/', created_at=datetime.now(timezone.utc)))
            db.commit()
        statements = []
        @event.listens_for(engine, 'before_cursor_execute')
        def record(conn, cursor, statement, params, context, executemany):
            statements.append(statement)
        context = PluginContext('qb-integration', hooks=MagicMock(), permissions=['db.read','fs.read','fs.write'],
                                db_factory=factory, app=FastAPI(), plugin_data_dir=directory)
        scheduler = init_scheduler('sqlite:///' + directory + '/jobs.sqlite3')
        scheduler.start(paused=True)
        plugin = module.QbCleanupPlugin()
        await plugin.on_load(context)
        snapshot = module.host_snapshot(context, [1])
        assert len(snapshot['tasks']) == 1002, 'pagination lost records'
        assert snapshot['tasks'][0]['created_at'] > 0
        assert snapshot['tasks'][0]['drive_config_id'] == 1 and snapshot['tasks'][0]['remote_path'] == '/'
        targets = {t['id']: t for t in snapshot['targets']}
        assert set(targets) == {1, 2} and 'members' not in targets[1], targets
        assert targets[2]['members'] == [3, 4], 'balance group members must mirror host target_rows'
        assert all(not s.lstrip().upper().startswith(('INSERT', 'UPDATE', 'DELETE')) for s in statements), statements
        db = context.get_db()
        try:
            try:
                db.commit()
                raise AssertionError('host DB write unexpectedly permitted')
            except PermissionError:
                pass
        finally:
            db.close()
        jobs = scheduler.get_jobs()
        assert len(jobs) == 1
        # Reading the job back from the persistent store exercises serialization too.
        job = scheduler._jobstores['default'].lookup_job(jobs[0].id)
        assert job is not None
        plugin.monitor.run = MagicMock()
        await job.func()
        plugin.monitor.run.assert_called_once()
        plugin.monitor.run.reset_mock()
        await plugin.on_unload()
        context.unregister_jobs()
        await job.func()
        plugin.monitor.run.assert_not_called()
        assert not scheduler.get_jobs()
        await plugin.on_load(context)
        assert len(scheduler.get_jobs()) == 1
        await plugin.on_unload()
        context.unregister_jobs()
        await run_hooks(module, package, directory, factory)
        scheduler.shutdown(wait=False)
        await asyncio.sleep(0)
        engine.dispose()
    print('PASS: real host imports, 1002-row pagination, read-only DbProxy, persistent scheduling, unload/reload, '
          'before_upload through the real HookDispatcher + process sandbox')


async def run_hooks(module, package, directory, factory):
    plugin_id = 'qb-hook-it'
    sandbox = PluginSandbox(max_workers=1)
    sandbox.set_plugin_specs([(module.__name__, module.__file__, str(package))])
    failures = []
    record_failure = sandbox._record_failure
    sandbox._record_failure = lambda pid, reason: (failures.append((pid, reason)), record_failure(pid, reason))
    hooks = HookDispatcher()
    hooks.set_sandbox(sandbox)
    plugin = module.QbCleanupPlugin()
    meta = plugin.get_meta()
    assert 'drive.upload' in meta.permissions and meta.hooks == ['before_upload'], meta
    context = PluginContext(plugin_id, hooks=hooks, permissions=meta.permissions, db_factory=factory, app=FastAPI(),
                            plugin_data_dir=directory + '/plugin_data')
    hooks.set_plugins_ref({plugin_id: (meta, plugin, True)})
    await plugin.on_load(context)
    assert hooks.get_hook_names() == ['before_upload'], hooks.get_hook_names()
    root = Path(context.get_fs().root)
    media = Path(directory) / 'hlink' / '沧元图(2023)' / 'Season 1' / '沧元图.S01E108.mkv'
    media.parent.mkdir(parents=True)
    media.write_bytes(b'x' * 64)
    config = {'enabled': True, 'base_url': 'http://127.0.0.1:9', 'username': 'u', 'password': 'p',
              'timeout_seconds': 5, 'watcher_ids': [1], 'poll_seconds': 10, 'quiet_seconds': 60,
              'path_mappings': [{'local_path': directory + '/dl', 'qb_path': '/download/1'}], 'enable_inode': True}
    (root / 'config.json').write_text(json.dumps(config))
    # Exactly the keys DriveCat's UploadWorker._upload_with_retry sends (no task id, no mtime).
    payload = {'local_path': str(media), 'remote_path': '/影视/沧元图.S01E108.mkv', 'filename': media.name,
               'drive_config_id': 1, 'drive_name': '115', 'drive_type': '115', 'file_size': 64}

    async def dispatch(data):
        result = await hooks.dispatch('before_upload', HookContext(hook_name='before_upload', data=dict(data)))
        assert result.success and not result.errors and not result.modified, result
        assert result.data == data, 'the hook must never change the upload'

    await dispatch(payload)
    state = module.State(root)
    st = os.stat(media)
    assert state.inode_versions() == {(str(media), 64, st.st_mtime): {(st.st_dev, st.st_ino)}}, state.inode_versions()
    assert state.meta('hook_probe')['captured'] == 1
    await dispatch({**payload, 'local_path': str(media) + '.gone'})
    assert state.meta('hook_probe')['last_miss_reason'] == 'not_found'
    (root / 'config.json').write_text('{broken')
    await dispatch(payload)
    (root / 'config.json').write_text(json.dumps(config))
    lines = []
    sink = host_logger.add(lambda m: lines.append(str(m)), format='{name} | {level} | {message}')
    mode = state.path.stat().st_mode
    state.path.chmod(0o444)
    try:
        await dispatch(payload)
    finally:
        state.path.chmod(mode)
        host_logger.remove(sink)
    if os.geteuid() != 0 and hasattr(HookContext, 'logger'):
        assert any('WARNING' in line and 'inode 采集失败' in line for line in lines), lines
    assert failures == [], failures  # Three would auto-disable the whole plugin.
    await plugin.on_unload()
    hooks.unregister_plugin(plugin_id)
    context.unregister_jobs()
    assert not hooks.get_hook_names()
    await sandbox.shutdown()


asyncio.run(run())
