"""Poll watcher evidence and authorize torrent removal after a quiet period.

Upload tasks are linked to qB files by exact mapped path, by hardlink inode (the version captured by the
before_upload hook or by polling, re-checked against the current qB file's size and mtime) or, as a fallback,
by a (size, mtime) fingerprint that no other file in qB has (checked against every torrent). Fingerprints only
ever authorize removing a torrent; downloaded data is only deleted when the user opted in, every file is covered
by successful uploads proven by path or inode, and nothing else in qB uses those files.
"""
import hashlib
import json
import math
import os
import random
import sqlite3
import stat as stat_module
import threading
import time
from collections import defaultdict
from pathlib import PurePosixPath

from qb_cleanup import (DEFAULT_IGNORE_EXTENSIONS, QbClient, QbError, absolute_path, mapped_path, parse_tags,
                        qb_to_local_paths, tag_matches, torrent_files, torrent_vanished, valid_hash,
                        watcher_excludes, watcher_patterns)
from qb_state import TERMINAL_STATUSES, sqlite_int


TASK_FIELDS = ('id', 'watch_rule_id', 'upload_target_id', 'drive_config_id', 'local_path', 'remote_path',
               'file_size', 'file_mtime', 'status', 'created_at', 'origin_type')
STABLE_STATES = {'uploading', 'stalledUP', 'pausedUP', 'stoppedUP', 'queuedUP', 'forcedUP'}
IN_FLIGHT = ('pending', 'quota_pending', 'running')  # Polling may capture inodes only before the upload ends.
SHARED_BLOCK_SECONDS = 900
PARTIAL_SHARE_REASON = '与其他种子部分共用文件，需人工处理'
INVALID_PEER_REASON = '其他种子的文件清单无效，无法确认是否共用文件，已中止删除'


class PeerVanished(Exception):
    """Another torrent disappeared during the shared-file scan: give up this attempt and retry next poll."""


def fingerprint(value):
    return hashlib.sha256(json.dumps(value, sort_keys=True, separators=(',', ':'), allow_nan=False).encode()).hexdigest()


def identity(instance, torrent):
    added = torrent.get('added_on')
    if not valid_hash(torrent.get('hash')) or not isinstance(added, (int, float)) or added <= 0:
        raise ValueError('种子 hash 或添加时间缺失，无法确认代际')
    return fingerprint([instance, torrent['hash'], added, absolute_path(torrent.get('save_path'))])


def eligible_watchers(config, host):
    selected = set(config['watcher_ids'])
    watchers = {w['id']: w for w in host['watchers'] if w['id'] in selected}
    eligible = {wid: w for wid, w in watchers.items() if w['is_enabled'] and w['post_action'] == 'delete'}
    return watchers, eligible


def eligible_tasks(host, eligible):
    """(task, normalized local path) for watcher tasks inside an eligible watcher's directory."""
    result = []
    for task in host['tasks']:
        if task['watch_rule_id'] not in eligible or task.get('origin_type') != 'watcher':
            continue
        try:
            local = absolute_path(task['local_path'])
            if not PurePosixPath(local).is_relative_to(absolute_path(eligible[task['watch_rule_id']]['local_path'])):
                continue
        except ValueError:
            continue
        result.append((task, local))
    return result


def _number(value):
    return isinstance(value, (int, float)) and not isinstance(value, bool)


class PreparedTasks:
    """Everything evaluate needs from one host snapshot, computed once per poll instead of once per torrent:
    with tens of thousands of historical tasks, per-torrent path arithmetic made polls slow enough to look like
    observation gaps, so no quiet period could ever finish."""

    def __init__(self, config, host):
        self.watchers, self.eligible = eligible_watchers(config, host)
        self.targets = [t for t in host['targets'] if t['watch_rule_id'] in self.eligible and t['is_enabled']]
        mappings = config['path_mappings']
        self.by_mapped = defaultdict(list)   # mapped qB path -> [(task, local, mapped)]
        self.by_size = defaultdict(list)     # task file size -> [(task, local, mapped)]
        self.fp_owners = defaultdict(set)    # (size, mtime) -> {(watcher, local)}
        for task, local in eligible_tasks(host, self.eligible):
            mapped = mapped_path(local, mappings)
            item = (task, local, mapped)
            if mapped is not None:
                self.by_mapped[mapped].append(item)
            size, mtime = task.get('file_size'), task.get('file_mtime')
            if _number(size):
                self.by_size[size].append(item)
                if _number(mtime):
                    self.fp_owners[(size, mtime)].add((task['watch_rule_id'], local))

    def candidates(self, paths, enable_inode):
        """Only tasks that can link to this torrent: by mapped path or, through inode or fingerprint, by a file of
        the same size (every inode/fingerprint key includes the size). Any other task could only be unrelated."""
        chosen = {}
        for path in paths:
            for item in self.by_mapped.get(path, ()):
                chosen[id(item[0])] = item
        if enable_inode:
            for size in set(paths.values()):
                for item in self.by_size.get(size, ()):
                    chosen[id(item[0])] = item
        return list(chosen.values())


class FileIndex:
    """Current local metadata of a torrent's qB files, read through the reverse path mapping."""

    def __init__(self):
        self.by_inode = defaultdict(list)   # (dev, ino, size, mtime) -> [qb_path]
        self.by_ino = defaultdict(set)      # (ino, size, mtime) -> {dev}
        self.by_fp = defaultdict(list)      # (size, mtime) -> [qb_path]
        self.stats = {}                     # qb_path -> (dev, ino, mtime)
        self.ambiguous = set()              # qB paths with more than one reverse mapping
        self.unreadable = set()             # qB paths whose local file exists but cannot be read (EACCES, EIO...)


def local_file_index(paths, mappings, stat_fn=os.lstat):
    """lstat every qB file once through the reverse mapping. A missing file is simply unresolved; any other
    OSError is remembered, because "cannot read it now" must never look like "not linked"."""
    index = FileIndex()
    for qb_path, size in paths.items():
        try:
            candidates = qb_to_local_paths(qb_path, mappings)
        except ValueError:
            continue
        if len(candidates) > 1:
            index.ambiguous.add(qb_path)
        if len(candidates) != 1:
            continue
        try:
            st = stat_fn(candidates[0])
        except (FileNotFoundError, NotADirectoryError):
            continue
        except OSError:
            index.unreadable.add(qb_path)
            continue
        if not stat_module.S_ISREG(st.st_mode) or st.st_size != size:
            continue
        mtime = float(st.st_mtime)
        dev, ino = sqlite_int(st.st_dev), sqlite_int(st.st_ino)  # Same representation as file_inodes.
        index.by_inode[(dev, ino, st.st_size, mtime)].append(qb_path)
        index.by_ino[(ino, st.st_size, mtime)].add(dev)
        index.stats[qb_path] = (dev, ino, mtime)
        if st.st_size > 0 and mtime > 0:
            index.by_fp[(st.st_size, mtime)].append(qb_path)
    return index


def match_inode_or_fingerprint(local, task, inodes, index, fp_owners, fp_unique=None):
    """Returns (qb_path, kind) on a match, (None, problem) on ambiguity, (None, None) when unrelated.

    Inode: the version's recorded (dev, ino) plus the task's size and mtime must all equal the current qB file,
    so a reused inode number or a file rewritten in place never matches. Fingerprint: only when the version has
    no inode record (hook missed, history before upgrade) or only the device number changed since capture.
    ``fp_unique(size, mtime, (dev, ino, mtime))`` is the monitor's check against every torrent in qB: True when no
    other file has or may have this fingerprint, False on a collision, None while not every torrent is indexed.
    Without it (diagnostics only) uniqueness is only checked inside this torrent and among the tasks.
    """
    size, mtime = task.get('file_size'), task.get('file_mtime')
    if not (_number(size) and _number(mtime)):
        return None, None
    recorded = inodes.get((local, size, mtime), set())
    # Records differing only in the device number (captured before and after a remount) are one inode.
    inos = {ino for _, ino in recorded}
    hits = sorted({p for dev, ino in recorded for p in index.by_inode.get((dev, ino, size, mtime), [])})
    renumbered = not hits and any(index.by_ino.get((ino, size, mtime)) for ino in inos)
    allow_fingerprint = not recorded or renumbered
    if len(inos) > 1 and (hits or (allow_fingerprint and index.by_fp.get((size, mtime)))):
        return None, 'inode_ambiguous'
    if len(hits) == 1:
        return hits[0], 'inode'
    if len(hits) > 1:
        return None, 'inode_ambiguous'
    if not allow_fingerprint or size <= 0 or mtime <= 0:
        return None, None
    hits = index.by_fp.get((size, mtime), [])
    if not hits:
        return None, None
    if len(hits) > 1 or len(fp_owners.get((size, mtime), ())) > 1:
        return None, 'fingerprint_ambiguous'
    if fp_unique is not None:
        unique = fp_unique(size, mtime, index.stats.get(hits[0]))
        if unique is None:
            return None, 'fingerprint_pending'
        if not unique:
            return None, 'fingerprint_ambiguous'
    return hits[0], 'fingerprint'


def _padding(name):
    """Padding by its exact naming only (libtorrent '.pad/<n>' or '.____padding_file/<n>', BitComet prefix), so a
    real file under some directory called '.pad' is never waved through."""
    path = PurePosixPath(name)
    return ((path.parent.name in ('.pad', '.____padding_file') and path.name.isdigit())
            or path.name.startswith('_____padding_file'))


def _complete_on_disk(path, mappings, size, stat_fn):
    """An unselected (priority 0) file still holds real data when its full-size file exists locally: qB deleteFiles
    removes it too. Anything that cannot be checked counts as present; only a missing or partial file does not."""
    try:
        candidates = qb_to_local_paths(path, mappings)
    except ValueError:
        return True
    if not candidates:
        return True
    for local in candidates:
        try:
            st = stat_fn(local)
        except (FileNotFoundError, NotADirectoryError):
            continue
        except OSError:
            return True
        if stat_module.S_ISREG(st.st_mode) and st.st_size == size:
            return True
    return False


def expected_remote_path(local_path, watcher_local_path, target_remote_path):
    """Mirror of DriveCat's upload_worker._compute_remote_path (same raw strings, same basename fallback)."""
    try:
        relative = PurePosixPath(local_path).relative_to(PurePosixPath(watcher_local_path))
    except ValueError:
        return (PurePosixPath(target_remote_path) / PurePosixPath(local_path).name).as_posix()
    return (PurePosixPath(target_remote_path) / relative).as_posix()


def _target_covered(target, group, watcher):
    """The rule DriveCat itself uses to call a file version already uploaded to a target (upload_worker
    de-duplication, upload_versions.target_rows / _settled_same_version): a success for the target's current
    remote path, on the target's drive (single drive, whatever target id: rebuilt targets reuse ids) or, for a
    balance group, on this target id with a drive that is a current member."""
    remote = target.get('remote_path')
    if not isinstance(remote, str) or not isinstance(watcher.get('local_path'), str):
        return False
    for task in group:
        drive = task.get('drive_config_id')
        if drive is None or not isinstance(task.get('local_path'), str):
            continue
        if task.get('remote_path') != expected_remote_path(task['local_path'], watcher['local_path'], remote):
            continue
        if target.get('target_type') == 'balance_group':
            if task.get('upload_target_id') == target['id'] and drive in (target.get('members') or ()):
                return True
        elif drive == target.get('drive_config_id'):
            return True
    return False


def required_paths(config, torrent, files, tasks, eligible, stat_fn=os.lstat):
    """Files that must be uploaded before qB may delete data, skipping only what the host would never upload.

    Returns (required, uncertain). ``required`` maps each such qB path to the watchers whose own directory holds
    it and that do not exclude it: each of them must have uploaded it itself (a hardlink watcher's success does not
    cover a direct watcher's targets). ``uncertain`` holds files skipped by an exclude rule judged on the qB file
    name although DriveCat sees them through a hardlink whose name may differ (hlink renames).
    """
    save = PurePosixPath(absolute_path(torrent.get('save_path')))
    mappings = config['path_mappings']
    ignored = set(config.get('ignore_extensions', DEFAULT_IGNORE_EXTENSIONS))
    associated = {t['watch_rule_id'] for t in tasks}
    patterns = {wid: watcher_patterns(w.get('exclude_patterns')) for wid, w in eligible.items()}
    required, uncertain = {}, set()
    for file in files:
        path = (save / file['name']).as_posix()
        if file['size'] == 0 or _padding(file['name']):
            continue
        if file.get('priority', 1) == 0 and not _complete_on_disk(path, mappings, file['size'], stat_fn):
            # Never downloaded here (boundary pieces stay in qB's .parts file): nothing on disk to lose. A complete
            # file is removed by deleteFiles whatever qB's own progress says (another torrent may have written it).
            continue
        if PurePosixPath(path).suffix.lower() in ignored:
            continue
        # Watchers that could upload this file: those already linked to the torrent, plus any watcher whose
        # directory contains the file. Skippable only when every one of them excludes it (intersection).
        try:
            locals_ = qb_to_local_paths(path, mappings)
        except ValueError:
            locals_ = []
        in_dir = set()
        for wid, watcher in eligible.items():
            try:
                if any(PurePosixPath(l).is_relative_to(absolute_path(watcher['local_path'])) for l in locals_):
                    in_dir.add(wid)
            except ValueError:
                continue
        relevant = associated | in_dir
        if relevant and all(watcher_excludes(path, patterns.get(wid, [])) for wid in relevant):
            # Only watchers whose directory holds this very path see the qB file name; the rest see a hardlink.
            if relevant - in_dir:
                uncertain.add(path)
            continue
        required[path] = {wid for wid in in_dir if not watcher_excludes(path, patterns.get(wid, []))}
    return required, uncertain


def evaluate(config, host, torrent, files, inodes=None, stat_fn=os.lstat, index=None, fp_unique=None,
             prepared=None):
    """One authorization function for normal polling and final recheck."""
    inodes = inodes or {}
    paths = torrent_files(torrent, files)
    prepared = prepared or PreparedTasks(config, host)
    watchers, eligible, targets = prepared.watchers, prepared.eligible, prepared.targets
    mappings = config['path_mappings']
    enable_inode = config.get('enable_inode') is True
    if not enable_inode:
        index = FileIndex()
    elif index is None:
        index = local_file_index(paths, mappings, stat_fn)
    tasks, problems = [], set()
    sources = defaultdict(set)
    for task, local, mapped in prepared.candidates(paths, enable_inode):
        target, kind = mapped, 'path'
        if target in paths:
            sources[target].add(local)
        elif enable_inode:
            target, kind = match_inode_or_fingerprint(local, task, inodes, index, prepared.fp_owners, fp_unique)
            if target is None:
                if kind:
                    problems.add(kind)
                continue
        else:
            continue
        tasks.append({**{field: task.get(field) for field in TASK_FIELDS}, 'qb_path': target, 'match_kind': kind})
    tasks.sort(key=lambda t: t['id'])
    file_identity = sorted(({field: f.get(field) for field in ('name', 'size', 'index', 'priority')} for f in files), key=lambda f: f['name'])
    digest = fingerprint([config, sorted(watchers.values(), key=lambda w: w['id']),
                          sorted(targets, key=lambda t: t['id']), tasks, file_identity,
                          torrent.get('added_on'), torrent.get('save_path')])
    result = dict(fingerprint=digest, tasks=tasks, task_count=len(tasks), status='needs_inspection', reason='',
                  keep_data='')
    def verdict(status, reason):
        return {**result, 'status': status, 'reason': reason}
    downloading = (torrent.get('progress') != 1 or torrent.get('amount_left') != 0
                   or torrent.get('state') not in STABLE_STATES)
    if enable_inode and downloading:
        # Incomplete files (.!qB names, temp paths, preallocation) cannot be linked yet: just wait.
        return verdict('waiting_download', 'qB 尚未下载完成，或正在下载、移动、校验')
    if index.ambiguous:
        return verdict('needs_inspection', '多条映射的 qB 路径相同，反向映射有歧义')
    if index.unreadable - set(sources):
        # Links through unreadable files are unknown, not absent (a path link needs no stat): hold, and keep
        # every earlier link.
        return {**verdict('needs_inspection', '部分 qB 文件无法读取本地状态（权限或磁盘错误），关联无法确认'),
                'preserve_tasks': True}
    if 'inode_ambiguous' in problems:
        return verdict('needs_inspection', '同一文件版本对应多个 inode 或多个 qB 文件，关联有歧义')
    if 'fingerprint_ambiguous' in problems:
        return verdict('needs_inspection', '大小与修改时间指纹不唯一，无法安全关联')
    if 'fingerprint_pending' in problems:
        return verdict('needs_inspection', '全局指纹索引尚未覆盖 qB 中的全部种子，暂不按（大小, 修改时间）关联')
    if not tasks:
        return verdict('needs_inspection', '没有可关联的所选 watcher 上传任务')
    if any(len(values) > 1 for values in sources.values()):
        return verdict('needs_inspection', '多个本地路径映射至同一 qB 文件，关联有歧义')
    versions = defaultdict(set)
    groups = defaultdict(list)
    for task in tasks:
        if (not isinstance(task['created_at'], (int, float)) or task['created_at'] < torrent['added_on']
                or not isinstance(task['file_mtime'], (int, float)) or task['file_mtime'] <= 0):
            return verdict('needs_inspection', '任务时间不足以证明属于当前种子代际')
        if task['file_size'] != paths[task['qb_path']]:
            return verdict('needs_inspection', '任务文件大小与 qB 文件不一致')
        version = (task['file_size'], task['file_mtime'])
        versions[(task['watch_rule_id'], task['local_path'])].add(version)
        groups[(task['watch_rule_id'], task['local_path'], *version)].append(task)
    if any(len(v) != 1 for v in versions.values()):
        return verdict('needs_inspection', '同路径存在多个文件版本，无法确认替代关系')
    if any(task['status'] != 'success' for task in tasks):
        return verdict('waiting_upload', '关联上传任务尚未全部成功（含失败、取消及重试）')
    for (watcher, *_), group in groups.items():
        required = [t for t in targets if t['watch_rule_id'] == watcher]
        if (not required or any(t['upload_target_id'] is None for t in group)
                or not all(_target_covered(target, group, eligible[watcher]) for target in required)):
            return verdict('waiting_upload', '当前文件版本的有效上传目标尚未全部成功')
    if downloading:
        return verdict('waiting_download', 'qB 尚未下载完成，或正在下载、移动、校验')
    keep, coverage = [], None
    if config.get('delete_files') is True:
        for task in tasks:
            if task['match_kind'] != 'path':
                continue  # Inode and fingerprint matches already compared the current qB file's size and mtime.
            # The task's file is the qB file itself, seen through every mapping alias: gone everywhere means
            # DriveCat's post-action removed it after the upload; still there means it must be exactly the
            # uploaded version, not a same-size replacement.
            locations = {absolute_path(task['local_path'])} | set(qb_to_local_paths(task['qb_path'], mappings))
            for location in sorted(locations):
                try:
                    st = stat_fn(location)
                except (FileNotFoundError, NotADirectoryError):
                    continue
                except OSError:
                    return verdict('needs_inspection', '无法读取本地文件状态，不能确认已上传的版本')
                if (not stat_module.S_ISREG(st.st_mode) or st.st_size != task['file_size']
                        or float(st.st_mtime) != task['file_mtime']):
                    return verdict('waiting_upload', '本地文件已被替换或修改，等待新版本上传完成'
                                                     f'（例如：{PurePosixPath(task["qb_path"]).name}）')
        required, uncertain = required_paths(config, torrent, files, tasks, eligible, stat_fn)
        if not required:
            return verdict('needs_inspection', '种子内无有效待校验文件，拒绝删除数据')
        linked = defaultdict(set)
        for task in tasks:
            linked[task['qb_path']].add(task['watch_rule_id'])
        missing = sorted(p for p, needed in required.items() if p not in linked or not needed <= linked[p])
        if missing:
            return verdict('waiting_upload', f'仍有 {len(missing)}/{len(required)} 个有效文件未上传完成'
                                             f'（例如：{PurePosixPath(missing[0]).name}）')
        uncertain = {p for p in uncertain if p not in linked}  # An exclusion only matters for unuploaded files.
        # Weak evidence still authorizes removing the torrent, never deleting its data.
        if any(t['match_kind'] == 'fingerprint' for t in tasks):
            keep.append('部分文件仅凭（大小, 修改时间）指纹关联')
        if uncertain:
            keep.append('部分文件按 qB 原文件名命中排除规则，无法确认硬链接文件名'
                        f'（例如：{PurePosixPath(min(uncertain)).name}）')
        coverage = [sorted((p, sorted(w)) for p, w in required.items()), sorted(uncertain)]
    keep_data = '；'.join(keep)
    # The quiet period also binds what the delete decision rests on, local file state included.
    quiet = {**result, 'status': 'quiet', 'fingerprint': fingerprint([digest, coverage, keep_data]),
             'keep_data': keep_data, 'reason': '关联任务全部成功，等待安静期'}
    if keep_data:
        quiet['reason'] += f'；{keep_data}，届时仅移除种子、保留下载数据'
    return quiet


class Monitor:
    BATCH = 40

    def __init__(self, state, read_host, get_config, client_factory=QbClient,
                 wall=time.time, monotonic=time.monotonic, stat_fn=os.lstat):
        self.state, self.read_host, self.get_config = state, read_host, get_config
        self.client_factory, self.wall, self.monotonic = client_factory, wall, monotonic
        self.stat_fn = stat_fn
        self.lock = threading.RLock()
        self.stopped = threading.Event()
        self.quiet = {}
        self.error = ''
        self.last_run = None
        self.client = None
        self.client_config = None
        self.observation_interval = 10
        self.last_end = None          # Monotonic end of the previous run: gaps are measured from here.
        self.poll_duration = 0
        self._task_ids = (None, set())
        self._fp_reset()

    def invalidate(self):
        self.quiet.clear()
        self.client = None
        self.last_run = None
        self.last_end = None
        self._fp_reset()

    def cancel(self, key):
        with self.lock:
            row = self.state.get(key)
            if not row:
                raise KeyError(key)
            row.update(status='cancelled', reason='用户取消当前种子代际', tasks=[], updated=self.wall(), quiet_since=None)
            self.state.put(row)
            self.quiet.pop(key, None)

    def _save(self, row, status, reason):
        row.update(status=status, reason=reason, updated=self.wall(), quiet_since=None)
        if status in TERMINAL_STATUSES:
            row['tasks'] = []
        self.quiet.pop(row['key'], None)
        self.state.put(row)

    def _observe(self, row, result, config, host, continuous=False):
        """Record one observation. ``continuous`` marks the re-checks of a deletion attempt: they follow a due
        observation without any pause in watching (however long the shared-file scan took), so only a changed
        verdict restarts the quiet period there, never elapsed time."""
        key = row['key']
        if result.get('preserve_tasks'):
            # Unreadable files: their links are unknown, not gone. Keep every earlier link so the evidence check
            # below (and the next readable poll) still sees those tasks.
            kept = {t['id']: t for t in row.get('tasks', [])}
            kept.update((t['id'], t) for t in result['tasks'])
            result = {**result, 'tasks': sorted(kept.values(), key=lambda t: t['id'])}
        result = {k: v for k, v in result.items() if k != 'preserve_tasks'}
        prior_ids = {t['id'] for t in row.get('tasks', []) if t['watch_rule_id'] in config['watcher_ids']}
        if self._task_ids[0] is not host['tasks']:
            self._task_ids = (host['tasks'], {t['id'] for t in host['tasks']})
        current_ids = self._task_ids[1]
        if row.get('evidence_lost') or not prior_ids.issubset(current_ids):
            result = {**result, 'status': 'needs_inspection', 'reason': '曾关联的任务历史已缺失，不能自动授权'}
            row['evidence_lost'] = True
        block = row.get('shared_block')
        if block and result['status'] == 'quiet':
            # A partial overlap with other torrents blocks for a while instead of re-querying every quiet period.
            if block.get('fingerprint') == result['fingerprint'] and self.wall() < block.get('until', 0):
                result = {**result, 'status': 'needs_inspection', 'reason': block.get('reason', PARTIAL_SHARE_REASON)}
            else:
                row.pop('shared_block', None)
        row.update(result, updated=self.wall(), last_observed_at=self.wall())
        if result['status'] != 'quiet':
            self.quiet.pop(key, None)
            row['quiet_since'] = None
        else:
            previous = self.quiet.get(key)
            now = self.monotonic()
            gap = previous is not None and now - previous[2] > max(max(previous[3], self.observation_interval) * 3, 30)
            if previous is None or previous[0] != result['fingerprint'] or (gap and not continuous):
                previous = (result['fingerprint'], now, now, self.observation_interval)
                row['quiet_since'] = self.wall()
            self.quiet[key] = (previous[0], previous[1], now, self.observation_interval)
            row['remaining_seconds'] = max(0, config['quiet_seconds'] - (now - previous[1]))
        self.state.put(row)
        return result['status'] == 'quiet' and row['remaining_seconds'] == 0

    def _retry(self, exc):
        self.quiet.clear()
        self.client = None
        retry = self.state.meta('retry', {})
        attempts = retry.get('attempts', 0) + 1
        permanent = isinstance(exc, QbError) and exc.permanent
        delay = [30, 60, 300, 900][min(attempts-1, 3)] * random.uniform(1, 1.1)
        self.state.set_meta('retry', dict(attempts=attempts, error=str(exc) if isinstance(exc, QbError) else '宿主查询或状态存储失败，请检查权限及磁盘',
                                        paused=permanent, next_retry_at=None if permanent else self.wall()+delay))

    def run(self, force=False):
        if not self.lock.acquire(blocking=False):
            return
        started = None
        try:
            if self.stopped.is_set():
                return
            config = self.get_config()
            if not config['enabled']:
                self.invalidate()
                return
            if not force and self.last_run is not None and self.monotonic()-self.last_run < config['poll_seconds']:
                return
            # Observation stopped (disabled, stuck, host down) if the previous run ended long ago. Measured from its
            # end, not its start: a slow poll is still continuous watching.
            if self.last_end is not None and self.monotonic()-self.last_end > max(config['poll_seconds'] * 3, 30):
                self.quiet.clear()
            self.last_run = self.monotonic()
            started = self.last_run
            binding = fingerprint(config)
            if self.state.meta('config') != binding:
                self.invalidate()
                self.state.set_meta('config', binding)
                self.state.set_meta('retry', {})
            retry = self.state.meta('retry', {})
            if not force and (retry.get('paused') or (retry.get('next_retry_at') or 0) > self.wall()):
                return
            self._poll(config)
            self.state.set_meta('retry', {})
            self.error = ''
            if self.wall() - self.state.meta('last_prune', 0) > 86400:
                self.state.prune(self.wall())
                self.state.set_meta('last_prune', self.wall())
        except Exception as exc:
            self.quiet.clear()
            self.error = '检查失败：' + (str(exc) if isinstance(exc, QbError) else type(exc).__name__)
            try:
                self._retry(exc)
            except Exception:
                self.error = '状态数据库不可写或已损坏，已停止删除；请检查磁盘及数据库'
        finally:
            if started is not None:
                self.last_end = self.monotonic()
                self.poll_duration = self.last_end - started
            self.lock.release()

    def _capture_task_inodes(self, host, config, inodes, diagnostics):
        """Fallback capture while the hardlink still exists (hook missed or not yet delivered).

        Only tasks still queued or uploading: DriveCat binds the file it reads to the task's version, so the inode
        seen now is the one that gets uploaded. After success the same path may hold another file with the same
        size and mtime, which must never become inode evidence. Captured versions are added to ``inodes``.
        """
        _, eligible = eligible_watchers(config, host)
        now = self.wall()
        captured = []
        for task, local in eligible_tasks(host, eligible):
            if task.get('status') not in IN_FLIGHT:
                continue
            size, mtime = task.get('file_size'), task.get('file_mtime')
            if not (_number(size) and _number(mtime)) or (local, size, mtime) in inodes:
                continue
            try:
                st = self.stat_fn(local)
            except OSError:
                continue
            if not stat_module.S_ISREG(st.st_mode) or st.st_size != size or float(st.st_mtime) != mtime:
                continue
            key = (local, size, float(mtime))
            inodes.setdefault(key, set()).add((sqlite_int(st.st_dev), sqlite_int(st.st_ino)))
            captured.append((key, st))
        try:
            self.state.record_inodes(captured, 'poll', now)
        except (sqlite3.Error, OverflowError, ValueError) as exc:
            # A failed fallback capture must never stop evaluation; this poll still uses the in-memory records.
            diagnostics.append({'hash': '', 'reason': f'轮询补采 inode 写入失败（{type(exc).__name__}）'})

    # ── global (size, mtime) index over every torrent in qB, for fingerprint uniqueness ──

    def _fp_reset(self):
        self.fp_entries = {}                  # hash -> [(size, key)]
        self.fp_by_size = {}                  # size -> {key: {hash: mtime or None}}
        self.fp_covered, self.fp_invalid, self.fp_current = set(), set(), set()

    def _fp_forget(self, hash_value):
        for size, key in self.fp_entries.pop(hash_value, ()):
            bucket = self.fp_by_size.get(size, {})
            holders = bucket.get(key, {})
            holders.pop(hash_value, None)
            if not holders:
                bucket.pop(key, None)
            if not bucket:
                self.fp_by_size.pop(size, None)
        self.fp_covered.discard(hash_value)
        self.fp_invalid.discard(hash_value)

    def _fp_record(self, hash_value, entries, valid=True):
        self._fp_forget(hash_value)
        self.fp_entries[hash_value] = [(size, key) for size, key, _ in entries]
        for size, key, mtime in entries:
            self.fp_by_size.setdefault(size, {}).setdefault(key, {})[hash_value] = mtime
        self.fp_covered.add(hash_value)
        if not valid:
            self.fp_invalid.add(hash_value)

    def _fp_sync(self, current):
        self.fp_current = set(current)
        for hash_value in (self.fp_covered | set(self.fp_entries)) - self.fp_current:
            self._fp_forget(hash_value)

    def _fp_check(self, size, mtime, own):
        """True only when no other file in qB has, or may have (mtime unknown), exactly this (size, mtime).
        Physical files are keyed by inode, so cross-seeds of the very same file never count as collisions."""
        if not self.fp_current or not self.fp_current <= self.fp_covered:
            return None
        if self.fp_invalid:
            return False
        own_key = ('inode', own[0], own[1]) if own else None
        for key, holders in self.fp_by_size.get(size, {}).items():
            if key != own_key and any(m is None or m == mtime for m in holders.values()):
                return False
        return True

    def _index_files(self, hash_value, torrent, files, config):
        """Refresh a torrent's global fingerprint entries; returns its FileIndex (None for an invalid list)."""
        try:
            paths = torrent_files(torrent, files)
        except ValueError:
            # Unusable names: every valid size still counts as a possible collision with an unknown mtime.
            entries, valid = [], True
            for position, file in enumerate(files):
                size = file.get('size')
                if not isinstance(size, int) or isinstance(size, bool) or size < 0:
                    valid = False
                elif size > 0:
                    entries.append((size, ('raw', hash_value, position), None))
            self._fp_record(hash_value, entries, valid)
            return None
        index = local_file_index(paths, config['path_mappings'], self.stat_fn)
        entries = []
        for qb_path, size in paths.items():
            if size <= 0:
                continue
            stat = index.stats.get(qb_path)
            if stat:
                entries.append((size, ('inode', stat[0], stat[1]), stat[2]))
            else:
                entries.append((size, ('path', qb_path), None))
        self._fp_record(hash_value, entries)
        return index

    def _fetch_files(self, client, hash_value):
        """torrents/files, or None when qB answers 404: removed since torrents/info, not a broken setup."""
        try:
            return client.json('torrents/files', {'hash': hash_value})
        except QbError as exc:
            if not torrent_vanished(exc):
                raise
            self._fp_forget(hash_value)
            return None

    def _poll(self, config):
        binding = fingerprint(config)
        instance = fingerprint(config['base_url'])
        if self.client is None or self.client_config != binding:
            self.client = self.client_factory(config)
            self.client.login()
            self.client_config = binding
        client = self.client
        torrents = client.json('torrents/info')
        by_hash = {t['hash']: t for t in torrents if valid_hash(t.get('hash'))}
        diagnostics = []
        # Reconcile uncertain deletes before considering any new authorization.
        pending = list(self.state.active())
        for row in pending:
            if row['instance'] != instance:
                if row['status'] not in ('out_of_scope', 'deleting'):
                    self._save(row, 'out_of_scope', 'qB 实例已改变；七天后清理旧快照')
                continue
            current = by_hash.get(row['hash'])
            try:
                same = current is not None and identity(instance, current) == row['key']
            except ValueError as exc:
                diagnostics.append({'hash': row['hash'], 'reason': str(exc)})
                continue
            if row['status'] == 'deleting':
                if same:
                    self._save(row, 'needs_inspection', '删除结果未确认，重新完整观察')
                else:
                    self._save(row, 'completed', '已确认原种子代际不存在')
            elif current is not None and not same:
                self._save(row, 'removed_externally', '种子代际或保存路径已在 qB 中改变（非本插件移除）')
            elif current is None:
                self._save(row, 'removed_externally', '种子已由外部移除（非本插件移除）')
        host = self.read_host()
        enable_inode = config.get('enable_inode') is True
        inodes = {}
        if enable_inode:
            inodes = self.state.inode_versions()
            self._capture_task_inodes(host, config, inodes, diagnostics)
        required_tags = config.get('required_tags') or []
        ordered = sorted(by_hash)
        # Expected time between two observations of one torrent, from the measured poll duration when polls run
        # longer than the configured interval.
        self.observation_interval = (max(config['poll_seconds'], self.poll_duration)
                                     * max(1, math.ceil(len(ordered) / self.BATCH)))
        cursor = self.state.meta('cursor', '')
        ordered = [h for h in ordered if h > cursor] + [h for h in ordered if h <= cursor]
        batch = ordered[:self.BATCH]
        prepared = PreparedTasks(config, host)
        fetched = {}
        if enable_inode:
            self._fp_sync(by_hash)
            # Index the whole batch first (every torrent counts for fingerprint uniqueness: in scope or not, valid
            # identity or not), plus up to a batch of torrents never indexed (startup, newly added), so no
            # evaluation below depends on the order inside the batch or waits a rotation for a new torrent.
            unindexed = [h for h in ordered if h not in self.fp_covered and h not in batch][:self.BATCH]
            for hash_value in batch + unindexed:
                if self.stopped.is_set():
                    return
                files = self._fetch_files(client, hash_value)
                fetched[hash_value] = None if files is None else (
                    files, self._index_files(hash_value, by_hash[hash_value], files, config))
        vanished = '种子在查询期间已被移除，下轮重新核对'
        for hash_value in batch:
            if self.stopped.is_set():
                return
            torrent = by_hash[hash_value]
            try:
                key = identity(instance, torrent)
            except ValueError as exc:
                diagnostics.append({'hash': hash_value, 'reason': str(exc)})
                continue
            files = index = None
            if enable_inode:
                if fetched.get(hash_value) is None:
                    diagnostics.append({'hash': hash_value, 'reason': vanished})
                    self.quiet.pop(key, None)
                    continue
                files, index = fetched[hash_value]
            old = self.state.get(key)
            if old and old['status'] in TERMINAL_STATUSES:
                continue
            if not tag_matches(parse_tags(torrent.get('tags')), required_tags):
                if old and old['status'] not in ('out_of_scope', 'deleting'):
                    self._save(old, 'out_of_scope', '种子标签不符合白名单；七天后清理快照')
                continue
            if files is None:
                files = self._fetch_files(client, hash_value)
                if files is None:
                    diagnostics.append({'hash': hash_value, 'reason': vanished})
                    self.quiet.pop(key, None)
                    continue
            try:
                result = evaluate(config, host, torrent, files, inodes, self.stat_fn, index=index,
                                  fp_unique=self._fp_check, prepared=prepared)
            except (ValueError, TypeError, KeyError):
                diagnostics.append({'hash': hash_value, 'reason': '种子清单或任务字段无效'})
                self.quiet.pop(key, None)
                continue
            row = old or dict(key=key, hash=hash_value, instance=instance, name=torrent.get('name', hash_value),
                              added_on=torrent['added_on'], tasks=[])
            if not result['tasks'] and old and old.get('tasks') and not any(t['watch_rule_id'] in config['watcher_ids'] for t in old['tasks']):
                if old['status'] != 'out_of_scope':
                    self._save(row, 'out_of_scope', '已不属于所选 watcher；七天后清理快照')
                continue
            ready = self._observe(row, result, config, host)
            if ready:
                self._delete_if_unchanged(row, config, client, diagnostics)
        if ordered:
            self.state.set_meta('cursor', ordered[min(len(ordered), self.BATCH)-1])
        self.state.set_meta('diagnostics', diagnostics[:100])

    def _shared_files(self, client, row, torrent, files, result):
        """Gate 3: 'none' / 'full' / 'partial' overlap of this torrent's data files with other torrents in qB."""
        save = PurePosixPath(absolute_path(torrent.get('save_path')))
        # qB deleteFiles removes every file of the torrent present on disk, whatever its priority, size or name,
        # so every path counts here, padding included (only the coverage check skips unselected/empty files).
        active = set(torrent_files(torrent, files)) | {t['qb_path'] for t in result['tasks']}
        padding = {(save / f['name']).as_posix() for f in files if _padding(f['name'])}
        peers = set()
        for other in client.json('torrents/info'):
            if other.get('hash') == row['hash']:
                continue
            other_save = PurePosixPath(absolute_path(other.get('save_path')))
            if not (other_save.is_relative_to(save) or save.is_relative_to(other_save)):
                continue
            if not valid_hash(other.get('hash')):
                raise ValueError('其他种子 hash 无效')
            other_files = self._fetch_files(client, other['hash'])
            if other_files is None:
                raise PeerVanished()
            peers |= set(torrent_files(other, other_files))
        shared = active & peers
        if not shared:
            return 'none'
        # Full: every real data file is a cross-seed's file too (padding need not match between torrents).
        real = active - padding
        return 'full' if real and real <= shared else 'partial'

    def _same_generation(self, row, client):
        """Re-read this torrent from qB; on a vanished or replaced generation record it and return None."""
        torrents = client.json('torrents/info', {'hashes': row['hash']})
        current = next((t for t in torrents if t.get('hash') == row['hash']), None)
        if current is None:
            self._save(row, 'removed_externally', '种子已由外部移除（非本插件移除）')
            return None
        try:
            same = identity(row['instance'], current) == row['key']
        except ValueError:
            # An incomplete answer (e.g. added_on missing) proves nothing: hold off, the next poll re-reads it.
            self.quiet.pop(row['key'], None)
            return None
        if not same:
            self._save(row, 'removed_externally', '原种子代际已在 qB 中改变（非本插件移除）')
            return None
        return current

    def _recheck(self, row, config, client, diagnostics):
        """Complete re-evaluation from fresh qB and host data. qB's torrent state is read last, closest to the
        decision. Returns (torrent, files, result) only while the candidate is still quiet and due."""
        key = row['key']
        files = self._fetch_files(client, row['hash'])
        if files is None:
            self.quiet.pop(key, None)  # Removed meanwhile: the next poll reconciles it.
            return None
        host = self.read_host()
        fresh_config = self.get_config()
        if self.stopped.is_set() or fresh_config != config or not fresh_config['enabled']:
            self.quiet.pop(key, None)
            return None
        current = self._same_generation(row, client)
        if current is None:
            return None
        if not tag_matches(parse_tags(current.get('tags')), config.get('required_tags') or []):
            self._save(row, 'out_of_scope', '种子标签不符合白名单；七天后清理快照')
            return None
        enable_inode = config.get('enable_inode') is True
        inodes = self.state.inode_versions() if enable_inode else {}
        try:
            index = self._index_files(row['hash'], current, files, config) if enable_inode else None
            result = evaluate(config, host, current, files, inodes, self.stat_fn, index=index,
                              fp_unique=self._fp_check)
        except (ValueError, TypeError, KeyError):
            diagnostics.append({'hash': row['hash'], 'reason': '最终复核时种子清单或任务字段无效'})
            self.quiet.pop(key, None)
            return None
        if not self._observe(row, result, config, host, continuous=True):
            return None
        return current, files, result

    def _delete_if_unchanged(self, row, config, client, diagnostics=None):
        diagnostics = [] if diagnostics is None else diagnostics
        checked = self._recheck(row, config, client, diagnostics)
        if checked is None:
            return
        current, files, result = checked
        delete_files, reason = False, '种子任务已移除，下载数据保留'
        if config.get('delete_files') is True and result.get('keep_data'):
            reason = f"{result['keep_data']}，已仅移除种子并保留下载数据"
        elif config.get('delete_files') is True:
            try:
                shared = self._shared_files(client, row, current, files, result)
            except PeerVanished:
                return  # Still quiet: the next poll retries with a fresh peer list.
            except ValueError:
                shared = 'invalid'
            if shared in ('partial', 'invalid'):
                reason = PARTIAL_SHARE_REASON if shared == 'partial' else INVALID_PEER_REASON
                # Hold the verdict for a while instead of re-querying every peer each quiet period.
                row['shared_block'] = dict(fingerprint=result['fingerprint'], reason=reason,
                                           until=self.wall() + max(config['quiet_seconds'], SHARED_BLOCK_SECONDS))
                self._save(row, 'needs_inspection', reason)
                return
            if shared == 'full':
                reason = '全部有效文件均被其他辅种共用，已仅移除种子并保留下载数据'
            else:
                delete_files, reason = True, '种子任务及 qB 下载数据已移除'
        # The checks above take time (the peer scan many requests) and removal goes by hash. Decide on a second,
        # complete re-evaluation, read just now, that must reach the very same verdict: same generation, tags,
        # files, tasks, local file state and evidence strength.
        # (_observe restarts the quiet period, so this returns None, on any other fingerprint; keep_data is in it.)
        if self._recheck(row, config, client, diagnostics) is None:
            return
        row['delete_files'] = delete_files
        # Storage failure here must prevent the network mutation.
        self._save(row, 'deleting', '已记录删除意图，等待 qB 确认')
        if self.stopped.is_set():
            return
        if delete_files:
            client.remove([row['hash']], delete_files=True)
        else:
            client.remove([row['hash']])
        remaining = client.json('torrents/info', {'hashes': row['hash']})
        if not any(t.get('hash') == row['hash'] and identity(row['instance'], t) == row['key'] for t in remaining):
            self._save(row, 'completed', reason)

    def status(self, limit=100, offset=0):
        with self.lock:
            rows = self.state.rows(limit, offset)
            for row in rows:
                row.pop('tasks', None)
                row.pop('shared_block', None)
                clock = self.quiet.get(row['key'])
                if row['status'] == 'quiet':
                    row['remaining_seconds'] = max(0, self.get_config()['quiet_seconds']-(self.monotonic()-clock[1])) if clock else self.get_config()['quiet_seconds']
                    if not clock:
                        row['reason'] = '等待恢复连续观察，安静期将重新开始'
            return dict(rows=rows, retry=self.state.meta('retry', {}), diagnostics=self.state.meta('diagnostics', []),
                        error=self.error, hook_probe=self.state.meta('hook_probe', {}),
                        inode_count=self.state.inode_count(), **self.state.stats())
