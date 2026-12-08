"""Async Plex / Emby / Jellyfin clients (aiohttp, no env proxies, no redirects, secrets only in headers)."""

import asyncio
import json
import uuid
from urllib.parse import urlsplit, urlunsplit

import aiohttp

PRODUCT = "PrettyServer"
VERSION = "1.0.0"
PAGE = 200


class MediaError(Exception):
    """Safe to show and log: never contains tokens or query strings."""

    def __init__(self, message, status=None):
        super().__init__(message)
        self.status = status


def safe_url(url):
    try:
        parts = urlsplit(str(url))
        host = parts.hostname or ""
        if parts.port:
            host += f":{parts.port}"
        return urlunsplit((parts.scheme, host, parts.path, "", ""))
    except ValueError:
        return "<url>"


def describe_error(exc):
    if isinstance(exc, MediaError):
        return str(exc)
    if isinstance(exc, asyncio.TimeoutError):
        return "请求超时"
    if isinstance(exc, aiohttp.ClientConnectorError):
        return "无法连接服务器"
    if isinstance(exc, aiohttp.ClientError):
        return f"网络错误（{type(exc).__name__}）"
    return f"{type(exc).__name__}"


def _count(value):
    try:
        return int(value) if value is not None else None
    except (TypeError, ValueError):
        return None


async def paged(fetch, size):
    """Yield every item of fetch(start) -> (items, total). The first page's total (when given) decides the end;
    without one, a short page does. Some servers leave the total out, or report 0, on later pages."""
    start, total = 0, None
    while True:
        items, page_total = await fetch(start)
        if start == 0 and page_total:
            total = page_total
        for item in items:
            yield item
        start += len(items)
        if not items or (total is not None and start >= total) or (total is None and len(items) < size):
            return


class BaseClient:
    type = ""

    def __init__(self, server):
        self.server = server
        self.base = server.url.rstrip("/")
        self._session = None
        seconds = server.timeout_seconds
        self._timeout = aiohttp.ClientTimeout(total=None, connect=seconds, sock_connect=seconds, sock_read=seconds)

    def _get_session(self):
        if self._session is None or self._session.closed:
            self._session = aiohttp.ClientSession(trust_env=False, timeout=self._timeout)
        return self._session

    async def close(self):
        if self._session is not None and not self._session.closed:
            await self._session.close()
        self._session = None

    def _headers(self):
        return {"Accept": "application/json"}

    async def _send(self, method, path, params=None, json_body=None, headers=None):
        url = self.base + path
        merged = {**self._headers(), **(headers or {})}
        try:
            async with self._get_session().request(method, url, params=params, json=json_body, headers=merged,
                                                   allow_redirects=False) as response:
                text = await response.text(errors="replace")
                return response.status, text
        except (aiohttp.ClientError, asyncio.TimeoutError) as exc:
            raise MediaError(f"{method} {safe_url(url)}：{describe_error(exc)}") from None

    async def request(self, method, path, params=None, json_body=None, headers=None, retry=True, raw=False,
                      expect=dict):
        """Parsed JSON object (expect=list: array), or None for an empty body. raw=True: action endpoints,
        body ignored."""
        used = self._auth_marker()
        status, text = await self._send(method, path, params, json_body, headers)
        if status == 401 and retry and await self._reauthenticate(used):
            return await self.request(method, path, params, json_body, headers, retry=False, raw=raw, expect=expect)
        where = f"{method} {safe_url(self.base + path)}"
        if status in (301, 302, 303, 307, 308):
            raise MediaError(f"{where}：服务器返回重定向 {status}，请检查地址（http/https、端口、路径）", status)
        if status == 401:
            raise MediaError(f"{where}：认证失败（401），请检查 Token 或账号密码", status)
        if status == 403:
            raise MediaError(f"{where}：没有权限（403），请使用管理员账号或 API Key", status)
        if status >= 400:
            raise MediaError(f"{where}：HTTP {status}", status)
        if raw or not text.strip():
            return None
        try:
            data = json.loads(text)
        except ValueError:
            if method == "GET":
                raise MediaError(f"{where}：返回内容不是 JSON，请检查地址是否为媒体服务器", status) from None
            return None
        if not isinstance(data, expect):
            if method != "GET":
                return None  # an action that answered `true` / `[]` still succeeded
            raise MediaError(f"{where}：返回内容无法识别，请检查地址是否为媒体服务器", status)
        return data

    def _auth_marker(self):
        return None

    async def _reauthenticate(self, failed):
        return False


# ── Plex ──

class PlexClient(BaseClient):
    type = "plex"

    def _headers(self):
        return {
            "Accept": "application/json",
            "X-Plex-Token": self.server.token,
            "X-Plex-Product": PRODUCT,
            "X-Plex-Version": VERSION,
            "X-Plex-Client-Identifier": f"prettyserver-{self.server.id}",
            "X-Plex-Platform": "DriveCat",
            "X-Plex-Device-Name": "DriveCat",
        }

    @staticmethod
    def _container(data):
        return (data or {}).get("MediaContainer") or {}

    async def info(self):
        container = self._container(await self.request("GET", "/"))
        return {"name": container.get("friendlyName") or "Plex", "version": container.get("version") or ""}

    async def libraries(self):
        container = self._container(await self.request("GET", "/library/sections"))
        return [{"id": str(d.get("key")), "name": d.get("title") or "", "type": d.get("type") or ""}
                for d in container.get("Directory") or []]

    async def section_page(self, key, start, size=PAGE, params=None):
        """(items, totalSize or None when the server did not say)."""
        query = {"X-Plex-Container-Start": start, "X-Plex-Container-Size": size, **(params or {})}
        container = self._container(await self.request("GET", f"/library/sections/{key}/all", query))
        total = container.get("totalSize")
        return container.get("Metadata") or [], _count(total)

    async def iter_section(self, key, params=None):
        async for item in paged(lambda start: self.section_page(key, start, PAGE, params), PAGE):
            yield item

    async def metadata(self, rating_key):
        data = await self.request("GET", f"/library/metadata/{rating_key}", {"includeGuids": 1})
        items = self._container(data).get("Metadata") or []
        if not items:
            raise MediaError(f"Plex 条目 {rating_key} 不存在", 404)
        return items[0]

    async def edit_title_sort(self, section_id, rating_key, kind, value):
        params = {"id": rating_key, "type": kind, "titleSort.value": value, "titleSort.locked": 1}
        await self.request("PUT", f"/library/sections/{section_id}/all", params)

    async def edit_actors(self, rating_key, actors):
        params = {}
        for i, actor in enumerate(actors):
            params[f"actor[{i}].tag.tag"] = actor.get("tag") or ""
            params[f"actor[{i}].tagging.text"] = actor.get("role") or ""
            params[f"actor[{i}].tag.thumb"] = actor.get("thumb") or ""
            params[f"actor[{i}].tag.tagKey"] = actor.get("tagKey") or ""
        await self.request("PUT", f"/library/metadata/{rating_key}", params)

    async def refresh_library(self, key):
        await self.request("GET", f"/library/sections/{key}/refresh", raw=True)

    async def library_locations(self):
        """[{id, name, paths}] — the folders of every library (any Plex token that can list sections)."""
        container = self._container(await self.request("GET", "/library/sections"))
        return [{"id": str(d.get("key")), "name": d.get("title") or "",
                 "paths": [str(loc["path"]) for loc in d.get("Location") or []
                           if isinstance(loc, dict) and loc.get("path")]}
                for d in container.get("Directory") or [] if isinstance(d, dict)]

    async def refresh_path(self, path, library_id=None):
        """Partial scan of one folder; Plex needs the library (section) whose folders contain it."""
        await self.request("GET", f"/library/sections/{library_id}/refresh", {"path": path}, raw=True)

    # ── watch state (token owner's account) ──

    async def history_page(self, start, size, since=None):
        """Newest-first play history; `since` is only a server-side hint, callers filter again."""
        params = {"sort": "viewedAt:desc", "accountID": 1, "X-Plex-Container-Start": start,
                  "X-Plex-Container-Size": size}
        if since:
            params["viewedAt>"] = int(since) - 1
        container = self._container(await self.request("GET", "/status/sessions/history/all", params))
        return container.get("Metadata") or []

    async def continue_watching(self, count=50):
        container = self._container(await self.request("GET", "/hubs/home/continueWatching", {"count": count}))
        return container.get("Metadata") or []

    async def all_leaves(self, rating_key):
        container = self._container(await self.request("GET", f"/library/metadata/{rating_key}/allLeaves"))
        return container.get("Metadata") or []

    async def mark_played(self, rating_key):
        await self.request("GET", "/:/scrobble", {"identifier": "com.plexapp.plugins.library", "key": rating_key},
                           raw=True)

    async def set_position(self, rating_key, position_ms, duration_ms):
        params = {"ratingKey": rating_key, "key": f"/library/metadata/{rating_key}",
                  "identifier": "com.plexapp.plugins.library", "time": int(position_ms), "state": "stopped"}
        if duration_ms:
            params["duration"] = int(duration_ms)
        await self.request("GET", "/:/timeline", params, raw=True)


# ── Emby / Jellyfin ──

class EmbyClient(BaseClient):
    type = "emby"
    item_fields = ("ProviderIds,OriginalTitle,SortName,ForcedSortName,LockedFields,UserData,"
                   "DateCreated,PremiereDate,ProductionYear")
    # POST /Items/{id} replaces every field with the body, so an item about to be edited must be fetched in
    # full. /Users/{uid}/Items/{id} always is; the API-key /Items?Ids= path needs the original's field list.
    full_fields = ("OriginalTitle,Etag,DateCreated,CanDelete,CanDownload,PresentationUniqueKey,SupportsSync,"
                   "SortName,ForcedSortName,PremiereDate,ExternalUrls,Path,Overview,Taglines,Genres,FileName,"
                   "ProductionYear,RemoteTrailers,ProviderIds,ParentId,People,Studios,GenreItems,TagItems,"
                   "LocalTrailerCount,ChildCount,DisplayPreferencesId,Status,PrimaryImageAspectRatio,DisplayOrder,"
                   "LockedFields,LockData,"
                   # not in the original's list, but UpdateItem assigns them unconditionally (lost if absent)
                   "Tags,CustomRating,OfficialRating,ProductionLocations,CriticRating,CommunityRating,EndDate,"
                   "AirDays,AirTime,PreferredMetadataLanguage,PreferredMetadataCountryCode,OriginalTitle")

    def __init__(self, server):
        super().__init__(server)
        if self.type == "emby" and self.base.rsplit("/", 1)[-1].lower() != "emby":
            self.base += "/emby"
        self.access_token = None if server.has_login else server.token
        self.user_id = None
        self._login_lock = asyncio.Lock()

    def _client_fields(self):
        return (f'Client="{PRODUCT}", Device="DriveCat", DeviceId="prettyserver-{self.server.id}", '
                f'Version="{VERSION}"')

    def _headers(self):
        headers = {"Accept": "application/json"}
        if self.access_token:
            headers["X-Emby-Token"] = self.access_token
        return headers

    async def login(self):
        status, text = await self._send(
            "POST", "/Users/AuthenticateByName",
            json_body={"Username": self.server.username, "Pw": self.server.password},
            headers={"X-Emby-Authorization": f"Emby {self._client_fields()}", "Content-Type": "application/json"})
        self._check_login(status, text)

    def _check_login(self, status, text):
        if status in (401, 403):
            raise MediaError("登录失败：用户名或密码错误", 401)  # a status: wrong credentials are not retried
        if status in (301, 302, 303, 307, 308):
            raise MediaError(f"登录失败：服务器返回重定向 {status}，请检查地址")
        if status >= 400:
            raise MediaError(f"登录失败：HTTP {status}")
        try:
            data = json.loads(text)
            self.access_token = data["AccessToken"]
            self.user_id = data["User"]["Id"]
        except (ValueError, KeyError, TypeError):
            raise MediaError("登录失败：服务器返回内容无法识别，请检查地址是否为媒体服务器") from None

    async def ensure_auth(self):
        if self.server.has_login and not self.access_token:
            async with self._login_lock:
                if not self.access_token:
                    await self.login()

    def _auth_marker(self):
        return self.access_token

    async def _reauthenticate(self, failed):
        """Log in again once per expired token: concurrent 401s for the same token share one login."""
        if not self.server.has_login:
            return False
        async with self._login_lock:
            if self.access_token and self.access_token != failed:
                return True
            self.access_token = None
            await self.login()
        return True

    async def request(self, method, path, params=None, json_body=None, headers=None, retry=True, raw=False,
                      expect=dict):
        await self.ensure_auth()
        return await super().request(method, path, params, json_body, headers, retry, raw, expect)

    async def info(self):
        await self.ensure_auth()  # a failed login is the answer; do not retry it via the fallback below
        try:
            data = await self.request("GET", "/System/Info")
        except MediaError as exc:
            if exc.status != 403:
                raise
            data = await self.request("GET", "/System/Info/Public")
        data = data or {}
        return {"name": data.get("ServerName") or self.type.title(), "version": data.get("Version") or ""}

    async def libraries(self):
        await self.ensure_auth()
        path = f"/Users/{self.user_id}/Views" if self.user_id else "/Library/MediaFolders"
        data = await self.request("GET", path)
        return [{"id": str(item.get("Id")), "name": item.get("Name") or "",
                 "type": item.get("CollectionType") or "mixed"}
                for item in (data or {}).get("Items") or []]

    async def library_locations(self):
        """[{id, name, paths}], or None when this account may not read library folders (admin only)."""
        try:  # no re-login on 401: tokens do not expire here, a 401 means "not an admin"
            data = await self.request("GET", "/Library/VirtualFolders", retry=False, expect=list)
        except MediaError as exc:
            if exc.status in (401, 403) and self.server.has_login:
                return None  # an API key is admin-level: a 401 / 403 there is a wrong key, reported as such
            raise
        return [{"id": str(item.get("ItemId") or item.get("Id") or ""), "name": item.get("Name") or "",
                 "paths": [str(p) for p in item.get("Locations") or [] if p]}
                for item in data or [] if isinstance(item, dict)]

    async def refresh_path(self, path, library_id=None):
        """Report a changed folder; the server finds the library itself and scans it after its own delay."""
        await self.request("POST", "/Library/Media/Updated",
                           json_body={"Updates": [{"Path": path, "UpdateType": "Created"}]}, raw=True)

    def _items_path(self):
        return f"/Users/{self.user_id}/Items" if self.user_id else "/Items"

    async def items_page(self, start, limit=PAGE, **params):
        await self.ensure_auth()
        query = {"StartIndex": start, "Limit": limit, **{k: v for k, v in params.items() if v is not None}}
        data = await self.request("GET", self._items_path(), query) or {}
        return data.get("Items") or [], _count(data.get("TotalRecordCount"))

    async def iter_items(self, **params):
        async for item in paged(lambda start: self.items_page(start, PAGE, **params), PAGE):
            yield item

    async def library_items(self, library_id, item_types, fields=None):
        async for item in self.iter_items(ParentId=library_id, Recursive="true", IncludeItemTypes=item_types,
                                          Fields=fields or self.item_fields):
            yield item

    async def item(self, item_id):
        await self.ensure_auth()
        if self.user_id:
            return await self.request("GET", f"/Users/{self.user_id}/Items/{item_id}")
        data = await self.request("GET", "/Items", {"Ids": item_id, "Fields": self.full_fields}) or {}
        items = data.get("Items") or []
        if not items:
            raise MediaError(f"条目 {item_id} 不存在")
        return items[0]

    async def update_item(self, item_id, data):
        await self.request("POST", f"/Items/{item_id}", json_body=data)

    async def persons_page(self, start, limit=500):
        data = await self.request("GET", "/Persons", {"Fields": "ProviderIds", "StartIndex": start,
                                                      "Limit": limit}) or {}
        return data.get("Items") or [], _count(data.get("TotalRecordCount"))

    async def iter_persons(self, limit=500):
        async for item in paged(lambda start: self.persons_page(start, limit), limit):
            yield item

    async def seasons(self, series_id):
        await self.ensure_auth()
        params = {"UserId": self.user_id} if self.user_id else {}
        data = await self.request("GET", f"/Shows/{series_id}/Seasons", params) or {}
        return data.get("Items") or []

    async def refresh_library(self, library_id):
        await self.request("POST", f"/Items/{library_id}/Refresh", {
            "Recursive": "true", "ImageRefreshMode": "Default", "MetadataRefreshMode": "Default",
            "ReplaceAllImages": "false", "ReplaceAllMetadata": "false"})

    async def merge_versions(self, ids):
        await self.request("POST", "/Videos/MergeVersions", {"Ids": ",".join(ids)})

    # ── watch state (logged-in user only: user data is per user) ──

    sync_fields = "ProviderIds,UserData,SeriesId,ParentIndexNumber,IndexNumber,RunTimeTicks"

    async def _user_id(self):
        await self.ensure_auth()
        if not self.user_id:
            raise MediaError("观看同步需要账号登录（请在服务器设置中填写用户名）")
        return self.user_id

    async def played_page(self, start, limit):
        uid = await self._user_id()
        data = await self.request("GET", f"/Users/{uid}/Items", {
            "IsPlayed": "true", "SortBy": "DatePlayed", "SortOrder": "Descending", "Recursive": "true",
            "IncludeItemTypes": "Movie,Episode", "Fields": self.sync_fields, "StartIndex": start,
            "Limit": limit}) or {}
        return data.get("Items") or []

    async def resume_page(self, start, limit):
        uid = await self._user_id()
        data = await self.request("GET", f"/Users/{uid}/Items/Resume", {
            "SortBy": "DatePlayed", "SortOrder": "Descending", "Recursive": "true", "MediaTypes": "Video",
            "IncludeItemTypes": "Movie,Episode", "Fields": self.sync_fields, "StartIndex": start,
            "Limit": limit}) or {}
        return data.get("Items") or []

    async def find_by_ids(self, item_type, provider_ids):
        """Movies or Series carrying any of the given provider ids ({"tmdb": "1", ...})."""
        uid = await self._user_id()
        query = ",".join(f"{k}.{v}" for k, v in provider_ids.items())
        data = await self.request("GET", "/Items", {
            "UserId": uid, "Recursive": "true", "AnyProviderIdEquals": query, "IncludeItemTypes": item_type,
            "Fields": self.sync_fields}) or {}
        return data.get("Items") or []

    async def user_item(self, item_id):
        uid = await self._user_id()
        return await self.request("GET", f"/Users/{uid}/Items/{item_id}") or {}

    async def episodes(self, series_id):
        uid = await self._user_id()
        data = await self.request("GET", f"/Shows/{series_id}/Episodes", {
            "UserId": uid, "Fields": self.sync_fields}) or {}
        return data.get("Items") or []

    async def mark_played(self, item_id):
        uid = await self._user_id()
        await self.request("POST", f"/Users/{uid}/PlayedItems/{item_id}")

    async def set_position(self, item_id, position_ms, duration_ms=None):
        """Report a stopped playback at the position: the only progress write Emby offers a user session."""
        await self._user_id()
        body = {"ItemId": item_id, "PositionTicks": int(position_ms) * 10000, "PlaySessionId": uuid.uuid4().hex,
                "CanSeek": True, "IsPaused": True}
        headers = {"Content-Type": "application/json"}
        await self.request("POST", "/Sessions/Playing", json_body=body, headers=headers)
        await self.request("POST", "/Sessions/Playing/Stopped", json_body=body, headers=headers)


class JellyfinClient(EmbyClient):
    type = "jellyfin"

    def _headers(self):
        # Jellyfin 10.11 disables the legacy X-Emby-* headers by default; use the MediaBrowser scheme.
        value = f"MediaBrowser {self._client_fields()}"
        if self.access_token:
            value += f', Token="{self.access_token}"'
        return {"Accept": "application/json", "Authorization": value}

    async def login(self):
        status, text = await self._send(
            "POST", "/Users/AuthenticateByName",
            json_body={"Username": self.server.username, "Pw": self.server.password},
            headers={"Authorization": f"MediaBrowser {self._client_fields()}", "Content-Type": "application/json"})
        self._check_login(status, text)


CLIENTS = {"plex": PlexClient, "emby": EmbyClient, "jellyfin": JellyfinClient}


def make_client(server):
    return CLIENTS[server.type](server)


async def test_server(server):
    """Connectivity summary for the UI: name, version and library count."""
    client = make_client(server)
    try:
        info = await client.info()
        libraries = await client.libraries()
        return {"ok": True, **info, "libraries": len(libraries), "login": bool(getattr(client, "user_id", None))}
    finally:
        await client.close()
