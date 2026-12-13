"""MCP 桥接插件：HTTP 层测试（DevRT 桩 + httpx ASGITransport，不依赖宿主）。

覆盖：密钥鉴权与退避、Origin 校验、MCP 协议（初始化 / 工具列表过滤 / 调用 / 批量 / 202 / 405 / 版本头）、
REST、二次确认（过期 / 绑定密钥 / description / 权限复查 / 停用作废）、改名移动预览与执行、事件长轮询、
旧宿主降级、context 吊销。
"""
import asyncio
import importlib.util
import logging
import sys
import tempfile
import types
import unittest
from pathlib import Path

import httpx

ROOT = Path(__file__).resolve().parents[1]
PLUGIN_DIR = ROOT / "plugins" / "mcp-bridge"
sys.path.insert(0, str(ROOT))
from devrt import stubs  # noqa: E402
from devrt.mock_drive import MockDrive  # noqa: E402

sys.modules.setdefault("app", types.ModuleType("app"))
sys.modules.setdefault("app.plugin", types.ModuleType("app.plugin"))
sys.modules["app.plugin.base"] = stubs
_spec = importlib.util.spec_from_file_location("mcp_bridge_plugin_test", PLUGIN_DIR / "main.py")
plugin_mod = importlib.util.module_from_spec(_spec)
sys.modules[_spec.name] = plugin_mod
_spec.loader.exec_module(plugin_mod)

import mcpbridge_keys  # noqa: E402  （main.py 已把插件目录加进 sys.path）
import mcpbridge_tools  # noqa: E402

PID = "f0b216002557b0a1"
BASE = f"/api/plugins/{PID}"
V1 = f"{BASE}/v1"
ADMIN = f"{BASE}/admin"
DRIVES = [
    {"id": 1, "name": "我的 GDrive A", "drive_type": "google", "is_active": True},
    {"id": 2, "name": "我的 GDrive B", "drive_type": "google", "is_active": True},
    {"id": 3, "name": "GDrive 团队盘", "drive_type": "google", "is_active": True},
    {"id": 4, "name": "我的 115", "drive_type": "115", "is_active": True},
]
ALL = {"read": True, "organize": True, "control": True, "delete": True}


class OldHostContext(stubs.PluginContext):
    """模拟阶段 1 之前的宿主：没有 capabilities / api_version / events，register_router 不认识 public。"""

    capabilities = None
    api_version = None
    events = None

    def register_router(self, router, prefix="", tags=None):
        return super().register_router(router, prefix, tags)


class FailingRouterContext(stubs.PluginContext):
    """register_router 失败（模拟 on_load 中途出错）。"""

    def register_router(self, router, prefix="", tags=None, public=False):
        if public:
            raise RuntimeError("route conflict")
        return super().register_router(router, prefix, tags)


class BridgeCase(unittest.IsolatedAsyncioTestCase):
    context_cls = stubs.PluginContext

    async def asyncSetUp(self):
        from fastapi import FastAPI

        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.app = FastAPI()
        self.drive = MockDrive()
        manifest = plugin_mod.McpBridgePlugin().get_meta()
        self.ctx = self.context_cls(PID, list(manifest.permissions), self.app, self.tmp.name,
                                    logging.getLogger("test.mcp-bridge"), self.drive, drives=[dict(d) for d in DRIVES])
        self.plugin = plugin_mod.McpBridgePlugin()
        self.slept = []

        async def fake_sleep(d):
            self.slept.append(d)

        self.plugin.throttle = mcpbridge_keys.AuthThrottle(sleep=fake_sleep)
        await self.plugin.on_load(self.ctx)
        self.client = httpx.AsyncClient(transport=httpx.ASGITransport(app=self.app), base_url="http://dc.test")
        self.unloaded = False

    async def asyncTearDown(self):
        await self.client.aclose()
        if not self.unloaded:
            await self.plugin.on_unload()

    async def new_key(self, tiers=None, events=True, name="test"):
        r = await self.client.post(f"{ADMIN}/keys", json={"name": name, "tiers": tiers or {"read": True},
                                                          "events": events})
        self.assertEqual(r.status_code, 200, r.text)
        body = r.json()
        return body["key"], {"Authorization": "Bearer " + body["secret"]}

    async def tool(self, headers, name, args=None, status=200):
        r = await self.client.post(f"{V1}/tools/{name}", headers=headers, json=args or {})
        self.assertEqual(r.status_code, status, r.text)
        return r.json()

    async def rpc(self, headers, method, params=None, id_=1, status=200, extra_headers=None):
        msg = {"jsonrpc": "2.0", "method": method}
        if id_ is not None:
            msg["id"] = id_
        if params is not None:
            msg["params"] = params
        r = await self.client.post(f"{V1}/mcp", headers={**headers, **(extra_headers or {})}, json=msg)
        self.assertEqual(r.status_code, status, r.text)
        return r


class AuthTests(BridgeCase):
    async def test_missing_wrong_and_disabled_keys_get_401_with_backoff(self):
        r = await self.client.get(f"{V1}/ping")
        self.assertEqual(r.status_code, 401)
        self.assertEqual(r.headers["www-authenticate"], 'Bearer realm="DriveCat MCP Bridge"')
        self.assertEqual(r.json()["error"]["code"], "unauthorized")
        r = await self.client.get(f"{V1}/ping", headers={"Authorization": "Bearer dcb_wrongwrongwrongwrong"})
        self.assertEqual(r.status_code, 401)
        r = await self.client.post(f"{V1}/mcp", headers={"Authorization": "Basic abc"}, json={})
        self.assertEqual(r.status_code, 401)
        self.assertEqual(self.slept, [0.25, 0.5, 1.0])  # 只延迟，不封禁
        key, h = await self.new_key()
        r = await self.client.get(f"{V1}/ping", headers=h)
        self.assertEqual(r.status_code, 200)  # 有效密钥不受退避影响
        body = r.json()
        self.assertEqual((body["ok"], body["api_version"], body["host_api_version"]), (True, 1, 2))
        self.assertEqual(body["missing_capabilities"], [])
        self.assertEqual(body["key"]["id"], key["id"])
        self.assertNotIn("digest", body["key"])
        await self.client.put(f"{ADMIN}/keys/{key['id']}", json={"enabled": False})
        self.assertEqual((await self.client.get(f"{V1}/ping", headers=h)).status_code, 401)
        await self.client.put(f"{ADMIN}/keys/{key['id']}", json={"enabled": True})
        self.assertEqual((await self.client.get(f"{V1}/ping", headers=h)).status_code, 200)
        await self.client.delete(f"{ADMIN}/keys/{key['id']}")
        self.assertEqual((await self.client.get(f"{V1}/ping", headers=h)).status_code, 401)

    async def test_cross_site_origin_rejected(self):
        _, h = await self.new_key()
        r = await self.client.get(f"{V1}/ping", headers={**h, "Origin": "http://evil.test"})
        self.assertEqual(r.status_code, 403)
        self.assertEqual(r.json()["error"]["code"], "forbidden_origin")
        r = await self.client.get(f"{V1}/ping", headers={**h, "Origin": "http://dc.test"})
        self.assertEqual(r.status_code, 200)

    async def test_admin_state_and_key_management(self):
        r = await self.client.get(f"{ADMIN}/state")
        state = r.json()
        self.assertEqual(state["bridge_path"], f"/api/plugins/{PID}/v1")
        self.assertTrue(state["public_routes"])
        self.assertTrue(state["events_available"])
        self.assertEqual(state["subscribed"], ["after_folder_transfer", "after_sync", "on_error", "on_startup"])
        self.assertEqual(len(state["tools"]), 17)
        self.assertEqual([t["name"] for t in state["tools"] if t["destructive"]], ["confirm_action"])
        key, _ = await self.new_key(name="x" * 40)
        self.assertEqual(key["tiers"], {"read": True, "organize": False, "control": False, "delete": False})
        r = await self.client.post(f"{ADMIN}/keys", json={"name": "x" * 41})
        self.assertEqual(r.status_code, 422)
        r = await self.client.put(f"{ADMIN}/keys/nope", json={"enabled": False})
        self.assertEqual(r.status_code, 404)
        r = await self.client.delete(f"{ADMIN}/keys/nope")
        self.assertEqual(r.status_code, 404)
        state = (await self.client.get(f"{ADMIN}/state")).json()
        self.assertEqual(len(state["keys"]), 1)


class McpProtocolTests(BridgeCase):
    async def test_initialize_negotiates_version_and_is_stateless(self):
        _, h = await self.new_key()
        r = await self.rpc(h, "initialize", {"protocolVersion": "2025-06-18", "capabilities": {},
                                             "clientInfo": {"name": "t", "version": "1"}})
        body = r.json()
        self.assertEqual(body["result"]["protocolVersion"], "2025-06-18")
        self.assertEqual(body["result"]["capabilities"], {"tools": {"listChanged": False}})
        self.assertEqual(body["result"]["serverInfo"]["name"], "drivecat-mcp-bridge")
        self.assertIn("confirm_action", body["result"]["instructions"])
        self.assertNotIn("mcp-session-id", r.headers)
        self.assertTrue(r.headers["content-type"].startswith("application/json"))
        r = await self.rpc(h, "initialize", {"protocolVersion": "1999-01-01"})
        self.assertEqual(r.json()["result"]["protocolVersion"], "2025-11-25")
        r = await self.rpc(h, "notifications/initialized", id_=None, status=202)
        self.assertEqual(r.content, b"")
        r = await self.rpc(h, "ping", extra_headers={"MCP-Protocol-Version": "2025-03-26"})
        self.assertEqual(r.json()["result"], {})
        r = await self.rpc(h, "ping", extra_headers={"MCP-Protocol-Version": "2030-01-01"}, status=400)
        self.assertEqual(r.json()["error"]["code"], "unsupported_protocol_version")

    async def test_get_delete_parse_and_method_errors(self):
        _, h = await self.new_key()
        for method in ("GET", "DELETE"):
            r = await self.client.request(method, f"{V1}/mcp", headers=h)
            self.assertEqual(r.status_code, 405)
            self.assertEqual(r.headers["allow"], "POST")
        r = await self.client.post(f"{V1}/mcp", headers={**h, "content-type": "application/json"}, content=b"{oops")
        self.assertEqual(r.status_code, 400)
        self.assertEqual(r.json()["error"]["code"], -32700)
        r = await self.rpc(h, "resources/read")
        self.assertEqual(r.json()["error"]["code"], -32601)
        r = await self.rpc(h, "prompts/list")
        self.assertEqual(r.json()["result"], {"prompts": []})
        r = await self.client.post(f"{V1}/mcp", headers=h, json={"jsonrpc": "1.0", "id": 1, "method": "ping"})
        self.assertEqual(r.json()["error"]["code"], -32600)
        r = await self.client.post(f"{V1}/mcp", headers=h, json=[])
        self.assertEqual(r.status_code, 400)

    async def test_batch_mixes_requests_and_notifications(self):
        _, h = await self.new_key()
        batch = [{"jsonrpc": "2.0", "id": 1, "method": "ping"},
                 {"jsonrpc": "2.0", "method": "notifications/cancelled", "params": {"requestId": 9}},
                 {"jsonrpc": "2.0", "id": 2, "method": "tools/list"}]
        r = await self.client.post(f"{V1}/mcp", headers=h, json=batch)
        self.assertEqual(r.status_code, 200)
        self.assertEqual([m["id"] for m in r.json()], [1, 2])
        r = await self.client.post(f"{V1}/mcp", headers=h, json=[{"jsonrpc": "2.0", "method": "notifications/x"}])
        self.assertEqual(r.status_code, 202)

    async def test_tools_list_is_filtered_by_key_tiers(self):
        _, read = await self.new_key()
        tools = (await self.rpc(read, "tools/list")).json()["result"]["tools"]
        names = [t["name"] for t in tools]
        self.assertEqual(names, ["drives_status", "list_dir", "search_files", "query_logs", "list_tasks",
                                 "list_rules", "recent_events"])
        for t in tools:
            self.assertTrue(t["annotations"]["readOnlyHint"])
            self.assertFalse(t["annotations"]["destructiveHint"])
            self.assertEqual(t["inputSchema"]["type"], "object")
            self.assertNotIn("title", t["inputSchema"])
        _, org = await self.new_key({"read": False, "organize": True})  # 没写的档沿用默认（只读开）
        names = [t["name"] for t in (await self.rpc(org, "tools/list")).json()["result"]["tools"]]
        self.assertEqual(names, ["make_dir", "rename_items", "move_items", "confirm_action"])
        _, full = await self.new_key(ALL)
        tools = (await self.rpc(full, "tools/list")).json()["result"]["tools"]
        self.assertEqual(len(tools), 17)
        self.assertEqual([t["name"] for t in tools if t["annotations"]["destructiveHint"]], ["confirm_action"])
        rest = (await self.client.get(f"{V1}/tools", headers=org)).json()["tools"]
        self.assertEqual({t["tier"] for t in rest}, {"organize", "confirm"})

    async def test_tools_call_results_and_errors(self):
        _, h = await self.new_key()
        r = await self.rpc(h, "tools/call", {"name": "list_dir", "arguments": {"drive_id": 1, "folder_id": "d1"}})
        result = r.json()["result"]
        self.assertFalse(result["isError"])
        self.assertIn("灼眼的夏娜", result["content"][0]["text"])
        self.assertIn('"folder_path":"/动漫"', result["content"][0]["text"])
        r = await self.rpc(h, "tools/call", {"name": "nope", "arguments": {}})
        self.assertEqual(r.json()["error"]["code"], -32602)
        r = await self.rpc(h, "tools/call", {"name": "list_dir", "arguments": {"drive_id": 1, "bogus": 1}})
        self.assertEqual(r.json()["error"]["code"], -32602)
        r = await self.rpc(h, "tools/call", {"name": "list_dir", "arguments": {"drive_id": "x"}})
        self.assertEqual(r.json()["error"]["code"], -32602)
        r = await self.rpc(h, "tools/call", {"name": "delete_items", "arguments": {}})
        self.assertTrue(r.json()["result"]["isError"])  # 没有权限 → 工具错误而不是协议错误
        self.assertIn("权限", r.json()["result"]["content"][0]["text"])
        r = await self.rpc(h, "tools/call", {"name": "list_dir", "arguments": {"drive_id": 99}})
        self.assertTrue(r.json()["result"]["isError"])
        self.assertIn("可用网盘", r.json()["result"]["content"][0]["text"])


class RestTests(BridgeCase):
    async def test_rest_status_codes(self):
        _, h = await self.new_key({"read": True, "control": True})
        ok = await self.tool(h, "drives_status")
        self.assertTrue(ok["ok"])
        drives = {d["id"]: d for d in ok["result"]["drives"]}
        self.assertEqual(drives[3]["health"]["status"], "auth_expired")
        self.assertIn("balance_rules", ok["result"])
        self.assertEqual((await self.tool(h, "nope", status=404))["error"]["code"], "unknown_tool")
        self.assertEqual((await self.tool(h, "list_dir", {"drive_id": 1, "x": 1}, status=400))["error"]["code"],
                         "invalid_params")
        self.assertEqual((await self.tool(h, "make_dir", {"drive_id": 1, "path": "a"}, status=403))["error"]["code"],
                         "forbidden")
        self.assertEqual((await self.tool(h, "list_dir", {"drive_id": 9}, status=404))["error"]["code"], "not_found")
        r = await self.client.post(f"{V1}/tools/list_dir", headers={**h, "content-type": "application/json"},
                                   content=b"[1")
        self.assertEqual(r.status_code, 400)
        # 宿主 ValueError → 409；PermissionError（sync 任务只读）→ 403；LookupError → 404
        err = await self.tool(h, "task_action", {"action": "retry", "item_id": "upload-8"}, status=409)
        self.assertIn("只能重试失败", err["error"]["message"])
        await self.tool(h, "job_action", {"job_id": "sync_1", "action": "trigger"}, status=403)
        await self.tool(h, "task_action", {"action": "cancel", "item_id": "upload-999"}, status=404)
        self.assertEqual((await self.tool(h, "task_action", {"action": "cancel", "item_id": "upload-8"}))["result"],
                         {"id": "upload-8", "status": "cancelled"})

    async def test_oversized_page_is_refetched_smaller_and_paging_skips_nothing(self):
        _, h = await self.new_key()
        folder = await self.drive.mkdir("0", "大目录")
        names = {f"{i:03d}-" + "长" * 100 for i in range(200)}
        for name in names:
            await self.drive.mkdir(folder, name)
        seen, token, reduced = [], None, None
        for _ in range(10):
            args = {"drive_id": 1, "folder_id": folder, "limit": 200}
            if token:
                args["page_token"] = token
            res = (await self.tool(h, "list_dir", args))["result"]
            self.assertNotIn("truncated", res)
            reduced = reduced or res.get("limit_reduced_to")
            seen += [i["name"] for i in res["items"]]
            token = res["next_page_token"]
            if not token:
                break
        self.assertEqual(reduced, 100)
        self.assertEqual(sorted(seen), sorted(names))  # 不漏、不重

    async def test_read_tools(self):
        _, h = await self.new_key()
        res = (await self.tool(h, "list_dir", {"drive_id": 1, "limit": 2, "order_by": "size", "order_dir": "desc"}))["result"]
        self.assertEqual([i["name"] for i in res["items"]], ["动漫", "电影"])
        self.assertEqual(res["next_page_token"], "2")
        page2 = (await self.tool(h, "list_dir", {"drive_id": 1, "page_token": "2"}))["result"]
        self.assertEqual([i["name"] for i in page2["items"]], ["notes.md", "README.txt"])
        found = (await self.tool(h, "search_files", {"drive_id": 1, "keyword": "进击", "limit": 2}))["result"]
        self.assertEqual((found["total"], len(found["items"]), found["items"][0]["location"]), (3, 2, "动漫"))
        logs = (await self.tool(h, "query_logs", {"level": "ERROR", "limit": 5}))["result"]
        self.assertEqual(len(logs["items"]), 5)
        self.assertTrue(logs["has_more"])
        self.assertNotIn("token=", " ".join(i["message"] for i in logs["items"]).replace("<redacted>", ""))
        older = (await self.tool(h, "query_logs", {"level": "ERROR", "limit": 5, "cursor": logs["next_cursor"]}))["result"]
        self.assertLess(older["items"][-1]["timestamp"], logs["items"][0]["timestamp"] + "~")
        mods = (await self.tool(h, "query_logs", {"list_modules": True}))["result"]["modules"]
        self.assertIn("SyncManager", mods)
        hist = (await self.tool(h, "list_tasks", {"status": "failed"}))["result"]
        self.assertEqual({i["id"] for i in hist["items"]}, {"upload-7", "transfer-12", "batch-3"})
        batch = (await self.tool(h, "list_tasks", {"view": "batch", "batch_id": "batch-3"}))["result"]
        self.assertEqual(batch["items"][0]["status"], "failed")
        await self.tool(h, "list_tasks", {"view": "batch"}, status=400)
        await self.tool(h, "list_tasks", {"view": "batch", "batch_id": "zz"}, status=409)
        active = (await self.tool(h, "list_tasks", {"view": "active"}))["result"]
        self.assertEqual(active["total"], 1)
        watch = (await self.tool(h, "list_rules", {"kind": "watch"}))["result"]
        self.assertEqual(watch["watcher"]["active_rule_ids"], [1])
        jobs = (await self.tool(h, "list_rules", {"kind": "jobs"}))["result"]["jobs"]
        self.assertEqual({j["id"]: j["controllable"] for j in jobs},
                         {"quota_reset": True, "custom_cleanup": True, "sync_1": False})


class ConfirmFlowTests(BridgeCase):
    async def test_delete_needs_confirmation_and_token_rules(self):
        key, h = await self.new_key(ALL)
        issued = (await self.tool(h, "delete_items", {"drive_id": 1, "folder_id": "0", "file_ids": ["f10", "d2"]}))["result"]
        self.assertTrue(issued["needs_confirmation"])
        self.assertIn("README.txt", issued["description"])
        self.assertIn("1 个目录", issued["description"])
        self.assertIsNotNone(self.drive.get_file("f10"))  # 尚未删除
        token, desc = issued["confirm_token"], issued["description"]
        # 别的密钥不能用
        _, other = await self.new_key(ALL, name="other")
        await self.tool(other, "confirm_action", {"confirm_token": token, "description": desc}, status=403)
        # description 不一致
        await self.tool(h, "confirm_action", {"confirm_token": token, "description": "删除全部"}, status=400)
        done = (await self.tool(h, "confirm_action", {"confirm_token": token, "description": desc}))["result"]
        self.assertTrue(done["confirmed"])
        self.assertEqual(done["result"]["deleted"], 2)
        self.assertIsNone(self.drive.get_file("f10"))
        self.assertIsNone(self.drive.get_file("f7"))  # 目录连同内容
        # 一次性
        await self.tool(h, "confirm_action", {"confirm_token": token, "description": desc}, status=404)
        # 不存在的文件 ID 直接拒绝，不生成确认单
        await self.tool(h, "delete_items", {"drive_id": 1, "folder_id": "0", "file_ids": ["f1"]}, status=404)

    async def test_confirm_rechecks_tier_and_expires(self):
        key, h = await self.new_key(ALL)
        issued = (await self.tool(h, "delete_items", {"drive_id": 1, "folder_id": "0", "file_ids": ["f11"]}))["result"]
        await self.client.put(f"{ADMIN}/keys/{key['id']}", json={"tiers": {"delete": False}})
        err = await self.tool(h, "confirm_action", {"confirm_token": issued["confirm_token"],
                                                    "description": issued["description"]}, status=403)
        self.assertIn("物理删除", err["error"]["message"])
        self.assertIsNotNone(self.drive.get_file("f11"))
        await self.client.put(f"{ADMIN}/keys/{key['id']}", json={"tiers": {"delete": True}})
        clock = [0.0]
        self.plugin.confirms = mcpbridge_tools.ConfirmBook(clock=lambda: clock[0])
        issued = (await self.tool(h, "delete_items", {"drive_id": 1, "folder_id": "0", "file_ids": ["f11"]}))["result"]
        clock[0] = 301
        await self.tool(h, "confirm_action", {"confirm_token": issued["confirm_token"],
                                              "description": issued["description"]}, status=404)
        self.assertIsNotNone(self.drive.get_file("f11"))

    async def test_confirm_action_available_without_delete_tier(self):
        _, h = await self.new_key({"control": True})
        issued = (await self.tool(h, "trigger_sync", {"rule_id": 2}))["result"]
        self.assertIn("mirror", issued["risk"])
        done = (await self.tool(h, "confirm_action", {"confirm_token": issued["confirm_token"],
                                                      "description": issued["description"]}))["result"]
        self.assertEqual(done["result"]["status"], "started")

    async def test_unload_voids_pending_confirmations(self):
        key, h = await self.new_key(ALL)
        issued = (await self.tool(h, "delete_items", {"drive_id": 1, "folder_id": "0", "file_ids": ["f11"]}))["result"]
        await self.plugin.on_unload()
        self.unloaded = True
        # 用发起确认单的同一把密钥：只有确认单真的作废了才会是 not_found（换密钥会是 forbidden）
        with self.assertRaises(mcpbridge_tools.ToolError) as caught:
            self.plugin.confirms.take(key, issued["confirm_token"], issued["description"])
        self.assertEqual(caught.exception.code, "not_found")
        self.assertIsNotNone(self.drive.get_file("f11"))

    async def test_control_risk_rules(self):
        _, h = await self.new_key({"control": True, "read": True})
        await self.tool(h, "trigger_sync", {"rule_id": 3}, status=409)  # 已停用且没 allow_disabled
        issued = (await self.tool(h, "trigger_sync", {"rule_id": 3, "allow_disabled": True}))["result"]
        self.assertIn("停用", issued["risk"])
        started = (await self.tool(h, "trigger_sync", {"rule_id": 1}))["result"]
        self.assertEqual(started["status"], "started")
        await self.tool(h, "trigger_sync", {"rule_id": 42}, status=404)
        # 启用会删本地文件的监控规则 → 确认；停用 / 启用无副作用的规则 → 直接执行
        issued = (await self.tool(h, "set_watch_rule", {"rule_id": 2, "enabled": True}))["result"]
        self.assertIn("删除本地文件", issued["risk"])
        self.assertIn("已有的文件", issued["risk"])
        off = (await self.tool(h, "set_watch_rule", {"rule_id": 1, "enabled": False}))["result"]
        self.assertEqual(off, {"rule_id": 1, "is_enabled": False, "changed": True, "active": False})
        on = (await self.tool(h, "set_watch_rule", {"rule_id": 1, "enabled": True}))["result"]
        self.assertTrue(on["changed"])
        # 自定义任务 resume / trigger → 确认；内置任务 pause → 直接执行
        issued = (await self.tool(h, "job_action", {"job_id": "custom_cleanup", "action": "resume"}))["result"]
        self.assertTrue(issued["needs_confirmation"])
        paused = (await self.tool(h, "job_action", {"job_id": "quota_reset", "action": "pause"}))["result"]
        self.assertEqual(paused["action"], "pause")
        await self.tool(h, "job_action", {"job_id": "custom_cleanup", "action": "pause"})
        await self.tool(h, "job_action", {"job_id": "nope", "action": "pause"}, status=404)
        # 单文件转存
        res = (await self.tool(h, "create_transfer", {"source_drive_id": 4, "target_drive_id": 1,
                                                      "source_path": "/电影/星际穿越.2014.BluRay.1080p.mkv"}))["result"]
        self.assertTrue(res["id"].startswith("transfer-"))
        await self.tool(h, "create_transfer", {"source_drive_id": 4, "target_drive_id": 1, "source_path": "/电影"},
                        status=409)
        await self.tool(h, "create_transfer", {"source_drive_id": 4, "target_drive_id": 1, "source_path": "/无"},
                        status=404)
        retried = (await self.tool(h, "task_action", {"action": "retry_batch_failed", "item_id": "batch-3"}))["result"]
        self.assertEqual(retried["retried"], ["transfer-22"])


class OrganizeTests(BridgeCase):
    async def test_rename_preview_conflicts_and_execute(self):
        _, h = await self.new_key({"organize": True})
        items = [{"file_id": "f1", "new_name": "夏娜 01.mkv"}, {"file_id": "f2", "new_name": "[BDMV] 灼眼的夏娜 S01E03.mkv"},
                 {"file_id": "f3", "new_name": "a/b"}, {"file_id": "nope", "new_name": "x"},
                 {"file_id": "f4", "new_name": "夏娜 01.mkv"}, {"file_id": "f5", "new_name": "[SubGroup] 进击的巨人 EP02 [1080p].mp4"}]
        preview = (await self.tool(h, "rename_items", {"drive_id": 1, "folder_id": "d1", "items": items}))["result"]
        self.assertTrue(preview["dry_run"])
        oks = [p["ok"] for p in preview["plan"]]
        self.assertEqual(oks, [True, False, False, False, False, False])
        reasons = [p.get("reason") for p in preview["plan"]]
        self.assertIn("改名前", reasons[1])  # f3 原名，本批 f3 也在改（逐个执行会撞名）
        self.assertIn("目标名称已存在", reasons[4])
        self.assertIn("相同", reasons[5])
        self.assertEqual(self.drive.get_file("f1").name, "[BDMV] 灼眼的夏娜 S01E01.mkv")
        done = (await self.tool(h, "rename_items", {"drive_id": 1, "folder_id": "d1", "items": items,
                                                    "dry_run": False}))["result"]
        self.assertEqual(done["renamed"], 1)
        self.assertEqual(self.drive.get_file("f1").name, "夏娜 01.mkv")
        swap = [{"file_id": "f7", "new_name": "盗梦空间.2010.BluRay.1080p.mkv"},
                {"file_id": "f8", "new_name": "星际穿越.2014.BluRay.1080p.mkv"}]
        preview = (await self.tool(h, "rename_items", {"drive_id": 1, "folder_id": "d2", "items": swap}))["result"]
        self.assertEqual([p["ok"] for p in preview["plan"]], [False, False])

    async def test_move_cycle_check_and_execute(self):
        _, h = await self.new_key({"organize": True})
        made = (await self.tool(h, "make_dir", {"drive_id": 1, "parent_id": "d1", "path": "/季度/第一季/"}))["result"]
        self.assertEqual(made["folder_path"], "/动漫/季度/第一季")
        again = (await self.tool(h, "make_dir", {"drive_id": 1, "parent_id": "d1", "path": "季度/第一季"}))["result"]
        self.assertEqual(again["folder_id"], made["folder_id"])  # 幂等
        await self.tool(h, "make_dir", {"drive_id": 1, "path": "a/../b"}, status=400)
        await self.tool(h, "make_dir", {"drive_id": 1, "path": "/".join("x" * 11)}, status=400)
        preview = (await self.tool(h, "move_items", {"drive_id": 1, "folder_id": "0", "file_ids": ["d1", "f10", "zz"],
                                                     "target_folder_id": made["folder_id"]}))["result"]
        self.assertEqual(preview["to_path"], "/动漫/季度/第一季")
        self.assertEqual([p["ok"] for p in preview["plan"]], [False, True, False])
        self.assertIn("子目录", preview["plan"][0]["reason"])
        done = (await self.tool(h, "move_items", {"drive_id": 1, "folder_id": "0", "file_ids": ["d1", "f10"],
                                                  "target_folder_id": made["folder_id"], "dry_run": False}))["result"]
        self.assertEqual(done["moved"], 1)
        self.assertEqual(self.drive.get_file("f10").parent_id, made["folder_id"])
        self.assertEqual(self.drive.get_file("d1").parent_id, "0")
        await self.tool(h, "move_items", {"drive_id": 1, "folder_id": "0", "file_ids": ["f11"],
                                          "target_folder_id": "0"}, status=400)
        await self.tool(h, "move_items", {"drive_id": 1, "folder_id": "0", "file_ids": ["f11"],
                                          "target_folder_id": "missing"}, status=404)


class EventApiTests(BridgeCase):
    async def poll(self, h, **params):
        return await self.client.get(f"{V1}/events", headers=h, params=params)

    async def test_long_poll_delivery_wake_ai_and_redaction(self):
        _, h = await self.new_key({"read": True, "control": True})
        r = await self.poll(h)
        self.assertEqual(r.status_code, 200)
        start = r.json()["next_after"]
        waiter = asyncio.create_task(self.poll(h, after=start, wait=5))
        await asyncio.sleep(0.1)
        self.assertFalse(waiter.done())
        await self.ctx.event_bus.emit("on_error", {"source": "drive_auth", "drive_name": "我的 115",
                                                   "message": "Cookie UID=123_abc 失效"})
        r = await asyncio.wait_for(waiter, 3)
        ev = r.json()["events"]
        self.assertEqual(len(ev), 1)
        self.assertTrue(ev[0]["wake"])
        self.assertEqual(ev[0]["kind"], "drive_auth")
        self.assertNotIn("123_abc", ev[0]["summary"] + str(ev[0]["data"]))
        cursor = r.json()["next_after"]
        # AI 触发同步 → 之后该规则的 after_sync 标 ai_related
        started = (await self.tool(h, "trigger_sync", {"rule_id": 1}))["result"]
        batch_no = int(started["batch_id"].split("-")[1])
        await self.ctx.event_bus.emit("after_sync", {"batch_id": batch_no, "sync_rule_id": 1, "name": "电影库",
                                                     "success_count": 2})
        await self.ctx.event_bus.emit("on_error", {"source": "transfer", "batch_id": 7, "message": "x"})
        body = (await self.poll(h, after=cursor, wait=0)).json()
        self.assertEqual([e["name"] for e in body["events"]], ["after_sync", "on_error"])
        self.assertTrue(body["events"][0]["ai_related"])
        self.assertIn("电影库", body["events"][0]["ai_note"])
        self.assertFalse(body["events"][1]["wake"])
        self.assertFalse(body["events"][1]["ai_related"])
        # recent_events 工具
        got = (await self.tool(h, "recent_events", {"ids": [body["events"][0]["id"]]}))["result"]
        self.assertEqual(got["events"][0]["name"], "after_sync")
        wake = (await self.tool(h, "recent_events", {"wake_only": True}))["result"]["events"]
        self.assertEqual([e["name"] for e in wake][-2:], ["on_error", "after_sync"])  # drive_auth、after_sync
        self.assertTrue(all(e["wake"] for e in wake))
        # wake_only 在查询时就过滤：前面一串只记录的事件不会把需要关注的挤出 limit
        quiet_from = body["events"][1]["id"]
        for i in range(3):
            await self.ctx.event_bus.emit("on_error", {"source": "transfer", "batch_id": 7, "message": str(i)})
        await self.ctx.event_bus.emit("on_error", {"source": "sync", "message": "扫描失败"})
        got = (await self.tool(h, "recent_events", {"after_id": quiet_from, "limit": 1, "wake_only": True}))["result"]
        self.assertEqual([e["kind"] for e in got["events"]], ["sync"])
        both = [quiet_from, got["events"][0]["id"]]
        got = (await self.tool(h, "recent_events", {"ids": both, "wake_only": True}))["result"]
        self.assertEqual([e["id"] for e in got["events"]], both[1:])

    async def test_already_running_sync_is_not_attributed_to_ai(self):
        _, h = await self.new_key({"read": True, "control": True})
        cursor = (await self.poll(h)).json()["next_after"]

        async def already_running(rule_id, allow_disabled=False):
            return {"rule_id": rule_id, "status": "already_running", "batch_id": "batch-99"}

        self.ctx.trigger_sync = already_running
        res = (await self.tool(h, "trigger_sync", {"rule_id": 1}))["result"]
        self.assertEqual(res["status"], "already_running")
        await self.ctx.event_bus.emit("on_error", {"source": "sync_run", "batch_id": 99, "sync_rule_id": 1,
                                                   "name": "电影库", "message": "1 个文件失败"})
        ev = (await self.poll(h, after=cursor, wait=0)).json()["events"]
        self.assertEqual([(e["kind"], e["ai_related"]) for e in ev], [("sync_run", False)])

    async def test_events_flag_limits_reset_and_toggles(self):
        _, no_events = await self.new_key(events=False)
        self.assertEqual((await self.poll(no_events)).status_code, 403)
        _, h = await self.new_key()
        await self.ctx.event_bus.emit("on_startup", {"version": "x"})
        r = (await self.poll(h, after=999, wait=25)).json()
        self.assertTrue(r["reset"] and r["gap"])
        self.assertEqual([(e["name"], e["wake"]) for e in r["events"]], [("on_startup", False)])  # 重启只记录
        self.assertEqual(r["next_after"], r["latest_id"])
        self.assertEqual((await self.poll(h, after=0, wait=26)).status_code, 422)
        self.assertEqual((await self.poll(h, after=-1)).status_code, 422)
        latest = r["latest_id"]
        waiters = [asyncio.create_task(self.poll(h, after=latest, wait=5)) for _ in range(4)]
        await asyncio.sleep(0.1)
        r = await self.poll(h, after=latest, wait=5)
        self.assertEqual(r.status_code, 429)
        await self.ctx.event_bus.emit("on_error", {"source": "sync", "message": "x"})
        results = await asyncio.wait_for(asyncio.gather(*waiters), 3)
        self.assertTrue(all(len(w.json()["events"]) == 1 for w in results))
        self.assertEqual(self.plugin.waiters, {})
        # 关掉 on_error 后不再记录；after_upload 打开后记录但不唤醒
        state = (await self.client.put(f"{ADMIN}/settings", json={"events": {"on_error": False, "after_upload": True,
                                                                            "bogus": True}})).json()
        self.assertNotIn("on_error", state["subscribed"])
        self.assertIn("after_upload", state["subscribed"])
        self.assertEqual(state["problems"], [])
        before = (await self.poll(h)).json()["latest_id"]
        await self.ctx.event_bus.emit("on_error", {"source": "sync"})
        await self.ctx.event_bus.emit("after_upload", {"filename": "a.mkv", "drive_name": "A"})
        body = (await self.poll(h, after=before, wait=0)).json()
        self.assertEqual([(e["name"], e["wake"]) for e in body["events"]], [("after_upload", False)])
        recent = (await self.client.get(f"{ADMIN}/events?limit=2")).json()["events"]
        self.assertEqual(recent[-1]["name"], "after_upload")
        # 设置持久化：重新加载插件后仍是新开关
        self.assertFalse(self.plugin.settings["events"]["on_error"])
        await self.plugin.on_unload()
        self.unloaded = True
        again = plugin_mod.McpBridgePlugin()
        ctx2 = stubs.PluginContext(PID, self.ctx.permissions, __import__("fastapi").FastAPI(), self.tmp.name,
                                   logging.getLogger("t"), self.drive, drives=DRIVES)
        await again.on_load(ctx2)
        self.assertNotIn("on_error", again.hub.subscribed)
        self.assertEqual(len(again.keys.list()), 2)
        self.assertEqual(again.store.bounds()[1], body["latest_id"])  # 事件库保留，游标继续
        await again.on_unload()

    async def test_unload_releases_waiters(self):
        _, h = await self.new_key()
        latest = (await self.poll(h)).json()["latest_id"]
        waiter = asyncio.create_task(self.poll(h, after=latest, wait=20))
        await asyncio.sleep(0.1)
        await self.plugin.on_unload()
        self.unloaded = True
        r = await asyncio.wait_for(waiter, 3)
        self.assertEqual(r.status_code, 200)
        self.assertEqual(r.json()["events"], [])

    async def test_audit_log_records_calls_redacted(self):
        _, h = await self.new_key()
        await self.tool(h, "query_logs", {"keyword": "password=hunter2"})
        await self.tool(h, "list_dir", {"drive_id": 77}, status=404)
        entries = (await self.client.get(f"{ADMIN}/audit")).json()["entries"]
        self.assertEqual([e["tool"] for e in entries], ["list_dir", "query_logs"])
        self.assertFalse(entries[0]["ok"])
        self.assertNotIn("hunter2", entries[1]["args"])
        # 执行前就被拒绝的调用也记录：无权限、未知工具、参数不合法
        await self.tool(h, "delete_items", {"drive_id": 1, "folder_id": "0", "file_ids": ["f11"]}, status=403)
        await self.tool(h, "no_such_tool", {}, status=404)
        await self.tool(h, "list_dir", {"password": "hunter2"}, status=400)
        entries = (await self.client.get(f"{ADMIN}/audit")).json()["entries"]
        self.assertEqual([(e["tool"], e["ok"]) for e in entries[:3]],
                         [("list_dir", False), ("no_such_tool", False), ("delete_items", False)])
        self.assertIn("权限", entries[2]["error"])
        self.assertIn("参数不合法", entries[0]["error"])
        self.assertNotIn("hunter2", entries[0]["args"])


class FailedLoadTests(unittest.IsolatedAsyncioTestCase):
    async def test_failed_on_load_closes_the_event_store(self):
        from fastapi import FastAPI

        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        manifest = plugin_mod.McpBridgePlugin().get_meta()
        ctx = FailingRouterContext(PID, list(manifest.permissions), FastAPI(), tmp.name,
                                   logging.getLogger("test.mcp-bridge"), MockDrive(), drives=[dict(d) for d in DRIVES])
        plugin = plugin_mod.McpBridgePlugin()
        with self.assertRaises(RuntimeError):
            await plugin.on_load(ctx)
        self.assertIsNone(plugin.store)
        self.assertIsNone(plugin.hub)


class RevocationTests(BridgeCase):
    async def test_revoked_context_turns_calls_into_forbidden(self):
        _, h = await self.new_key({"read": True, "organize": True})
        drive = await self.ctx.get_drive(1)
        self.ctx.revoke()
        err = await self.tool(h, "drives_status", status=403)
        self.assertIn("revoked", err["error"]["message"])
        with self.assertRaises(PermissionError):
            await drive.list_files("0")
        self.assertFalse(self.ctx.event_bus.has_subscribers("on_error"))


class OldHostTests(BridgeCase):
    context_cls = OldHostContext

    async def test_degrades_without_capabilities(self):
        state = (await self.client.get(f"{ADMIN}/state")).json()
        self.assertFalse(state["public_routes"])
        self.assertIn("升级", state["public_error"])
        self.assertFalse(state["events_available"])
        self.assertEqual(state["subscribed"], [])
        self.assertEqual(state["host_api_version"], 1)
        self.assertIn("events", state["missing_capabilities"])
        supported = {t["name"] for t in state["tools"] if t["supported"]}
        self.assertEqual(supported, {"drives_status", "make_dir", "rename_items", "delete_items", "confirm_action"})
        key, h = await self.new_key(ALL)
        self.assertEqual((await self.client.get(f"{V1}/ping", headers=h)).status_code, 404)  # 外部接口没挂
        k = self.plugin.keys.get(key["id"])
        result = await self.plugin.registry.call(k, "drives_status", {})
        self.assertNotIn("health", result["drives"][0])
        with self.assertRaises(mcpbridge_tools.ToolError) as cm:
            await self.plugin.registry.call(k, "list_dir", {"drive_id": 1})
        self.assertEqual(cm.exception.code, "host_too_old")
        self.assertEqual([t.name for t in self.plugin.registry.available(k)],
                         ["drives_status", "make_dir", "rename_items", "delete_items", "confirm_action"])


if __name__ == "__main__":
    unittest.main()
