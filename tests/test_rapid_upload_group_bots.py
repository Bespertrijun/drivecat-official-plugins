"""群主侧 Bot（rapid_group_bots / rapid_group_bot_net）单元测试。

网络层与 Relay 客户端用替身；加解密走真实 rapid_group_crypto，确保 /bind、/save 的 AAD 与密文格式正确。
"""

import asyncio
import copy
import json
import logging
import sys
import unittest
from pathlib import Path

PLUGIN_DIR = Path(__file__).resolve().parents[1] / "plugins" / "rapid-upload"
if str(PLUGIN_DIR) not in sys.path:
    sys.path.insert(0, str(PLUGIN_DIR))

import rapid_group_crypto as gc  # noqa: E402
from rapid_common import UserError  # noqa: E402
from rapid_group_bot_net import BotApiError, BotNet, OneBotLink, TelegramPoller  # noqa: E402
from rapid_group_bots import SAVE_BUTTON, BotManager, parse_command  # noqa: E402

NOW = 1_800_000_000
GID, GID2 = "GroupAbc0001", "GroupXyz0002"
PID = "PostAlpha001"
OWNER, MEMBER = "OwnerMember1", "MemberBob001"
TOKEN = "123456:" + "A" * 30
CHAT = "-100123"
KEYS = gc.derive_group_keys(bytes(range(16)))
LOG = logging.getLogger("test-rapid-bots")


class FakeStore:
    def __init__(self):
        self.bindings = {}
        self.config = {}

    def load_bindings(self, gid):
        return dict(self.bindings.get(gid, {}))

    def save_bindings(self, gid, bindings):
        self.bindings[gid] = dict(bindings)

    def load_config(self):
        return copy.deepcopy(self.config)

    def save_config(self, config):
        self.config = copy.deepcopy(config)


class FakeClient:
    """Relay 客户端替身；command 模拟目标成员插件：解密指令、回加密回执。"""

    def __init__(self):
        self.bind_codes = {}
        self.deleted = []
        self.commands = []
        self.reply_code = "queued"
        self.fail_delete = None       # None | "not_found"（模拟并发已核销 / 已覆盖）| "network"
        # P0-03：本机身份实时复核（GET /me）。me_status 为 Relay 返回的本人状态；
        # me_error 为 None | "forbidden"（403）| "gone"（410 解散）| "network"
        self.me_status = "active"
        self.me_error = None
        self.me_calls = 0

    async def me(self, gid):
        from rapid_relay import RelayError
        self.me_calls += 1
        if self.me_error == "network":
            raise RelayError(0, "network", "connection reset")
        if self.me_error == "forbidden":
            raise RelayError(403, "not_member")
        if self.me_error == "gone":
            raise RelayError(410, "group_dissolved")
        return {"status": self.me_status, "role": "owner"}

    def put(self, gid, mid, code, created=NOW):
        self.bind_codes[mid] = gc.seal("bind", KEYS.cmd, gc.aad_bind(gid, mid), gc.build_bind(code, created))

    @staticmethod
    def digest(encrypted_bind):
        """§9.8：digest = hex(SHA-256(encrypted_bind 解码后的字节))，64 位小写十六进制。"""
        import base64
        import hashlib
        try:
            raw = base64.b64decode(encrypted_bind, validate=True)
        except ValueError:
            raw = str(encrypted_bind).encode()
        return hashlib.sha256(raw).hexdigest()

    async def list_bind_codes(self, gid):
        return [{"member_id": m, "encrypted_bind": e, "digest": self.digest(e),
                 "expire_at": NOW + 600, "created_at": NOW}
                for m, e in self.bind_codes.items()]

    async def delete_bind_code(self, gid, mid, digest):
        """原子一次性核销：digest 必须与当前存储的码一致，否则 404 bind_code_not_found（不再幂等）。"""
        from rapid_relay import RelayError
        if self.fail_delete == "network":
            raise RelayError(0, "network", "connection reset")
        current = self.bind_codes.get(mid)
        if (self.fail_delete == "not_found" or current is None
                or not isinstance(digest, str) or self.digest(current) != digest):
            raise RelayError(404, "bind_code_not_found")
        self.deleted.append(mid)
        del self.bind_codes[mid]

    async def command(self, gid, mid, cmd_id, sealed):
        cmd = gc.validate_cmd(gc.open_sealed("cmd", KEYS.cmd, gc.aad_cmd(gid, mid, cmd_id), sealed), cmd_id)
        self.commands.append((mid, cmd))
        ok = self.reply_code in ("queued", "already_saved")
        body = gc.build_reply(cmd_id, ok, self.reply_code, "远端消息")
        return gc.seal("reply", KEYS.cmd, gc.aad_reply(gid, mid, cmd_id), body)


class FakeManage:
    def __init__(self):
        self.members = []
        self.approved = []
        self.rejected = []

    async def list_members(self, gid):
        return [dict(m) for m in self.members]

    async def approve(self, gid, mid):
        self.approved.append(mid)

    async def reject(self, gid, mid):
        self.rejected.append(mid)

    async def create_invite(self, gid, max_uses=0, ttl_seconds=0):
        return {"link": f"https://relay.example/g/{gid}#i=x&k=y", "max_uses": max_uses}


class FakeLedger:
    def __init__(self):
        self.calls = []

    async def remote_save(self, gid, pid, cmd):
        self.calls.append((gid, pid, cmd))
        return "queued", "本机已入队"


class FakeSvc:
    def __init__(self):
        self.log = LOG
        self.clock = lambda: NOW
        self.groups = {}
        self._caches = {}
        self.event_listeners, self.role_listeners, self.auth_listeners = [], [], []
        self.gstore = FakeStore()
        self.client_obj = FakeClient()
        self.manage = FakeManage()
        self.ledger = FakeLedger()
        self.synced = []
        self.deactivated = []         # P0-03：_deactivate() 调用记录 (gid, status)

    def add_group(self, gid, *, role="owner", chat=CHAT, bot=True):
        rec = {"relay": "https://relay.example", "member_id": OWNER, "role": role, "status": "active",
               "remote_save_enabled": True, "last_notified_event_id": 42}
        if bot:
            rec["bot_config"] = {"telegram": {"enabled": True, "token": TOKEN, "chat_id": chat, "api_base": ""}}
        self.groups[gid] = rec
        self._caches[gid] = {
            "posts": {PID: {"seq": 3, "revision": 1, "card": {
                "title": "进击的巨人", "tags": ["动漫"], "file_count": 2, "total_size": 2048, "description": ""}}},
            "profile": {"name": "动漫互助群"}, "info": {"last_event_id": 42}}
        return rec

    def cache(self, gid):
        return self._caches[gid]

    def _save_index(self):
        pass

    def _deactivate(self, gid, status):
        """与 rapid_groups.GroupService._deactivate 一致：落盘新状态（测试里只记录）。"""
        self.deactivated.append((gid, status))
        rec = self.groups.get(gid)
        if rec is not None:
            rec["status"] = status

    def _require(self, gid, active=True):
        if gid not in self.groups:
            raise UserError("群不存在", 404)
        return self.groups[gid]

    def keys(self, gid):
        return KEYS

    async def client(self, gid):
        return self.client_obj

    # 与 rapid_group_relay.MEMBERSHIP_ERRORS 对应的撤权错误码（测试替身只覆盖用到的几种）
    _MEMBERSHIP = {"not_member": "kicked", "group_dissolved": "dissolved"}

    async def _relay(self, gid, call):
        # 与 rapid_groups.GroupService._relay 一致：RelayError 统一转成 UserError，撤权类错误先本地失效
        from rapid_relay import RelayError
        try:
            return await call
        except RelayError as err:
            status = self._MEMBERSHIP.get(err.code)
            if status:
                self._deactivate(gid, status)
            raise UserError(f"Relay 错误 {err.status} {err.code}", 409 if err.status == 409 else 400) from None

    async def sync_posts(self, gid):
        self.synced.append(gid)
        return []


class FakePoller:
    def __init__(self):
        self.sent, self.answers = [], []
        self.me = {"username": "DcBot"}
        self.running = self.stopped = False
        self.error = ""

    def start(self):
        self.running = True

    def restart(self):
        self.stopped, self.running = False, True

    async def send_message(self, chat_id, text, *, buttons=None, reply_to=None):
        self.sent.append((chat_id, text, buttons))

    async def answer_callback(self, cid, text="", *, alert=False):
        self.answers.append(text)


class FakeNet:
    tg_key = staticmethod(BotNet.tg_key)

    def __init__(self):
        self.telegram, self.onebot = {}, {}
        self.released, self.webhooks = [], []
        self.closed = False

    def tg(self, token, api_base, **kw):
        return self.telegram.setdefault(self.tg_key(token, api_base), FakePoller())

    async def release_tg(self, key):
        self.released.append(key)
        self.telegram.pop(key, None)

    async def release_ob(self, key):
        self.onebot.pop(key, None)

    async def post_webhook(self, url, payload, headers=None):
        self.webhooks.append(payload)

    async def close(self):
        self.closed = True


def tg_msg(text, uid=777, private=False):
    chat = {"id": uid, "type": "private"} if private else {"id": int(CHAT), "type": "supergroup"}
    return {"update_id": 1, "message": {"message_id": 9, "date": NOW, "chat": chat,
                                        "from": {"id": uid, "is_bot": False}, "text": text}}


class BotManagerTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.svc = FakeSvc()
        self.rec = self.svc.add_group(GID)
        self.net = FakeNet()
        self.mgr = BotManager(self.svc, self.net)
        await self.mgr._activate(GID)
        self.key = BotNet.tg_key(TOKEN, "")
        self.poller = self.net.telegram[self.key]

    async def drain(self):
        while self.mgr._tasks:
            await asyncio.gather(*list(self.mgr._tasks), return_exceptions=True)

    async def say(self, text, **kw):
        self.poller.sent.clear()
        await self.mgr._on_tg(self.poller, tg_msg(text, **kw))
        self.assertTrue(self.poller.sent, f"Bot 没有回复 {text!r}")
        return self.poller.sent[-1][1]

    def bind(self, ext, mid):
        b = self.svc.gstore.load_bindings(GID)
        b[ext] = mid
        self.svc.gstore.save_bindings(GID, b)

    # ── /bind ──

    async def test_bind_private_flow(self):
        code = gc.new_bind_code()
        self.svc.client_obj.put(GID, MEMBER, code)
        text = await self.say(f"/bind {code}", private=True)
        self.assertIn("已绑定", text)
        self.assertEqual(self.svc.gstore.load_bindings(GID), {"tg:777": MEMBER})
        self.assertEqual(self.svc.client_obj.deleted, [MEMBER])          # 一次性：核销

    async def test_bind_in_group_revokes_leaked_code(self):
        code = gc.new_bind_code()
        self.svc.client_obj.put(GID, MEMBER, code)
        text = await self.say(f"/bind {code}")
        self.assertIn("请私聊", text)
        self.assertIn("已作废", text)
        self.assertEqual(self.svc.gstore.load_bindings(GID), {})
        self.assertEqual(self.svc.client_obj.bind_codes, {})

    async def test_bind_rejects_expired_and_limits_guesses(self):
        code = gc.new_bind_code()
        self.svc.client_obj.put(GID, MEMBER, code, created=NOW - 601)
        self.assertIn("不对或已过期", await self.say(f"/bind {code}", private=True))
        self.svc.client_obj.put(GID, MEMBER, code)
        for _ in range(4):
            wrong = gc.new_bind_code()
            while wrong == code:
                wrong = gc.new_bind_code()
            await self.say(f"/bind {wrong}", private=True)
        self.assertIn("次数太多", await self.say(f"/bind {code}", private=True))
        self.assertEqual(self.svc.gstore.load_bindings(GID), {})

    async def test_rebind_notifies_previous_member(self):
        self.bind("tg:777", MEMBER)
        self.bind("tg:555", MEMBER)
        code = gc.new_bind_code()
        other = "MemberCat002"
        self.svc.client_obj.put(GID, other, code)
        await self.say(f"/bind {code}", private=True)
        self.assertEqual(self.svc.gstore.load_bindings(GID)["tg:777"], other)
        notified = [chat for chat, text, _ in self.poller.sent if "重新绑定" in text]
        self.assertEqual(notified, [555])                                 # 只通知原成员的其他账号

    async def test_bind_refused_when_consume_not_confirmed(self):
        """P0-04：只有 Relay 核销返回 204 才落盘；404 bind_code_not_found 与网络错误一律拒绝，且不计入输错次数。"""
        for mode in ("not_found", "network"):
            with self.subTest(mode=mode):
                code = gc.new_bind_code()
                self.svc.client_obj.put(GID, MEMBER, code)
                self.svc.client_obj.fail_delete = mode
                text = await self.say(f"/bind {code}", private=True)
                self.assertIn("绑定未完成", text)
                self.assertNotIn("已绑定", text)
                self.assertEqual(self.svc.gstore.load_bindings(GID), {})
                self.assertEqual(self.svc.client_obj.deleted, [])
                self.assertEqual(getattr(self.mgr, "_bind_fails", {}).get("tg:777", []), [])
        self.svc.client_obj.fail_delete = None

    async def test_bind_concurrent_same_code_binds_once(self):
        """P0-04：两个外部账号并发使用同一个一次性码，只有一个能绑定成功。"""
        code = gc.new_bind_code()
        self.svc.client_obj.put(GID, MEMBER, code)
        self.poller.sent.clear()
        await asyncio.gather(
            self.mgr._on_tg(self.poller, tg_msg(f"/bind {code}", private=True, uid=777)),
            self.mgr._on_tg(self.poller, tg_msg(f"/bind {code}", private=True, uid=888)),
        )
        bindings = self.svc.gstore.load_bindings(GID)
        self.assertEqual(len(bindings), 1)
        self.assertEqual(list(bindings.values()), [MEMBER])
        self.assertEqual(self.svc.client_obj.deleted, [MEMBER])           # Relay 只核销一次
        self.assertEqual(sum("已绑定" in text for _, text, _ in self.poller.sent), 1)

    # ── /save ──

    def activate(self, *mids):
        """把成员登记为 Relay 上的 active 成员（P0-03：/save 与私聊查询都要复核）。"""
        self.svc.manage.members = [{"member_id": m, "status": "active"} for m in mids]
        self.mgr.forget_active()

    async def test_save_sends_encrypted_command_to_bound_member(self):
        self.bind("tg:777", MEMBER)
        self.activate(MEMBER)
        text = await self.say("/save 3")
        self.assertIn("已加入秒存队列", text)
        [(mid, cmd)] = self.svc.client_obj.commands
        self.assertEqual((mid, cmd["cmd"], cmd["post_id"], cmd["seq"], cmd["ts"]),
                         (MEMBER, "save_post", PID, 3, NOW))

    async def test_save_reply_codes_and_unbound(self):
        self.assertIn("还没有绑定", await self.say("/save 3"))
        self.bind("tg:777", MEMBER)
        self.activate(MEMBER)
        self.svc.client_obj.reply_code = "disabled"
        self.assertIn("关闭了远程秒存", await self.say("/save 3"))
        self.assertIn("没有这个资源", await self.say("/save 99"))

    async def test_owner_save_runs_locally_and_respects_switch(self):
        self.bind("tg:1", OWNER)
        self.rec["remote_save_enabled"] = False
        self.assertIn("关闭了远程秒存", await self.say("/save 3", uid=1))
        self.assertEqual(self.svc.ledger.calls, [])
        self.rec["remote_save_enabled"] = True
        text = await self.say("/save 3", uid=1)                          # 群公屏：只给标准化结果
        self.assertIn("已加入秒存队列", text)
        self.assertNotIn("本机已入队", text)
        self.assertEqual(self.svc.client_obj.commands, [])                # 不经 Relay
        self.assertIn("本机已入队", await self.say("/save 3", uid=1, private=True))   # 私聊保留详情

    # ── P0-03 查询鉴权 ──

    async def test_save_requires_active_membership_before_lookup(self):
        self.bind("tg:777", MEMBER)                                       # 已绑定但不再 active
        for ref in ("3", "99"):
            text = await self.say(f"/save {ref}")
            self.assertIn("不是该群的有效成员", text)
            self.assertNotIn("没有这个资源", text)                         # 不泄露资源是否存在
        self.assertEqual(self.svc.client_obj.commands, [])

    async def test_group_save_hides_remote_details(self):
        self.bind("tg:777", MEMBER)
        self.activate(MEMBER)
        text = await self.say("/save 3")
        self.assertIn("已加入秒存队列", text)
        self.assertNotIn("远端消息", text)                                # 回执 message 不上公屏
        self.assertIn("远端消息", await self.say("/save 3", private=True))

    async def test_private_queries_require_bound_active_member(self):
        for cmd in ("/latest", "/search 巨人", "/info 3"):
            with self.subTest(cmd=cmd, case="unbound"):
                text = await self.say(cmd, private=True)
                self.assertIn("还没有绑定", text)
                self.assertNotIn("进击的巨人", text)
        self.bind("tg:777", MEMBER)                                       # 已绑定但非 active
        for cmd in ("/latest", "/search 巨人"):
            with self.subTest(cmd=cmd, case="inactive"):
                self.assertNotIn("进击的巨人", await self.say(cmd, private=True))
        self.activate(MEMBER)
        self.assertIn("进击的巨人", await self.say("/latest", private=True))

    async def test_private_query_fails_closed_when_member_list_unavailable(self):
        self.bind("tg:777", MEMBER)

        async def boom(gid):
            raise UserError("Relay 不可用", 502)
        self.svc.manage.list_members = boom
        self.mgr.forget_active()
        self.assertNotIn("进击的巨人", await self.say("/latest", private=True))

    async def test_revocation_denies_immediately_without_manual_forget(self):
        """P0-03：成员查询过一次（缓存已热）后在 Relay 被踢，撤权事件丢失、也不手工 forget_active()，
        私聊 /latest、/search、/info 与 /save 必须立即拒绝，且不向 Relay 下发任何秒存指令。"""
        self.bind("tg:777", MEMBER)
        self.activate(MEMBER)
        self.assertIn("进击的巨人", await self.say("/latest", private=True))     # 预热 active 缓存
        self.assertIn("已加入秒存队列", await self.say("/save 3", private=True))
        self.svc.client_obj.commands.clear()
        # Relay 端撤权：只改真实成员状态，不调用 forget_active()，也不投递 member_kicked 事件
        self.svc.manage.members = [{"member_id": MEMBER, "status": "kicked"}]
        for cmd in ("/latest", "/search 巨人", "/info 3"):
            with self.subTest(cmd=cmd):
                text = await self.say(cmd, private=True)
                self.assertNotIn("进击的巨人", text)
                self.assertIn("还没有绑定", text)
        for private in (True, False):
            with self.subTest(save_private=private):
                text = await self.say("/save 3", private=private)
                self.assertNotIn("已加入秒存队列", text)
                if private:
                    self.assertIn("还没有绑定", text)
                else:
                    self.assertIn("不是该群的有效成员", text)
        self.assertEqual(self.svc.client_obj.commands, [])

    async def test_owner_identity_rechecked_live_when_fresh(self):
        """P0-03 ⑤：本机群主身份在 fresh=True（私聊查询 / 秒存）时同样实时向 Relay 复核。
        另一设备已解散群 / 转让后移除旧群主、本机 WS 尚未收到撤权事件（本地记录仍 active），
        私聊 /latest、/search、/info 与 /save 必须拒绝且不进入本机秒存分支；撤权类结果触发本地失效，
        网络失败只拒绝（fail closed）不误判失效。"""
        client = self.svc.client_obj
        self.bind("tg:777", OWNER)
        # 正常路径：Relay 实时确认仍为 active → 放行，且确实走了实时复核
        self.assertIn("进击的巨人", await self.say("/latest", private=True))
        self.assertGreaterEqual(client.me_calls, 1)
        self.assertIn("已加入秒存队列", await self.say("/save 3", private=True))
        self.assertEqual(len(self.svc.ledger.calls), 1)
        # 非敏感路径（fresh=False）本机身份仍直接放行，不额外请求 Relay
        before = client.me_calls
        self.assertTrue(await self.mgr._member_active(GID, OWNER))
        self.assertEqual(client.me_calls, before)

        cases = (
            ("remote_dissolved", {"me_status": "dissolved"}, "dissolved"),
            ("remote_kicked", {"me_status": "kicked"}, "kicked"),
            ("forbidden_403", {"me_error": "forbidden"}, "kicked"),
            ("gone_410", {"me_error": "gone"}, "dissolved"),
            ("network", {"me_error": "network"}, None),
        )
        for name, setup, expect_status in cases:
            with self.subTest(case=name):
                # 每个场景前恢复"本机 WS 尚未收到撤权事件"的本地状态
                self.rec["status"] = "active"
                self.svc.deactivated.clear()
                self.svc.ledger.calls.clear()
                client.me_status, client.me_error = "active", None
                for attr, value in setup.items():
                    setattr(client, attr, value)
                calls_before = client.me_calls
                self.assertFalse(await self.mgr._member_active(GID, OWNER, fresh=True))
                self.assertGreater(client.me_calls, calls_before)     # 本机身份也实时请求了 Relay
                if expect_status is None:
                    self.assertEqual(self.svc.deactivated, [])        # 网络失败不误判撤权
                    self.assertEqual(self.rec["status"], "active")
                else:
                    self.assertIn((GID, expect_status), self.svc.deactivated)
                for cmd in ("/latest", "/search 巨人", "/info 3"):
                    self.rec["status"] = "active"                     # 即使本地仍 active 也必须拒绝
                    text = await self.say(cmd, private=True)
                    self.assertNotIn("进击的巨人", text, f"{name}: {cmd} 泄露了资源")
                for private in (True, False):
                    self.rec["status"] = "active"
                    text = await self.say("/save 3", private=private)
                    self.assertNotIn("已加入秒存队列", text)
                self.assertEqual(self.svc.ledger.calls, [])              # 绝不进入本机秒存分支
                self.assertEqual(client.commands, [])
        client.me_status, client.me_error = "active", None
        self.rec["status"] = "active"

    def _cq(self, data):
        return {"update_id": 2, "callback_query": {
            "id": "cb1", "from": {"id": 777}, "data": data,
            "message": {"date": NOW - 10 * 86400, "chat": {"id": int(CHAT), "type": "supergroup"}}}}

    async def test_save_button_callback(self):
        self.bind("tg:777", MEMBER)
        self.activate(MEMBER)
        data = self.mgr._cb("s", GID, PID)
        self.assertLessEqual(len(data.encode()), 64)              # Telegram callback_data 上限
        # 2.15：有效期按签发时间计，原消息 message.date 很旧也不影响
        await self.mgr._on_tg(self.poller, self._cq(data))
        self.assertIn("已加入秒存队列", self.poller.answers[-1])

    async def test_callback_rejects_legacy_forged_and_expired_buttons(self):
        self.bind("tg:777", MEMBER)
        self.activate(MEMBER)
        good = self.mgr._cb("s", GID, PID)
        forged = good[:-1] + ("A" if good[-1] != "A" else "B")
        tampered = good.replace(f"|{PID}|", "|PostOther001|")
        real_clock = self.svc.clock
        self.svc.clock = lambda: NOW - 86400 - 60                   # 25 小时前签发
        expired = self.mgr._cb("s", GID, PID)
        self.svc.clock = real_clock
        for data, why in ((f"s|{GID}|{PID}", "失效"), (forged, "校验失败"),
                          (tampered, "校验失败"), (expired, "过期")):
            with self.subTest(data=data):
                self.svc.client_obj.commands.clear()
                await self.mgr._on_tg(self.poller, self._cq(data))
                self.assertIn(why, self.poller.answers[-1])
                self.assertEqual(self.svc.client_obj.commands, [])  # 拒绝时不执行任何远程秒存

    # ── 审批 / 私聊专属 ──

    async def test_review_is_owner_only_and_idempotent(self):
        self.svc.manage.members = [{"member_id": MEMBER, "status": "pending"}]
        self.bind("tg:777", MEMBER)
        self.assertIn("只有群主", await self.say(f"/approve {MEMBER}", private=True))
        self.bind("tg:1", OWNER)
        self.assertIn("请私聊", await self.say(f"/approve {MEMBER}", uid=1))
        self.assertIn("已同意", await self.say(f"/approve {MEMBER}", uid=1, private=True))
        self.assertEqual(self.svc.manage.approved, [MEMBER])
        self.svc.manage.members = [{"member_id": MEMBER, "status": "active"}]
        self.assertIn("已处理", await self.say(f"/reject {MEMBER}", uid=1, private=True))
        self.assertEqual(self.svc.manage.rejected, [])

    async def test_group_commands(self):
        self.assertIn("进击的巨人", await self.say("/latest"))
        self.assertIn("#3", await self.say("@DcBot 搜 巨人"))
        self.assertIn("没有找到", await self.say("/search 不存在的词"))
        self.poller.sent.clear()
        await self.mgr._on_tg(self.poller, tg_msg("/latest@OtherBot"))
        self.assertEqual(self.poller.sent, [])                              # 发给别的 Bot

    # ── 播报 / 角色 / 配置 ──

    async def test_announce_dedups_by_event_id_without_key(self):
        ev = {"event_id": 43, "event_type": "post_created", "ref_id": PID, "created_at": NOW}
        self.mgr.on_event(GID, ev)
        self.mgr.on_event(GID, dict(ev))
        self.mgr.on_event(GID, {**ev, "event_id": 40})
        await self.drain()
        self.assertEqual(len(self.poller.sent), 1)
        chat, text, buttons = self.poller.sent[0]
        self.assertEqual(chat, CHAT)
        self.assertIn("进击的巨人", text)
        self.assertIn(f"/g/{GID}?p={PID}", text)
        self.assertNotIn("#k=", text)
        self.assertEqual(buttons[0][0]["text"], SAVE_BUTTON)
        data = buttons[0][0]["callback_data"]
        self.assertLessEqual(len(data.encode()), 64)              # 2.15：签名后的 callback_data 仍在 TG 上限内
        self.assertEqual(self.mgr._cb_parse(data), (("s", GID, PID), ""))
        self.assertEqual(self.rec["last_notified_event_id"], 43)

    async def test_role_change_stops_and_restarts_bot(self):
        self.rec["role"] = "member"
        self.mgr.on_role(GID, "owner", "member")
        await self.drain()
        self.assertIn(self.key, self.net.released)
        self.assertNotIn(GID, self.mgr._uses)
        self.rec.update(role="owner", last_notified_event_id=0)
        self.svc.cache(GID)["info"]["last_event_id"] = 50
        self.mgr.on_role(GID, "member", "owner")
        await self.drain()
        self.assertEqual(self.rec["last_notified_event_id"], 50)          # 不刷历史
        self.assertIn(GID, self.mgr._uses)

    async def test_configure_one_tg_group_per_dc_group_and_hides_token(self):
        rec2 = self.svc.add_group(GID2, bot=False)
        rec2["last_notified_event_id"] = 0
        with self.assertRaises(UserError) as cm:
            await self.mgr.configure(GID2, {"telegram": {"enabled": True, "token": TOKEN, "chat_id": CHAT}})
        self.assertEqual(cm.exception.status, 409)
        out = await self.mgr.configure(GID2, {"telegram": {"enabled": True, "token": TOKEN, "chat_id": "-100999"}})
        self.assertTrue(out["telegram"]["token_set"])
        self.assertNotIn("token", out["telegram"])
        self.assertNotIn(TOKEN, json.dumps(out))
        self.assertEqual(rec2["last_notified_event_id"], 42)
        await self.mgr.configure(GID2, {"telegram": {"token": ""}})       # 空串 = 不修改
        self.assertEqual(rec2["bot_config"]["telegram"]["token"], TOKEN)
        with self.assertRaises(UserError):
            await self.mgr.configure(GID2, {"telegram": {"enabled": True, "token": "bad", "chat_id": "-1"}})

    async def test_webhook_path_secret_masked_restored_and_not_reused_across_origin(self):
        """2.17：Webhook 路径型密钥在 public_config() 中脱敏；原样回传脱敏地址不破坏原配置；换源绝不沿用旧地址。"""
        rec2 = self.svc.add_group(GID2, bot=False)
        rec2["last_notified_event_id"] = 0
        path_key = "super" + "secret"
        hook_url = "https://example.org/hooks/" + path_key
        masked = "https://example.org/***"
        qkey = "tok" + "en"
        out = await self.mgr.configure(GID2, {"webhook": {"enabled": True, "url": hook_url}})
        self.assertEqual(out["webhook"]["url"], masked)
        self.assertNotIn(path_key, json.dumps(out))
        self.assertNotIn(path_key, json.dumps(self.mgr.public_config(GID2)))
        # 前端把脱敏地址原样提交回来 = 没改：恢复真实地址，绝不把 /*** 写进配置
        await self.mgr.configure(GID2, {"webhook": {"enabled": True, "url": out["webhook"]["url"]}})
        self.assertEqual(rec2["bot_config"]["webhook"]["url"], hook_url)
        for moved in ("https://evil.example/***", "https://example.org:8443/***", "http://127.0.0.1/***",
                      masked + "?" + qkey + "=x"):
            with self.assertRaises(UserError):
                await self.mgr.configure(GID2, {"webhook": {"enabled": True, "url": moved}})
            self.assertEqual(rec2["bot_config"]["webhook"]["url"], hook_url)
        new = "https://other.example/hooks/abc"
        await self.mgr.configure(GID2, {"webhook": {"enabled": True, "url": new}})
        self.assertEqual(rec2["bot_config"]["webhook"]["url"], new)
        # 其他端点（TG API / OneBot）不做路径脱敏；query 值与 userinfo 仍脱敏
        src = "https://" + "u" + ":" + "p" + "@" + "example.org/hooks/s?" + qkey + "=abc"
        self.assertEqual(BotManager._mask_url(src, mask_path=True), masked + "?" + qkey + "=***")
        self.assertEqual(BotManager._mask_url("https://example.org/", mask_path=True), "https://example.org/")
        self.assertEqual(BotManager._mask_url("https://tg.example/proxy"), "https://tg.example/proxy")

        # 个人通知（FollowNotifier）复用同一套脱敏 / 恢复 / 换源拒绝规则
        from rapid_group_notify import FollowNotifier
        notifier = FollowNotifier(self.svc, net=self.net)
        pub = notifier.configure({"webhook": {"enabled": True, "url": hook_url}})
        self.assertEqual(pub["webhook"]["url"], masked)
        self.assertNotIn(path_key, json.dumps(notifier.public_config()))
        notifier.configure({"webhook": {"enabled": True, "url": pub["webhook"]["url"]}})
        self.assertEqual(self.svc.gstore.load_config()["notify"]["webhook"]["url"], hook_url)
        with self.assertRaises(UserError):
            notifier.configure({"webhook": {"enabled": True, "url": "https://evil.example/***"}})
        self.assertEqual(self.svc.gstore.load_config()["notify"]["webhook"]["url"], hook_url)

    async def test_close_shuts_down_net(self):
        await self.mgr.close()
        self.assertTrue(self.net.closed)
        self.mgr.on_event(GID, {"event_id": 99, "event_type": "post_created", "ref_id": PID})
        self.assertEqual(self.mgr._tasks, set())


class ParseTests(unittest.TestCase):
    def test_parse_command(self):
        self.assertEqual(parse_command("/save@DcBot 3", "DcBot"), ("save", "3"))
        self.assertEqual(parse_command("/save@Other 3", "DcBot"), ("", ""))
        self.assertEqual(parse_command("@DcBot 搜 进击", "DcBot"), ("search", "进击"))
        self.assertEqual(parse_command("hello", "DcBot"), ("", ""))

    def test_qq_text(self):
        raw = BotManager._qq_text({"raw_message": "[CQ:at,qq=10001] /save 3[CQ:image,file=x]"}, 10001)
        self.assertEqual(parse_command(raw, "", "@bot"), ("save", "3"))
        seg = BotManager._qq_text({"message": [{"type": "at", "data": {"qq": "10001"}},
                                               {"type": "text", "data": {"text": "搜 巨人"}}]}, 10001)
        self.assertEqual(parse_command(seg, "", "@bot"), ("search", "巨人"))


class NetTests(unittest.IsolatedAsyncioTestCase):
    async def test_poll_drops_stale_and_backlog_callbacks_then_halts_on_409(self):
        net = BotNet(LOG, clock=lambda: NOW)
        handled, saved, alerts, calls = [], [], [], []

        async def handler(_p, update):
            handled.append(update["update_id"])
        poller = TelegramPoller(net, TOKEN, "", handler=handler, offset_load=lambda: 0,
                                offset_save=saved.append, on_alert=alerts.append)
        msg = lambda uid, date: {"update_id": uid, "message": {"date": date, "text": "/latest"}}  # noqa: E731
        cb = lambda uid: {"update_id": uid, "callback_query": {"id": "c", "data": "x"}}         # noqa: E731
        responses = [{"id": 1, "username": "DcBot"},
                     [msg(10, NOW - 121), msg(11, NOW - 5), cb(12)],
                     [cb(13)],
                     BotApiError(409, "Conflict")]

        async def fake_call(method, payload=None, timeout=15):
            calls.append((method, payload))
            r = responses.pop(0)
            if isinstance(r, Exception):
                raise r
            return r
        poller.call = fake_call
        await poller._poll()
        await asyncio.gather(*list(poller._handlers))
        self.assertEqual(handled, [11, 13])
        self.assertEqual(saved, [13, 14])
        self.assertEqual([c[1]["timeout"] for c in calls[1:]], [0, 25, 25])
        self.assertEqual(calls[3][1]["offset"], 14)
        self.assertTrue(poller.stopped)
        self.assertIn("409", alerts[0])
        self.assertNotIn(TOKEN, repr(poller))
        await net.close()

    async def test_onebot_drops_stale_and_resolves_echo(self):
        net = BotNet(LOG, clock=lambda: NOW)
        seen = []

        async def handler(_link, data):
            seen.append(data["message_id"])
        link = OneBotLink(net, ws_url="ws://127.0.0.1:3001", handler=handler)
        base = {"post_type": "message", "self_id": 10001, "message_type": "group"}
        link._on_text(json.dumps({**base, "time": NOW - 200, "message_id": 1}))
        link._on_text(json.dumps({**base, "time": NOW - 1, "message_id": 2}))
        fut = asyncio.get_running_loop().create_future()
        link._pending["dc115-1"] = fut
        link._on_text(json.dumps({"echo": "dc115-1", "status": "ok", "retcode": 0, "data": {"message_id": 5}}))
        await asyncio.gather(*list(link._handlers))
        self.assertEqual(seen, [2])
        self.assertEqual(link.self_id, 10001)
        self.assertEqual(OneBotLink._result(fut.result()), {"message_id": 5})
        with self.assertRaises(BotApiError):
            OneBotLink._result({"status": "failed", "retcode": 100, "wording": "no"})
        await net.close()

    @staticmethod
    def _fresh_msg(uid):
        return {"update_id": uid, "message": {"date": NOW - 1, "text": "/latest"}}

    async def test_poll_limits_batch_to_queue_capacity_and_loses_nothing(self):
        """2.15：单批超过 MAX_QUEUED 时按剩余队列容量动态设 limit 分批拉全，每条指令都执行、offset 逐批推进。"""
        net = BotNet(LOG, clock=lambda: NOW)
        handled, saved, alerts, calls = [], [], [], []

        async def handler(_p, update):
            handled.append(update["update_id"])
        poller = TelegramPoller(net, TOKEN, "", handler=handler, offset_load=lambda: 0,
                                offset_save=saved.append, on_alert=alerts.append)
        poller.MAX_QUEUED = 3
        release = asyncio.Event()
        blocker = asyncio.get_running_loop().create_task(release.wait())   # 先占住 1 个名额
        poller._handlers.add(blocker)
        blocker.add_done_callback(poller._handlers.discard)
        m = self._fresh_msg
        responses = [{"id": 1, "username": "DcBot"},
                     [m(1), m(2)], [m(3), m(4), m(5)], [m(6)], BotApiError(409, "Conflict")]

        async def fake_call(method, payload=None, timeout=15):
            calls.append((method, dict(payload or {})))
            if method == "getUpdates":
                release.set()
            r = responses.pop(0)
            if isinstance(r, Exception):
                raise r
            return r
        poller.call = fake_call
        await poller._poll()
        gets = [p for meth, p in calls if meth == "getUpdates"]
        self.assertEqual([p["limit"] for p in gets], [2, 3, 3, 3])        # 绝不拉回放不进队列的 update
        self.assertEqual([p["timeout"] for p in gets], [0, 0, 0, 25])     # 满批不结束 draining
        self.assertEqual([p.get("offset") for p in gets], [None, 3, 6, 7])
        self.assertEqual(sorted(handled), [1, 2, 3, 4, 5, 6])              # 6 条 > MAX_QUEUED，一条不丢
        self.assertEqual(saved, [3, 6, 7])
        self.assertTrue(poller.stopped)
        await net.close()

    async def test_poll_never_acks_past_unfinished_update(self):
        """2.15：未完成的任务先取消，tg_offset 只推进到批首起连续已完成的前缀；重拉后被取消的指令只成功执行一次。"""
        net = BotNet(LOG, clock=lambda: NOW)
        done, saved, calls = [], [], []
        hang = {2: True}

        async def handler(_p, update):
            uid = update["update_id"]
            if hang.pop(uid, False):
                await asyncio.Event().wait()           # 第一次处理 #2 卡住，直到被取消
            done.append(uid)
        poller = TelegramPoller(net, TOKEN, "", handler=handler, offset_load=lambda: 0,
                                offset_save=saved.append, on_alert=lambda _m: None)
        poller._settle_timeout = lambda _n: 0.05
        m = self._fresh_msg
        responses = [{"id": 1, "username": "DcBot"},
                     [m(1), m(2), m(3)], [m(2), m(3)], BotApiError(409, "Conflict")]

        async def fake_call(method, payload=None, timeout=15):
            calls.append((method, dict(payload or {})))
            r = responses.pop(0)
            if isinstance(r, Exception):
                raise r
            return r
        poller.call = fake_call
        await poller._poll()
        gets = [p for meth, p in calls if meth == "getUpdates"]
        self.assertEqual(saved, [2, 4])                                    # 未越过卡住的 #2 确认
        self.assertEqual([p.get("offset") for p in gets], [None, 2, 4])
        self.assertEqual([p["timeout"] for p in gets], [0, 0, 25])         # 未全部完成时仍处于 draining
        self.assertEqual(done.count(2), 1)                                 # 被取消的那次没有生效
        self.assertEqual(sorted(set(done)), [1, 2, 3])
        self.assertEqual(poller._handlers, set())
        await net.close()

    async def test_dispatch_returns_false_on_timeout_and_uncaught_exception(self):
        """2.15 ⑮：run() 只有处理函数正常完成才返回 True；内层 TimeoutError、外层 HANDLER_TIMEOUT、
        未捕获 Exception 一律返回 False，_completed() 亦为 False。"""
        net = BotNet(LOG, clock=lambda: NOW)
        poller = TelegramPoller(net, TOKEN, "", handler=None, offset_load=lambda: 0,
                                offset_save=lambda _o: None, on_alert=lambda _m: None)
        poller.HANDLER_TIMEOUT = 0.2

        async def ok():
            return None

        async def inner_timeout():
            raise asyncio.TimeoutError()

        async def boom():
            raise RuntimeError("boom")

        async def hang():
            await asyncio.Event().wait()
        cases = [("ok", ok, True), ("inner_timeout", inner_timeout, False),
                 ("exception", boom, False), ("outer_timeout", hang, False)]
        for name, factory, expected in cases:
            with self.subTest(case=name):
                task = poller._dispatch(factory())
                self.assertIs(await task, expected)
                self.assertIs(poller._completed(task), expected)
        self.assertEqual(poller._handlers, set())
        await net.close()

    async def test_poll_handler_timeout_is_not_acked_and_retried(self):
        """2.15 ⑮：外层 HANDLER_TIMEOUT 放弃（#2）、处理函数内层 TimeoutError（#4）、未捕获 Exception（#5）
        都不算完成：不加入 _done_ids、不推进 tg_offset，重拉后重新执行；位于缺口之后明确成功的 #3 / #6
        记入 _done_ids，重拉时跳过、绝不重复执行。"""
        net = BotNet(LOG, clock=lambda: NOW)
        done, invoked, saved, calls, snaps = [], [], [], [], []
        hang = {2: True}
        fail = {4: asyncio.TimeoutError, 5: RuntimeError}

        async def handler(_p, update):
            uid = update["update_id"]
            invoked.append(uid)
            exc = fail.pop(uid, None)
            if exc is not None:
                raise exc()                             # 第一次：#4 内层超时（远未到外层期限）、#5 普通异常
            if hang.pop(uid, False):
                await asyncio.Event().wait()            # 第一次处理 #2 卡住，直到外层 HANDLER_TIMEOUT 放弃
            done.append(uid)
        poller = TelegramPoller(net, TOKEN, "", handler=handler, offset_load=lambda: 0,
                                offset_save=saved.append, on_alert=lambda _m: None)
        poller.HANDLER_TIMEOUT = 0.2
        poller._settle_timeout = lambda _n: 3.0         # 远大于 HANDLER_TIMEOUT：#2 由外层超时结束，而非被 _settle 取消
        poller._sem = asyncio.Semaphore(8)
        poller.MAX_QUEUED = 16
        m = self._fresh_msg
        responses = [{"id": 1, "username": "DcBot"},
                     [m(1), m(2), m(3), m(4), m(5), m(6)], [m(2), m(3), m(4), m(5), m(6)],
                     BotApiError(409, "Conflict")]

        async def fake_call(method, payload=None, timeout=15):
            calls.append((method, dict(payload or {})))
            if method == "getUpdates":
                snaps.append(set(poller._done_ids))
            r = responses.pop(0)
            if isinstance(r, Exception):
                raise r
            return r
        poller.call = fake_call
        await poller._poll()
        gets = [p for meth, p in calls if meth == "getUpdates"]
        self.assertEqual(saved, [2, 7])                                    # 第一轮只确认到 #1，绝不越过 #2
        self.assertEqual([p.get("offset") for p in gets], [None, 2, 7])
        self.assertEqual([p["timeout"] for p in gets], [0, 0, 25])
        self.assertEqual(snaps, [set(), {3, 6}, set()])                    # 超时 / 异常的 #4 #5 不入 _done_ids
        for uid in (2, 4, 5):
            self.assertEqual(invoked.count(uid), 2)                        # 未完成：下轮重新执行
        for uid in (1, 3, 6):
            self.assertEqual(invoked.count(uid), 1)                        # 已成功：绝不重放
        self.assertEqual(sorted(done), [1, 2, 3, 4, 5, 6])
        self.assertEqual(poller._handlers, set())
        await net.close()

    async def test_poll_completed_but_unacked_update_is_not_replayed(self):
        """2.15 ⑦：批首 #1 未完成被取消时，后面已处理完的 #2/#3 暂不确认；重拉时跳过、绝不重复执行，确认后清出记录。"""
        net = BotNet(LOG, clock=lambda: NOW)
        done, saved, calls, snaps = [], [], [], []
        hang = {1: True}

        async def handler(_p, update):
            uid = update["update_id"]
            if hang.pop(uid, False):
                await asyncio.Event().wait()            # 第一次处理 #1 卡住，直到被 _settle 取消
            done.append(uid)
        poller = TelegramPoller(net, TOKEN, "", handler=handler, offset_load=lambda: 0,
                                offset_save=saved.append, on_alert=lambda _m: None)
        poller._settle_timeout = lambda _n: 0.05
        poller._sem = asyncio.Semaphore(8)
        m = self._fresh_msg
        responses = [{"id": 1, "username": "DcBot"},
                     [m(1), m(2), m(3)], [m(1), m(2), m(3)], BotApiError(409, "Conflict")]

        async def fake_call(method, payload=None, timeout=15):
            calls.append((method, dict(payload or {})))
            if method == "getUpdates":
                snaps.append(set(poller._done_ids))
            r = responses.pop(0)
            if isinstance(r, Exception):
                raise r
            return r
        poller.call = fake_call
        await poller._poll()
        gets = [p for meth, p in calls if meth == "getUpdates"]
        self.assertEqual(saved, [4])                                       # 批首未完成：首轮一条都不确认
        self.assertEqual([p.get("offset") for p in gets], [None, None, 4])
        self.assertEqual(snaps, [set(), {2, 3}, set()])                    # 已完成未确认的记下，确认后清掉
        self.assertEqual(done, [2, 3, 1])                                  # #2/#3 各只执行一次，#1 重拉后执行一次
        self.assertEqual(poller._handlers, set())
        await net.close()


if __name__ == "__main__":
    unittest.main()
