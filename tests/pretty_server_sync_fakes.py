"""Stateful fake Plex / Emby servers with per-user watch state, for PrettyServer watch-sync tests.

Every server lives under /<name>/ on one aiohttp app and shares one clock (world.now). Writes behave like
the real servers as far as the sync relies on them:
- Emby PlayedItems / Plex scrobble mark watched now (Plex also adds a history row);
- Emby Playing/Stopped and Plex timeline store a position, or mark watched past 90 % / drop it below 5 %.
"""

import json
from datetime import UTC, datetime

from aiohttp import web

PLEX_TOKEN = "plex-tok"
EMBY_TOKEN = "tok"
EMBY_USER = "u1"
START = 1_700_000_000.0


def emby_iso(epoch):
    moment = datetime.fromtimestamp(epoch, UTC)
    return moment.strftime("%Y-%m-%dT%H:%M:%S") + f".{moment.microsecond * 10:07d}Z"


class FakeServer:
    def __init__(self, world, kind, name):
        self.world, self.kind, self.name = world, kind, name
        self.items = {}
        self.history = []  # Plex rows: (row id, item id, viewedAt)

    # ── seeding ──

    def _add(self, item_id, kind, title, duration, ids=None, played=False, pos=0, last=0.0, **extra):
        self.items[item_id] = {"id": item_id, "kind": kind, "title": title, "ids": ids or {}, "played": played,
                               "pos": pos, "last": last, "duration": duration, **extra}
        return self.items[item_id]

    def movie(self, item_id, title, ids, **state):
        return self._add(item_id, "movie", title, 7_200_000, ids, **state)

    def show(self, item_id, title, ids):
        return self._add(item_id, "show", title, 0, ids)

    def episode(self, item_id, show_id, season, number, **state):
        return self._add(item_id, "episode", f"Episode {number}", 2_400_000, show=show_id, season=season,
                         number=number, **state)

    def play(self, item_id, *, pos=None, at=None):
        """Simulate the user watching here: a position, or (pos=None) finishing the item."""
        at = self.world.now if at is None else at
        item = self.items[item_id]
        if pos is None:
            item.update(played=True, pos=0, last=at)
            if self.kind == "plex":
                self.history.append((len(self.history) + 1, item_id, int(at)))
        else:
            item.update(pos=pos, last=at)

    # ── writes from the plugin ──

    def write(self, action, item_id, value=None):
        item = self.items.get(item_id)
        if item is None:
            return web.Response(status=404)
        if (self.name, item_id) in self.world.fail_writes:
            return web.Response(status=500)
        self.world.writes.append((self.name, action, item_id, value))
        if action == "played":
            self.play(item_id)
        else:
            duration = item["duration"]
            if duration and value >= 0.9 * duration:
                self.play(item_id)
            else:
                self.play(item_id, pos=0 if duration and value < 0.05 * duration else value)
        return web.Response(status=204 if self.kind == "emby" else 200)

    # ── rendering ──

    def emby_json(self, item):
        types = {"movie": "Movie", "show": "Series", "episode": "Episode"}
        data = {"Id": item["id"], "Name": item["title"], "Type": types[item["kind"]],
                "ProviderIds": {k.title(): v for k, v in item["ids"].items()},
                "RunTimeTicks": item["duration"] * 10000,
                "UserData": {"Played": item["played"], "PlaybackPositionTicks": item["pos"] * 10000}}
        if item["last"]:
            data["UserData"]["LastPlayedDate"] = emby_iso(item["last"])
        if item["kind"] == "episode":
            show = self.items[item["show"]]
            data.update(SeriesId=show["id"], SeriesName=show["title"], ParentIndexNumber=item["season"],
                        IndexNumber=item["number"])
        return data

    def plex_json(self, item, guids=True):
        data = {"ratingKey": item["id"], "key": f"/library/metadata/{item['id']}", "type": item["kind"],
                "title": item["title"]}
        if item["duration"]:
            data["duration"] = item["duration"]
        if item["played"]:
            data["viewCount"] = 1
        if item["pos"]:
            data["viewOffset"] = item["pos"]
        if item["last"]:
            data["lastViewedAt"] = int(item["last"])
        if guids and item["kind"] != "episode":
            data["Guid"] = [{"id": f"{k}://{v}"} for k, v in item["ids"].items()]
        if item["kind"] == "episode":
            show = self.items[item["show"]]
            data.update(grandparentRatingKey=show["id"], grandparentKey=f"/library/metadata/{show['id']}",
                        grandparentTitle=show["title"], parentIndex=item["season"], index=item["number"])
        return data

    def of_kind(self, *kinds):
        return [i for i in self.items.values() if i["kind"] in kinds]


def _page(items, start, size):
    return items[start:start + size]


class SyncWorld:
    def __init__(self):
        self.now = START
        self.servers = {}
        self.writes = []  # (server, action, item id, value)
        self.requests = []  # (server, method, path, query)
        self.fail_writes = set()  # (server, item id) answering 500
        self.down = set()  # server names answering 503 to everything
        self.hold = None  # asyncio.Event: requests wait for it while set here
        app = web.Application()
        app.router.add_route("*", "/{tail:.*}", self.handle)
        self.app = app

    def add(self, kind, name):
        self.servers[name] = FakeServer(self, kind, name)
        return self.servers[name]

    def tick(self, seconds=60):
        self.now += seconds

    async def start(self):
        self.runner = web.AppRunner(self.app)
        await self.runner.setup()
        site = web.TCPSite(self.runner, "127.0.0.1", 0)
        await site.start()
        self.url = f"http://127.0.0.1:{site._server.sockets[0].getsockname()[1]}"

    async def stop(self):
        await self.runner.cleanup()

    def url_of(self, name):
        return f"{self.url}/{name}"

    async def handle(self, request):
        name, _, rest = request.match_info["tail"].partition("/")
        server = self.servers.get(name)
        if server is None:
            return web.Response(status=404)
        path = "/" + rest
        query = dict(request.query)
        self.requests.append((name, request.method, path, query))
        if self.hold is not None:
            await self.hold.wait()
        if name in self.down:
            return web.Response(status=503)
        if server.kind == "plex":
            if request.headers.get("X-Plex-Token") != PLEX_TOKEN:
                return web.Response(status=401)
            return self.plex(server, request.method, path, query)
        if not path.startswith("/emby/"):
            return web.Response(status=404)
        return await self.emby(server, request, path[len("/emby"):], query)

    # ── Emby ──

    async def emby(self, server, request, path, query):
        if path == "/Users/AuthenticateByName":
            data = json.loads(await request.text())
            if (data.get("Username"), data.get("Pw")) == ("admin", "pw"):
                return web.json_response({"AccessToken": EMBY_TOKEN, "User": {"Id": EMBY_USER}})
            return web.Response(status=401)
        if request.headers.get("X-Emby-Token") != EMBY_TOKEN:
            return web.Response(status=401)
        if path in ("/System/Info", "/System/Info/Public"):
            return web.json_response({"ServerName": server.name, "Version": "4.8"})
        if path == f"/Users/{EMBY_USER}/Views":
            return web.json_response({"Items": [{"Id": "lib1", "Name": "全部", "CollectionType": "movies"}]})
        start, limit = int(query.get("StartIndex", 0)), int(query.get("Limit", 100000))
        if path == f"/Users/{EMBY_USER}/Items" and query.get("IsPlayed") == "true":
            items = sorted((i for i in server.of_kind("movie", "episode") if i["played"]),
                           key=lambda i: i["last"], reverse=True)
            return self.emby_list(server, _page(items, start, limit), len(items))
        if path == f"/Users/{EMBY_USER}/Items/Resume":
            items = sorted((i for i in server.of_kind("movie", "episode") if not i["played"] and i["pos"] > 0),
                           key=lambda i: i["last"], reverse=True)
            return self.emby_list(server, _page(items, start, limit), len(items))
        if path == f"/Users/{EMBY_USER}/Items":
            kinds = {"Movie": "movie", "Series": "show"}
            wanted = [kinds[t] for t in (query.get("IncludeItemTypes") or "").split(",") if t in kinds]
            items = sorted(server.of_kind(*wanted), key=lambda i: i["title"])
            return self.emby_list(server, _page(items, start, limit), len(items))
        if path == "/Items" and "AnyProviderIdEquals" in query:
            wanted = {tuple(p.split(".", 1)) for p in query["AnyProviderIdEquals"].split(",")}
            kind = {"Movie": "movie", "Series": "show"}[query["IncludeItemTypes"]]
            items = [i for i in server.of_kind(kind) if wanted & set(i["ids"].items())]
            return self.emby_list(server, items, len(items))
        if path.startswith(f"/Users/{EMBY_USER}/Items/"):
            item = server.items.get(path.rsplit("/", 1)[1])
            return web.json_response(server.emby_json(item)) if item else web.Response(status=404)
        if path.startswith("/Shows/") and path.endswith("/Episodes"):
            show_id = path.split("/")[2]
            if show_id not in server.items:
                return web.Response(status=404)
            items = sorted((i for i in server.of_kind("episode") if i["show"] == show_id),
                           key=lambda i: (i["season"], i["number"]))
            return self.emby_list(server, items, len(items))
        if path.startswith(f"/Users/{EMBY_USER}/PlayedItems/") and request.method == "POST":
            return server.write("played", path.rsplit("/", 1)[1])
        if path == "/Sessions/Playing" and request.method == "POST":
            return web.Response(status=204)
        if path == "/Sessions/Playing/Stopped" and request.method == "POST":
            body = json.loads(await request.text())
            return server.write("position", body["ItemId"], body["PositionTicks"] // 10000)
        return web.Response(status=404)

    @staticmethod
    def emby_list(server, items, total):
        return web.json_response({"Items": [server.emby_json(i) for i in items], "TotalRecordCount": total})

    # ── Plex ──

    def plex(self, server, method, path, query):
        def container(**data):
            return web.json_response({"MediaContainer": data})

        start = int(query.get("X-Plex-Container-Start", 0))
        size = int(query.get("X-Plex-Container-Size", 100000))
        parts = path.strip("/").split("/")
        if path == "/library/sections":
            return container(Directory=[{"key": "1", "title": "电影", "type": "movie"},
                                        {"key": "2", "title": "剧集", "type": "show"}])
        if len(parts) == 4 and parts[:2] == ["library", "sections"] and parts[3] == "all":
            kind = {"1": "movie", "2": "show"}.get(parts[2])
            items = sorted(server.of_kind(kind), key=lambda i: i["title"])
            guids = query.get("includeGuids") == "1"
            return container(Metadata=[server.plex_json(i, guids) for i in _page(items, start, size)],
                             totalSize=len(items), size=len(items))
        if len(parts) >= 3 and parts[:2] == ["library", "metadata"]:
            item = server.items.get(parts[2])
            if item is None:
                return web.Response(status=404)
            if len(parts) == 4 and parts[3] == "allLeaves":
                episodes = sorted((i for i in server.of_kind("episode") if i["show"] == item["id"]),
                                  key=lambda i: (i["season"], i["number"]))
                return container(Metadata=[server.plex_json(i) for i in episodes])
            return container(Metadata=[server.plex_json(item, query.get("includeGuids") == "1")])
        if path == "/status/sessions/history/all":
            since = int(query.get("viewedAt>", 0))
            rows = sorted((r for r in server.history if r[2] > since), key=lambda r: r[2], reverse=True)
            out = []
            for row_id, item_id, viewed_at in _page(rows, start, size):
                item = server.items.get(item_id)
                row = {"historyKey": f"/status/sessions/history/{row_id}", "viewedAt": viewed_at, "accountID": 1}
                if item is not None:
                    data = server.plex_json(item, guids=False)
                    row.update({k: data[k] for k in ("ratingKey", "key", "type", "title", "grandparentTitle",
                                                     "grandparentKey", "parentIndex", "index") if k in data})
                else:
                    row.update(type="movie", title="已删除")
                out.append(row)
            return container(Metadata=out, size=len(out))
        if path == "/hubs/home/continueWatching":
            items = sorted((i for i in server.of_kind("movie", "episode") if i["pos"] > 0),
                           key=lambda i: i["last"], reverse=True)
            return container(Metadata=[server.plex_json(i, guids=False) for i in items])
        if path == "/:/scrobble":
            return server.write("played", query.get("key"))
        if path == "/:/timeline" and query.get("state") == "stopped":
            return server.write("position", query.get("ratingKey"), int(query["time"]))
        return web.Response(status=404)


def seed_demo(world):
    """Small Plex + Emby pair for manual DevRT checks and the UI smoke test (names plexA / embyA)."""
    plex, emby = world.add("plex", "plexA"), world.add("emby", "embyA")
    before = world.now - 3600
    plex.movie("p1", "阿凡达", {"tmdb": "19995"}, played=True, last=before)
    emby.movie("e1", "阿凡达", {"tmdb": "19995"})
    plex.movie("p2", "黑客帝国", {"tmdb": "603"})
    emby.movie("e2", "黑客帝国", {"tmdb": "603"}, pos=30 * 60_000, last=before)
    plex.show("ps", "绝命毒师", {"tvdb": "81189"})
    emby.show("es", "绝命毒师", {"tvdb": "81189"})
    plex.episode("ps-1", "ps", 1, 1, played=True, last=before)
    emby.episode("es-1", "es", 1, 1)
    return world

