"""Stateful fake Emby (/emby), Jellyfin (/jf), Plex (/plex) and TMDB (/tmdb) for PrettyServer task tests.

Listings are sorted by sort name, like the real servers, so a task that edits names while paging would
skip items. Updates replace the stored item with the posted body, like POST /Items/{id}: a partial body
wipes fields, which the tests check never happens.
"""

import asyncio
import copy
import json
from urllib.parse import parse_qsl

from aiohttp import web

TMDB_KEY = "tmdb-key"
BASE_FIELDS = {"Id", "Name", "Type", "ParentId", "IndexNumber"}
EMBY_TOKEN = "tok"
PLEX_TOKEN = "plex-tok"
EXTRA_PEOPLE = 520  # more than one /Persons page (500)


def _video(item_id, name, kind, parent, tmdb=None, **extra):
    item = {"Id": item_id, "Name": name, "Type": kind, "ParentId": parent, "SortName": name,
            "ForcedSortName": None, "OriginalTitle": None, "ProviderIds": {"Tmdb": tmdb} if tmdb else {},
            "LockedFields": ["Genres"], "Genres": ["剧情"], "Overview": f"{name} overview", "Tags": ["收藏"],
            "CustomRating": "PG"}
    item.update(extra)
    return item


def _seed_library():
    items = [
        _video("m1", "阿凡达", "Movie", "lib-movie", "19995"),
        _video("m2", "Avatar (4K)", "Movie", "lib-movie", "19995"),
        _video("m3", "The Matrix", "Movie", "lib-mix", "603"),
        _video("m4", "无ID电影", "Movie", "lib-movie"),
        _video("s1", "Breaking Bad", "Series", "lib-tv", "1396"),
        _video("s2", "九重天之神藏", "Series", "lib-mix", "5000"),
        _video("a1", "Some Song", "Audio", "lib-music"),
        _video("se1", "Season 1", "Season", "s1", IndexNumber=1),
        _video("se2", "Season 2", "Season", "s1", IndexNumber=2),
    ]
    people = [
        {"Id": "p1", "Name": "Tom Hanks", "ProviderIds": {"Tmdb": "31"}},
        {"Id": "p1b", "Name": "Tom Hanks II", "ProviderIds": {"Tmdb": "31"}},
        {"Id": "p2", "Name": "Keanu Reeves", "ProviderIds": {"Tmdb": "6384"}},
        {"Id": "p3", "Name": "张三", "ProviderIds": {"Tmdb": "7"}},
        {"Id": "p4", "Name": "No Id", "ProviderIds": {}},
        {"Id": "p5", "Name": "Ghost", "ProviderIds": {"Tmdb": "999999"}},
    ]
    people += [{"Id": f"x{i}", "Name": f"Extra {i:03d}", "ProviderIds": {"Tmdb": str(100000 + i)}}
               for i in range(EXTRA_PEOPLE)]
    for person in people:
        person.update(Type="Person", Genres=[], LockedFields=[], SortName=person["Name"])
    store = {item["Id"]: item for item in items + people}
    return store


LIBRARIES = [
    {"Id": "lib-movie", "Name": "电影", "CollectionType": "movies"},
    {"Id": "lib-tv", "Name": "剧集", "CollectionType": "tvshows"},
    {"Id": "lib-mix", "Name": "混合"},
    {"Id": "lib-music", "Name": "音乐", "CollectionType": "music"},
]

PLEX_SECTIONS = [{"key": "1", "title": "电影", "type": "movie", "Location": [{"id": 1, "path": "/data/movies"}]},
                 {"key": "2", "title": "剧集", "type": "show",
                  "Location": [{"id": 2, "path": "/data/tv"}, {"id": 3, "path": "/data/tv2"}]},
                 {"key": "3", "title": "音乐", "type": "artist", "Location": [{"id": 4, "path": "/data/music"}]},
                 {"key": "4", "title": "剧集备份", "type": "show", "Location": [{"id": 5, "path": "/data/tv"}]}]
# GET /Library/VirtualFolders (admin only): Emby on Linux, Jellyfin on Windows
VIRTUAL_FOLDERS = {
    "emby": [{"Name": "电影", "Locations": ["/mnt/media/movies"], "ItemId": "lib-movie", "CollectionType": "movies"},
             {"Name": "剧集", "Locations": ["/mnt/media/tv", "/mnt/nas/tv/"], "ItemId": "lib-tv",
              "CollectionType": "tvshows"}],
    "jf": [{"Name": "剧集", "Locations": ["D:\\Media\\TV"], "ItemId": "lib-tv", "CollectionType": "tvshows"}],
}


def _seed_plex():
    return {
        "101": {"ratingKey": "101", "title": "阿凡达", "type": "movie", "section": "1",
                "Guid": [{"id": "imdb://tt0499549"}, {"id": "tmdb://19995"}],
                "Role": [{"tag": "Sam Worthington", "role": "Jake", "thumb": "http://img/1", "tagKey": "k1"},
                         {"tag": "张三", "role": "路人", "thumb": "", "tagKey": "k2"},
                         {"tag": "Nobody Known", "role": "X", "thumb": "", "tagKey": "k3"}]},
        "102": {"ratingKey": "102", "title": "无ID", "type": "movie", "section": "1", "Guid": [], "Role": []},
        "201": {"ratingKey": "201", "title": "九重天之神藏", "type": "show", "section": "2",
                "Guid": [{"id": "tmdb://1396"}],
                "Role": [{"tag": "Bryan Cranston", "role": "Walter", "thumb": "", "tagKey": "k4"}]},
    }


TMDB = {
    "/person/31": {"also_known_as": ["湯姆·漢克斯", "汤姆·汉克斯"]},
    "/person/6384": {"also_known_as": ["Keanu", "基努·里维斯"]},
    "/person/7": {"also_known_as": ["张三"]},
    "/person/17838": {"also_known_as": ["萨姆·沃辛顿"]},
    "/person/17419": {"also_known_as": ["布莱恩·科兰斯顿"]},
    "/movie/19995/credits": {"cast": [
        {"name": "Sam Worthington", "id": 17838, "known_for_department": "Acting"},
        {"name": "James Cameron", "id": 2710, "known_for_department": "Directing"}]},
    "/tv/1396/aggregate_credits": {"cast": [
        {"name": "Bryan Cranston", "id": 17419, "known_for_department": "Acting"}]},
    "/movie/19995/alternative_titles": {"titles": [{"iso_3166_1": "JP", "title": "アバター"}]},
    "/movie/19995/translations": {"translations": [{"iso_3166_1": "CN", "data": {"title": "阿凡达"}}]},
    "/movie/603/alternative_titles": {"titles": [{"iso_3166_1": "CN", "title": "黑客帝国"}]},
    "/movie/603/translations": {"translations": []},
    "/tv/1396/alternative_titles": {"results": []},
    "/tv/1396/translations": {"translations": [{"iso_3166_1": "SG", "data": {"name": "绝命毒师"}}]},
    "/tv/1396/season/1/translations": {"translations": [
        {"iso_3166_1": "SG", "data": {"name": "Season 1"}}, {"iso_3166_1": "CN", "data": {"name": "第 1 季"}}]},
    "/tv/1396/season/2/translations": {"translations": [{"iso_3166_1": "SG", "data": {"name": "Season 2"}}]},
}


class FakeWorld:
    def __init__(self):
        self.reset()
        app = web.Application()
        app.router.add_route("*", "/{tail:.*}", self.handle)
        self.app = app

    def reset(self):
        self.store = {"emby": _seed_library(), "jf": _seed_library()}
        self.plex = _seed_plex()
        self.requests = []  # (method, path, query)
        self.writes = []  # (flavor, action, id, payload)
        self.tmdb_hits = {}
        self.throttle = set()  # TMDB paths answering 429 once
        self.fail_updates = set()  # item ids whose POST /Items/{id} answers 500
        self.fail_all_updates = False
        self.update_delay = 0.0
        self.folders_status = None  # e.g. 403: /Library/VirtualFolders for a non-admin account
        self.refresh_status = None  # e.g. 500: answer for /Library/Media/Updated and Plex section refresh

    async def start(self, port=0):
        self.runner = web.AppRunner(self.app)
        await self.runner.setup()
        site = web.TCPSite(self.runner, "127.0.0.1", port)
        await site.start()
        self.port = site._server.sockets[0].getsockname()[1]
        self.url = f"http://127.0.0.1:{self.port}"

    async def stop(self):
        await self.runner.cleanup()

    async def handle(self, request):
        path = "/" + request.match_info["tail"]
        query = dict(request.query)
        self.requests.append((request.method, path, query))
        if path.startswith("/tmdb/3/"):
            return self.tmdb(path[len("/tmdb/3"):], query)
        if path.startswith("/plex/"):
            if request.headers.get("X-Plex-Token") != PLEX_TOKEN:
                return web.Response(status=401)
            return await self.plex_handle(request, path[len("/plex"):], query)
        for flavor in ("emby", "jf"):
            if path.startswith(f"/{flavor}/"):
                return await self.emby_handle(request, flavor, path[len(flavor) + 1:], query)
        return web.Response(status=404)

    # ── TMDB ──

    def tmdb(self, sub, query):
        if query.get("api_key") != TMDB_KEY:
            return web.json_response({"status_message": "Invalid API key"}, status=401)
        self.tmdb_hits[sub] = self.tmdb_hits.get(sub, 0) + 1
        if sub in self.throttle:
            self.throttle.discard(sub)
            return web.Response(status=429, headers={"Retry-After": "0"})
        if sub.startswith("/person/1") and len(sub) == len("/person/100000"):
            return web.json_response({"also_known_as": ["群演"]})
        if sub in TMDB:
            return web.json_response(TMDB[sub])
        return web.json_response({"status_message": "not found"}, status=404)

    # ── Emby / Jellyfin ──

    def _token(self, request, flavor):
        if flavor == "emby":
            return request.headers.get("X-Emby-Token")
        auth = request.headers.get("Authorization", "")
        return auth.split('Token="', 1)[1].split('"', 1)[0] if 'Token="' in auth else None

    async def emby_handle(self, request, flavor, sub, query):
        store = self.store[flavor]
        if sub == "/Users/AuthenticateByName":
            data = json.loads(await request.text())
            if (data.get("Username"), data.get("Pw")) == ("admin", "pw"):
                return web.json_response({"AccessToken": EMBY_TOKEN, "User": {"Id": "uid1"}})
            return web.Response(status=401)
        if self._token(request, flavor) != EMBY_TOKEN:
            return web.Response(status=401)
        if sub in ("/System/Info", "/System/Info/Public"):
            return web.json_response({"ServerName": f"World {flavor}", "Version": "4.8"})
        if sub in ("/Users/uid1/Views", "/Library/MediaFolders"):
            return web.json_response({"Items": LIBRARIES, "TotalRecordCount": len(LIBRARIES)})
        if sub in ("/Users/uid1/Items", "/Items") and request.method == "GET":
            if "Ids" in query:
                # like the real servers, optional fields only come back when asked for in Fields
                wanted = BASE_FIELDS | set((query.get("Fields") or "").split(","))
                items = [{k: copy.deepcopy(v) for k, v in store[i].items() if k in wanted}
                         for i in query["Ids"].split(",") if i in store]
                return web.json_response({"Items": items, "TotalRecordCount": len(items)})
            return self._page(self._children(store, query), query)
        if sub.startswith("/Users/uid1/Items/") and request.method == "GET":
            item = store.get(sub.rsplit("/", 1)[1])
            return web.json_response(copy.deepcopy(item)) if item else web.Response(status=404)
        if sub == "/Library/VirtualFolders" and request.method == "GET":
            if self.folders_status:
                return web.Response(status=self.folders_status)
            return web.json_response(VIRTUAL_FOLDERS[flavor])
        if sub == "/Library/Media/Updated" and request.method == "POST":
            self.writes.append((flavor, "media_updated", None, json.loads(await request.text())))
            return web.Response(status=self.refresh_status or 204)
        if sub == "/Persons":
            people = [p for p in store.values() if p["Type"] == "Person"]
            return self._page(people, query)
        if sub.startswith("/Shows/") and sub.endswith("/Seasons"):
            series = sub.split("/")[2]
            seasons = [copy.deepcopy(i) for i in store.values() if i["Type"] == "Season" and i["ParentId"] == series]
            return web.json_response({"Items": seasons, "TotalRecordCount": len(seasons)})
        if sub.startswith("/Items/") and sub.endswith("/Refresh") and request.method == "POST":
            self.writes.append((flavor, "refresh", sub.split("/")[2], dict(query)))
            return web.Response(status=204)
        if sub == "/Videos/MergeVersions" and request.method == "POST":
            self.writes.append((flavor, "merge", query.get("Ids"), None))
            return web.Response(status=204)
        if sub.startswith("/Items/") and request.method == "POST":
            item_id = sub.split("/")[2]
            if self.update_delay:
                await asyncio.sleep(self.update_delay)
            if self.fail_all_updates or item_id in self.fail_updates:
                return web.Response(status=500)
            body = json.loads(await request.text())
            self.writes.append((flavor, "update", item_id, body))
            stored = store[item_id]
            for key in list(stored):
                if key not in ("Id", "Type", "ParentId"):
                    stored[key] = body.get(key)  # absent fields are wiped, like the real UpdateItem
            stored["SortName"] = body.get("ForcedSortName") or body.get("Name")
            return web.Response(status=204)
        return web.Response(status=404)

    @staticmethod
    def _children(store, query):
        types = set((query.get("IncludeItemTypes") or "").split(","))
        parent = query.get("ParentId")
        return [i for i in store.values() if i["Type"] in types and i.get("ParentId") == parent]

    @staticmethod
    def _page(items, query):
        items = sorted(items, key=lambda i: str(i.get("SortName") or i["Name"]).casefold())
        start, limit = int(query.get("StartIndex", 0)), int(query.get("Limit", 100000))
        page = [copy.deepcopy(i) for i in items[start:start + limit]]
        return web.json_response({"Items": page, "TotalRecordCount": len(items)})

    # ── Plex ──

    async def plex_handle(self, request, sub, query):
        if sub == "/library/sections" and request.method == "GET":
            return web.json_response({"MediaContainer": {"Directory": PLEX_SECTIONS}})
        parts = sub.strip("/").split("/")
        if len(parts) == 4 and parts[:2] == ["library", "sections"] and parts[3] == "all":
            section = parts[2]
            if request.method == "PUT":
                item = self.plex[query["id"]]
                item["titleSort"] = query["titleSort.value"]
                self.writes.append(("plex", "titleSort", query["id"], dict(query)))
                return web.Response(status=200)
            items = sorted((i for i in self.plex.values() if i["section"] == section),
                           key=lambda i: (i.get("titleSort") or i["title"]).casefold())
            start = int(query.get("X-Plex-Container-Start", 0))
            size = int(query.get("X-Plex-Container-Size", 100000))
            page = [{k: v for k, v in i.items() if k not in ("Guid", "Role", "section")} for i in items]
            return web.json_response({"MediaContainer": {"Metadata": page[start:start + size],
                                                         "totalSize": len(items), "size": len(page)}})
        if len(parts) == 4 and parts[:2] == ["library", "sections"] and parts[3] == "refresh":
            self.writes.append(("plex", "refresh", parts[2], dict(query) or None))
            return web.Response(status=self.refresh_status or 200)
        if len(parts) == 3 and parts[:2] == ["library", "metadata"]:
            item = self.plex.get(parts[2])
            if item is None:
                return web.Response(status=404)
            if request.method == "PUT":
                pairs = dict(parse_qsl(request.query_string, keep_blank_values=True))
                roles, i = [], 0
                while f"actor[{i}].tag.tag" in pairs:
                    roles.append({"tag": pairs[f"actor[{i}].tag.tag"], "role": pairs[f"actor[{i}].tagging.text"],
                                  "thumb": pairs[f"actor[{i}].tag.thumb"], "tagKey": pairs[f"actor[{i}].tag.tagKey"]})
                    i += 1
                item["Role"] = roles
                self.writes.append(("plex", "actors", parts[2], roles))
                return web.Response(status=200)
            return web.json_response({"MediaContainer": {"Metadata": [copy.deepcopy(item)]}})
        return web.Response(status=404)
