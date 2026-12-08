"""In-memory task scheduler driven by the host's 30-second tick job (R3 / R10).

The host only calls tick(); next-run times live in memory and are recomputed from "now", so nothing is
caught up after downtime. tick() dispatches and returns; a task still running skips its next turn.
Single-server tasks run on 5-field crons; sync tasks run on a fixed interval in minutes.
"""

import asyncio
import time
from dataclasses import dataclass, field
from datetime import datetime
from typing import Any

import ps_config
import ps_cron
import ps_sync
import ps_tasks
from ps_client import MediaError, describe_error
from ps_config import TASK_LABELS, TASK_SUPPORT, TASK_TYPES, ConfigError
from ps_manager import NotFound
from ps_tmdb import TmdbError

TMDB_CONCURRENCY = 8
CLOSE_TIMEOUT = 5
SYNC_TYPE = "synctask"
SYNC_LABEL = "观看同步"
TRIGGER_LABELS = {"schedule": "定时", "manual": "手动"}
STATUS_LABELS = {"success": "完成", "warning": "完成（有需处理项）", "partial": "部分失败", "failed": "失败",
                 "cancelled": "已取消"}


def parse_key(key):
    """server:<id>:<task>[:<library>] -> (server_id, task_type, library_id)."""
    parts = key.split(":")
    if len(parts) in (3, 4) and parts[0] == "server":
        return parts[1], parts[2], parts[3] if len(parts) == 4 else None
    return None, None, None


def sync_id(key):
    return key[5:] if key.startswith("sync:") else None


def jobs(config):
    """{task_key: (kind, value)} for every enabled, supported job in the config."""
    out = {}
    for server in config.servers:
        for task_type in TASK_TYPES:
            cfg = getattr(server.tasks, task_type)
            if not cfg.enabled or server.type not in TASK_SUPPORT[task_type]:
                continue
            if task_type == "titletask" and not (cfg.movie_title or cfg.show_title or cfg.season_title):
                continue  # nothing to do: do not touch the server (or its online status) on a schedule
            if task_type == "scantask":
                for library_id, library in cfg.libraries.items():
                    out[f"server:{server.id}:scantask:{library_id}"] = ("cron", library.crontab)
            else:
                out[f"server:{server.id}:{task_type}"] = ("cron", cfg.crontab)
    for task in config.sync_tasks:
        if task.enabled:
            out[f"sync:{task.id}"] = ("interval", task.interval_minutes)
    return out


class _AllOf:
    """Holds several semaphores; always taken in one order (sorted by server id), so never deadlocks."""

    def __init__(self, semaphores):
        self.semaphores = semaphores

    async def __aenter__(self):
        taken = []
        try:
            for semaphore in self.semaphores:
                await semaphore.acquire()
                taken.append(semaphore)
        except BaseException:
            for semaphore in reversed(taken):
                semaphore.release()
            raise

    async def __aexit__(self, *exc):
        for semaphore in reversed(self.semaphores):
            semaphore.release()


@dataclass
class _Job:
    key: str
    task_type: str
    label: str
    ctx: Any
    body: Any  # () -> awaitable doing the work
    health: list = field(default_factory=list)  # servers marked online when the run succeeds
    health_on_error: bool = False  # a MediaError marks them offline (single-server tasks only)
    quiet: bool = False  # scheduled sync check: no run row / DriveCat log unless something happened
    after: Any = None  # () -> awaitable, once the work finished without raising


class Scheduler:
    def __init__(self, runtime, clock=time.time):
        self.runtime = runtime
        self.clock = clock
        self._next = {}  # task_key -> (spec, next fire epoch)
        self._running = {}  # task_key -> asyncio.Task
        self._contexts = {}  # task_key -> RunContext (progress)
        self._server_sems = {}  # server_id -> (limit, Semaphore)
        self._tmdb_sem = asyncio.Semaphore(TMDB_CONCURRENCY)
        self._closing = False
        self._refresh_task = None  # 实时刷新 pass: at most one at a time, started by every tick
        runtime.scheduler = self
        self._refresh(self.clock())

    # ── schedule ──

    def _fire_after(self, spec, now):
        kind, value = spec
        if kind == "interval":
            return now + value * 60
        try:
            fires = ps_cron.next_fire(value, datetime.fromtimestamp(now, ps_cron.local_zone()))
        except ValueError:
            return None
        return fires[0].timestamp() if fires else None

    def _refresh(self, now):
        """Keep next-run times for unchanged jobs; (re)compute them for new or edited ones."""
        current = jobs(self.runtime.config)
        fresh = {}
        for key, spec in current.items():
            old = self._next.get(key)
            if old is not None and old[0] == spec:
                fresh[key] = old
            else:
                fresh[key] = (spec, self._fire_after(spec, now))
        self._next = fresh

    def config_changed(self, previous, config):
        self._refresh(self.clock())

    async def tick(self):
        if self._closing:
            return
        now = self.clock()
        self._refresh(now)
        for key, (spec, due) in list(self._next.items()):
            if due is None or now < due:
                continue
            self._next[key] = (spec, self._fire_after(spec, now))
            if key in self._running:
                if not sync_id(key):  # a long sync skipping its 1-minute turns is expected, not news
                    self.runtime.log("info", f"{self._label(key)} 上一次仍在运行，跳过本次")
                continue
            self._start(key, "schedule")
        self.kick_refresh()

    def kick_refresh(self):
        """Start a 实时刷新 pass unless one is still going (a slow server can outlast a tick)."""
        if self._closing or (self._refresh_task is not None and not self._refresh_task.done()):
            return
        self._refresh_task = asyncio.create_task(self._refresh_pass())

    async def _refresh_pass(self):
        try:
            await self.runtime.refresher.run()
        except asyncio.CancelledError:
            raise
        except Exception as exc:  # noqa: BLE001 - next tick tries again; pending windows stay in the queue
            self.runtime.log("error", f"实时刷新异常：{type(exc).__name__}")

    def next_runs(self):
        return {key: due for key, (_, due) in self._next.items() if due is not None}

    # ── manual run / cancel ──

    def run_now(self, server_id, task_type, library_id=None):
        server = self.runtime.config.server(server_id)
        if server is None:
            raise NotFound("服务器不存在")
        if task_type not in TASK_TYPES:
            raise NotFound("任务类型不存在")
        if server.type not in TASK_SUPPORT[task_type]:
            raise ConfigError(f"该服务器类型不支持「{TASK_LABELS[task_type]}」")
        if self._closing:
            raise ConfigError("插件正在停用")
        if task_type == "titletask":
            cfg = server.tasks.titletask
            if not (cfg.movie_title or cfg.show_title or cfg.season_title):
                raise ConfigError("请先开启至少一项标题修正并保存")
        if task_type == "scantask":
            libraries = server.tasks.scantask.libraries
            if library_id:
                if library_id not in libraries:
                    raise ConfigError("该媒体库不在扫库列表中，请先添加并保存")
                keys = [f"server:{server_id}:scantask:{library_id}"]
            else:
                keys = [f"server:{server_id}:scantask:{lib}" for lib in libraries]
                if not keys:
                    raise ConfigError("请先选择要扫描的媒体库并保存")
        else:
            keys = [f"server:{server_id}:{task_type}"]
        started = [key for key in keys if key not in self._running]
        if not started:
            raise ConfigError("任务正在运行")
        for key in started:
            self._start(key, "manual")
        return started

    def run_sync_now(self, task_id, full=False):
        config = self.runtime.config
        task = config.sync_task(task_id)
        if task is None:
            raise NotFound("同步任务不存在")
        if self._closing:
            raise ConfigError("插件正在停用")
        _sync_servers(config, task)
        key = f"sync:{task_id}"
        if key in self._running:
            raise ConfigError("同步正在运行")
        self._start(key, "manual", full=full)
        return [key]

    async def cancel_owner(self, prefix):
        """Cancel running tasks whose key is prefix or starts with prefix + ':'; wait briefly."""
        tasks = [task for key, task in self._running.items() if key == prefix or key.startswith(prefix + ":")]
        for task in tasks:
            task.cancel()
        if tasks:
            await asyncio.wait(tasks, timeout=CLOSE_TIMEOUT)
        return len(tasks)

    def running_keys(self):
        return set(self._running)

    def progress(self):
        return {key: {"done": ctx.counts["done"], "total": ctx.counts["total"]}
                for key, ctx in self._contexts.items()}

    async def close(self):
        self._closing = True
        tasks = list(self._running.values())
        if self._refresh_task is not None and not self._refresh_task.done():
            tasks.append(self._refresh_task)
        for task in tasks:
            task.cancel()
        if tasks:
            _, pending = await asyncio.wait(tasks, timeout=CLOSE_TIMEOUT)
            if pending:  # stuck (e.g. a busy SQLite): close their sessions anyway (R10)
                for ctx in list(self._contexts.values()):
                    try:
                        await ctx.close()
                    except Exception as exc:  # noqa: BLE001 - best effort on unload
                        self.runtime.log("warning", f"关闭会话失败：{type(exc).__name__}")

    # ── running ──

    def _server_sem(self, server_id):
        limit = self.runtime.config.env.concurrent_num
        entry = self._server_sems.get(server_id)
        if entry is None or entry[0] != limit:
            entry = self._server_sems[server_id] = (limit, asyncio.Semaphore(limit))
        return entry[1]

    def _label(self, key):
        task_id = sync_id(key)
        if task_id:
            task = self.runtime.config.sync_task(task_id)
            return f"同步任务「{task.name if task else task_id}」"
        server_id, task_type, library_id = parse_key(key)
        server = self.runtime.config.server(server_id)
        name = server.name if server else server_id
        label = TASK_LABELS.get(task_type, task_type)
        if library_id and server:
            library = server.tasks.scantask.libraries.get(library_id)
            label += f"「{library.name if library and library.name else library_id}」"
        return f"「{name}」{label}"

    def _start(self, key, trigger, full=False):
        task = asyncio.create_task(self._run(key, trigger, full), name=f"prettyserver:{key}")
        self._running[key] = task
        task.add_done_callback(lambda done, key=key: self._finished(key, done))

    def _finished(self, key, task):
        if self._running.get(key) is task:
            del self._running[key]
            self._contexts.pop(key, None)
        if not task.cancelled() and task.exception() is not None:
            self.runtime.log("error", f"{key} 调度异常：{type(task.exception()).__name__}")

    def _job(self, key, trigger, full):
        config = self.runtime.config
        workers = config.env.concurrent_num
        task_id = sync_id(key)
        if task_id:
            task = config.sync_task(task_id)
            if task is None:
                return None
            servers = [config.server(i) for i in task.server_ids]
            if any(server is None for server in servers):
                return None
            full = full or task.is_first
            sems = [self._server_sem(s.id) for s in sorted(servers, key=lambda s: s.id)]
            ctx = ps_tasks.RunContext(self.runtime, None, SYNC_TYPE, key, server_sem=_AllOf(sems),
                                      tmdb_sem=self._tmdb_sem, workers=workers, owner=(task.id, task.name))
            pair_key = ps_config.sync_pair_key(task, config)

            async def body():
                _sync_servers(config, task)  # a manual run of a disabled task skipped config validation
                await ps_sync.run(ctx, task, servers, pair_key, full)

            after = (lambda: self.runtime.clear_first(task.id)) if full and task.is_first else None
            return _Job(key, SYNC_TYPE, self._label(key) + ("（全量）" if full else ""), ctx, body,
                        health=[s.id for s in servers], quiet=trigger == "schedule" and not full, after=after)
        server_id, task_type, library_id = parse_key(key)
        server = config.server(server_id)
        if server is None or task_type not in ps_tasks.TASKS:
            return None
        ctx = ps_tasks.RunContext(self.runtime, server, task_type, key, server_sem=self._server_sem(server_id),
                                  tmdb_sem=self._tmdb_sem, workers=workers)
        return _Job(key, task_type, self._label(key), ctx,
                    lambda: ps_tasks.TASKS[task_type](ctx, library_id=library_id),
                    health=[server.id], health_on_error=True)

    async def _run(self, key, trigger, full=False):
        job = self._job(key, trigger, full)
        if job is None:
            return
        ctx = job.ctx
        self._contexts[key] = ctx
        started = time.time()
        run_id = None
        if not job.quiet:
            run_id = await self._start_row(job, trigger, started)
            self.runtime.log("info", f"{job.label} 开始（{TRIGGER_LABELS.get(trigger, trigger)}）")
        status, error, ok = "success", "", None
        try:
            await job.body()
            ok = True
        except asyncio.CancelledError:
            status = "cancelled"
            raise
        except MediaError as exc:
            status, error = "failed", str(exc)
            ok = False
        except (ps_tasks.TaskAbort, TmdbError, ConfigError) as exc:
            status, error = "failed", str(exc)
        except Exception as exc:
            status, error = "failed", describe_error(exc)
            if self.runtime.logger is not None:
                self.runtime.logger.exception(f"[PrettyServer] {key} 运行异常")
        finally:
            await _completely(self._finish(job, run_id, trigger, started, status, error, ok))
        if job.after is not None and ok:
            try:
                await job.after()
            except Exception as exc:  # noqa: BLE001 - the run itself succeeded
                self.runtime.log("error", f"{job.label} 收尾失败：{describe_error(exc)}")

    async def _start_row(self, job, trigger, started):
        # The row insert runs in a thread that a cancel cannot stop: wait for it either way, so a run cancelled
        # right at the start is recorded as cancelled instead of staying "running" until the next restart.
        state = self.runtime.state
        ctx = job.ctx
        starting = asyncio.ensure_future(asyncio.to_thread(state.start_run, job.key, job.task_type, ctx.owner_id,
                                                           ctx.owner_name, trigger, started))
        try:
            return await asyncio.shield(starting)
        except asyncio.CancelledError:
            try:
                run_id = await _completely(starting)
            except asyncio.CancelledError:
                raise
            except Exception:  # noqa: BLE001 - the row was never written; nothing to finish
                await _completely(ctx.close())
                raise asyncio.CancelledError from None
            await _completely(self._finish(job, run_id, trigger, started, "cancelled", "", None))
            raise
        except BaseException:
            await ctx.close()
            raise

    async def _finish(self, job, run_id, trigger, started, status, error, ok):
        ctx = job.ctx
        state = self.runtime.state
        counts = ctx.counts
        if status == "success" and counts[ps_tasks.FAILED]:
            status = "partial"
        elif status == "success" and counts[ps_tasks.WARNED]:
            status = "warning"
        summary = ctx.summary()
        if status == "cancelled":
            summary = f"已取消 {counts['done']}/{counts['total']}；{summary}"
        quiet = job.quiet and ctx.quiet and status == "success"
        try:
            await ctx.close()
            await ctx.flush(force=True)
            if quiet:
                await asyncio.to_thread(state.record_idle, job.key, trigger, started, summary)
            else:
                if run_id is None:
                    run_id = await asyncio.to_thread(state.start_run, job.key, job.task_type, ctx.owner_id,
                                                     ctx.owner_name, trigger, started)
                await asyncio.to_thread(state.finish_run, run_id, job.key, status, summary, counts, error)
            if ok or (ok is False and job.health_on_error):
                for server_id in job.health:
                    await asyncio.to_thread(state.set_health, server_id, bool(ok), "连接正常" if ok else error)
        except Exception as exc:  # noqa: BLE001 - bookkeeping must not mask the run result
            self.runtime.log("error", f"{job.label} 记录结果失败：{type(exc).__name__}")
        if quiet:
            return
        level = "error" if status == "failed" else ("warning" if status in ("partial", "warning") else "info")
        detail = f"：{error}" if error else ""
        self.runtime.log(level, f"{job.label} {STATUS_LABELS.get(status, status)}，{summary}{detail}")


async def _completely(awaitable):
    """Run bookkeeping to the end even if cancelled again meanwhile (a double-click on 取消, unload), so a
    run never stays "running"; the cancellation is re-raised afterwards."""
    task = asyncio.ensure_future(awaitable)
    cancelled = False
    while True:
        try:
            result = await asyncio.shield(task)
            break
        except asyncio.CancelledError:
            if task.done():
                raise
            cancelled = True
    if cancelled:
        raise asyncio.CancelledError
    return result


def _sync_servers(config, task):
    """The task's two servers, or ConfigError when they cannot sync (R5: Plex / Emby; Emby needs a login)."""
    servers = []
    for server_id in task.server_ids:
        server = config.server(server_id)
        if server is None:
            raise ConfigError("同步任务引用的服务器不存在")
        if server.type not in ps_config.SYNC_SERVER_TYPES:
            raise ConfigError(f"暂不支持 {ps_config.TYPE_LABELS[server.type]} 观看同步")
        if server.type == "emby" and not server.has_login:
            raise ConfigError(f"Emby 服务器「{server.name}」需要填写用户名（账号登录）才能同步观看记录")
        servers.append(server)
    return servers
