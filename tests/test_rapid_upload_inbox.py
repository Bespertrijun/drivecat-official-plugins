"""个人外部渠道接收（rapid_inbox）与仪表盘一键接收（/receive/quick）单元测试及端到端测试。"""

import asyncio
import logging
import tempfile
import unittest
from pathlib import Path
from typing import Any, Dict, List

import httpx

from rapid_upload_fakes import Cloud, FakeContext, FakeDrive115, FakeRelay, Harness, load_plugin_module, wait_for

import rapid_inbox as ri  # noqa: E402
from rapid_common import UserError  # noqa: E402
from rapid_group_bot_net import BotApiError, BotNet  # noqa: E402

SAMPLE_KEY = "AAAAAAAAAAAAAAAAAAAAAA"  # 16 字节零值的无填充 Base64URL
SAMPLE_LINK = f"https://relay.example.com/s/AbCdEf123456#k={SAMPLE_KEY}"
SAMPLE_COMPACT = f"dc115://AbCdEf123456#{SAMPLE_KEY}"
SAMPLE_LEGACY = "115://Movie.mkv|1048576|" + ("a" * 40)
TG_TOKEN = "123456:" + "B" * 30
LOG = logging.getLogger("test.rapid.inbox")


class ExtractSharePayloadTests(unittest.TestCase):
    def test_extracts_web_link_and_labeled_password(self):
        msg = f"朋友分享的资源：\n{SAMPLE_LINK}，提取码：XyZ9\n欢迎保存"
        got = ri.extract_share_payload(msg)
        self.assertEqual(got, (SAMPLE_LINK, "XyZ9"))

    def test_extracts_compact_link_with_second_line_password(self):
        got = ri.extract_share_payload(f"{SAMPLE_COMPACT}\nabc123")
        self.assertEqual(got, (SAMPLE_COMPACT, "abc123"))

    def test_explicit_password_overrides_text(self):
        got = ri.extract_share_payload(f"{SAMPLE_LINK} 提取码: oldpwd", explicit_password="newpwd")
        self.assertEqual(got, (SAMPLE_LINK, "newpwd"))

    def test_extracts_legacy_115_lines_from_chat_text(self):
        line2 = "115://Sub/Ep2.mkv|2048|" + ("b" * 40) + "|" + ("c" * 40)
        msg = f"以下是旧分享码：\n{SAMPLE_LEGACY}\n随便一行文字\n{line2}"
        got = ri.extract_share_payload(msg)
        self.assertEqual(got, (f"{SAMPLE_LEGACY}\n{line2}", ""))

    def test_non_share_text_returns_none(self):
        self.assertIsNone(ri.extract_share_payload("你好，今天天气不错 https://example.com/hello"))
        self.assertIsNone(ri.extract_share_payload(""))

    def test_parse_allowed_users(self):
        self.assertEqual(ri.parse_allowed_users("111, 222\n111 333"), [111, 222, 333])
        self.assertEqual(ri.parse_allowed_users([10, "20", 10]), [10, 20])
        for bad in ("abc", [-1], [True], "0"):
            with self.assertRaises(UserError):
                ri.parse_allowed_users(bad)


class SharedBotNetTests(unittest.IsolatedAsyncioTestCase):
    async def test_tg_subscribe_shares_one_poller_and_fans_out_updates(self):
        net = BotNet(LOG)
        self.addAsyncCleanup(net.close)
        seen_a: List[Dict[str, Any]] = []
        seen_b: List[Dict[str, Any]] = []
        alerts_a: List[str] = []
        alerts_b: List[str] = []

        async def ha(_p, upd):
            seen_a.append(upd)

        async def hb(_p, upd):
            seen_b.append(upd)

        p1 = net.tg_subscribe("groups", TG_TOKEN, "", handler=ha,
                              offset_load=lambda: 0, offset_save=lambda _: None, on_alert=alerts_a.append)
        p2 = net.tg_subscribe("inbox", TG_TOKEN, "", handler=hb,
                              offset_load=lambda: 0, offset_save=lambda _: None, on_alert=alerts_b.append)
        self.assertIs(p1, p2)
        self.assertEqual(len(net.telegram), 1)
        # 同 Token 不同 api_base：跨订阅者判定冲突；自身是唯一订阅者时不冲突
        self.assertTrue(net.tg_conflict(TG_TOKEN, "https://proxy.example.com", ignore_owner="inbox"))
        await p1._handle_update({"update_id": 7})
        self.assertEqual(len(seen_a), 1)
        self.assertEqual(len(seen_b), 1)
        p1._halt("boom")
        self.assertEqual(alerts_a, ["boom"])
        self.assertEqual(alerts_b, ["boom"])

        # 退订一方时 poller 继续存活给另一方
        key = BotNet.tg_key(TG_TOKEN)
        await net.tg_unsubscribe("groups", key)
        self.assertIn(key, net.telegram)
        self.assertFalse(net.tg_conflict(TG_TOKEN, "https://proxy.example.com", ignore_owner="inbox"))
        # 退订最后一方后彻底释放
        await net.tg_unsubscribe("inbox", key)
        self.assertNotIn(key, net.telegram)

    async def test_conflicting_api_base_rejected(self):
        net = BotNet(LOG)
        self.addAsyncCleanup(net.close)
        net.tg_subscribe("groups", TG_TOKEN, "https://a.example.com",
                         handler=lambda _p, _u: asyncio.sleep(0),
                         offset_load=lambda: 0, offset_save=lambda _: None, on_alert=lambda _: None)
        with self.assertRaises(BotApiError):
            net.tg_subscribe("inbox", TG_TOKEN, "https://b.example.com",
                             handler=lambda _p, _u: asyncio.sleep(0),
                             offset_load=lambda: 0, offset_save=lambda _: None, on_alert=lambda _: None)


class InboxE2ETests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.h = Harness(Path(self.temp.name))
        # 重新构建带 public_router 能力的 B 端上下文
        await self.h.relay.start()
        await self.h.load("a", {1: self.h.drive_a})

        module = load_plugin_module()
        ctx_b = FakeContext("plugin-b", Path(self.temp.name), {2: self.h.drive_b},
                            capabilities={"public_router"})
        plugin_b = module.RapidUploadPlugin()
        await plugin_b.on_load(ctx_b)
        self.h.plugins["b"] = plugin_b
        self.h.contexts["b"] = ctx_b
        self.h.clients["b"] = httpx.AsyncClient(transport=httpx.ASGITransport(app=ctx_b.app), base_url="http://host")

        self.h.set_settings("a", relay_url=self.h.relay.url, receiver_interval_ms=0)
        self.h.set_settings(
            "b",
            relay_url=self.h.relay.url,
            receiver_interval_ms=0,
            default_receive_drive_id=2,
            default_receive_parent_id="0",
            default_receive_target_label="/最近接收",
        )
        self.addAsyncCleanup(self.h.close)

    async def _create_share(self, password: str = "") -> str:
        f1 = self.h.drive_a.add_file("0", "Demo.mkv", b"hello-rapid-inbox-" * 8192)
        res = await self.h.call("a", "POST", "/shares", {
            "drive_id": 1, "parent_id": "0",
            "items": [{"id": f1.id, "name": f1.name, "is_dir": False}],
            "title": "测试电影", "password": password, "ttl_seconds": 3600,
        })
        await wait_for(lambda: res["share_id"] in self.h.relay.providers)
        return res["link"]

    async def test_public_webhook_auth_throttle_and_e2e_receive(self):
        link = await self._create_share(password="sec99")
        client = self.h.clients["b"]
        public_url = "/api/plugins/plugin-b/rapid-inbox/receive"

        # 1. 默认未启用 → 403
        r = await client.post(public_url, json={"text": link})
        self.assertEqual(r.status_code, 403)

        # 2. 未生成密钥前不能启用
        r = await client.put("/api/plugins/plugin-b/rapid/inbox", json={"webhook": {"enabled": True}})
        self.assertEqual(r.status_code, 400)

        # 3. 生成密钥：本次返回明文，GET /inbox 绝不回显明文
        rot = await self.h.call("b", "POST", "/inbox/webhook-token", {})
        secret = rot["token"]
        self.assertTrue(secret.startswith("dcr_"))
        cfg = await self.h.call("b", "GET", "/inbox")
        self.assertTrue(cfg["webhook"]["token_set"])
        self.assertTrue(cfg["webhook"]["public_available"])
        self.assertNotIn(secret, str(cfg))

        # 4. 启用 Webhook 并挂模拟回调记录
        sent_webhooks: List[Dict[str, Any]] = []

        async def fake_post_webhook(url, payload, headers=None):
            sent_webhooks.append({"url": url, "payload": payload})

        self.h.plugins["b"].inbox.net.post_webhook = fake_post_webhook
        await self.h.call("b", "PUT", "/inbox", {
            "webhook": {"enabled": True, "notify_url": "http://127.0.0.1:9999/hook/secret-path"},
        })
        # 路径型密钥脱敏展示，原样回传保持不变
        cfg2 = await self.h.call("b", "GET", "/inbox")
        self.assertEqual(cfg2["webhook"]["notify_url"], "http://127.0.0.1:9999/***")
        await self.h.call("b", "PUT", "/inbox", {"webhook": {"notify_url": cfg2["webhook"]["notify_url"]}})
        self.assertEqual(self.h.plugins["b"].inbox._cfg["webhook"]["notify_url"],
                         "http://127.0.0.1:9999/hook/secret-path")

        # 5. 错误密钥 401，连续达到上限触发 429 + Retry-After
        bad = await client.post(public_url, json={"text": link}, headers={"X-Inbox-Token": "wrong"})
        self.assertEqual(bad.status_code, 401)

        # 6. 合法 Bearer Token + 文案自带提取码 → 端到端秒传成功并推送完成回调
        ok = await client.post(
            public_url,
            json={"text": f"快存这部片：{link}\n提取码：sec99"},
            headers={"Authorization": f"Bearer {secret}"},
        )
        self.assertEqual(ok.status_code, 200, ok.text)
        body = ok.json()
        self.assertTrue(body["ok"])
        task = await self.h.wait_task(body["task_id"])
        self.assertEqual(task["status"], "done")
        self.assertEqual(task["counts"]["success"], 1)
        await wait_for(lambda: len(sent_webhooks) == 1)
        self.assertEqual(sent_webhooks[0]["payload"]["event"], "rapid_receive_finished")
        self.assertEqual(sent_webhooks[0]["payload"]["counts"]["success"], 1)

        # 7. 验证失败次数锁定
        for _ in range(ri.AUTH_FAIL_LIMIT - 1):
            resp = await client.post(public_url, json={"text": link}, headers={"X-Inbox-Token": "wrong"})
            self.assertEqual(resp.status_code, 401)
        locked = await client.post(public_url, json={"text": link}, headers={"X-Inbox-Token": secret})
        self.assertEqual(locked.status_code, 429)
        self.assertIn("retry-after", {k.lower() for k in locked.headers})

    async def test_quick_receive_endpoint_and_password_prompt(self):
        link = await self._create_share(password="p1234")
        # 缺提取码返回 400 + need_password=true
        r = await self.h.clients["b"].post(
            "/api/plugins/plugin-b/rapid/receive/quick",
            json={"text": f"转发：{link}"},
        )
        self.assertEqual(r.status_code, 400)
        self.assertTrue(r.json().get("need_password"))

        # 带提取码一键秒存到默认目录
        task = await self.h.call("b", "POST", "/receive/quick", {"text": f"转发：{link}", "password": "p1234"})
        done = await self.h.wait_task(task["id"])
        self.assertEqual(done["status"], "done")
        self.assertEqual(done["counts"]["success"], 1)
        self.assertEqual(done["target"]["label"], "/最近接收")

    async def test_telegram_private_whitelist_and_completion_reply(self):
        link = await self._create_share()
        inbox = self.h.plugins["b"].inbox

        # 启用但未填白名单 → 400
        with self.assertRaises(UserError):
            await inbox.configure({"telegram": {"enabled": True, "token": TG_TOKEN, "allowed_users": []}})

        # 写入配置（用假 poller 避免真实外网轮询）
        inbox._cfg["telegram"].update({
            "enabled": True, "token": TG_TOKEN, "allowed_users": [10001], "reply_result": True,
        })
        sent: List[Dict[str, Any]] = []

        class StubPoller:
            me = {"username": "dc_test_bot"}
            handlers = {"inbox": None}
            alerts = {}

            async def send_message(self, chat_id, text, *, buttons=None, reply_to=None):
                sent.append({"chat_id": chat_id, "text": text, "reply_to": reply_to})

            async def stop(self):
                pass

        poller = StubPoller()
        inbox._tg_key = BotNet.tg_key(TG_TOKEN)
        inbox.net.telegram[inbox._tg_key] = poller

        # 非白名单用户忽略
        await inbox._on_tg(poller, {
            "update_id": 1,
            "message": {"message_id": 10, "chat": {"id": 99999, "type": "private"},
                        "from": {"id": 99999, "is_bot": False}, "text": link},
        })
        self.assertEqual(sent, [])

        # 群聊消息忽略
        await inbox._on_tg(poller, {
            "update_id": 2,
            "message": {"message_id": 11, "chat": {"id": -100123, "type": "supergroup"},
                        "from": {"id": 10001, "is_bot": False}, "text": link},
        })
        self.assertEqual(sent, [])

        # 群 Bot 私聊指令（/bind）安静忽略不抢答
        await inbox._on_tg(poller, {
            "update_id": 3,
            "message": {"message_id": 12, "chat": {"id": 10001, "type": "private"},
                        "from": {"id": 10001, "is_bot": False}, "text": "/bind ABCD2345"},
        })
        self.assertEqual(sent, [])

        # 白名单私聊转发链接 → 立即回执入队 + 完成后回执结果
        await inbox._on_tg(poller, {
            "update_id": 4,
            "message": {"message_id": 13, "chat": {"id": 10001, "type": "private"},
                        "from": {"id": 10001, "is_bot": False}, "text": f"看这个 {link}"},
        })
        self.assertEqual(len(sent), 1)
        self.assertIn("已加入秒存队列", sent[0]["text"])
        await wait_for(lambda: len(sent) == 2)
        self.assertIn("秒存完成", sent[1]["text"])
        self.assertIn("成功 1", sent[1]["text"])


if __name__ == "__main__":
    unittest.main()
