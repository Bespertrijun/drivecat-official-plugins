"""跨组件端到端：A、B 两个真实插件实例 + 真实 Go Relay 进程（drivecat-115-relay）+ 假 115 云。

默认跳过。先编译 Relay，再用环境变量指向二进制：

    cd drivecat-115-relay && go build -o /tmp/dc115-relay ./cmd/relay
    RAPID_UPLOAD_RELAY_BIN=/tmp/dc115-relay python -m pytest tests/test_rapid_upload_relay_e2e.py

与 test_rapid_upload_e2e.py（假 Relay）的区别：这里验证的是双方对 PROTOCOL.md 的理解一致——
HTTP 接口、鉴权、WebSocket 认领 / challenge 下推 / 回执、HMAC、离线判定、撤销、失败锁定，
都由真实 Relay 执行，测试只能通过公开 HTTP 接口观察它。
"""

import asyncio
import os
import socket
import subprocess
import tempfile
import time
import unittest
from pathlib import Path
from typing import Dict, Optional

from rapid_upload_fakes import Harness, sha1_hex

RELAY_BIN = os.environ.get("RAPID_UPLOAD_RELAY_BIN", "")


def _free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


class RealRelay:
    """以子进程运行真实 Relay；接口与 FakeRelay 中被 Harness 用到的部分一致（url / start / stop）。"""

    def __init__(self, data_dir: Path, env: Optional[Dict[str, str]] = None):
        self.data_dir = Path(data_dir)
        self.extra_env = env or {}
        self.url = ""
        self.proc: Optional[subprocess.Popen] = None
        self.log_path = self.data_dir / "relay.log"

    async def start(self, port: Optional[int] = None) -> None:
        """启动 Relay；传入 port 时复用同一端口与同一 DB（模拟 Relay 升级重启）。"""
        import httpx

        port = port or _free_port()
        self.url = f"http://127.0.0.1:{port}"
        env = {
            "PATH": os.environ.get("PATH", ""),
            "LISTEN_ADDR": f"127.0.0.1:{port}",
            "DB_PATH": str(self.data_dir / "relay.db"),
            "LOG_LEVEL": "debug",
            **self.extra_env,
        }
        self._log = open(self.log_path, "ab")
        self.proc = subprocess.Popen([RELAY_BIN], env=env, stdout=self._log, stderr=subprocess.STDOUT)
        end = time.monotonic() + 10
        async with httpx.AsyncClient() as client:
            while time.monotonic() < end:
                if self.proc.poll() is not None:
                    raise AssertionError(f"relay exited early:\n{self.log()}")
                try:
                    if (await client.get(f"{self.url}/healthz")).status_code == 200:
                        return
                except httpx.TransportError:
                    pass
                await asyncio.sleep(0.05)
        raise AssertionError(f"relay did not become healthy:\n{self.log()}")

    async def stop(self) -> None:
        if self.proc and self.proc.poll() is None:
            self.proc.terminate()
            try:
                self.proc.wait(timeout=5)
            except subprocess.TimeoutExpired:
                self.proc.kill()
                self.proc.wait()
        if getattr(self, "_log", None):
            self._log.close()

    def log(self) -> str:
        try:
            return self.log_path.read_text(errors="replace")[-4000:]
        except OSError:
            return ""


@unittest.skipUnless(RELAY_BIN and os.access(RELAY_BIN, os.X_OK),
                     "set RAPID_UPLOAD_RELAY_BIN to a built drivecat-115-relay binary")
class RealRelayE2E(unittest.IsolatedAsyncioTestCase):
    relay_env: Dict[str, str] = {}

    async def asyncSetUp(self):
        import httpx

        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.h = Harness(self.temp.name)
        self.h.relay = RealRelay(Path(self.temp.name), self.relay_env)
        a = self.h.drive_a
        self.blobs = {
            "random": os.urandom(400_000),
            "whole": os.urandom(150_000),
            "direct": os.urandom(80_000),
            "two_rounds": os.urandom(500_000),
            "preid_range": os.urandom(300_000),
            "tail": os.urandom(70_000),
            "ghost": os.urandom(20_000),
        }
        self.show = a.add_dir("0", "Show")
        s1 = a.add_dir(self.show, "Season 1")
        self.files = {
            "random": a.add_file(s1, "E01.mkv", self.blobs["random"]),
            "whole": a.add_file(s1, "E02.mkv", self.blobs["whole"]),
            "two_rounds": a.add_file(s1, "E03.mkv", self.blobs["two_rounds"]),
            "preid_range": a.add_file(s1, "E04.mkv", self.blobs["preid_range"]),
            "tail": a.add_file(s1, "E05.mkv", self.blobs["tail"]),
            "ghost": a.add_file(s1, "ghost.bin", self.blobs["ghost"], in_cloud=False),
        }
        a.add_dir(self.show, "Extras")
        self.files["direct"] = a.add_file("0", "movie.mkv", self.blobs["direct"])
        self.addAsyncCleanup(self._close)
        await self.h.start()
        self.http = httpx.AsyncClient(base_url=self.h.relay.url)
        self.inbox = self.h.drive_b.add_dir("0", "Inbox")

    async def _close(self):
        if getattr(self, "http", None):
            await self.http.aclose()
        await self.h.close()
        # pytest 只在用例失败时显示捕获的输出
        print(f"\n--- relay log (tail) ---\n{self.h.relay.log()}")

    def policy(self, key, ranges):
        self.h.drive_b.policies[self.files[key].content_hash] = ranges

    def default_policies(self):
        self.policy("random", [(5000, 70_000)])
        self.policy("whole", [(0, 150_000 - 1)])
        self.policy("direct", [])
        self.policy("two_rounds", [(1000, 9999), (400_000, 499_999)])
        self.policy("preid_range", [(0, 131071)])
        self.policy("tail", [(70_000 - 100, 70_000 - 1)])

    async def meta(self, share_id: str):
        return await self.http.get(f"/v1/shares/{share_id}/meta")

    async def wait_online(self, share_id: str, online: bool = True, timeout: float = 10.0):
        end = time.monotonic() + timeout
        while time.monotonic() < end:
            resp = await self.meta(share_id)
            if resp.status_code == 200 and resp.json()["online"] == online:
                return resp.json()
            await asyncio.sleep(0.1)
        raise AssertionError(f"share {share_id} online != {online}")

    async def share(self, password=""):
        items = [{"id": self.show}, {"id": self.files["direct"].id}]
        share = await self.h.call("a", "POST", "/shares", {
            "drive_id": 1, "parent_id": "0", "items": items, "password": password,
        })
        await self.wait_online(share["share_id"])
        return share

    async def receive(self, text, password="", expect=200, **extra):
        body = {"text": text, "password": password, "drive_id": 2, "parent_id": self.inbox,
                "target_label": "/Inbox", **extra}
        task = await self.h.call("b", "POST", "/receive/tasks", body, expect=expect)
        if expect != 200:
            return task
        return await self.h.wait_task(task["id"], timeout=30)

    def statuses(self, task):
        return {i["path"]: i["status"] for i in task["items"]}


class FlowTests(RealRelayE2E):
    async def test_full_flow_with_password(self):
        self.default_policies()
        share = await self.share(password="pw12")
        link = share["link"]
        self.assertTrue(link.startswith(f"{self.h.relay.url}/s/{share['share_id']}#k="), link)

        # 真实 Relay 的 meta：有提取码、在线
        meta = (await self.meta(share["share_id"])).json()
        self.assertTrue(meta["has_pwd"])
        self.assertEqual(meta["online_providers"], 1)

        need = await self.h.call("b", "POST", "/receive/preview", {"text": link})
        self.assertTrue(need["need_password"])
        wrong = await self.h.call("b", "POST", "/receive/preview", {"text": link, "password": "nope"},
                                  expect=400)
        self.assertIn("提取码错误", wrong["detail"])
        preview = await self.h.call("b", "POST", "/receive/preview",
                                    {"text": link, "password": "\t pw12 \r\n"})
        self.assertEqual(preview["file_count"], 7)
        self.assertEqual(preview["empty_dirs"], ["Show/Extras"])
        self.assertTrue(preview["online"])
        # 全角空格是提取码的一部分（PROTOCOL.md §2），不能被吃掉
        await self.h.call("b", "POST", "/receive/preview", {"text": link, "password": "　pw12"},
                          expect=400)

        task = await self.receive(link, password="pw12")
        self.assertEqual(task["status"], "done", task)
        st = self.statuses(task)
        self.assertEqual(st.pop("Show/Season 1/ghost.bin"), "unavailable")
        self.assertEqual(set(st.values()), {"success"}, task)

        tree = self.h.drive_b.tree(self.inbox)
        for key, path in (("random", "Show/Season 1/E01.mkv"), ("whole", "Show/Season 1/E02.mkv"),
                          ("two_rounds", "Show/Season 1/E03.mkv"),
                          ("preid_range", "Show/Season 1/E04.mkv"),
                          ("tail", "Show/Season 1/E05.mkv"), ("direct", "movie.mkv")):
            self.assertEqual(tree[path], sha1_hex(self.blobs[key]), path)
        self.assertIsNone(tree["Show/Extras"])

        # 只有需要 A 的区间经过了真实 Relay → WS → A 插件 → hash_range
        hashed = sorted((s, e) for _, s, e in self.h.drive_a.hash_calls)
        self.assertEqual(hashed, sorted([(5000, 70_000), (1000, 9999), (400_000, 499_999), (0, 131071),
                                         (69_900, 69_999)]))
        listed = (await self.h.call("a", "GET", "/shares"))["shares"][0]
        self.assertEqual(listed["used_challenges"], 5)

    async def test_compact_code_and_pause_resume(self):
        self.default_policies()
        share = await self.share()
        sid = share["share_id"]
        await self.h.call("a", "POST", f"/shares/{sid}/pause")      # unregister，连接保持
        await self.wait_online(sid, online=False)
        task = await self.receive(share["compact_code"])
        st = self.statuses(task)
        self.assertEqual(st["Show/Season 1/E01.mkv"], "share_offline")
        self.assertEqual(st["Show/Season 1/E02.mkv"], "success")
        self.assertEqual(st["movie.mkv"], "success")
        self.assertEqual(task["counts"]["share_offline"], 4)

        await self.h.call("a", "POST", f"/shares/{sid}/resume")     # 重新 register
        await self.wait_online(sid)
        await self.h.call("b", "POST", f"/receive/tasks/{task['id']}/retry")
        task = await self.h.wait_task(task["id"], timeout=30)
        st = self.statuses(task)
        self.assertEqual(st.pop("Show/Season 1/ghost.bin"), "unavailable")
        self.assertEqual(set(st.values()), {"success"}, task)

    async def test_provider_reconnects_after_relay_restart(self):
        share = await self.share()
        sid = share["share_id"]
        port = int(self.h.relay.url.rsplit(":", 1)[1])
        await self.h.relay.stop()
        await self.h.relay.start(port=port)
        # A 按 1s→2s… 退避（测试里已缩短）重连并重新 register；分享仍在 DB 里
        await self.wait_online(sid, timeout=15)
        self.policy("random", [(5000, 70_000)])
        preview = await self.h.call("b", "POST", "/receive/preview", {"text": share["link"]})
        ids = [i["id"] for i in preview["items"] if i["path"] == "Show/Season 1/E01.mkv"]
        task = await self.receive(share["link"], selected_item_ids=ids)
        self.assertEqual(self.statuses(task), {"Show/Season 1/E01.mkv": "success"}, task)

    async def test_large_share_manifest_over_real_http(self):
        # 2000 个文件的清单（数百 KB 密文）经真实 Relay 下发：响应会分多段到达，
        # 接收方必须读到 EOF 再解析，不能只读第一段。
        a = self.h.drive_a
        big = a.add_dir("0", "Big")
        for i in range(2000):        # 随机文件名，压缩不掉，密文约 300 KB
            a.add_file(big, f"{i:05d}-{os.urandom(48).hex()}.mkv", i.to_bytes(4, "big") * 4)
        share = await self.h.call("a", "POST", "/shares", {
            "drive_id": 1, "parent_id": "0", "items": [{"id": big}], "password": "",
        })
        await self.wait_online(share["share_id"])
        preview = await self.h.call("b", "POST", "/receive/preview", {"text": share["link"]})
        self.assertEqual(preview["file_count"], 2000)

    async def test_revoke(self):
        share = await self.share()
        sid = share["share_id"]
        await self.h.call("a", "DELETE", f"/shares/{sid}", expect=None)
        resp = await self.meta(sid)
        self.assertEqual(resp.status_code, 404)
        gone = await self.h.call("b", "POST", "/receive/preview", {"text": share["link"]}, expect=404)
        self.assertIn("不存在", gone["detail"])


class LockoutTests(RealRelayE2E):
    relay_env = {"AUTH_FAIL_PER_HOUR": "3"}

    async def test_wrong_password_lockout_is_reported(self):
        share = await self.share(password="right1")
        link = share["link"]
        for _ in range(3):
            await self.h.call("b", "POST", "/receive/preview", {"text": link, "password": "wrong"},
                              expect=400)
        # 锁定按 (分享, IP)：之后连正确提取码也被拒
        locked = await self.h.call("b", "POST", "/receive/preview", {"text": link, "password": "right1"},
                                   expect=429)
        self.assertIn("尝试次数过多", locked["detail"])
        # 别的分享不受影响
        other = await self.share()
        ok = await self.h.call("b", "POST", "/receive/preview", {"text": other["link"]})
        self.assertEqual(ok["file_count"], 7)


if __name__ == "__main__":
    unittest.main()
