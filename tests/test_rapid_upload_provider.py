"""分享方 A 的 challenge 应答规则（PROTOCOL.md §5.6），逐条验证顺序与返回码；register / register_ack（§5.1、§5.2）。"""

import asyncio
import hashlib
import json
import logging
import os
import tempfile
import unittest
from pathlib import Path

from rapid_upload_fakes import (
    OLD_PERMISSION_MAP,
    Cloud,
    DriveAuthError,
    DriveBusyError,
    FakeContext,
    FakeDrive115,
    wait_for,
)

import rapid_provider
import rapid_share
from rapid_crypto import challenge_mac, derive_keys
from rapid_provider import REJECT_EXPIRED, ProviderHub, RelayConnection
from rapid_share import INDEX_FILE, ShareService
from rapid_store import DEFAULT_SETTINGS, JsonStore

SID = "aB3k9Xm2Qp7Z"
NOW = 1_800_000_000


class ProviderRuleTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.cloud = Cloud()
        self.drive = FakeDrive115(self.cloud, "A")
        self.data = os.urandom(200_000)
        info = self.drive.add_file("0", "f.bin", self.data)
        self.ctx = FakeContext("prov", Path(self.temp.name), {1: self.drive})
        self.store = JsonStore(self.ctx.get_fs())
        self.settings = dict(DEFAULT_SETTINGS)
        self.now = NOW
        self.svc = ShareService(self.ctx, self.store, None, lambda: self.settings,
                                logging.getLogger("test.provider"), clock=lambda: self.now)
        self.keys = derive_keys(bytes(range(16)), "pw")
        self.svc.shares[SID] = {
            "share_id": SID, "relay_url": "http://relay", "owner_secret": "o", "key_b64u": "k",
            "mac_key": self.keys["mac_key"].hex(), "status": "active", "paused": False,
            "expire_at": None, "max_challenges": 0, "used_challenges": 0,
        }
        self.store.write(f"shares/{SID}.json", {"items": {
            "1": {"drive_id": 1, "pickcode": info.download_id, "size": len(self.data),
                  "sha1": info.content_hash, "path": "f.bin"},
        }})

    def msg(self, start=0, end=4095, item_id="1", ts=None, share_id=SID, mac=None, **over):
        ts = self.now if ts is None else ts
        if mac is None:
            mac = challenge_mac(self.keys["mac_key"], share_id, item_id, start, end, ts)
        data = {"type": "challenge", "req_id": "r", "share_id": share_id, "item_id": item_id,
                "start": start, "end": end, "ts": ts, "mac": mac}
        data.update(over)
        return data

    async def code(self, **kw):
        result = await self.svc.handle_challenge(self.msg(**kw))
        return "ok" if result.get("ok") else result["code"]

    async def test_success_returns_range_sha1_and_counts(self):
        result = await self.svc.handle_challenge(self.msg(start=1000, end=9999))
        self.assertEqual(result, {"ok": True, "sha1": hashlib.sha1(self.data[1000:10000]).hexdigest()})
        self.assertEqual(self.drive.hash_calls, [(self.svc._load_items(SID)["1"]["pickcode"], 1000, 9999)])
        self.assertEqual(self.svc.shares[SID]["used_challenges"], 1)

    async def test_step1_pending_limit_busy(self):
        self.svc.pending = 20
        self.assertEqual(await self.code(), "busy")
        self.svc.pending = 0
        # 真并发：上限 2 时第 3 个立即 busy
        self.settings["provider_max_pending"] = 2
        self.drive.hash_delay = 0.1
        results = await asyncio.gather(*(self.svc.handle_challenge(self.msg(start=i * 5000, end=i * 5000 + 4999))
                                         for i in range(3)))
        self.assertEqual(sorted(r.get("code", "ok") for r in results), ["busy", "ok", "ok"])
        self.assertEqual(self.svc.pending, 0)

    async def test_step2_share_missing_paused_expired(self):
        self.assertEqual(await self.code(share_id="zzzzzzzzzzzz"), "not_found")
        self.svc.shares[SID]["paused"] = True
        self.assertEqual(await self.code(), "not_found")
        self.svc.shares[SID]["paused"] = False
        self.svc.shares[SID]["expire_at"] = NOW
        self.assertEqual(await self.code(), "not_found")
        self.svc.shares[SID]["expire_at"] = None
        self.svc.shares[SID]["status"] = "expired"
        self.assertEqual(await self.code(), "not_found")
        self.assertEqual(self.drive.hash_calls, [])

    async def test_step3_item_missing_before_signature(self):
        self.assertEqual(await self.code(item_id="2"), "not_found")
        self.assertEqual(await self.code(item_id="2", mac="0" * 64), "not_found")
        self.assertEqual(await self.code(item_id=None), "not_found")

    async def test_step4_signature_and_time_window(self):
        self.assertEqual(await self.code(mac="0" * 64), "rejected")
        good = self.msg()["mac"]
        self.assertEqual(await self.code(mac=good.upper()), "rejected")
        self.assertEqual(await self.code(mac=good[:-1]), "rejected")
        self.assertEqual(await self.code(mac=None, end=4096, **{}), "ok")
        # 签名覆盖区间：改区间不改签名 → rejected
        signed = self.msg(start=0, end=4095)
        signed["end"] = 8191
        self.assertEqual((await self.svc.handle_challenge(signed))["code"], "rejected")
        self.assertEqual(await self.code(ts=NOW - 301), "rejected")
        self.assertEqual(await self.code(ts=NOW + 301), "rejected")
        self.assertEqual(await self.code(ts=NOW - 300, start=10000, end=14095), "ok")
        self.assertEqual(await self.code(ts=str(NOW)), "rejected")
        # 签名不对且区间也不对：第 4 步先于第 5 步
        self.assertEqual(await self.code(start=5, end=1, mac="0" * 64), "rejected")
        # 用别的提取码派生的 mac_key 签名 → rejected
        other = derive_keys(bytes(range(16)), "other")["mac_key"]
        self.assertEqual(await self.code(mac=challenge_mac(other, SID, "1", 0, 4095, NOW)), "rejected")

    async def test_step5_range_rules(self):
        size = len(self.data)
        self.assertEqual(await self.code(start=0, end=size), "bad_request")
        self.assertEqual(await self.code(start=0, end=4094), "bad_request")       # 短于 4096
        self.assertEqual(await self.code(start=size - 10, end=size - 1), "ok")  # 到达末尾可以更短
        self.assertEqual(await self.code(start=10, end=5), "bad_request")
        self.assertEqual(await self.code(start=-1, end=5000), "bad_request")
        self.assertEqual(await self.code(start=0.0, end=5000), "bad_request")
        self.settings["min_range_bytes"] = 100
        self.assertEqual(await self.code(start=0, end=99), "ok")
        big = FakeDrive115(self.cloud, "B")
        self.svc._load_items(SID)["1"]["size"] = 5 * 1024 * 1024
        self.assertEqual(await self.code(start=0, end=1024 * 1024), "bad_request")  # > 1 MiB
        self.assertIsNotNone(big)

    async def test_step6_share_max_challenges(self):
        self.svc.shares[SID]["max_challenges"] = 2
        self.assertEqual(await self.code(start=0, end=4095), "ok")
        self.assertEqual(await self.code(start=0, end=4095), "ok")
        calls = len(self.drive.hash_calls)
        self.assertEqual(await self.code(start=0, end=4095), "limit_exceeded")
        self.assertEqual(len(self.drive.hash_calls), calls)

    async def test_step6_max_challenges_counts_inflight(self):
        self.svc.shares[SID]["max_challenges"] = 1
        self.drive.hash_delay = 0.05
        results = await asyncio.gather(self.svc.handle_challenge(self.msg(start=0, end=4095)),
                                       self.svc.handle_challenge(self.msg(start=0, end=4095)))
        self.assertEqual(sorted(r.get("code", "ok") for r in results), ["limit_exceeded", "ok"])

    async def test_step6_distinct_ranges_per_item_per_hour(self):
        for i in range(8):
            self.assertEqual(await self.code(start=i * 4096, end=i * 4096 + 4095), "ok")
        self.assertEqual(await self.code(start=9 * 4096, end=9 * 4096 + 4095), "limit_exceeded")
        # 重复的同一区间不计
        self.assertEqual(await self.code(start=0, end=4095), "ok")
        # 滑动一小时后可以再要新区间
        self.now += 3600
        self.assertEqual(await self.code(start=9 * 4096, end=9 * 4096 + 4095), "ok")
        self.settings["item_ranges_per_hour"] = 1
        self.assertEqual(await self.code(start=20 * 4096, end=20 * 4096 + 4095), "limit_exceeded")

    async def test_step7_exception_mapping(self):
        cases = [
            (DriveBusyError("slot"), "busy"),
            (TimeoutError("net"), "busy"),
            (ValueError("bad"), "bad_request"),
            (NotImplementedError(), "error"),
            (PermissionError("perm"), "error"),
            (DriveAuthError("expired"), "error"),
            (RuntimeError("boom"), "error"),
        ]
        for i, (exc, expected) in enumerate(cases):
            self.drive.hash_error = exc
            start = i * 4096
            self.assertEqual(await self.code(start=start, end=start + 4095), expected, repr(exc))
            self.settings["item_ranges_per_hour"] = 100
        self.drive.hash_error = None
        self.assertEqual(self.svc.shares[SID]["used_challenges"], 0)

    async def test_step7_slow_hash_is_busy(self):
        rapid_share.HASH_TIMEOUT, old = 0.05, rapid_share.HASH_TIMEOUT
        self.addCleanup(setattr, rapid_share, "HASH_TIMEOUT", old)
        self.drive.hash_delay = 0.3
        self.assertEqual(await self.code(), "busy")

    async def test_step7_bad_digest_is_error(self):
        async def bad(*a, **k):
            return "XYZ"
        self.drive.hash_range = bad
        self.assertEqual(await self.code(), "error")

    async def test_pause_or_revoke_while_hashing_is_not_found(self):
        # §5.6 第 2 步的状态以交出结果时为准：正在算哈希时被暂停 / 撤销，不能再返回 SHA1
        self.drive.hash_delay = 0.2
        for i, change in enumerate(("pause", "revoke")):
            start = i * 4096
            pending = asyncio.ensure_future(self.svc.handle_challenge(self.msg(start=start, end=start + 4095)))
            await wait_for(lambda n=i: len(self.drive.hash_calls) > n)
            if change == "pause":
                await self.svc.pause(SID)
            else:
                rec = self.svc.shares.pop(SID)                   # 撤销会把本地记录删掉
            result = await pending
            self.assertEqual(result, {"ok": False, "code": "not_found", "message": "share not found"}, change)
            if change == "pause":
                self.assertEqual(self.svc.shares[SID]["used_challenges"], 0)
                await self.svc.resume(SID)
        self.assertEqual(rec["used_challenges"], 0)
        self.assertEqual(self.svc.pending, 0)
        self.assertEqual(self.svc._inflight, {})
        # 正常情况下不受影响
        self.svc.shares[SID] = rec
        self.drive.hash_delay = 0
        self.assertEqual(await self.code(start=8 * 4096, end=8 * 4096 + 4095), "ok")

    async def test_old_host_without_hash_range(self):
        self.ctx._permission_map = OLD_PERMISSION_MAP
        result = await self.svc.handle_challenge(self.msg())
        self.assertEqual(result["code"], "error")
        self.assertIn("宿主版本过旧", result["message"])

    async def test_missing_drive_is_error(self):
        self.svc._load_items(SID)["1"]["drive_id"] = 99
        self.assertEqual(await self.code(), "error")


class _FrameSink:
    """只记录 send_str 的假 WebSocket。"""

    closed = False

    def __init__(self):
        self.frames = []

    async def send_str(self, data):
        self.frames.append(data)


class RegisterAckTests(unittest.IsolatedAsyncioTestCase):
    """§5.2：只有 not_found_or_expired 让本地分享失效；too_many_shares / 未知 reason 保留分享。"""

    RELAY = "http://relay"
    FULL, GONE, ODD, BLANK, OK = "fullAAAAAAAA", "goneAAAAAAAA", "oddAAAAAAAAA", "blankAAAAAAA", "okAAAAAAAAAA"

    async def asyncSetUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        ctx = FakeContext("ack", Path(self.temp.name), {})
        self.store = JsonStore(ctx.get_fs())
        self.log = logging.getLogger("test.register_ack")
        self.svc = ShareService(ctx, self.store, None, lambda: dict(DEFAULT_SETTINGS), self.log,
                                clock=lambda: NOW)
        for sid in (self.FULL, self.GONE, self.ODD, self.BLANK, self.OK):
            self.svc.shares[sid] = {
                "share_id": sid, "relay_url": self.RELAY, "owner_secret": "o-" + sid, "key_b64u": "k",
                "mac_key": "00" * 32, "status": "active", "paused": False, "expire_at": None,
            }
        self.reconciles = 0

        async def fake_reconcile():
            self.reconciles += 1
        self.svc.hub.reconcile = fake_reconcile
        self.conn = RelayConnection(self.RELAY, lambda: None, lambda: [], self.svc.handle_challenge,
                                    self.svc.on_register_rejected, self.log)   # 2.5：回调带 relay_url

    def states(self):
        return {sid: self.svc.public_view(rec)["state"] for sid, rec in self.svc.shares.items()}

    async def test_only_not_found_or_expired_marks_share_expired(self):
        self.conn.accepted.update(self.svc.shares)
        self.conn._pending_shares.update(self.svc.shares)   # 2.5：只有本连接已发送待确认的 ID 才处理回执
        ack = {"type": "register_ack", "accepted": [self.OK], "rejected": [
            {"share_id": self.FULL, "reason": "too_many_shares"},
            {"share_id": self.GONE, "reason": "not_found_or_expired"},
            {"share_id": self.ODD, "reason": "some_future_reason"},
            {"share_id": self.BLANK},
        ]}
        with self.assertLogs(self.log, "WARNING") as logs:
            self.conn._dispatch(json.dumps(ack))
        await asyncio.sleep(0)

        self.assertEqual(self.states(), {self.FULL: "active", self.GONE: "expired", self.ODD: "active",
                                         self.BLANK: "active", self.OK: "active"})
        self.assertEqual(self.svc.shares[self.GONE]["status_reason"], "not_found_or_expired")
        persisted = self.store.read(INDEX_FILE, {})
        self.assertEqual(persisted[self.GONE]["status"], "expired")
        self.assertEqual(persisted[self.FULL]["status"], "active")
        self.assertEqual(self.reconciles, 1)
        # 被拒的分享在这条连接上都不在线，但未失效的仍会在重连时再次 register
        self.assertEqual(self.conn.accepted, {self.OK})
        self.assertEqual({sid for sid, _ in self.svc.active_by_relay()[self.RELAY]},
                         {self.FULL, self.ODD, self.BLANK, self.OK})
        text = "\n".join(logs.output)
        self.assertIn("too_many_shares", text)
        self.assertIn("some_future_reason", text)
        self.assertIn("3 个分享", text)

    async def test_share_service_callback_ignores_other_reasons(self):
        for reason in ("too_many_shares", "", "NOT_FOUND_OR_EXPIRED"):
            self.svc._on_rejected(self.FULL, reason)
        self.assertEqual(self.svc.shares[self.FULL]["status"], "active")
        self.svc._on_rejected(self.FULL, "not_found_or_expired")
        await asyncio.sleep(0)
        self.assertEqual(self.svc.shares[self.FULL]["status"], "expired")

    async def test_register_and_unregister_frames_are_chunked(self):
        self.assertLessEqual(rapid_provider.REGISTER_CHUNK, 500)
        sink = _FrameSink()
        self.conn._ws = sink
        shares = [(f"s{i:011d}", "x" * 43) for i in range(1200)]
        with self.assertLogs(self.log, "WARNING"):
            await self.conn.register(shares)
        frames = [json.loads(f) for f in sink.frames]
        self.assertTrue(all(f["type"] == "register" for f in frames))
        self.assertTrue(all(len(f["shares"]) <= 500 for f in frames))
        self.assertTrue(all(len(raw.encode()) <= rapid_provider.MAX_FRAME_BYTES for raw in sink.frames))
        sent = [s["share_id"] for f in frames for s in f["shares"]]
        self.assertEqual(sent, [sid for sid, _ in shares[:rapid_provider.MAX_SHARES_PER_CONNECTION]])

        sink.frames.clear()
        await self.conn.unregister([sid for sid, _ in shares])
        frames = [json.loads(f) for f in sink.frames]
        self.assertTrue(all(f["type"] == "unregister" and len(f["share_ids"]) <= 500 for f in frames))
        self.assertEqual(sum(len(f["share_ids"]) for f in frames), 1200)

    def _reject(self, conn, share_id):
        conn._dispatch(json.dumps({"type": "register_ack", "accepted": [],
                                   "rejected": [{"share_id": share_id, "reason": "not_found_or_expired"}]}))

    async def test_forged_or_unsent_register_ack_is_ignored(self):
        """2.5：本连接没发送过 / 已不在待确认集合的 ID，伪造的 register_ack 绝不让普通分享失效。"""
        self.assertEqual(self.conn._pending_shares, set())
        self._reject(self.conn, self.GONE)
        await asyncio.sleep(0)
        self.assertEqual(self.svc.shares[self.GONE]["status"], "active")
        self.assertEqual(self.reconciles, 0)

    async def test_cross_relay_register_ack_is_ignored(self):
        """2.5：其他 Relay 的连接即使登记过同名 ID，其拒绝回执也不能让本 Relay 的分享失效。"""
        other = RelayConnection("wss://relay-b.example", lambda: None, lambda: [], self.svc.handle_challenge,
                                self.svc.on_register_rejected, self.log)
        self.assertNotEqual(other.relay_url, self.svc.shares[self.GONE]["relay_url"])
        other._pending_shares.add(self.GONE)
        self._reject(other, self.GONE)
        await asyncio.sleep(0)
        self.assertEqual(self.svc.shares[self.GONE]["status"], "active")
        self.assertEqual(self.reconciles, 0)
        self.svc.on_register_rejected("", self.GONE, "not_found_or_expired")      # 缺 relay 同样拒绝
        self.assertEqual(self.svc.shares[self.GONE]["status"], "active")

    async def test_unregister_clears_pending_share(self):
        """2.5：unregister() 同步作废待确认记录，之后迟到的拒绝回执不生效。"""
        self.conn._ws = _FrameSink()
        self.conn._pending_shares.add(self.GONE)
        await self.conn.unregister([self.GONE])
        self.assertNotIn(self.GONE, self.conn._pending_shares)
        self._reject(self.conn, self.GONE)
        await asyncio.sleep(0)
        self.assertEqual(self.svc.shares[self.GONE]["status"], "active")

    async def test_valid_pending_rejection_applies_exactly_once(self):
        """2.5：本连接待确认的合法拒绝正常生效，并且单次消费：重复回执不再处理。"""
        self.conn._pending_shares.add(self.GONE)
        self._reject(self.conn, self.GONE)
        await asyncio.sleep(0)
        self.assertEqual(self.svc.shares[self.GONE]["status"], "expired")
        self.assertNotIn(self.GONE, self.conn._pending_shares)
        self.assertEqual(self.reconciles, 1)
        self.svc.shares[self.GONE]["status"] = "active"
        self._reject(self.conn, self.GONE)
        await asyncio.sleep(0)
        self.assertEqual(self.svc.shares[self.GONE]["status"], "active")
        self.assertEqual(self.reconciles, 1)



class _HangingWs:
    """已连上、但不再收到任何帧的 WebSocket；close() 也迟迟不返回（对端不回关闭帧）。"""

    closed = False

    def __init__(self):
        self.sent = []
        self.slow_close = False

    async def send_str(self, data):
        self.sent.append(data)

    async def close(self):
        if self.slow_close:
            await asyncio.sleep(3600)
        self.closed = True

    def __aiter__(self):
        return self

    async def __anext__(self):
        await asyncio.Event().wait()


class _HangingSession:
    """会话替身：ws_connect 立即"连上"一个 _HangingWs，用于观察连接是否被建出来 / 停掉。"""

    closed = False

    def __init__(self):
        self.ws = _HangingWs()

    def ws_connect(self, *a, **k):
        ws = self.ws

        class _Ctx:
            async def __aenter__(self):
                return ws

            async def __aexit__(self, *exc):
                return False
        return _Ctx()


class HubLifecycleTests(unittest.IsolatedAsyncioTestCase):
    """unload 安全：hub 关闭后的 reconcile 不能再建连接；ShareService.close 取消后台 reconcile。"""

    async def asyncSetUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        ctx = FakeContext("life", Path(self.temp.name), {1: FakeDrive115(Cloud(), "A")})
        sessions = type("S", (), {"get": staticmethod(lambda trusted: _HangingSession())})()
        self.svc = ShareService(ctx, JsonStore(ctx.get_fs()), sessions, lambda: dict(DEFAULT_SETTINGS),
                                logging.getLogger("test.life"))
        for sid in ("aB3k9Xm2Qp7Z", "zZ9y8X7w6V5u"):
            self.svc.shares[sid] = {"share_id": sid, "relay_url": "http://relay", "owner_secret": "o",
                                    "key_b64u": "k", "status": "active", "paused": False, "expire_at": None}

    async def test_reconcile_after_close_is_noop(self):
        hub = self.svc.hub
        await hub.reconcile()
        conn = hub.connections["http://relay"]
        await hub.close()
        self.assertTrue(hub.closed)
        self.assertTrue(conn._stopping)
        await hub.reconcile()
        await hub.register("http://relay", [("aB3k9Xm2Qp7Z", "o")])
        self.assertEqual(hub.connections, {})

    async def test_close_cancels_background_reconcile(self):
        hub = self.svc.hub
        await hub._lock.acquire()                     # 让 _on_rejected 派生的 reconcile 卡在锁上
        self.svc._on_rejected("aB3k9Xm2Qp7Z", REJECT_EXPIRED)
        background = list(self.svc._background)
        self.assertEqual(len(background), 1)
        await asyncio.sleep(0)
        hub._lock.release()
        await self.svc.close()
        self.assertTrue(background[0].done())
        self.assertEqual(self.svc._background, set())
        self.assertEqual(hub.connections, {})
        # 关闭之后再被拒绝认领：仍会标记失效，但不再派生 reconcile
        self.svc._on_rejected("zZ9y8X7w6V5u", REJECT_EXPIRED)
        self.assertEqual(self.svc.shares["zZ9y8X7w6V5u"]["status"], "expired")
        self.assertEqual(self.svc._background, set())

    async def test_connection_stop_survives_cancelled_caller(self):
        # 调用方（例如被取消的 reconcile）在 stop() 的 await 处被取消，连接也必须停下
        session = _HangingSession()
        hub = ProviderHub(lambda: session, lambda: {"http://relay": [("s", "o")]},
                          None, None, logging.getLogger("test.life"))
        await hub.reconcile()
        conn = hub.connections.pop("http://relay")
        run_task = conn._task
        await wait_for(lambda: conn.connected and session.ws.sent)    # 已连上并发出 register
        session.ws.slow_close = True
        stopper = asyncio.ensure_future(conn.stop())
        await asyncio.sleep(0.05)                                      # stop() 卡在 ws.close()
        self.assertFalse(stopper.done())
        stopper.cancel()
        await asyncio.gather(stopper, return_exceptions=True)
        await asyncio.sleep(0)
        self.assertTrue(run_task.done())
        self.assertFalse(conn.connected)


if __name__ == "__main__":
    unittest.main()
