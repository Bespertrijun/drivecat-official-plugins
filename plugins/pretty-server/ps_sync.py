"""Cross-server watch sync for Plex / Emby (R2, R4, R5), rewritten from PrettyServer task/synctask.py.

Two modes:
- full: walk every movie and show on the first server, match the second by provider id and apply the full
  rules per movie / episode: both watched -> skip; one watched -> mark the other; neither -> the longer
  progress wins when they differ by more than 5 s. "Unwatched" is never synced.
- incremental: read each server's recent played and in-progress lists newer than the stored watermarks and
  push every entry to the other server unless the other side already matches or holds the newer state.

Anti-echo is a state comparison: a write we made shows up in the other server's lists next round, finds
both sides equal and is skipped. Watermarks advance to the newest time fetched, but stop before an entry
that failed (retried next round, at most MAX_ATTEMPTS times); a cancelled run saves nothing.
"""

import asyncio
import re
from dataclasses import dataclass, field
from datetime import datetime

from ps_client import MediaError, make_client
from ps_config import TYPE_LABELS
from ps_tasks import CHANGED, UNCHANGED, WARNED, TaskAbort

TOLERANCE_MS = 5000
PAGE = 20
CAP = 200
MAX_ATTEMPTS = 5
MAX_KEYS = 500
MAX_ROWS = 1000  # raw list rows read per list and round (Plex history also holds music / photo rows)
RESUME_MAX = 0.9  # a position this far in makes the server mark the item played instead (Plex / Emby defaults)
EMBY_RESUME_MIN = 0.05  # Emby drops positions below this
EMBY_MIN_RUNTIME_MS = 300_000  # Emby marks shorter items played instead of saving a position
STREAMS = ("viewed", "viewing")
STREAM_LABELS = {"viewed": "已看记录", "viewing": "继续观看"}
ID_ORDER = ("tmdb", "imdb", "tvdb")
_ID_RULES = {"tmdb": re.compile(r"^\d{1,12}$"), "tvdb": re.compile(r"^\d{1,12}$"),
             "imdb": re.compile(r"^tt\d{5,12}$")}
_PLEX_GUID = re.compile(r"^(tmdb|tvdb|imdb)://([^?/#]+)", re.IGNORECASE)
_PLEX_LEGACY = re.compile(r"^com\.plexapp\.agents\.(themoviedb|thetvdb|imdb)://([^?/#]+)", re.IGNORECASE)
_LEGACY_NAMES = {"themoviedb": "tmdb", "thetvdb": "tvdb", "imdb": "imdb"}
_EMBY_TIME = re.compile(r"^(\d{4}-\d\d-\d\dT\d\d:\d\d:\d\d)(?:\.(\d+))?(Z|[+-]\d\d:?\d\d)?$")
_EMBY_KINDS = {"Movie": "movie", "Series": "show", "Episode": "episode"}

QUIET_NOTE = "没有新的观看记录"
FIRST_NOTE = "首次运行：已记录同步起点，之后的新观看记录会自动同步；已有的观看记录请运行一次全量同步"


# ── normalised media ──

@dataclass
class Media:
    kind: str  # movie | show | episode
    id: str
    name: str
    played: bool = False
    position: int = 0  # ms
    last: float = 0.0  # epoch seconds of the latest play / progress on this server
    duration: int = 0  # ms (Plex progress writes)
    ids: dict = field(default_factory=dict)  # provider ids of a movie or show
    show_id: str = ""
    show_name: str = ""
    season: int | None = None
    episode: int | None = None
    at: float = 0.0  # time of this entry in its history / resume list
    key: str = ""  # unique within its list (one Plex item can have several history rows)

    @property
    def code(self):
        def two(n):
            return "??" if n is None else f"{n:02d}"
        return f"S{two(self.season)}E{two(self.episode)}"

    @property
    def label(self):
        return f"{self.show_name or '?'} {self.code}" if self.kind == "episode" else self.name


def _int(value):
    try:
        return int(value)
    except (TypeError, ValueError):
        return None


def clean_ids(pairs):
    out = {}
    for key, value in pairs:
        key, value = str(key).lower(), str(value or "").strip()
        rule = _ID_RULES.get(key)
        if rule and rule.match(value) and key not in out:
            out[key] = value
    return out


def same_title(a, b):
    """The first provider both sides carry decides (tmdb > imdb > tvdb); no shared provider -> no match."""
    for key in ID_ORDER:
        if key in a and key in b:
            return a[key] == b[key]
    return False


def emby_time(value):
    match = _EMBY_TIME.match(str(value or "").strip())
    if not match:
        return 0.0
    base, fraction, zone = match.groups()
    text = base + (f".{fraction[:6].ljust(6, '0')}" if fraction else "") + ("+00:00" if zone in (None, "Z") else zone)
    try:
        return datetime.fromisoformat(text).timestamp()
    except ValueError:
        return 0.0


def plex_ids(meta):
    pairs = []
    for guid in meta.get("Guid") or []:
        match = _PLEX_GUID.match(str(guid.get("id") or ""))
        if match:
            pairs.append(match.groups())
    match = _PLEX_LEGACY.match(str(meta.get("guid") or ""))
    if match:
        pairs.append((_LEGACY_NAMES[match.group(1).lower()], match.group(2)))
    return clean_ids(pairs)


def plex_media(meta):
    kind = meta.get("type")
    if kind not in ("movie", "show", "episode"):
        return None
    rating_key = str(meta.get("ratingKey") or "")
    media = Media(kind=kind, id=rating_key, name=str(meta.get("title") or rating_key or "?"),
                  played=(_int(meta.get("viewCount")) or 0) > 0, position=_int(meta.get("viewOffset")) or 0,
                  last=float(_int(meta.get("lastViewedAt")) or 0), duration=_int(meta.get("duration")) or 0)
    if kind == "episode":
        parent = meta.get("grandparentRatingKey") or str(meta.get("grandparentKey") or "").rstrip("/").rsplit("/", 1)[-1]
        media.show_id = str(parent or "")
        media.show_name = str(meta.get("grandparentTitle") or "")
        media.season, media.episode = _int(meta.get("parentIndex")), _int(meta.get("index"))
    else:
        media.ids = plex_ids(meta)
    media.at, media.key = media.last, rating_key
    return media


def emby_media(item):
    kind = _EMBY_KINDS.get(item.get("Type"))
    if kind is None or not item.get("Id"):
        return None
    data = item.get("UserData") or {}
    media = Media(kind=kind, id=str(item["Id"]), name=str(item.get("Name") or item["Id"]),
                  played=bool(data.get("Played")), position=(_int(data.get("PlaybackPositionTicks")) or 0) // 10000,
                  last=emby_time(data.get("LastPlayedDate")),
                  duration=(_int(item.get("RunTimeTicks")) or 0) // 10000)
    if kind == "episode":
        media.show_id = str(item.get("SeriesId") or "")
        media.show_name = str(item.get("SeriesName") or "")
        media.season, media.episode = _int(item.get("ParentIndexNumber")), _int(item.get("IndexNumber"))
    else:
        media.ids = clean_ids((item.get("ProviderIds") or {}).items())
    media.at, media.key = media.last, media.id
    return media


def clock(ms):
    seconds = max(0, int(ms) // 1000)
    return f"{seconds // 3600}:{seconds // 60 % 60:02d}:{seconds % 60:02d}"


def is_new(entry, mark):
    if entry.at <= 0:
        return False
    return entry.at > mark["t"] or (entry.at == mark["t"] and entry.key not in mark["keys"])


def advance(mark, entries, finished):
    """Next mark of one list: past every entry when all finished, else just before the oldest unfinished."""
    if not entries:
        return {"t": mark["t"], "keys": list(mark["keys"])}
    pending = [e.at for e in entries if e.key not in finished]
    t = min(pending) if pending else max(e.at for e in entries)
    keys = [e.key for e in entries if e.at == t and e.key in finished]
    if t == mark["t"]:
        keys = list(mark["keys"]) + keys
    return {"t": t, "keys": list(dict.fromkeys(keys))[-MAX_KEYS:]}


def empty_mark():
    return {"t": 0.0, "keys": []}


# ── one side of the pair ──

class Side:
    def __init__(self, index, server):
        self.index = index
        self.server = server
        self.client = make_client(server)
        self.label = f"{TYPE_LABELS[server.type]}「{server.name}」"
        self._shows = {}

    async def close(self):
        await self.client.close()

    async def recent(self, stream, mark):
        """(entries newer than mark, capped): pages newest-first only while a whole page is newer. Rows that
        are not movies / episodes count for the paging decision too, so they cannot make it read on forever."""
        out, start = [], 0
        while True:
            raw, entries, times = await self._fetch(stream, start, PAGE, mark["t"])
            fresh = [e for e in entries if is_new(e, mark)]
            out.extend(fresh)
            if raw < PAGE or len(fresh) < len(entries) or any(t < mark["t"] for t in times):
                return out, False
            start += PAGE
            if len(out) >= CAP or start >= MAX_ROWS:
                return out, True

    async def head(self, stream):
        """Mark at the newest row of a list (of any type): the starting point when nothing is stored yet."""
        _, entries, times = await self._fetch(stream, 0, PAGE, None)
        times = [t for t in times if t > 0]
        if not times:
            return empty_mark()
        top = max(times)
        return {"t": top, "keys": [e.key for e in entries if e.at == top]}

    def position_skip(self, media, position):
        """Why a position cannot be written to this item (None: it can): the server would turn it into
        "played" (a state sync never creates) or drop it."""
        if media.duration <= 0:
            return "对端没有片长信息，写入进度会被当作已看"
        if position >= media.duration * RESUME_MAX:
            return "进度超过片长的 90%，对端会直接标记为已看"
        return None

    async def show(self, show_id):
        """The show of an episode (for its provider ids); None when it no longer exists."""
        if not show_id:
            return None
        if show_id not in self._shows:
            try:
                self._shows[show_id] = await self._load_show(show_id)
            except MediaError as exc:
                if exc.status != 404:
                    raise
                self._shows[show_id] = None
        return self._shows[show_id]


class PlexSide(Side):
    def __init__(self, index, server):
        super().__init__(index, server)
        self._indexes = {}
        self._index_lock = asyncio.Lock()

    async def _fetch(self, stream, start, size, since):
        if stream == "viewed":
            rows = await self.client.history_page(start, size, since)
            entries, times = [], [float(_int(row.get("viewedAt")) or 0) for row in rows]
            for row, at in zip(rows, times, strict=True):
                media = plex_media(row)
                if media is None or media.kind == "show":
                    continue
                media.at = at
                media.key = f"h{row.get('historyKey') or (media.id + ':' + str(int(media.at)))}"
                entries.append(media)
            return len(rows), entries, times
        items = await self.client.continue_watching()  # a hub: one short list, not paged
        parsed = [m for m in map(plex_media, items) if m]
        entries = [m for m in parsed if m.kind != "show" and m.position > 0]
        return 0, entries, [m.at for m in parsed]

    async def current(self, entry):
        if not entry.id:
            return None
        try:
            media = plex_media(await self.client.metadata(entry.id))
        except MediaError as exc:
            if exc.status == 404:
                return None
            raise
        if media is not None and media.kind == "episode" and not media.show_name:
            media.show_name = entry.show_name
        return media

    async def _load_show(self, show_id):
        return plex_media(await self.client.metadata(show_id))

    async def _index(self, kind):
        async with self._index_lock:  # built once per run, only when a lookup is needed
            if kind not in self._indexes:
                index = {}
                for library in await self.client.libraries():
                    if library["type"] != kind:
                        continue
                    async for meta in self.client.iter_section(library["id"], {"includeGuids": 1}):
                        media = plex_media(meta)
                        if media is not None and media.kind == kind:
                            for pair in media.ids.items():
                                index.setdefault(pair, []).append(media)
                self._indexes[kind] = index
        return self._indexes[kind]

    async def find(self, kind, ids):
        index = await self._index(kind)
        seen, out = set(), []
        for pair in ids.items():
            for media in index.get(pair, ()):
                if media.id not in seen and same_title(ids, media.ids):
                    seen.add(media.id)
                    out.append(media)
        return out

    async def episodes(self, show):
        episodes = [m for m in map(plex_media, await self.client.all_leaves(show.id)) if m and m.kind == "episode"]
        for media in episodes:
            media.show_name = media.show_name or show.name
        return episodes

    async def library(self):
        items = []
        for library in await self.client.libraries():
            if library["type"] not in ("movie", "show"):
                continue
            async for meta in self.client.iter_section(library["id"], {"includeGuids": 1}):
                media = plex_media(meta)
                if media is not None and media.kind == library["type"]:
                    items.append(media)
        return items

    async def mark_played(self, media):
        await self.client.mark_played(media.id)

    async def set_position(self, media, position):
        await self.client.set_position(media.id, position, media.duration)


class EmbySide(Side):
    async def _fetch(self, stream, start, size, since):
        page = self.client.played_page if stream == "viewed" else self.client.resume_page
        rows = await page(start, size)
        parsed = [m for m in map(emby_media, rows) if m]
        entries = [m for m in parsed if m.kind != "show" and (stream == "viewed" or m.position > 0)]
        return len(rows), entries, [m.at for m in parsed]

    async def current(self, entry):
        return entry  # the list rows already carry this user's UserData

    async def _load_show(self, show_id):
        return emby_media(await self.client.user_item(show_id))

    async def find(self, kind, ids):
        rows = await self.client.find_by_ids("Movie" if kind == "movie" else "Series", ids)
        return [m for m in map(emby_media, rows) if m and m.kind == kind and same_title(ids, m.ids)]

    async def episodes(self, show):
        episodes = [m for m in map(emby_media, await self.client.episodes(show.id)) if m and m.kind == "episode"]
        for media in episodes:
            media.show_name = media.show_name or show.name
        return episodes

    async def library(self):
        await self.client._user_id()
        items = []
        async for row in self.client.iter_items(Recursive="true", IncludeItemTypes="Movie,Series",
                                                Fields=self.client.sync_fields):
            media = emby_media(row)
            if media is not None and media.kind in ("movie", "show"):
                items.append(media)
        return items

    async def mark_played(self, media):
        await self.client.mark_played(media.id)

    async def set_position(self, media, position):
        await self.client.set_position(media.id, position)

    def position_skip(self, media, position):
        reason = super().position_skip(media, position)
        if reason is None and media.duration < EMBY_MIN_RUNTIME_MS:
            reason = "片长不足 5 分钟，Emby 会直接标记为已看"
        if reason is None and position < media.duration * EMBY_RESUME_MIN:
            reason = "进度不足片长的 5%，Emby 不会记录"
        return reason


SIDES = {"plex": PlexSide, "emby": EmbySide}


# ── decisions ──

def push_skip_reason(src, dst):
    """Why an incremental entry is not pushed (None: push it). Watched wins; never un-watch."""
    if src.played:
        if dst.played:
            return "两边都已看"
    elif src.position <= 0:
        return "没有播放进度"
    elif dst.played:
        return "对端已看"
    elif abs(dst.position - src.position) <= TOLERANCE_MS:
        return "进度一致"
    if dst.last and src.last and dst.last > src.last:
        return "对端的记录更新"
    return None


def full_action(a, b):
    """(target index, value) for a full-sync pair; value "played" or a position in ms. None: nothing."""
    if a.played and b.played:
        return None
    if a.played:
        return 1, "played"
    if b.played:
        return 0, "played"
    if max(a.position, b.position) <= 0 or abs(a.position - b.position) <= TOLERANCE_MS:
        return None
    return (1, a.position) if a.position > b.position else (0, b.position)


# ── the run ──

class SyncRun:
    def __init__(self, ctx, task, servers, pair_key):
        self.ctx = ctx
        self.task = task
        self.pair_key = pair_key
        self.sides = [SIDES[server.type](index, server) for index, server in enumerate(servers)]

    async def close(self):
        for side in self.sides:
            await side.close()

    async def _write(self, side, media, value, name):
        if value == "played":
            await side.mark_played(media)
            self.ctx.log("INFO", f"「{name}」：{side.label} 已标记为已看")
        else:
            await side.set_position(media, value)
            self.ctx.log("INFO", f"「{name}」：{side.label} 进度同步为 {clock(value)}")

    async def _heads(self):
        return {f"{side.index}:{stream}": await side.head(stream) for side in self.sides for stream in STREAMS}

    async def _save(self, marks):
        await asyncio.to_thread(self.ctx.runtime.state.save_watermark, self.task.id, self.pair_key,
                                {"marks": marks})

    # ── full ──

    async def full(self):
        marks = await self._heads()  # taken first: anything played during the walk is picked up afterwards
        items = await self.sides[0].library()
        await self.ctx.each(items, self._full_item, lambda m: m.name)
        for mark in marks.values():
            mark["after_full"] = True  # the next round re-reads the walk's own writes: no "too many" warning
        await self._save(marks)

    async def _full_item(self, item):
        a, b = self.sides
        if not item.ids:
            self.ctx.log("WARNING", f"{a.label}「{item.name}」没有任何刮削 ID（TMDB / IMDB / TVDB），无法匹配")
            return WARNED
        targets = await b.find(item.kind, item.ids)
        if not targets:
            self.ctx.log("DEBUG", f"「{item.name}」在 {b.label} 中未找到")
            return UNCHANGED
        if item.kind == "movie":
            return CHANGED if await self._full_group(item, targets, item.name) else UNCHANGED
        episodes = [e for e in await a.episodes(item) if e.season is not None and e.episode is not None]
        theirs = {}
        for target in targets if episodes else ():
            for other in await b.episodes(target):
                theirs.setdefault((other.season, other.episode), []).append(other)
        changed = False
        for episode in episodes:
            others = theirs.get((episode.season, episode.episode))
            if others:
                changed |= await self._full_group(episode, others, f"{item.name} {episode.code}")
        return CHANGED if changed else UNCHANGED

    async def _full_group(self, mine, theirs, name):
        """Bring a title on the first server and its matches on the second (normally one; two copies of a
        movie in different libraries happen) to the best state among them: watched, else the longest progress.
        Every copy is compared with that one state, so a shorter progress never overwrites a longer one."""
        copies = [(self.sides[0], mine)] + [(self.sides[1], media) for media in theirs]
        best = max((media for _, media in copies), key=lambda m: (m.played, m.position))
        changed = False
        for side, media in copies:
            action = None if media is best else full_action(best, media)
            if action is None:
                continue
            value = action[1]
            reason = None if value == "played" else side.position_skip(media, value)
            if reason:
                self.ctx.log("INFO", f"「{name}」：{side.label} {reason}，跳过")
                continue
            await self._write(side, media, value, name)
            # keep the in-memory copy current: the Plex lookup index is reused for the rest of the run
            if value == "played":
                media.played = True
            else:
                media.position = value
            changed = True
        return changed

    # ── incremental ──

    async def incremental(self):
        stored = await asyncio.to_thread(self.ctx.runtime.state.watermark, self.task.id, self.pair_key)
        if stored is None:
            await self._save(await self._heads())
            self.ctx.note = FIRST_NOTE
            self.ctx.log("INFO", FIRST_NOTE)
            return
        marks = stored.get("marks") or {}
        fetched, work = {}, []
        for side in self.sides:
            for stream in STREAMS:
                sid = f"{side.index}:{stream}"
                mark = marks.setdefault(sid, empty_mark())
                mark.setdefault("keys", [])
                entries, capped = await side.recent(stream, mark)
                if capped and mark.get("after_full"):
                    self.ctx.log("INFO", f"{side.label} 的{STREAM_LABELS[stream]}在全量同步后新增较多（多为全量"
                                         f"同步本身的写入），只检查了最新的 {CAP} 条")
                elif capped:
                    self.ctx.log("WARNING", f"{side.label} 的{STREAM_LABELS[stream]}自上次同步以来超过 {CAP} 条，"
                                            "更早的记录未同步，建议运行一次全量同步")
                fetched[sid] = entries
                work.extend((sid, side, entry) for entry in entries)
        if not work:
            self.ctx.note = QUIET_NOTE
            self.ctx.quiet = True
            return
        work.sort(key=lambda w: w[2].at)  # oldest first, so the newest state is written last
        outcome = {}

        async def handle(item):
            sid, side, entry = item
            try:
                status = await self._push(side, entry)
            except Exception:
                outcome[(sid, entry.key)] = "failed"
                raise
            outcome[(sid, entry.key)] = "done"
            return status

        aborted = None
        try:
            await self.ctx.each(work, handle, lambda w: f"{w[1].label}「{w[2].label}」", workers=1)
        except TaskAbort as exc:
            aborted = exc
        await self._save({sid: self._next_mark(sid, marks[sid], fetched.get(sid, []), outcome) for sid in marks})
        if aborted is not None:
            raise aborted

    def _next_mark(self, sid, mark, entries, outcome):
        fails = dict(mark.get("fails") or {})
        finished, still = set(), {}
        for entry in entries:
            result = outcome.get((sid, entry.key))
            if result == "done":
                finished.add(entry.key)
            elif result == "failed":
                attempts = fails.get(entry.key, 0) + 1
                if attempts >= MAX_ATTEMPTS:
                    finished.add(entry.key)
                    self.ctx.log("ERROR", f"「{entry.label}」连续 {attempts} 次同步失败，已放弃")
                else:
                    still[entry.key] = attempts
            elif entry.key in fails:  # not reached (run aborted): keep its count
                still[entry.key] = fails[entry.key]
        mark = advance(mark, entries, finished)
        mark["fails"] = still
        return mark

    async def _push(self, src, entry):
        dst = self.sides[1 - src.index]
        current = await src.current(entry)
        if current is None:
            self.ctx.log("INFO", f"{src.label}「{entry.label}」已不在媒体库中，跳过")
            return UNCHANGED
        if current.kind == "episode":
            show = await src.show(current.show_id)
            if show is None:
                self.ctx.log("INFO", f"{src.label}「{current.label}」所属剧集已不存在，跳过")
                return UNCHANGED
            current.show_name = current.show_name or show.name
            ids, kind = show.ids, "show"
        else:
            ids, kind = current.ids, "movie"
        name = current.label
        if not ids:
            self.ctx.log("WARNING", f"{src.label}「{name}」没有任何刮削 ID（TMDB / IMDB / TVDB），无法匹配")
            return WARNED
        found = await dst.find(kind, ids)
        if not found:
            self.ctx.log("INFO", f"「{name}」在 {dst.label} 中未找到，跳过")
            return UNCHANGED
        if kind == "movie":
            targets = found
        else:
            if current.season is None or current.episode is None:
                self.ctx.log("DEBUG", f"{src.label}「{name}」缺少季 / 集编号，跳过")
                return UNCHANGED
            targets = []
            for show in found:
                targets.extend(e for e in await dst.episodes(show)
                               if (e.season, e.episode) == (current.season, current.episode))
            if not targets:
                self.ctx.log("INFO", f"「{name}」在 {dst.label} 中没有这一集，跳过")
                return UNCHANGED
        changed = False
        for target in targets:
            reason = push_skip_reason(current, target)
            if reason:
                self.ctx.log("DEBUG", f"「{name}」：{reason}，跳过")
                continue
            reason = None if current.played else dst.position_skip(target, current.position)
            if reason:
                self.ctx.log("INFO", f"「{name}」：{dst.label} {reason}，跳过")
                continue
            await self._write(dst, target, "played" if current.played else current.position, name)
            changed = True
        return CHANGED if changed else UNCHANGED


async def run(ctx, task, servers, pair_key, full):
    job = SyncRun(ctx, task, servers, pair_key)
    try:
        if full:
            await job.full()
        else:
            await job.incremental()
    finally:
        await job.close()
