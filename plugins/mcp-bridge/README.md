# MCP 桥接

把 DriveCat 的查询与控制能力以 **MCP（Streamable HTTP）** 和 REST 暴露给 AI Agent（Claude Code、Codex、Paseo 等），
包括查看和控制其他插件；并把 DriveCat 事件（错误、同步完成、文件夹转存完成、启动、其他插件上报的事件）存成可长轮询的
事件流，供 Paseo 唤醒常驻 Agent。

需要 DriveCat 支持插件能力探测（`context.api_version >= 2`），查看和控制其他插件需要 `api_version >= 3`。旧版 DriveCat 上
插件仍能启用，但缺失能力对应的工具会自动隐藏、页面顶部提示升级；没有免登录路由能力时外部接口不可用。

## 快速开始

1. 在 DriveCat 插件市场安装并启用「MCP 桥接」，打开插件页面。
2. 「新建密钥」：起个名字，勾选权限（默认只读），点「生成密钥」。**明文只显示这一次**，立即复制保存。
3. 按页面「接入示例」配置客户端：
   - Paseo：先装 Paseo 的 DriveCat 插件（`paseo plugin add git:Bespertrijun/paseo-drivecat`，
     说明见 <https://github.com/Bespertrijun/paseo-drivecat>），再在 Paseo 设置的「DriveCat」页面填 DriveCat 地址和密钥；
   - Claude Code：`claude mcp add --transport http drivecat <MCP 地址> --header "Authorization: Bearer <密钥>"`；
   - 其他客户端：`{"type": "http", "url": "<MCP 地址>", "headers": {"Authorization": "Bearer <密钥>"}}`。
4. `curl -H "Authorization: Bearer <密钥>" <接口前缀>/ping` 返回 `ok: true` 即连通。

MCP 地址形如 `https://<你的 DriveCat>/api/plugins/f0b216002557b0a1/v1/mcp`。Agent 和 DriveCat 不在同一台机器时，
请用 Agent 能访问到的地址；经公网访问务必用 HTTPS，密钥在请求头里传输。

## 权限分级

每把密钥单独勾选，工具列表按密钥过滤（没有权限的工具 Agent 看不到）：

| 级别 | 工具 | 说明 |
|---|---|---|
| 只读 | `drives_status` `list_dir` `search_files` `query_logs` `list_tasks` `list_rules` `recent_events` | 网盘健康 / 今日用量、列目录、搜索、日志、任务与批次、同步 / 监控规则与定时任务、事件 |
| 整理 | `make_dir` `rename_items` `move_items` | 改名和移动默认 `dry_run=true` 只预览，确认后再执行 |
| 控制 | `trigger_sync` `create_transfer` `task_action` `set_watch_rule` `job_action` | 触发同步、单文件转存、取消 / 重试、启停监控规则、暂停 / 恢复 / 立即执行定时任务 |
| 删除 | `delete_items` | 默认关闭；每次删除都要二次确认 |
| 查看插件 | `list_plugins` `list_plugin_apis` `read_plugin_api` | 默认关闭；已安装的插件、接口清单，调用其他插件的 GET 接口读取数据；也决定能不能收到插件上报事件的附加数据、被它唤醒 |
| 控制插件 | `call_plugin_api` `set_plugin_enabled` | 默认关闭；直接调用其他插件的写接口、启用 / 停用插件，**没有二次确认**；勾选时自动带上「查看插件」 |
| — | `confirm_action` | 有整理 / 控制 / 删除任一权限时出现，用来确认高风险操作 |

### 高风险操作的二次确认

以下操作**不会直接执行**，而是返回一张确认单（`needs_confirmation`、风险说明、`confirm_token`，5 分钟有效）：

- 删除文件；
- 启用「上传后删除 / 移动本地文件」或「删除被排除文件」的监控规则；
- 触发已停用的同步规则，或镜像（mirror）方向的同步（目标端多出的文件会被删除）；
- 触发 / 恢复自定义定时任务（会执行用户写的代码）。

Agent 需要把风险告诉用户、得到同意后调用 `confirm_action`。确认单绑定发起它的密钥和参数，只能用一次，插件停用后全部作废；
确认时还会重新检查密钥当前是否仍有该权限。

`confirm_action`、`call_plugin_api`、`set_plugin_enabled` 都标注了 `destructiveHint`，客户端只要不自动放行它们，就会弹窗让人批准。
Paseo 的 DriveCat 插件在无人值守（自动唤醒）的回合里会拒绝这三个工具。**前提是 Agent 的模式会弹出权限请求**：在不询问的模式下
（如 Claude 的 Bypass、Codex 的 Full Access、Oh My Pi 的默认模式）没有东西能拦住，别给这样的 Agent 勾「控制插件」「删除文件」。

### 控制其他插件

`call_plugin_api` 和 `set_plugin_enabled` 不走确认单：密钥开了「控制插件」，Agent 一调用就立即执行，效果等同于你在网页上操作那个插件
（修改设置、触发任务、删除数据），只给信得过的 Agent 开。桥接做的保护：

- 只能调用其他插件需要登录的接口，桥接自己的管理接口调不到（Agent 不能给自己加权限）；插件作者可以把个别接口设为不允许调用；
- 读到的密码、令牌等显示为 `<redacted>`；写请求里带有这类占位内容时直接拒绝，避免把打码后的内容当成真密码写回去，
  也会提醒 Agent 不要干脆去掉这个字段（有的插件会因此清空已保存的密码）；
- 写操作超时不会中断，而是告诉 Agent「结果未知，先查状态」，避免重复执行；流式和二进制接口（实时日志、下载等）不支持；
- 不能停用桥接自己，也不能安装、卸载插件。

## 事件流

「事件记录」里勾选的事件会写进插件自己的 SQLite 环形表（保留最近 2000 条），外部用
`GET <接口前缀>/events?after=<id>&wait=25` 长轮询。默认记录：错误（`on_error`）、同步完成（`after_sync`）、
文件夹转存完成（`after_folder_transfer`）、DriveCat 启动（`on_startup`，只记录、不唤醒 Agent）、其他插件上报的事件
（`plugin_event`）；单文件上传 / 转存完成量大，默认不记录。

- 每条事件带 `wake`（是否建议唤醒 Agent）、中文 `summary`、脱敏截断后的 `data`；
- 由 AI 通过本插件发起的同步 / 重试 / 转存 / 调用插件写接口 / 启停插件，30 分钟内对应的事件会标 `ai_related`，
  方便 Agent 侧防止"自己唤醒自己"；
- 其他插件上报的事件要不要唤醒由那个插件决定，但每个插件每小时最多唤醒 3 次（重启后接着算），超出的只记录。密钥没开「查看插件」时只能看到
  摘要，没有附加数据，也不会被唤醒——**升级前建的密钥默认就是这样，需要的话到页面上打开**；
- `gap: true` 表示中间有事件没收到（被淘汰或宿主队列溢出），`reset: true` 表示插件重装过、游标已重置。

协议细节见 [PROTOCOL.md](PROTOCOL.md)。

## 安全

- 密钥只存 SHA-256 摘要；明文只在生成时显示一次。可随时停用、删除、调整权限，立即生效。
- 错误密钥只做**延迟响应**（同一来源连续失败逐次加倍，最多 4 秒），不封禁 IP：反代 / Docker 下来源 IP 不可靠，封禁可能误伤；有效密钥永远不受影响。
- 外部接口拒绝浏览器跨站请求（`Origin` 与 `Host` 不一致时 403）。插件页面的管理接口只认 DriveCat 登录，外部密钥访问不了；反之 DriveCat 登录令牌也访问不了外部接口。
- 返回给 Agent 的内容（日志、错误、事件数据、其他插件的接口返回）会去掉 URL 里的登录信息、查询串与密钥片段（如 `#k=` / `#i=` / `dc115://` 分享钥匙）、Bearer / JWT、Cookie、Telegram Bot Token、`token=` / `password=` 等；键名像 password / token / cookie / api_key / secret 的字段整体打码。
- 每次工具调用记一条日志（DriveCat 日志页按本插件模块筛选；插件页面「调用记录」显示最近 300 条），参数已脱敏；
  因无权限、参数不合法、工具不存在而被拒绝的调用也会记录。调用插件写接口只记方法、路径、状态码和参数的字段名，不记内容。

## 数据

存放在 `data/plugin_data/f0b216002557b0a1/`：`keys.json`（密钥摘要）、`config.json`（事件开关）、`events.db`（事件环形表）。
卸载插件时 DriveCat 会一并删除这个目录（密钥失效、事件清空）；从市场更新不会删除。

## 开发与验证

```sh
python -m devrt.server plugins/mcp-bridge            # DevRT：示例网盘 / 规则 / 任务 / 日志
curl -X POST localhost:9000/devrt/events/on_error -H 'content-type: application/json' \
  -d '{"source":"sync","message":"扫描失败","sync_rule_id":1,"rule_name":"电影库"}'
python -m pytest tests/test_mcp_bridge*.py
DRIVECAT_BACKEND=/path/to/DriveCat/backend python tests/mcp_bridge_host_check.py
```
