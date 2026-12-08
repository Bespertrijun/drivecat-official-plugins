"""The five single-server tasks, ported from PrettyServer task/*.py, plus the per-run context.

Every task first collects a slim list of items and only then edits them: the servers list items by sort
name, so editing names while paging would shift later items past the cursor and silently skip them.
"""

import asyncio
import re
import time

import ps_text
from ps_client import MediaError, describe_error, make_client
from ps_state import LEVELS
from ps_tmdb import Tmdb, TmdbError

CHANGED, UNCHANGED, WARNED, FAILED = "changed", "unchanged", "warned", "failed"
FLUSH_ROWS = 200
ABORT_STREAK = 20  # consecutive item failures (server down, token revoked) end the run early
TRACEBACKS = 3  # unexpected per-item exceptions written to the DriveCat log per run
EMBY_VIDEO_LIBS = ("movies", "tvshows", "mixed")
_TMDB_GUID = re.compile(r"^tmdb://(\d{1,12})$", re.IGNORECASE)
_DIGITS = re.compile(r"^\d{1,12}$")


class TaskAbort(Exception):
    """Ends the whole run with this message instead of failing every remaining item."""


class RunContext:
    def __init__(self, runtime, server, task_type, key, *, server_sem, tmdb_sem, workers, owner=None):
        """server: the server a single-server task works on (None for sync); owner: (id, name) for logs."""
        self.runtime = runtime
        self.server = server
        self.owner_id, self.owner_name = owner or (server.id, server.name)
        self.task_type = task_type
        self.key = key
        self.env = runtime.config.env
        self.server_sem = server_sem
        self.tmdb_sem = tmdb_sem
        self.workers = max(1, workers)
        self.client = make_client(server) if server is not None else None
        self.counts = {"total": 0, "done": 0, CHANGED: 0, UNCHANGED: 0, WARNED: 0, FAILED: 0}
        self.note = ""  # replaces the count summary for tasks that are not item lists (scan)
        self.quiet = False  # nothing happened: keep it out of the run history and the DriveCat log
        self._tmdb = None
        self._rows = []
        self._streak = 0
        self._tracebacks = 0
        self._abort = None
        self._last_error = ""

    @property
    def tmdb(self):
        if self._tmdb is None:
            self._tmdb = Tmdb(self.env, self.tmdb_sem)
        return self._tmdb

    # ── logging (R9) ──

    def log(self, level, message):
        # read every time: a level changed in the settings applies to running tasks too (R9)
        if LEVELS[level] >= LEVELS.get(self.runtime.config.env.log_level, LEVELS["WARNING"]):
            self._rows.append((time.time(), level, self.owner_id, self.owner_name, self.key, self.task_type,
                               str(message)[:1000]))

    async def flush(self, force=False):
        if not self._rows or (not force and len(self._rows) < FLUSH_ROWS):
            return
        rows, self._rows = self._rows, []
        try:
            await asyncio.to_thread(self.runtime.state.add_logs, rows)
        except Exception as exc:  # noqa: BLE001 - losing item logs must not fail the task
            self.runtime.log("warning", f"写入运行日志失败：{type(exc).__name__}")

    async def close(self):
        if self.client is not None:
            await self.client.close()
        if self._tmdb is not None:
            await self._tmdb.close()

    # ── worker pool (R10) ──

    async def each(self, items, handler, name, workers=None):
        """handler(item) -> status on a fixed pool sharing the per-server limit; errors stay per item."""
        items = list(items)
        self.counts["total"] += len(items)
        iterator = iter(items)

        async def worker():
            for item in iterator:
                if self._abort is not None:
                    return
                await self._one(handler, item, name)

        workers = [asyncio.create_task(worker()) for _ in range(min(workers or self.workers, len(items)))]
        try:
            await asyncio.gather(*workers)
        finally:
            for task in workers:
                task.cancel()
            await asyncio.gather(*workers, return_exceptions=True)
        if self._abort is not None:
            raise self._abort

    async def _one(self, handler, item, name):
        try:
            async with self.server_sem:
                status = await handler(item)
        except TaskAbort as exc:
            self._abort = exc
            return
        except TmdbError as exc:
            if exc.fatal:
                self._abort = TaskAbort(str(exc))
                return
            status = self._failed(name(item), str(exc))
        except MediaError as exc:
            status = self._failed(name(item), str(exc))
        except Exception as exc:
            status = self._failed(name(item), describe_error(exc))
            if self._tracebacks < TRACEBACKS:
                self._tracebacks += 1
                if self.runtime.logger is not None:
                    self.runtime.logger.exception(f"[PrettyServer] {self.key} 处理「{name(item)}」异常")
        self.counts[status] += 1
        self.counts["done"] += 1
        self._streak = self._streak + 1 if status == FAILED else 0
        if self._streak >= ABORT_STREAK and self._abort is None:
            self._abort = TaskAbort(f"连续 {ABORT_STREAK} 项失败，任务已中止。最后一个错误：{self._last_error}")
        await self.flush()

    def _failed(self, label, error):
        self._last_error = error
        self.log("ERROR", f"{label}：{error}")
        return FAILED

    def summary(self):
        if self.note:
            return self.note
        c = self.counts
        parts = [f"共 {c['total']} 项", f"修改 {c[CHANGED]}", f"未变 {c[UNCHANGED]}"]
        if c[WARNED]:
            parts.append(f"需处理 {c[WARNED]}")
        if c[FAILED]:
            parts.append(f"失败 {c[FAILED]}")
        return "，".join(parts)


# ── helpers ──

def emby_tmdbid(item):
    for key, value in (item.get("ProviderIds") or {}).items():
        if key.lower() == "tmdb" and value and _DIGITS.match(str(value)):
            return str(value)
    return None


def plex_tmdbid(meta):
    for guid in meta.get("Guid") or []:
        match = _TMDB_GUID.match(str(guid.get("id") or ""))
        if match:
            return match.group(1)
    return None


def _slim(item, keys):
    return {k: item.get(k) for k in keys}


def _emby_name(item):
    return item.get("Name") or item.get("Id") or "?"


def _plex_name(item):
    return item.get("title") or item.get("ratingKey") or "?"


async def _emby_libraries(ctx, kinds):
    libraries = await ctx.client.libraries()
    chosen = [lib for lib in libraries if lib["type"] in kinds]
    for lib in libraries:
        if lib["type"] not in kinds:
            ctx.log("DEBUG", f"媒体库「{lib['name']}」类型为 {lib['type']}，跳过")
    return chosen


async def _emby_collect(ctx, libraries, item_types, keys, fields="ProviderIds,OriginalTitle,SortName,ForcedSortName"):
    items = []
    for lib in libraries:
        async for item in ctx.client.library_items(lib["id"], item_types, fields):
            items.append(_slim(item, keys))
    return items


async def _plex_collect(ctx):
    libraries = await ctx.client.libraries()
    items = []
    for lib in libraries:
        if lib["type"] not in ("movie", "show"):
            ctx.log("DEBUG", f"媒体库「{lib['name']}」类型为 {lib['type']}，跳过")
            continue
        async for item in ctx.client.iter_section(lib["id"]):
            if item.get("type") in ("movie", "show"):
                entry = _slim(item, ("ratingKey", "title", "titleSort", "type"))
                entry["section"] = lib["id"]
                items.append(entry)
    return items


async def _edit_emby_item(ctx, item_id, changes, lock=()):
    data = await ctx.client.item(item_id)
    if not isinstance(data, dict):
        raise MediaError(f"条目 {item_id} 数据无法识别")
    data.update(changes)
    if lock:
        locked = list(data.get("LockedFields") or [])
        locked += [field for field in lock if field not in locked]
        data["LockedFields"] = locked
    await ctx.client.update_item(item_id, data)


# ── roletask: Chinese actor names ──

async def roletask(ctx, **_):
    ctx.tmdb  # noqa: B018 - fail fast when the TMDB key is missing
    await asyncio.to_thread(ps_text.load_opencc)
    if ctx.server.type == "plex":
        await ctx.each(await _plex_collect(ctx), lambda item: _plex_roles(ctx, item), _plex_name)
    else:
        people = [_slim(p, ("Id", "Name", "ProviderIds")) async for p in ctx.client.iter_persons()]
        await ctx.each(people, lambda person: _emby_person(ctx, person), _emby_name)


async def _emby_person(ctx, person):
    name = person.get("Name") or ""
    if ps_text.check_chs(name):
        ctx.log("DEBUG", f"{name}：已是中文名")
        return UNCHANGED
    tmdbid = emby_tmdbid(person)
    if not tmdbid:
        ctx.log("DEBUG", f"{name}：没有 TMDB ID")
        return UNCHANGED
    found, alias = await ctx.tmdb.person_alias(tmdbid)
    if not found:
        ctx.log("DEBUG", f"{name}：TMDB 找不到人物 {tmdbid}")
        return UNCHANGED
    if not alias:
        ctx.log("DEBUG", f"{name}：TMDB 没有简体中文名")
        return UNCHANGED
    await _edit_emby_item(ctx, person["Id"], {"Name": alias})
    ctx.log("INFO", f"{name} → {alias}")
    return CHANGED


async def _plex_roles(ctx, item):
    title = _plex_name(item)
    meta = await ctx.client.metadata(item["ratingKey"])
    tmdbid = plex_tmdbid(meta)
    if not tmdbid:
        ctx.log("WARNING", f"{title}：没有 TMDB ID，请检查刮削")
        return WARNED
    cast = await ctx.tmdb.acting_cast("tv" if item["type"] == "show" else "movie", tmdbid)
    if cast is None:
        ctx.log("WARNING", f"{title}：TMDB 找不到条目 {tmdbid}，请检查刮削")
        return WARNED
    roles = [dict(role) for role in meta.get("Role") or []]
    renamed = []
    for role in roles:
        tag = role.get("tag") or ""
        if not tag or ps_text.check_chs(tag):
            continue
        person_id = cast.get(tag)
        if person_id is None:
            ctx.log("DEBUG", f"{title}：{tag} 不在 TMDB 演员表中")
            continue
        _, alias = await ctx.tmdb.person_alias(person_id)
        if alias:
            renamed.append(f"{tag} → {alias}")
            role["tag"] = alias
    if not renamed:
        ctx.log("DEBUG", f"{title}：没有可替换的演员名")
        return UNCHANGED
    await ctx.client.edit_actors(item["ratingKey"], roles)
    ctx.log("INFO", f"{title}：{'，'.join(renamed)}")
    return CHANGED


# ── sorttask: pinyin sort title and search keywords (R8) ──

async def sorttask(ctx, **_):
    await asyncio.to_thread(ps_text.load_pinyin)
    phrases = ctx.env.custom_phrases
    if ctx.server.type == "plex":
        items = await _plex_collect(ctx)
        await ctx.each(items, lambda item: _plex_sort(ctx, item, phrases), _plex_name)
        return
    libraries = await _emby_libraries(ctx, EMBY_VIDEO_LIBS)
    keys = ("Id", "Name", "SortName", "ForcedSortName", "OriginalTitle", "ProviderIds")
    items = await _emby_collect(ctx, libraries, "Movie,Series", keys)
    await ctx.each(items, lambda item: _emby_sort(ctx, item, phrases), _emby_name)


async def _plex_sort(ctx, item, phrases):
    title = _plex_name(item)
    values = ps_text.sort_values(item.get("title"), phrases)
    if values is None:
        ctx.log("DEBUG", f"{title}：标题无法生成排序")
        return UNCHANGED
    initials = values[0]
    if item.get("titleSort") == initials:
        ctx.log("DEBUG", f"{title}：排序已是 {initials}")
        return UNCHANGED
    await ctx.client.edit_title_sort(item["section"], item["ratingKey"], 2 if item["type"] == "show" else 1,
                                     initials)
    ctx.log("INFO", f"{title}：排序 → {initials}")
    return CHANGED


async def _emby_sort(ctx, item, phrases):
    title = _emby_name(item)
    values = ps_text.sort_values(item.get("Name"), phrases, emby_tmdbid(item))
    if values is None:
        ctx.log("DEBUG", f"{title}：标题无法生成排序")
        return UNCHANGED
    _, sort_name, search = values
    emby = ctx.server.type == "emby"
    current = item.get("SortName") if emby else item.get("ForcedSortName")
    if str(current or "").casefold() == sort_name.casefold() and item.get("OriginalTitle") == search:
        ctx.log("DEBUG", f"{title}：排序已是 {sort_name}")
        return UNCHANGED
    if emby:
        changes = {"OriginalTitle": search, "ForcedSortName": sort_name, "SortName": sort_name}
        await _edit_emby_item(ctx, item["Id"], changes, lock=("OriginalTitle", "SortName"))
    else:
        await _edit_emby_item(ctx, item["Id"], {"OriginalTitle": search, "ForcedSortName": sort_name})
    ctx.log("INFO", f"{title}：排序 → {sort_name}，搜索词 → {search}")
    return CHANGED


# ── scantask: refresh one library ──

async def scantask(ctx, library_id=None, **_):
    configured = ctx.server.tasks.scantask.libraries.get(library_id)
    name = configured.name if configured and configured.name else library_id
    ctx.counts["total"] = 1
    libraries = {lib["id"]: lib for lib in await ctx.client.libraries()}
    if library_id not in libraries:
        ctx.counts[WARNED] = ctx.counts["done"] = 1
        ctx.log("WARNING", f"媒体库「{name}」在服务器上不存在，请重新选择扫库的媒体库")
        ctx.note = f"媒体库「{name}」不存在"
        return
    name = libraries[library_id]["name"] or name
    await ctx.client.refresh_library(library_id)
    ctx.counts[CHANGED] = ctx.counts["done"] = 1
    ctx.log("INFO", f"已触发扫描媒体库「{name}」")
    ctx.note = f"已触发扫描「{name}」"


# ── mergetask: merge movie versions sharing a TMDB ID (movies only, also in mixed libraries) ──

async def mergetask(ctx, **_):
    entries = []
    for lib in await _emby_libraries(ctx, ("movies", "mixed")):
        groups = {}
        for movie in await _emby_collect(ctx, [lib], "Movie", ("Id", "Name", "ProviderIds"), "ProviderIds"):
            tmdbid = emby_tmdbid(movie)
            if tmdbid:
                groups.setdefault(tmdbid, []).append(movie)
            else:
                entries.append(("missing", movie))
        entries += [("group", group) for group in groups.values()]

    async def handle(entry):
        kind, value = entry
        if kind == "missing":
            ctx.log("WARNING", f"{_emby_name(value)}：没有 TMDB ID，请检查刮削")
            return WARNED
        if len(value) < 2:
            return UNCHANGED
        await ctx.client.merge_versions([movie["Id"] for movie in value])
        ctx.log("INFO", f"{_emby_name(value[0])}：合并 {len(value)} 个版本")
        return CHANGED

    await ctx.each(entries, handle, lambda entry: _emby_name(entry[1] if entry[0] == "missing" else entry[1][0]))


# ── titletask: Chinese movie / series / season titles ──

async def titletask(ctx, **_):
    cfg = ctx.server.tasks.titletask
    if not (cfg.movie_title or cfg.show_title or cfg.season_title):
        ctx.note = "未开启任何标题修正项"
        return
    ctx.tmdb  # noqa: B018 - fail fast when the TMDB key is missing
    entries = []
    keys = ("Id", "Name", "ProviderIds")
    if cfg.movie_title:
        libraries = await _emby_libraries(ctx, ("movies", "mixed"))
        entries += [("movie", item) for item in await _emby_collect(ctx, libraries, "Movie", keys, "ProviderIds")]
    if cfg.show_title or cfg.season_title:
        libraries = await _emby_libraries(ctx, ("tvshows", "mixed"))
        entries += [("series", item) for item in await _emby_collect(ctx, libraries, "Series", keys, "ProviderIds")]
    await ctx.each(entries, lambda entry: _title(ctx, cfg, *entry), lambda entry: _emby_name(entry[1]))


async def _title(ctx, cfg, kind, item):
    name = _emby_name(item)
    tmdbid = emby_tmdbid(item)
    if not tmdbid:
        ctx.log("WARNING", f"{name}：没有 TMDB ID，无法查询中文标题，请检查刮削")
        return WARNED
    changed = False
    if kind == "movie" or cfg.show_title:
        changed = await _main_title(ctx, kind, item, tmdbid)
    if kind == "series" and cfg.season_title:
        changed = await _season_titles(ctx, item, tmdbid) or changed
    return CHANGED if changed else UNCHANGED


async def _main_title(ctx, kind, item, tmdbid):
    name = _emby_name(item)
    if ps_text.has_chinese_no_japanese(item.get("Name") or ""):
        ctx.log("DEBUG", f"{name}：已是中文标题")
        return False
    title = await (ctx.tmdb.movie_title(tmdbid) if kind == "movie" else ctx.tmdb.show_title(tmdbid))
    if not title:
        ctx.log("DEBUG", f"{name}：TMDB 没有中文标题")
        return False
    if title == item.get("Name"):
        return False
    await _edit_emby_item(ctx, item["Id"], {"Name": title})
    ctx.log("INFO", f"{name} → {title}")
    return True


async def _season_titles(ctx, series, tmdbid):
    name = _emby_name(series)
    changed = False
    for season in await ctx.client.seasons(series["Id"]):
        number = season.get("IndexNumber")
        if not isinstance(number, int):
            continue
        title = await ctx.tmdb.season_title(tmdbid, number)
        if not title:
            ctx.log("DEBUG", f"{name}：第 {number} 季 TMDB 没有中文标题")
            continue
        if season.get("Name") == title:
            continue
        await _edit_emby_item(ctx, season["Id"], {"Name": title})
        ctx.log("INFO", f"{name}：第 {number} 季 → {title}")
        changed = True
    return changed


TASKS = {"roletask": roletask, "sorttask": sorttask, "scantask": scantask, "mergetask": mergetask,
         "titletask": titletask}
