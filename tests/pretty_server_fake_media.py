"""Standalone fakes for manual DevRT checks and the UI smoke test.

Usage: python tests/pretty_server_fake_media.py 9138
  /        FakeMedia (connection tests: Plex token plex-token, Emby/Jellyfin admin/pw)
  /w/...   FakeWorld (tasks: /w/emby, /w/jf, /w/plex and TMDB at /w/tmdb, key tmdb-key)
  /s/...   SyncWorld (watch sync: Plex /s/plexA token plex-tok, Emby /s/embyA admin/pw)
"""
import asyncio
import sys
from pathlib import Path

from aiohttp import web

sys.path.insert(0, str(Path(__file__).resolve().parent))
from pretty_server_fakes import FakeWorld
from pretty_server_sync_fakes import SyncWorld, seed_demo
from test_pretty_server import FakeMedia


async def main(port):
    app = web.Application()
    app.add_subapp("/w/", FakeWorld().app)  # registered before FakeMedia's catch-all route
    app.add_subapp("/s/", seed_demo(SyncWorld()).app)
    app.router.add_route("*", "/{tail:.*}", FakeMedia().handle)
    runner = web.AppRunner(app)
    await runner.setup()
    await web.TCPSite(runner, "127.0.0.1", port).start()
    print(f"fake media on http://127.0.0.1:{port} (task world under /w/, sync world under /s/)", flush=True)
    await asyncio.Event().wait()


if __name__ == "__main__":
    asyncio.run(main(int(sys.argv[1]) if len(sys.argv) > 1 else 9138))
