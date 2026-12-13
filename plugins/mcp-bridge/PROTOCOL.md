# MCP 桥接 — 对外接口协议（v1）

插件 ID：`f0b216002557b0a1`（由 `source_url + ":" + name("MCP 桥接")` 派生，**插件名不能再改**，否则地址变化、密钥作废）。

桥接地址（下文记作 `BASE`）：`http(s)://<DriveCat 地址>/api/plugins/f0b216002557b0a1/v1`

## 鉴权

所有 `/v1/*` 请求带 `Authorization: Bearer dcb_<43 位 base64url>`（在插件页面生成，只显示一次）。

- 缺失 / 无效 / 已停用的密钥：HTTP 401，`{"error": {"code": "unauthorized", "message": "..."}}`，
  带 `WWW-Authenticate: Bearer realm="DriveCat MCP Bridge"`。连续错误会被逐步延迟响应（不封禁，有效密钥不受影响）。
- 每把密钥独立的权限档：`read`（只读诊断）、`organize`（网盘整理）、`control`（调度控制）、`delete`（物理删除）；
  以及 `events`（是否允许拉事件）。
- 请求带 `Origin` 头且与 `Host` 不一致时 403（防 DNS 重绑定）。

## `GET BASE/ping`

`{"ok": true, "plugin_version", "api_version": 1, "host_api_version", "key": {"id", "name", "prefix", "tiers": {...}, "events": bool, "enabled", "created_at", "last_used_at"}, "missing_capabilities": [...], "events_available": bool}`

`missing_capabilities` 非空表示 DriveCat 版本偏旧，相关工具已从列表里隐藏；`events_available=false` 时 `/events` 回 501。

## MCP：`POST BASE/mcp`（无状态 Streamable HTTP）

- JSON-RPC 2.0；单条请求回 `application/json` 单个响应；数组（批量）回数组；只有通知 / 响应时回 202 空体。
- 支持 `initialize`、`notifications/initialized`（及任何通知）、`ping`、`tools/list`、`tools/call`。
- 不下发 `Mcp-Session-Id`；`GET` / `DELETE BASE/mcp` 回 405（`Allow: POST`）。
- `protocolVersion`：回显客户端请求的已知版本（2024-11-05 / 2025-03-26 / 2025-06-18 / 2025-11-25），否则回最新版。
- `tools/list` 只列出当前密钥权限档允许的工具；`tools/call` 执行前再次校验。
- 工具执行失败（含权限档不允许、对象不存在、状态不允许）→ `result.isError = true`，`content[0].text` 为说明；
  未知工具 / 参数不合法 → JSON-RPC 错误 `-32602`。
- 修改密钥权限后需重新连接（重载 Agent）才会刷新工具列表（无状态服务器不推送 `list_changed`）。

## REST：`GET BASE/tools`、`POST BASE/tools/{name}`

- `GET BASE/tools` → `{"tools": [{"name", "title", "description", "inputSchema", "annotations", "tier"}]}`（同 `tools/list`，已按密钥过滤）。
  `tier` 为 read / organize / control / delete；`confirm_action` 的 `tier` 为 `"confirm"`（只要密钥开了任一需要确认的档就列出）。
- `POST BASE/tools/{name}`，请求体为参数对象 → 成功 200 `{"ok": true, "result": <JSON>}`；
  失败 `{"ok": false, "error": {"code", "message"}}`，状态码：参数错 400、权限档不允许 403、未知工具 / 对象不存在 404、
  状态不允许 409、宿主错误 / 网盘凭证失效 502、宿主过旧或网盘不支持 501、网盘繁忙 503；请求体超过 1 MB 413。

### 工具与注解

| 工具 | 档 | annotations |
|---|---|---|
| `drives_status`、`list_dir`、`search_files`、`query_logs`、`list_tasks`、`list_rules`、`recent_events` | read | `readOnlyHint: true` |
| `make_dir`、`rename_items`、`move_items` | organize | `readOnlyHint: false, destructiveHint: false` |
| `trigger_sync`、`create_transfer`、`task_action`、`set_watch_rule`、`job_action` | control | `destructiveHint: false` |
| `delete_items` | delete | `destructiveHint: false`（第一步只生成确认单，不执行） |
| `confirm_action` | 随确认单 | **`destructiveHint: true`**（唯一真正执行高风险操作的工具） |

**两步确认**：以下操作第一次调用不执行，返回
`{"needs_confirmation": true, "risk": "...", "confirm_token": "...", "description": "...", "expires_in": 300}`：
删除文件、启用 `post_action=delete/move` 或 `delete_excluded` 的监控规则、触发已停用或 `mirror` 方向的同步规则、
触发 / 恢复 `kind=custom` 的自定义定时任务。确认需调用
`confirm_action({"confirm_token": ..., "description": <原样复制 description>})`（5 分钟有效、一次性、绑定发起的密钥与参数）。
因此只要不自动放行 `confirm_action`，无人值守时就不会执行任何高风险操作。

`confirm_action` 对拥有 organize / control / delete 任一档的密钥可见；执行时还会复查确认单对应的档（删除需 `delete`，其余需 `control`）当前仍开启。description 不一致回 400（确认单保留，可重试）；过期 / 已用过回 404；别的密钥发起的确认单回 403。插件停用后未确认的确认单全部作废。

## 事件：`GET BASE/events?after=<id>&wait=<0..25>&limit=<1..200>`

需要密钥开启 `events`（否则 403）。长轮询：没有比 `after` 新的事件时最多挂起 `wait` 秒（默认 25）；插件禁用时提前返回。
每把密钥最多同时挂起 4 个请求（超出 429）。

- 不带 `after`：立即返回 `{"events": [], "next_after": <当前最新 id>, "gap": false, ...}`（从"现在"开始订阅）。
- `after=0`：从保留的最旧事件开始。

响应：

```json
{
  "events": [
    {"id": 12, "name": "on_error", "ts": "2026-12-12T08:00:00+00:00", "wake": true,
     "kind": "sync_run", "summary": "同步「电影」本轮 3 个文件失败",
     "ai_related": false, "ai_note": null, "data": {...已脱敏、已截断...}}
  ],
  "next_after": 12,
  "gap": false,
  "reset": false,
  "oldest_id": 1,
  "latest_id": 12
}
```

- `gap: true`：`after` 之后有事件已被环形表淘汰，或宿主事件队列溢出丢过事件 —— 调用方应提示 Agent 去查日志 / 活动记录。
- `reset: true`（此时 `gap` 也为 `true`）：`after` 比当前最新 id 还大 —— 插件被卸载重装过（事件库随插件数据一起删除，id 从 1 重新计）。
  服务端按 `after=0` 处理，返回保留的全部事件；调用方应直接采用新的 `next_after`，不要再拿旧游标比较。
- `next_after`：下次请求的 `after`。有事件时为最后一条的 id；没有事件时原样返回 `after`（`reset` 时为 0）。
- `wake`：建议是否唤醒 Agent。批次内逐文件的 `on_error(transfer|upload)`（带 `batch_id`）、`after_upload`、`after_transfer`、
  `on_startup`、`on_shutdown` 为 `false`（只记录；DriveCat 重启是例行操作，不值得叫醒 Agent）；
  `on_error` 其他来源、`after_sync`、`after_folder_transfer` 为 `true`。
- `kind`：`on_error` 时为 `data.source`（upload / transfer / folder_transfer / sync_run / sync / drive_auth），其余为事件名。
- 区分"同一件事"可用的 `data` 字段（如做冷却 / 去重）：同步相关（after_sync、sync_run、sync）为 `sync_rule_id`；
  drive_auth 为 `drive_id`；upload 与 after_upload 为 `drive_config_id`；文件夹转存（after_folder_transfer、folder_transfer）
  `sync_rule_id` 为 null，每次是独立的一批，用 `batch_id`；单个 transfer / after_transfer 带 `task_id`、`batch_id`（批次内才有）；
  on_startup 带 `version`，on_shutdown 无字段。
- `ai_related`：事件与该插件最近 30 分钟内由 AI 发起的操作（触发同步、重试、转存、立即执行任务）关联，`ai_note` 说明是哪次操作。
- 环形表保留最近 2000 条。
