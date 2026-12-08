"""TMDB client bound to one task run: small per-run memo, in-flight de-duplication, 429 back-off (R13).

The v3 API key can only travel in the query string, so every error message strips the query (R12).
Only small derived values are memoised (an actor's chosen alias), never raw responses: a library with
tens of thousands of actors would otherwise keep every zh-CN biography in memory for the whole run.
"""

import asyncio
import re

import aiohttp
from ps_client import describe_error, safe_url
from ps_text import has_chinese, has_chinese_no_japanese, pick_simplified_alias

MAX_RETRIES = 3
MAX_RETRY_AFTER = 30
_ID = re.compile(r"^\d{1,12}$")


class TmdbError(Exception):
    def __init__(self, message, fatal=False):
        super().__init__(message)
        self.fatal = fatal  # retrying other items cannot help (missing/invalid key): stop the run


class Tmdb:
    def __init__(self, env, semaphore, sleep=asyncio.sleep):
        if not env.tmdb_api:
            raise TmdbError("未设置 TMDB API Key，请在「环境与迁移」中填写", fatal=True)
        self.base = env.tmdb_api_base.rstrip("/")
        self.key = env.tmdb_api
        self.proxy = env.proxy.http if env.proxy.enabled and env.proxy.http else None
        self.semaphore = semaphore
        self._sleep = sleep
        self._session = None
        self._memo = {}
        self._pending = {}

    def _get_session(self):
        if self._session is None or self._session.closed:
            timeout = aiohttp.ClientTimeout(total=None, connect=10, sock_connect=10, sock_read=20)
            self._session = aiohttp.ClientSession(trust_env=False, timeout=timeout)
        return self._session

    async def close(self):
        for task in self._pending.values():
            task.cancel()
        self._pending.clear()
        self._memo.clear()
        if self._session is not None and not self._session.closed:
            await self._session.close()
        self._session = None

    async def _once(self, key, factory):
        """Memoise factory() under key; concurrent callers share one request."""
        if key in self._memo:
            return self._memo[key]
        task = self._pending.get(key)
        if task is None:
            task = self._pending[key] = asyncio.ensure_future(factory())
        try:
            # shield: one cancelled caller must not cancel the request other workers are waiting on
            result = await asyncio.shield(task)
        finally:
            if task.done():
                self._pending.pop(key, None)
        self._memo[key] = result
        return result

    async def get(self, path, **params):
        """JSON for 200, None for 404."""
        url = f"{self.base}/3{path}"
        query = {"api_key": self.key, **params}
        for attempt in range(MAX_RETRIES + 1):
            async with self.semaphore:
                try:
                    async with self._get_session().get(url, params=query, proxy=self.proxy,
                                                       allow_redirects=False) as response:
                        status = response.status
                        retry_after = response.headers.get("Retry-After")
                        data = await response.json(content_type=None) if status == 200 else None
                except (aiohttp.ClientError, asyncio.TimeoutError, ValueError) as exc:
                    raise TmdbError(f"TMDB {safe_url(url)}：{describe_error(exc)}") from None
            if status == 200:
                if not isinstance(data, dict):
                    raise TmdbError(f"TMDB {safe_url(url)}：返回内容无法识别，请检查 TMDB API 地址")
                return data
            if status == 404:
                return None
            if status == 429 and attempt < MAX_RETRIES:
                try:
                    wait = float(retry_after)
                except (TypeError, ValueError):
                    wait = 2.0 * (attempt + 1)
                await self._sleep(min(max(wait, 0.5), MAX_RETRY_AFTER))
                continue
            if status == 401:
                raise TmdbError("TMDB API Key 无效（401），请检查「环境与迁移」中的设置", fatal=True)
            if status in (301, 302, 303, 307, 308):
                raise TmdbError(f"TMDB {safe_url(url)}：返回重定向 {status}，请检查 TMDB API 地址", fatal=True)
            raise TmdbError(f"TMDB {safe_url(url)}：HTTP {status}")
        raise TmdbError(f"TMDB {safe_url(url)}：请求过于频繁（429）")

    # ── people ──

    async def person_alias(self, person_id):
        """(found, alias): the first all-Chinese simplified also_known_as entry, as in the original."""
        person_id = str(person_id)
        if not _ID.match(person_id):
            return False, None

        async def fetch():
            data = await self.get(f"/person/{person_id}", language="zh-CN")
            if data is None:
                return False, None
            return True, pick_simplified_alias(data.get("also_known_as"))

        return await self._once(("alias", person_id), fetch)

    async def acting_cast(self, kind, tmdb_id):
        """{name: person_id} of acting cast, or None when the title is unknown. kind: movie | tv."""
        tmdb_id = str(tmdb_id)
        if not _ID.match(tmdb_id):
            return None
        path = f"/tv/{tmdb_id}/aggregate_credits" if kind == "tv" else f"/movie/{tmdb_id}/credits"
        data = await self.get(path, language="zh-CN")
        if data is None:
            return None
        return {c["name"]: c["id"] for c in data.get("cast") or []
                if c.get("known_for_department") == "Acting" and c.get("name") and c.get("id")}

    # ── titles (priority ported from the original Util.movie_title / show_title / season_title) ──

    async def _optional(self, path, errors):
        """One of several lookups: a failure is collected so the caller can tell "none" from "unknown"."""
        try:
            return await self.get(path)
        except TmdbError as exc:
            if exc.fatal:
                raise
            errors.append(exc)
            return None

    async def _title(self, kind, tmdb_id):
        tmdb_id = str(tmdb_id)
        if not _ID.match(tmdb_id):
            return None
        errors = []
        alt = await self._optional(f"/{kind}/{tmdb_id}/alternative_titles", errors)
        trans = await self._optional(f"/{kind}/{tmdb_id}/translations", errors)
        alt_items = (alt or {}).get("titles" if kind == "movie" else "results") or []
        trans_items = (trans or {}).get("translations") or []
        field = "title" if kind == "movie" else "name"
        for region in ("CN", "SG"):
            for item in alt_items:
                title = item.get("title")
                if item.get("iso_3166_1") == region and title and has_chinese_no_japanese(title):
                    return title
            for item in trans_items:
                title = (item.get("data") or {}).get(field)
                if item.get("iso_3166_1") == region and title and has_chinese_no_japanese(title):
                    return title
        if errors:  # nothing found, but part of the data never arrived
            raise errors[0]
        return None

    async def movie_title(self, tmdb_id):
        return await self._title("movie", tmdb_id)

    async def show_title(self, tmdb_id):
        return await self._title("tv", tmdb_id)

    async def season_title(self, series_id, season_number):
        series_id = str(series_id)
        if not _ID.match(series_id):
            return None
        data = await self.get(f"/tv/{series_id}/season/{int(season_number)}/translations")
        cn = sg = None
        for item in (data or {}).get("translations") or []:
            name = (item.get("data") or {}).get("name")
            # R13: the original only checked the region; an SG entry may be English or empty.
            if not name or not has_chinese(name):
                continue
            if item.get("iso_3166_1") == "CN":
                cn = name
            elif item.get("iso_3166_1") == "SG":
                sg = name
        return cn or sg
