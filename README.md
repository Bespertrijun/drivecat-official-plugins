# DriveCat 官方插件源

DriveCat 官方维护的插件集合，同时也是插件开发的参考模板。

## 项目结构

```
plugins/
  _shared/               ← 共享资源
    sdk.js               ← 插件 UI 通信 SDK
  rename/                ← 示例：批量重命名插件
    manifest.json        ← 插件清单（version 由 git tag 自动注入）
    main.py              ← 入口（实现 PluginInterface）
    rename_engine.py     ← 8 种规则引擎
    rename_manager.py    ← 预览 / 并发执行 / 流式进度
    ui/
      index.html         ← 3 步向导骨架
      style.css          ← 样式（DriveCat 主题变量）
      app.js             ← 交互逻辑（选文件 / 配规则 / SSE 执行）
  qb-cleanup/            ← Watcher 关联任务成功并通过安静期后清理 qB 种子，支持持久化重试
  onestrm/               ← OneStrm 自动工具：115 监控上传成功后通知扫描，支持目录合并和持久化重试
  mcp-bridge/            ← MCP 桥接：把 DriveCat 查询 / 控制能力以 MCP + REST 暴露给 AI Agent，事件流供 Paseo 唤醒
    PROTOCOL.md          ← 对外协议（/v1/mcp、/v1/tools、/v1/events 长轮询）
  notify/                ← 示例：事件通知系统（Telegram，可扩展多渠道）
    manifest.json        ← 监听 after_upload/after_transfer/after_folder_transfer/after_sync/on_error/on_startup
    main.py              ← 入口：注册钩子 + /notify 配置/测试路由
    notify_notifier.py   ← 调度核心（事件网关 / 后台派发 / 测试发送）
    notify_messages.py   ← 事件 → 渠道无关消息（容错字段提取）
    notify_channel_base.py     ← 渠道抽象基类 NotifyChannel
    notify_channel_telegram.py ← Telegram 渠道（urllib，零新依赖）
    notify_channels.py   ← 渠道注册表 + 工厂（加渠道只需在此登记）
    notify_config.py     ← 配置读写（FileProxy → config.json）
    ui/
      index.html         ← 设置页骨架（渠道配置 + 事件开关）
      style.css          ← 样式（DriveCat 主题变量）
      app.js             ← 交互逻辑（读写配置 / 测试发送）
dist/                    ← 发布目录（自动生成，勿手动修改）
  index.json
  packages/
scripts/
  build.py               ← 打包 + 签名脚本
requirements.txt         ← 开发依赖
```

## 插件开发教程

### 1. 创建插件目录

在 `plugins/` 下新建目录，至少包含 `manifest.json` 和入口文件：

```
plugins/
  my-plugin/
    manifest.json
    main.py
```

### 2. 编写 manifest.json

```json
{
  "name": "我的插件",
  "author": "YourName",
  "description": "插件功能描述",
  "hooks": ["before_rename", "after_rename"],
  "permissions": ["drive.list", "drive.rename", "fs.read", "fs.write"],
  "source": "official",
  "source_url": "https://github.com/Bespertrijun/drivecat-official-plugins",
  "entry": "main.MyPlugin"
}
```

> **注意**：`version` 和 `changelog` 不要写在 manifest.json 里，由 `build.py` 自动生成。版本号写在 `version.py` 中。

**字段说明：**

| 字段 | 说明 |
|------|------|
| `name` | 插件显示名称 |
| `version` | 语义化版本号 |
| `hooks` | 本插件需要监听的钩子列表 |
| `permissions` | 声明需要的权限（决定 `DriveProxy` 可调用的方法） |
| `entry` | 入口，格式 `模块名.类名` |

**可用权限与方法参考：**

#### `drive.list` — 列出 / 查询

**`list_files(parent_id) → List[FileInfo]`**

列出目录下的文件和子目录。

| 参数 | 类型 | 默认值 | 说明 |
|------|------|--------|------|
| `parent_id` | `str` | `"0"` | 目录 ID，`"0"` 表示根目录 |

**返回值：** `List[FileInfo]` — 该目录下所有文件和子目录的列表。

**`resolve_path(remote_path) → Optional[str]`**

将远程路径解析为目录 ID。若中间目录不存在会自动创建（类似 `mkdir -p`）。

| 参数 | 类型 | 说明 |
|------|------|------|
| `remote_path` | `Path` | 远程目录路径，如 `Path("/photos/2026")` |

返回最终目录 ID，失败返回 `None`。

**`get_quota() → dict`**

获取空间配额信息，无参数。

**返回值：** `dict` — 包含 `used`（已用字节）、`total`（总容量字节）等字段。

以下三个需要宿主 `api_version >= 2`（用 `"drive.list_files_page"` 等 capability 探测，见 §4「能力探测」）：

**`list_files_page(parent_id="0", page_token=None, limit=100, order_by="name", order_dir="asc") → ListResult`**

分页列目录。`order_by` 取 `name` / `size` / `modified_at`，`order_dir` 取 `asc` / `desc`。
返回 `ListResult`：`files`（`List[FileInfo]`）+ `next_page_token`（`None` 表示没有下一页，否则原样传回 `page_token`）。

**`search_files(keyword) → List[FileInfo]`**

全盘按文件名搜索；结果的 `FileInfo.location` 为所在父目录名。不支持搜索的网盘返回空列表。

**`get_ancestors(folder_id) → List[dict]`**

从根到 `folder_id` 的祖先链 `[{id, name}, ...]`（**含** `folder_id` 自身）；根目录 `"0"` 返回 `[]`。拼目录完整路径、判断"移进自己子目录"时用。

---

#### `drive.rename` — 重命名

**`rename(file_id, new_name) → bool`**

重命名文件或目录。

| 参数 | 类型 | 说明 |
|------|------|------|
| `file_id` | `str` | 文件/目录 ID |
| `new_name` | `str` | 新名称 |

**返回值：** `bool` — `True` 成功，`False` 失败。

---

#### `drive.move` — 移动（宿主 `api_version >= 2`）

**`move(file_id, new_parent_id) → bool`**

把文件 / 目录移动到另一个目录（同一网盘内）。`True` 成功，`False` 失败。目标是自己或自己的子目录时由调用方先用
`get_ancestors` 检查。

---

#### `drive.upload` — 上传

**`upload_file(local_path, remote_parent_id, progress_callback?) → Optional[FileInfo]`**

上传本地文件到网盘。

| 参数 | 类型 | 默认值 | 说明 |
|------|------|--------|------|
| `local_path` | `str` | — | 本地文件路径 |
| `remote_parent_id` | `str` | `"0"` | 上传到的目标目录 ID |
| `progress_callback` | `Callable[[int, int], None]` | `None` | 进度回调 `(已传字节, 总字节)` |

返回上传后的 `FileInfo`，失败返回 `None`。

**`mkdir(parent_id, name) → Optional[str]`**

在指定目录下创建子目录。

| 参数 | 类型 | 说明 |
|------|------|------|
| `parent_id` | `str` | 父目录 ID |
| `name` | `str` | 新目录名称 |

返回新目录 ID，失败返回 `None`。

**`ensure_dir(parent_id, name) → str`**

在 `parent_id` 下幂等确保存在名为 `name` 的子目录：已存在就复用，并发调用不会建出同名目录（适合按相对路径逐级还原目录树）。

| 参数 | 类型 | 说明 |
|------|------|------|
| `parent_id` | `str` | 父目录 ID |
| `name` | `str` | 单级目录名：非空，不含 `/` 与空字符，不是 `.` / `..` |

返回目录 ID。`name` 非法抛 `ValueError`；凭证失效抛 `DriveAuthError`；其他失败抛异常；不支持的网盘抛 `NotImplementedError`（目前 115、Google Drive 支持）。

**`rapid_upload(name, size, sha1, parent_id="0", *, sign_key="", sign_value="") → RapidUploadResult`**

单步秒传：只凭 名称 + 大小 + SHA1 在 `parent_id` 下落盘，不传数据、不读本地文件。目前只有 115 支持。

| 参数 | 类型 | 默认值 | 说明 |
|------|------|--------|------|
| `name` | `str` | — | 文件名（单级，规则同 `ensure_dir`） |
| `size` | `int` | — | 文件大小（字节，非负） |
| `sha1` | `str` | — | 整个文件的 SHA1（40 位十六进制，大小写均可） |
| `parent_id` | `str` | `"0"` | 目标目录 ID |
| `sign_key` | `str` | `""` | 二次校验：上一次返回的 `sign_key`；首次调用留空 |
| `sign_value` | `str` | `""` | 二次校验：区间 `[range_start, range_end]` 的 SHA1；与 `sign_key` 同时提供 |

**返回值：** `RapidUploadResult`，按 `status` 分流：

| `status` | 含义 | 有用的字段 |
|------|------|------|
| `"success"` | 已落盘 | `file`（新文件的 `FileInfo`） |
| `"challenge"` | 服务端要求二次校验：算出闭区间 `[range_start, range_end]` 的 SHA1，带 `sign_key` + `sign_value` 再调一次 | `sign_key`、`sign_check`（原始 `"start-end"`）、`range_start`、`range_end` |
| `"unavailable"` | 服务端没有这个文件，只能真实上传 | `message` |
| `"failed"` | 参数非法或服务端业务错误 | `code`、`message` |

一次调用只走一步，是否继续、最多几轮由调用方决定。凭证失效抛 `DriveAuthError`；网络异常原样抛出；不支持秒传的网盘抛 `NotImplementedError`。旧版宿主没有这个方法（`DriveProxy` 抛 `PermissionError`），请据此提示用户升级。

```python
drive = await context.get_drive(drive_id)
res = await drive.rapid_upload("a.mkv", size, sha1, parent_id)
if res.status == "challenge":
    sign_value = compute_sha1(res.range_start, res.range_end)  # 例如整文件区间直接用 sha1
    res = await drive.rapid_upload("a.mkv", size, sha1, parent_id,
                                   sign_key=res.sign_key, sign_value=sign_value)
```

> 插件不 `import app.*`：`DriveAuthError` 按类名识别（`type(exc).__name__ == "DriveAuthError"`）。

---

#### `drive.download` — 下载

**`download_file(file_id, local_path) → bool`**

下载文件到本地。

| 参数 | 类型 | 说明 |
|------|------|------|
| `file_id` | `str` | 文件 ID |
| `local_path` | `str` | 保存到的本地路径 |

**返回值：** `bool` — `True` 成功，`False` 失败。

**`hash_range(file_id, start, end, *, algorithm="sha1") → str`**

计算文件闭区间 `[start, end]` 字节的哈希，返回小写十六进制（只读这一小段，不下载整个文件）。目前只有 115 支持。

| 参数 | 类型 | 默认值 | 说明 |
|------|------|--------|------|
| `file_id` | `str` | — | 与 `download_file` 相同的下载标识：115 为 pickcode（`FileInfo.download_id`），不接受纯数字文件 ID |
| `start` | `int` | — | 起始偏移（含） |
| `end` | `int` | — | 结束偏移（含），要求 `0 <= start <= end`，区间长度不超过 1 MiB |
| `algorithm` | `str` | `"sha1"` | 目前只支持 `"sha1"` |

| 异常 | 含义 |
|------|------|
| `ValueError` | 参数非法（区间、算法、`file_id`） |
| `DriveBusyError`（`TimeoutError` 子类） | 网盘暂时繁忙（如 10 秒内拿不到下载连接槽），稍后可重试；插件直接 `except TimeoutError` |
| `DriveAuthError` | 凭证失效（按类名识别） |
| `NotImplementedError` | 该网盘不支持 |

宿主对它做了直链缓存、新取链限速（默认 1 次/秒）与区间结果缓存，但它**不是安全边界**：能调 `drive.download` 的插件本来就能下载整个文件。

---

#### `drive.delete` — 删除

**`delete(file_id) → bool`**

删除文件或目录。

| 参数 | 类型 | 说明 |
|------|------|------|
| `file_id` | `str` | 文件/目录 ID |

**返回值：** `bool` — `True` 成功，`False` 失败。

---

#### `drive.sync` — 增量同步

**`get_changes_start_token() → Optional[str]`**

获取变更追踪的起始 token，无参数。

**返回值：** `Optional[str]` — 起始 token，`None` 表示该网盘不支持 Changes API。

**`list_changes(token, root_path) → Tuple[List[ChangeItem], Optional[str]]`**

列出自上次 token 以来的文件变更。

| 参数 | 类型 | 默认值 | 说明 |
|------|------|--------|------|
| `token` | `str` | — | 上一次获取的变更 token |
| `root_path` | `str` | `"/"` | 限定监听的根路径 |

**返回值：** `Tuple[List[ChangeItem], Optional[str]]` — `(变更列表, 新 token)`。`ChangeItem` 定义见下方数据模型。

---

#### `drive.config.list` — 枚举网盘配置

**`list_drives() → List[dict]`**

列出系统中所有网盘配置的脱敏摘要。**不**返回 `config_data`（cookies / tokens / credentials 等敏感信息）。

**返回值：** `List[dict]` — 每项包含：

| 字段 | 类型 | 说明 |
|------|------|------|
| `id` | `int` | 网盘配置 ID（用于 `get_drive(id)` 等调用） |
| `name` | `str` | 用户自定义名称，如 `"我的115"` |
| `drive_type` | `str` | 网盘类型，如 `"115"`、`"google"` |
| `is_active` | `bool` | 是否启用 |

```python
# 示例：列出所有网盘并遍历
drives = context.list_drives()
for d in drives:
    print(f"{d['name']} ({d['drive_type']}) - {'启用' if d['is_active'] else '禁用'}")
    
    # 结合 get_drive() 获取文件列表
    if d['is_active']:
        drive = await context.get_drive(d['id'])
        files = await drive.list_files("0")
```

> **安全说明**：此方法仅返回 id/name/drive_type/is_active 四个字段，不暴露任何凭证信息。

---

#### 宿主能力权限（`context` 上的 async 方法，宿主 `api_version >= 2`）

这些权限不作用于 `DriveProxy`，而是开放 `context` 上的方法。全部是 `async`，返回纯 JSON（时间为 ISO 字符串），不含任何凭证。
异常约定：缺权限 / context 已吊销 → `PermissionError`；不存在 → `LookupError`；参数或状态不对 → `ValueError`；
服务未就绪 / 凭证失效 → `RuntimeError`。写操作宿主会记一条 `[PluginAPI]` 审计日志。

| 权限 | 方法 | capability |
|------|------|-----------|
| `drive.status.read` | `get_drives_health(probe=False)` → `{"<id>": {id, name, drive_type, is_active, status, message, since}}`，status：ok / auth_expired / error / disabled / unknown | `drives.health` |
| | `get_daily_quota_usage()` → `{"<id>": {..., date, used_bytes, limit_bytes, remaining_bytes, exhausted}}`（limit 为 None 表示不限额） | `drives.daily_quota` |
| | `list_balance_rules()` → `[{id, name, strategy, is_enabled, members: [{drive_id, drive_name, weight, is_enabled}]}]` | `balance_rules.list` |
| `log.read` | `query_logs(level, module, keyword, start_time, end_time, limit=100, cursor)` → `{items, has_more, next_cursor, truncated, error}`（最多 500 条，旧→新，已脱敏；时间格式 `YYYY-MM-DD HH:MM:SS`）；`list_log_modules()` | `logs.query` |
| `task.read` | `get_active_progress()` → 进行中任务实时进度 | `tasks.progress` |
| | `list_activity(type, status, keyword, limit=50, cursor)` → `{items, next_cursor, status_counts}`（新→旧，limit ≤ 200）；`list_batch_items(batch_id, status, keyword, offset, limit)` → `{items, total}` | `tasks.activity` |
| `task.cancel` | `cancel_task(item_id)`（`upload-N` / `transfer-N` / `batch-N`）→ `{id, status}` | `tasks.cancel` |
| `task.retry` | `retry_task(item_id)`（只重试 failed 的 `upload-N` / `transfer-N`）→ `{id, status: "quota_pending"}`；`retry_batch_failed(batch_id)` → `{batch_id, retried_count, retried, skipped_count, skipped}`。会拒绝的情况（单条抛 `ValueError`，批次里的计入 `skipped`）：同一文件已有进行中的任务（转存按源盘 + 源路径 + 目标目录 + 目标盘 / 均衡组判断，信息为「同一文件已有进行中的任务 transfer-N」）；上传的本地文件已变化（大小或修改时间与记录不同），或旧记录没有修改时间 | `tasks.retry` |
| `transfer.create` | `create_transfer(source_drive_id, target_drive_id, source_path, target_path="/", prefer_server_side_copy=False)` → `{id: "transfer-N", task_id, status, filename, file_size, source_path, target_path, origin_label}`（单文件，路径为网盘绝对路径；源 / 目标网盘不存在抛 `LookupError`，源文件不存在 `LookupError`、源路径是目录 `ValueError`） | `transfer.create` |
| `sync.run` | `list_sync_rules()`（含 `sync_direction` one_way / mirror / bidirectional、`running`）；`trigger_sync(rule_id, allow_disabled=False)` → `{rule_id, status: started / already_running, batch_id}`（同一规则同一时间只跑一轮，定时 / 网页 / 插件共用；`batch_id` 只作关联参考，可能为 None、是已结束的那一轮或紧接着的下一轮，确认是否在跑请看 `list_sync_rules` 的 `running` 和任务列表） | `sync.rules` |
| `watcher.toggle` | `get_watcher_status()`；`list_watch_rules()`（含 `post_action` keep / delete / move、`delete_excluded`、`existing_files_policy`、`targets`）；`set_watch_rule_enabled(rule_id, enabled)` → `{rule_id, is_enabled, changed, active}`（`active` 为监控是否真的在运行：启用后为 false 说明没能启动，如本地目录不可用；已启用但没在运行时再启用一次会重试启动）。停用调用返回后不再删除被排除的文件；还没建成任务的待上传文件被丢弃，已建成的任务（pending / quota_pending）照常执行，不想传用 `cancel_task` | `watcher.rules` |
| `scheduler.control` | `list_jobs()`（`kind` builtin / custom / sync / plugin / other，`controllable`）；`pause_job` / `resume_job` / `trigger_job(job_id)` → `{id, kind, action, ok, requested_at}`（只能控制 builtin / custom，其他类型抛 `PermissionError`；不存在抛 `LookupError`；`trigger_job` 遇到已暂停的任务抛 `ValueError`，先 `resume_job`） | `scheduler.jobs` |

> 安全边界：不能新建 / 编辑 / 删除监控规则、同步规则、自定义任务，也拿不到自定义任务的代码。启用监控规则会按规则配置处理本地文件
> （`post_action` 为 delete / move 时上传后删除 / 移动本地文件），调用前请先 `list_watch_rules` 确认。

---

#### `plugin.read` / `plugin.call` / `plugin.manage` — 其他插件（宿主 `api_version >= 3`）

同样是 `context` 上的 async 方法，异常约定同上。

| 权限 | 方法 | capability |
|------|------|-----------|
| `plugin.read` | `list_plugins()` → `[{plugin_id, name, version, author, description, source, is_enabled, is_loaded, is_self, route_count}]`（含已停用的；`is_enabled` 而未 `is_loaded`：加载失败，或宿主正在启动、还没轮到它） | `plugins.read` |
| | `list_plugin_routes(plugin_id, *, path=None)` → 可以调用的接口 `[{method, path, summary}]`；传 `path`（清单里的路由模板）时另有 `description`、`path_params`、`query_params`、`body_schema` | `plugins.read` |
| `plugin.call`（敏感） | `call_plugin_api(plugin_id, method, path, *, query=None, body=None, timeout=30)` → `{plugin_id, method, path, status_code, ok, data}`。`path` 相对 `/api/plugins/{plugin_id}`，按 URL 规则解码一次（参数值里的 `/` 写成 `%2F`） | `plugins.call` |
| `plugin.manage`（敏感） | `set_plugin_enabled(plugin_id, enabled)` → `{plugin_id, is_enabled, is_loaded, changed}`；启用失败抛 `RuntimeError`，内容是原因；不能停用自己，不能在 `on_load` / `on_unload` 里调用 | `plugins.manage` |

`call_plugin_api` 的规则：

- 只能调用目标插件**需要登录**的接口（宿主代为放行，不用带令牌）。宿主自己的接口、`public=True` 的接口、标了 `plugin_api: False` 的接口（见 §5.5）都调不到；不能调用自己，不能循环调用，一条调用链最多 3 个插件。
- 目标接口返回 4xx / 5xx 不抛异常：`ok=False`，`data` 是它返回的内容；空响应 `data=None`。没有匹配的接口抛 `LookupError`，方法不对或插件没启用抛 `ValueError`。
- 请求体只能是 JSON，最大 512 KiB；表单和文件上传接口调不了。流式（SSE）/ 二进制响应抛 `NotImplementedError`；响应超过 1 MiB 时 `truncated=True`，JSON 内容不返回。
- `timeout` 为 1–60 秒。GET 超时会取消并抛 `TimeoutError`；写操作超时**不取消**，留在后台跑完，返回 `timed_out=True`、`status_code=None`——结果未知，先查状态再决定，不要直接重试。
- 不要在 `on_load` 里依赖其他插件：宿主启动时逐个加载，目标可能还没加载好（调用抛 `ValueError`）。用到时再调用，或订阅 `on_startup`（全部加载完后发一次；之后才启用的插件收不到）。

---

#### `fs.read` / `fs.write` — 文件存储

通过 `context.get_fs()` 获取 `FileProxy`。所有操作限制在 `plugin_data/{plugin_id}/` 目录内，防止路径遍历。

需在 manifest 中声明 `fs.read` 和/或 `fs.write` 权限。

| 方法 | 所需权限 | 说明 |
|------|---------|------|
| `read_bytes(path)` | `fs.read` | 读取文件（二进制） |
| `read_text(path, encoding?)` | `fs.read` | 读取文件（文本，默认 UTF-8） |
| `list_dir(path?)` | `fs.read` | 列出目录内容，返回文件名列表 |
| `exists(path)` | `fs.read` | 检查文件/目录是否存在 |
| `write_bytes(path, data)` | `fs.write` | 写入文件（二进制），自动创建父目录 |
| `write_text(path, data, encoding?)` | `fs.write` | 写入文件（文本），自动创建父目录 |
| `mkdir(path)` | `fs.write` | 创建目录（含父目录） |
| `delete(path)` | `fs.write` | 删除文件（不允许删除目录） |
| `delete_dir(path)` | `fs.write` | 递归删除目录（不能删根目录） |
| `root` | 无 | 属性，返回插件数据目录的绝对路径 |

```python
# 示例：用 FileProxy 存储 JSON 配置
fs = context.get_fs()
fs.write_text("config.json", json.dumps({"key": "value"}))
data = json.loads(fs.read_text("config.json"))
```

---

#### `db.read` / `db.write` — 数据库

通过 `context.get_db()` 获取 `DbProxy`。需在 manifest 中声明 `db.read` 和/或 `db.write` 权限。

| 方法 | 所需权限 | 说明 |
|------|---------|------|
| `query(*args)` | `db.read` | 查询数据库，用法同 SQLAlchemy `session.query()` |
| `add(instance)` | `db.write` | 添加记录 |
| `delete(instance)` | `db.write` | 删除记录 |
| `commit()` | `db.write` | 提交事务 |
| `rollback()` | 无 | 回滚事务，始终可用 |
| `close()` | 无 | 关闭连接，始终可用 |

> **推荐**：大多数插件应优先使用 `FileProxy` (`fs.read/fs.write`) 存储自身数据（如模板、配置），仅在需要查询宿主数据表时才使用 `DbProxy`。

> **🔒 安全策略 — 表级白名单**
>
> `DbProxy` 采用**白名单机制**，插件只能访问以下 11 张运营数据表。查询或写入其他表会抛出 `PermissionError`。
>
> 被禁止的表包括：`users`、`permissions`、`user_permissions`（认证域）、`drive_configs`（含凭证）、`custom_jobs`（用户代码）、`installed_plugins`（安装路径）。
>
> 网盘配置请使用 `context.list_drives()` 获取脱敏摘要。

**插件可访问的表：**

| 表名 | 导入路径 | 说明 |
|------|---------|------|
| `quota_usage` | `app.models.quota.QuotaUsage` | 每日配额统计 |
| `upload_tasks` | `app.models.watch.UploadTask` | 上传任务历史 |
| `transfer_tasks` | `app.models.transfer.TransferTask` | 跨盘转存历史 |
| `watch_rules` | `app.models.watch.WatchRule` | 监控规则配置 |
| `upload_targets` | `app.models.watch.UploadTarget` | 上传目标配置 |
| `sync_rules` | `app.models.sync.SyncRule` | 同步规则 |
| `sync_snapshots` | `app.models.sync.SyncSnapshot` | 同步快照 |
| `sync_snapshot_entries` | `app.models.sync.SyncSnapshotEntry` | 快照文件记录 |
| `balance_rules` | `app.models.balance.BalanceRule` | 均衡规则 |
| `balance_rule_members` | `app.models.balance.BalanceRuleMember` | 均衡组成员 |
| `scheduler_runs` | `app.models.scheduler_state.SchedulerJobRun` | 定时任务执行历史 |

<details>
<summary><b>📦 可访问表的字段详情（点击展开）</b></summary>

> **⚠️ 耦合警告**：直接 `import` 宿主模型会耦合内部实现，宿主表结构升级时插件可能需要跟着改。优先使用 `PluginContext` 提供的高级 API（如 `list_drives()`），仅在需要查询细粒度数据时才走 `DbProxy`。

**导入方式：**

```python
from app.models.watch import WatchRule, UploadTarget, UploadTask
from app.models.transfer import TransferTask
from app.models.sync import SyncRule, SyncSnapshot, SyncSnapshotEntry
from app.models.balance import BalanceRule, BalanceRuleMember
from app.models.quota import QuotaUsage
from app.models.scheduler_state import SchedulerJobRun
```

---

##### 监控规则 — `watch_rules`

| 列 | 类型 | 说明 |
|---|---|---|
| `id` | `int` PK | 规则 ID |
| `name` | `str(100)` | 规则名称 |
| `local_path` | `str(500)` | 监控的本地目录路径 |
| `exclude_patterns` | `str(500)?` | 排除的文件模式（glob） |
| `delete_excluded` | `bool` | 是否删除被排除的文件 |
| `existing_files_policy` | `str(20)` | 启动时已存在文件的处理策略：`keep` / `upload` |
| `post_action` | `str(20)` | 上传后处理：`keep` / `delete` / `move` |
| `archive_path` | `str(500)?` | move 模式的归档路径 |
| `is_enabled` | `bool` | 是否启用 |

**关系**：`WatchRule.targets` → `List[UploadTarget]`（1:N）

##### 上传目标 — `upload_targets`

| 列 | 类型 | 说明 |
|---|---|---|
| `id` | `int` PK | 目标 ID |
| `watch_rule_id` | `int` FK | 所属监控规则 |
| `target_type` | `str(20)` | `"drive"` 单盘 / `"balance_group"` 均衡组 |
| `drive_config_id` | `int?` | 单盘模式的网盘 ID |
| `balance_rule_id` | `int?` | 均衡组模式的规则 ID |
| `remote_path` | `str(500)` | 远程上传路径 |
| `is_enabled` | `bool` | 是否启用 |

##### 上传任务 — `upload_tasks`

| 列 | 类型 | 说明 |
|---|---|---|
| `id` | `int` PK | 任务 ID |
| `watch_rule_id` | `int` | 所属监控规则 |
| `drive_config_id` | `int?` | 目标网盘 |
| `upload_target_id` | `int?` | 对应的 UploadTarget |
| `local_path` | `str(500)` | 本地文件路径 |
| `remote_path` | `str(500)` | 远程路径 |
| `status` | `str(20)` | `pending` / `running` / `success` / `failed` / `skipped` / `quota_pending` |
| `file_size` | `int` | 文件大小（字节） |
| `file_mtime` | `float` | 文件修改时间戳 |
| `quota_reserved` | `bool` | 是否已预扣配额 |
| `error_message` | `text?` | 失败原因 |
| `retry_count` | `int` | 重试次数 |
| `origin_type` | `str(20)` | 来源类型 `"watcher"` / `"reconcile"` |
| `created_at` / `completed_at` | `datetime` | 创建/完成时间 |

---

##### 跨盘转存 — `transfer_tasks`

| 列 | 类型 | 说明 |
|---|---|---|
| `id` | `int` PK | 任务 ID |
| `source_drive_id` | `int` | 源网盘 |
| `target_drive_id` | `int?` | 目标网盘（均衡组时为空） |
| `source_path` / `target_path` | `str(500)` | 源/目标路径 |
| `source_file_id` | `str(200)?` | 源文件 ID |
| `filename` | `str(300)` | 文件名 |
| `status` | `str(20)` | `pending` / `running` / `downloading` / `uploading` / `success` / `failed` / `quota_pending` |
| `file_size` | `int` | 文件大小 |
| `source_mtime` | `float?` | 源文件修改时间 |
| `bytes_transferred` | `int` | 已传输字节 |
| `quota_reserved` | `bool` | 是否已预扣配额 |
| `error_message` | `text?` | 失败原因 |
| `sync_rule_id` | `int?` | 关联的同步规则（由同步触发时） |
| `balance_rule_id` | `int?` | 关联的均衡规则 |
| `origin_type` | `str(20)` | `"manual"` / `"sync_mirror"` / `"sync_one_way"` 等 |
| `created_at` / `completed_at` | `datetime` | 创建/完成时间 |

---

##### 同步规则 — `sync_rules`

| 列 | 类型 | 说明 |
|---|---|---|
| `id` | `int` PK | 规则 ID |
| `name` | `str(100)` | 规则名称 |
| `source_drive_id` | `int` | 源网盘 |
| `target_type` | `str(20)` | `"drive"` / `"balance_group"` |
| `target_drive_id` | `int?` | 目标网盘 |
| `balance_rule_id` | `int?` | 均衡组 ID |
| `source_path` / `target_path` | `str(500)` | 源/目标路径 |
| `sync_direction` | `str(20)` | `mirror` / `one_way` / `bidirectional` |
| `sync_scope` | `str(20)` | `full` / `incremental` |
| `conflict_policy` | `str(20)` | `newer_wins` / `source_wins` / `target_wins` / `keep_both` |
| `cron_expr` | `str(100)?` | CRON 表达式（定时同步） |
| `is_enabled` | `bool` | 是否启用 |
| `last_synced_at` | `datetime?` | 上次同步时间 |

**关系**：`SyncRule.snapshots` → `List[SyncSnapshot]`

##### 同步快照 — `sync_snapshots` / `sync_snapshot_entries`

`SyncSnapshot`：

| 列 | 类型 | 说明 |
|---|---|---|
| `id` | `int` PK | 快照 ID |
| `sync_rule_id` | `int` | 所属同步规则 |
| `is_latest` | `bool` | 是否为最新快照 |
| `change_token` | `str(200)?` | Changes API token |
| `created_at` | `datetime` | 快照创建时间 |

`SyncSnapshotEntry`（快照内的文件记录）：

| 列 | 类型 | 说明 |
|---|---|---|
| `id` | `int` PK | 条目 ID |
| `snapshot_id` | `int` | 所属快照 |
| `relative_path` | `str(500)` | 相对路径 |
| `file_id` | `str(200)` | 文件 ID |
| `file_size` | `int` | 文件大小 |
| `modified_at` | `float?` | 修改时间戳 |

---

##### 负载均衡 — `balance_rules` / `balance_rule_members`

`BalanceRule`：

| 列 | 类型 | 说明 |
|---|---|---|
| `id` | `int` PK | 规则 ID |
| `name` | `str(100)` | 规则名称 |
| `strategy` | `str(20)` | `round_robin` / `quota_first` / `weighted` |
| `is_enabled` | `bool` | 是否启用 |

**关系**：`BalanceRule.members` → `List[BalanceRuleMember]`

`BalanceRuleMember`：

| 列 | 类型 | 说明 |
|---|---|---|
| `id` | `int` PK | 成员 ID |
| `balance_rule_id` | `int` | 所属规则 |
| `drive_config_id` | `int` | 网盘配置 ID |
| `weight` | `float` | 权重（weighted 策略使用） |
| `is_enabled` | `bool` | 是否启用 |

---

##### 每日配额 — `quota_usage`

| 列 | 类型 | 说明 |
|---|---|---|
| `id` | `int` PK | 记录 ID |
| `drive_config_id` | `int` | 网盘配置 ID |
| `usage_date` | `date` | 日期（每日每盘一行） |
| `bytes_used` | `int` | 当日已上传字节数 |
| `upload_count` | `int` | 当日成功上传文件数 |
| `failed_count` | `int` | 当日失败次数 |

**唯一约束**：`(drive_config_id, usage_date)`

> 💡 历史记录不会自动清理，可按日期范围查询用量趋势。

```python
# 示例：查询某网盘最近 7 天的上传用量
from datetime import date, timedelta
from app.models.quota import QuotaUsage

db = context.get_db()
week_ago = date.today() - timedelta(days=7)
rows = db.query(QuotaUsage).filter(
    QuotaUsage.drive_config_id == 1,
    QuotaUsage.usage_date >= week_ago,
).order_by(QuotaUsage.usage_date).all()

for r in rows:
    print(f"{r.usage_date}: {r.bytes_used / 1024**3:.1f} GB, {r.upload_count} files")
db.close()
```

---

##### 定时任务执行历史 — `scheduler_runs`

| 列 | 类型 | 说明 |
|---|---|---|
| `id` | `int` PK | 记录 ID |
| `job_id` | `str(128)` | 任务 ID |
| `job_name` | `str(255)` | 任务名称 |
| `ran_at` | `datetime` | 执行时间 |
| `success` | `bool` | 是否成功 |
| `error` | `text?` | 错误信息 |

> 自动保留每个 job 最近 10 条执行记录。

</details>


#### 数据模型

**`FileInfo`** — 文件/目录信息，`list_files` / `upload_file` 等方法的返回类型。

| 字段 | 类型 | 必选 | 说明 |
|------|------|------|------|
| `id` | `str` | ✅ | 文件/目录的唯一 ID |
| `name` | `str` | ✅ | 文件名或目录名 |
| `size` | `int` | ✅ | 文件大小（字节），目录为 `0` |
| `is_dir` | `bool` | ✅ | `True` 表示目录 |
| `mime_type` | `str` | ❌ | MIME 类型，如 `"image/png"` |
| `parent_id` | `str` | ❌ | 父目录 ID |
| `modified_at` | `float` | ❌ | 最后修改时间（Unix 时间戳） |
| `target_id` | `str` | ❌ | 快捷方式指向的实际文件 ID（Google Drive 专用） |

**`ChangeItem`** — 文件变更记录，`list_changes` 的返回类型。

| 字段 | 类型 | 必选 | 说明 |
|------|------|------|------|
| `file_id` | `str` | ✅ | 文件 ID |
| `name` | `str` | ✅ | 文件名 |
| `relative_path` | `str` | ✅ | 相对于同步根路径的路径 |
| `size` | `int` | ✅ | 文件大小（字节），默认 `0` |
| `modified_at` | `float` | ❌ | 最后修改时间（Unix 时间戳） |
| `removed` | `bool` | ✅ | `True` 表示文件被删除，默认 `False` |

### 3. 实现 PluginInterface

```python
# main.py
import sys
from pathlib import Path

# 让同目录模块可被导入（必须，因为框架用 spec_from_file_location 加载）
_plugin_dir = str(Path(__file__).parent)
if _plugin_dir not in sys.path:
    sys.path.insert(0, _plugin_dir)

from app.plugin.base import HookContext, PluginContext, PluginInterface, PluginMeta
```

插件类必须继承 `PluginInterface` 并实现以下方法：

| 方法 | 签名 | 说明 |
|------|------|------|
| `get_meta` | `() → PluginMeta` | 返回插件元信息 |
| `on_load` | `(context: PluginContext) → None` | 插件启用时调用，在此注册钩子和路由。抛异常或被取消时，已注册的事件订阅、钩子、路由、定时任务都会撤掉，context 作废（不会调 `on_unload`，自己打开的文件 / 连接要在 `on_load` 里自行清理）；下次启用会从磁盘重新导入插件。最长 30 秒 |
| `on_unload` | `() → None` | 插件禁用/卸载时调用，清理自身资源。最长 30 秒 |

`on_load` / `on_unload` 超过 30 秒会被取消：`on_load` 按启用失败处理，`on_unload` 没做完的清理不再继续（宿主注册的东西照常撤掉）。连服务器、首次导入这类耗时的事放到后台任务或 `register_job` 里做。DevRT 不限时，要自己留意。

```python
import json
from pathlib import Path


def on_before_rename(ctx: HookContext):
    # 钩子 handler：模块级的同步函数（在宿主的独立进程里执行，见「context.hooks」）
    return ctx


class MyPlugin(PluginInterface):

    def __init__(self):
        self._context = None
        # 从 manifest.json 读取元数据（唯一真相源）
        manifest_path = Path(__file__).parent / "manifest.json"
        with open(manifest_path, "r", encoding="utf-8") as f:
            self._meta = PluginMeta(**json.load(f))

    def get_meta(self) -> PluginMeta:
        return self._meta

    async def on_load(self, context: PluginContext) -> None:
        self._context = context

        # 注册钩子
        context.hooks.register(
            "before_rename",
            on_before_rename,
            plugin_id=context.plugin_id,
        )

        # 注册路由（可选）
        from fastapi import APIRouter
        router = APIRouter()

        @router.get("/hello")
        async def hello():
            return {"message": "hello from my plugin"}

        context.register_router(router, prefix="/my-plugin", tags=["我的插件"])
        context.logger.info("[MyPlugin] Loaded")

    async def on_unload(self) -> None:
        if self._context:
            self._context.logger.info("[MyPlugin] Unloaded")
        self._context = None
```

### 4. 关键 API

#### context.hooks — 钩子注册

```python
# 注册
context.hooks.register(hook_name, handler, plugin_id=context.plugin_id, priority=100)

# handler：模块级的同步函数
def handler(ctx: HookContext) -> Optional[HookContext]:
    # ctx.data 是可读写的字典
    # 返回 ctx 表示修改了数据，返回 None 表示不修改
    ...

# 需要插件目录等参数时，用 functools.partial 绑定（绑定的值也要能 pickle）
context.hooks.register("after_upload", functools.partial(on_upload, str(context.get_fs().root)),
                       plugin_id=context.plugin_id)
```

handler 在宿主的独立进程池里执行（插件出错或卡住不会拖垮宿主），因此：

- 必须是**可 pickle 的模块级同步函数**：`async def`、绑定方法、闭包、lambda 都不行；进程里拿不到 `context`，需要的东西用 `functools.partial` 绑定。
- 单次最长 30 秒；**连续失败 3 次插件会被自动禁用**，handler 内部要自己捕获异常。
- 写日志用 `ctx.logger`（见下文「日志」）。Python 自带的 `logging` 在这个进程里没人收集，只会打印到运行 DriveCat 的终端。

**可用钩子：**

| 钩子 | 触发时机 | 所需权限 |
|------|---------|---------|
| `before_upload` / `after_upload` | 上传前 / 上传成功后 | `drive.upload` |
| `after_transfer` | 单个文件转存成功后（含文件夹内、同步内的文件） | `drive.upload` |
| `after_folder_transfer` | 文件夹转存整批全部成功后 | `drive.upload` |
| `before_rename` / `after_rename` | 重命名前后 | `drive.rename` |
| `before_sync` | 同步前 | `drive.sync` |
| `after_sync` | 一轮同步的文件全部成功后（没有新文件的轮次不触发） | `drive.sync` |
| `on_file_detected` | 检测到文件 | `file.read` |
| `on_startup` / `on_shutdown` | 系统启停（`on_startup` 的 data 带 `version`） | 无 |
| `on_error` | 失败 / 错误发生，`data["source"]` 区分来源（见下） | 无 |

> `after_*` 只代表成功，失败一律走 `on_error`，`data["source"]` 取值：`upload`（上传失败）、`transfer`（单个转存失败）、`folder_transfer`（文件夹转存有文件失败）、`sync_run`（同步一轮有文件失败，或中途出错时 `aborted=True`）、`sync`（同步扫描失败 / 中途出错）、`drive_auth`（网盘凭证失效）；`data["message"]` 为错误说明。`after_transfer` / `after_folder_transfer` / `after_sync` / `on_error` 在后台逐条分发，不阻塞业务流程。
> `after_upload` 与 `after_transfer` 成功时均透传目标文件结果元数据：`result_file_id`、`result_parent_id`、`result_content_hash`（小写 40 位 SHA1）、`result_download_id`（115 为 pickcode）；驱动未返回或旧宿主时为 `None` / 缺失。

#### 能力探测 — context.api_version / context.capabilities

```python
caps = getattr(context, "capabilities", frozenset())   # 旧版宿主没有这两个属性
if "events" in caps:
    ...
version = getattr(context, "api_version", 1)            # 当前为 3
```

capability 全集：`public_router`、`events`、`context_revocation`、`drive.list_files_page`、`drive.search_files`、
`drive.get_ancestors`、`drive.move`、`drives.health`、`drives.daily_quota`、`balance_rules.list`、`logs.query`、
`tasks.progress`、`tasks.activity`、`tasks.cancel`、`tasks.retry`、`transfer.create`、`sync.rules`、`watcher.rules`、
`scheduler.jobs`、`uninstall_purges_data`（卸载插件时宿主一并删除 `plugin_data/<插件ID>/`）、
`plugins.read`、`plugins.call`、`plugins.manage`、`events.plugin_emit`（后 4 个从 `api_version` 3 起有）。
建议缺能力时降级（隐藏对应功能、页面提示升级），不要直接报错。

**context 吊销**（`context_revocation`）：插件禁用 / 卸载后，宿主依次调用 `on_unload` → 注销钩子 → 摘路由 → 吊销 context。
吊销后 context 的能力方法和已拿到的 `DriveProxy` 一律抛 `PermissionError`，事件订阅全部退订（`context.revoked` 为 `True`）。

#### context.events — 主进程事件总线（`events`）

事后只读的通知可以直接在主进程订阅，不受钩子"可 pickle 模块级函数、连续失败 3 次自动禁用"的限制：

```python
async def on_error(event):
    # event = {"name", "ts"（UTC ISO）, "seq"（进程内递增）, "dropped"（本插件累计因队列满丢弃的条数）, "data"}
    ...

unsubscribe = context.events.subscribe("on_error", on_error)   # 返回退订函数
```

| 事件 | 订阅所需权限（任一） |
|------|------|
| `after_upload` / `after_transfer` / `after_folder_transfer` | `drive.upload` 或 `task.read` |
| `after_sync` | `drive.sync` 或 `task.read` |
| `on_error` / `on_startup` / `on_shutdown` | 无 |
| `plugin_event`（其他插件用 `context.events.emit` 上报的，见下） | `plugin.read` |

- `data` 与同名钩子相同（见上表），每个 handler 拿一份深拷贝。
- `async` handler 在主事件循环上执行（不要做阻塞 IO，用 `asyncio.to_thread`）；普通函数每次在一个临时守护线程里执行（同一插件的事件依次处理，不并发）。
- 每个插件一个有界队列（1000 条，满了丢最旧的并累加 `dropped`；`dropped` 比上一条大说明中间丢过事件）；单条处理最长 30 秒——普通函数返回协程时，线程执行和等协程共用这 30 秒。
- 超时的普通函数线程没法强行结束：每个插件最多容忍 2 个超时后仍没返回的线程，到上限后跳过该插件的普通函数 handler 并记日志（计数停用再启用也不清零）；起不了新线程时这条事件跳过。
- 宿主启动时就把总线绑定到主事件循环：在 `on_load` 里从工作线程或临时事件循环订阅也可以；`on_startup` 只在宿主启动加载插件后发一次。

##### 上报自己的事件 — context.events.emit（`events.plugin_emit`）

插件里发生了值得关注的事，可以上报给订阅了 `plugin_event` 的插件。MCP 桥接就靠它把事件转给 AI，需要时唤醒常驻 Agent。不需要任何权限：

```python
if "events.plugin_emit" in getattr(context, "capabilities", frozenset()):
    context.events.emit("sync.failed", "3 个文件同步失败", level="error", data={"rule_id": 5})
```

| 参数 | 说明 |
|------|------|
| `kind` | 事件类型，字母、数字和 `_ . -`，最多 64 个字符 |
| `summary` | 一句话说明，压成一行，超过 300 字截断 |
| `data` | 附加数据，能转成 JSON 的 dict，最多 8 KiB。不要放密码、令牌 |
| `level` | `info`（默认）/ `warning` / `error` |
| `wake` | 是否需要 AI 马上处理。默认 `warning` / `error` 需要、`info` 只记录；传 `True` / `False` 可以覆盖 |

- 参数不对抛 `ValueError`。每个插件最多连发 10 条，之后每 10 秒 1 条，超出的丢弃并返回 `False`，不抛异常。
- 来源（`plugin_id`、`plugin_name`）由宿主填写。订阅方收到的 `data` 是 `{plugin_id, plugin_name, kind, summary, level, wake, data}`；自己上报的事件不会发回给自己。
- MCP 桥接对每个插件每小时最多唤醒 3 次，超出的只记录。请只在真的需要处理时唤醒，不要每个文件报一条。

#### context.list_drives() — 枚举网盘配置

```python
# 需声明 drive.config.list 权限
drives = context.list_drives()
# → [{"id": 1, "name": "我的115", "drive_type": "115", "is_active": True}, ...]
```

#### context.get_drive() — 获取网盘实例

```python
# 返回 DriveProxy，只允许调用 manifest 中声明权限对应的方法
drive = await context.get_drive(drive_config_id)

# 例：声明了 drive.list + drive.rename
await drive.list_files(parent_id)   # ✅
await drive.rename(file_id, name)   # ✅
await drive.delete(file_id)         # ❌ PermissionError
```

#### context.register_router() — 注册 API 路由

```python
context.register_router(router, prefix="/my-route", tags=["标签"])
# 最终路径: /api/plugins/{plugin_id}/my-route/...
# 默认要求登录（与宿主接口一致）；确需免登录的接口（如接收外部 webhook）单独建路由器：
context.register_router(hook_router, prefix="/webhook", public=True)
```

#### context.get_fs() — 获取文件存储代理

```python
# 需声明 fs.read 和/或 fs.write 权限
fs = context.get_fs()

# 读写 JSON
if fs.exists("templates.json"):
    data = json.loads(fs.read_text("templates.json"))
fs.write_text("templates.json", json.dumps(data, ensure_ascii=False))

# 存储路径：plugin_data/{plugin_id}/templates.json
```

#### context.get_db() — 获取数据库代理

```python
# 需声明 db.read 和/或 db.write 权限
db = context.get_db()
results = db.query(SomeModel).all()  # 需 db.read
db.add(record)                       # 需 db.write
db.commit()
db.close()
```

#### 日志 — context.logger / ctx.logger

插件只通过宿主给的 logger 写日志，用法与 loguru 相同（带参数时 `{}` 按 `str.format` 填充）：

```python
# 主程序里（on_load、路由、定时任务）
context.logger.info("已同步 {} 个文件", count)

# 事件处理（钩子 handler）里：info / debug / warning / error / exception
def on_upload(ctx):
    try:
        ...
    except Exception:
        ctx.logger.exception("处理 {} 失败", ctx.get("filename"))  # 附带异常堆栈
```

- **来源由宿主写死**为 `plugin/<插件ID>`：日志页「模块」显示为「插件:<插件名称>」，可按插件筛选；插件管理页的「日志」按钮只看这个插件的日志（最近 200 条）。
- 消息和异常堆栈里的**换行会转义成 `\n`**（插件写不出伪造的日志行），多行内容显示为一行。
- `ctx.logger` 的日志在事件处理结束后由宿主带回主程序写出，时间是写出时间；单次最多记 100 条，超出的只记条数；事件处理超时或进程崩溃时，这一次的日志会丢失（宿主另记一条失败）。
- **兼容旧版宿主**：旧版 DriveCat 的 `ctx` 没有 `logger`，主程序日志的来源也只是代码位置（所以消息前加 `[插件名]` 仍有用）。事件处理里这样退回，本地 Dev Runtime 也走这条路：

```python
import logging

def hook_log(ctx):
    """新版宿主用 ctx.logger（进 DriveCat 日志）；旧版没有，退回 logging（只到终端）。"""
    return getattr(ctx, "logger", None) or logging.getLogger(__name__)
```

### 5. UI 插件开发

除了后端钩子和路由，插件还可以提供前端 UI，嵌入到 DriveCat 的文件浏览器等界面中。

#### 5.1 manifest.json 中的 `ui` 字段

```json
{
  "name": "我的插件",
  "version": "1.0.0",
  "author": "YourName",
  "description": "插件功能描述",
  "hooks": ["before_rename"],
  "permissions": ["drive.list", "drive.rename"],
  "source": "official",
  "source_url": "https://github.com/Bespertrijun/drivecat-official-plugins",
  "changelog": "v1.0.0: 初始版本",
  "entry": "main.MyPlugin",
  "ui": {
    "mode": "iframe",
    "entry": "ui/index.html",
    "hooks": [
      {
        "position": "file.context_menu",
        "label": "我的操作",
        "icon": "CreateOutline",
        "match": {}
      }
    ]
  }
}
```

| 字段 | 说明 |
|------|------|
| `ui.mode` | 目前只支持 `"iframe"` |
| `ui.entry` | 入口 HTML 文件，相对于插件目录 |
| `ui.hooks` | UI 挂载点列表 |
| `ui.hooks[].position` | 挂载位置：`"file.context_menu"` (右键菜单)、`"dashboard.widget"` (仪表盘卡片) |
| `ui.hooks[].label` | 菜单/按钮文字 |
| `ui.hooks[].icon` | ionicons5 图标名，如 `"CreateOutline"` |
| `ui.hooks[].match` | 过滤/分流条件。右键菜单用 `{"is_dir": true}` 过滤文件类型；仪表盘用 `{"card": "xxx"}` 区分多卡（见下文）。右键菜单另有两个特殊键（见下表） |
| `ui.hooks[].entry` | 可选，覆盖 `ui.entry`，让同一插件的不同菜单打开不同页面（如 `"ui/share.html"`） |

**右键菜单 `match` 的特殊键：**

| 键 | 取值 | 说明 |
|------|------|------|
| `drive_type` | 字符串或字符串数组，如 `"115"`、`["115", "google"]` | 只在当前网盘类型匹配时显示 |
| `multi` | `true` | 允许多选时触发；此时其他文件属性条件（如 `is_dir`）要求**所有**选中项都满足。未声明 `multi` 的菜单多选时显示但置灰 |

其余键与文件属性做等值匹配（如 `{"is_dir": true}`）。示例：

```json
"hooks": [
  { "position": "file.context_menu", "label": "创建分享", "match": { "drive_type": "115", "multi": true }, "entry": "ui/share.html" },
  { "position": "file.context_menu", "label": "导入到此目录", "match": { "drive_type": "115", "is_dir": true }, "entry": "ui/import.html" }
]
```

#### 5.2 仪表盘多卡插件 (`dashboard.widget`)

一个插件可注册多个 `dashboard.widget` hook，每个 hook 用 `match.card` 区分卡片类型。宿主为每张卡片创建独立 iframe，通过 `host.init` 的 `context.match.card` 告知插件应渲染哪张卡。

```json
{
  "ui": {
    "mode": "iframe",
    "entry": "ui/index.html",
    "hooks": [
      {
        "position": "dashboard.widget",
        "label": "上传统计",
        "icon": "CloudUploadOutline",
        "match": { "card": "uploads" }
      },
      {
        "position": "dashboard.widget",
        "label": "网盘配额",
        "icon": "ServerOutline",
        "match": { "card": "quotas" }
      }
    ]
  }
}
```

**Widget 模式下宿主与插件的职责分界：**

| 层 | 由谁渲染 | 内容 |
|---|---------|------|
| 卡片壳（`.dash-card`） | 宿主 | border / border-radius / accent bar / padding |
| 卡片头（`.card-head`） | 宿主 | 图标 + label + 插件名 badge |
| 卡片体（`.widget-body`） | 宿主 | 仅是一个 flex 容器，内嵌 `<PluginFrame>` iframe |
| iframe 内容 | 插件 | 图表、数据列表等实际内容 |

插件通过 `context.position` 检测是否处于 widget 模式，并跳过自身的卡片壳和 header 渲染：

```javascript
DriveCat.onInit(function (ctx) {
  if (ctx.position === 'dashboard.widget') {
    document.getElementById('app').classList.add('widget-mode')
  }
  var card = ctx.match && ctx.match.card  // 'uploads' 或 'quotas'
})
```

**Widget 尺寸**：宿主根据 `match.size`（`"small"` / `"medium"` / `"large"`，默认 `"medium"`）决定卡片在 grid 中的大小。`"large"` 会占满整行（`grid-column: 1 / -1`）。

#### 5.3 通信协议 (`drivecat.plugin.v1`)

插件 UI 运行在 iframe 沙箱中，通过 `postMessage` 与宿主通信。协议名：`drivecat.plugin.v1`。

**宿主 → 插件：`host.init`**

插件加载完成后，宿主会发送初始化消息：

```js
{
  protocol: "drivecat.plugin.v1",
  type: "host.init",
  pluginId: "abc123...",
  payload: {
    token: "eyJ...",           // 受限 JWT，30 分钟有效；到期前宿主会用 host.token 推新令牌
    token_expires_in: 1800,    // 令牌剩余秒数（新版宿主）
    theme: "dark",             // "dark" 或 "light"
    cssVars: {                 // 宿主当前 CSS 变量
      "--dc-primary": "#6c63ff",
      "--dc-bg-card": "#16213e",
      "--dc-text-primary": "#e0e0e0",
      // ... 完整列表见下方
    },
    context: {                 // 业务上下文
      plugin_id: "abc123...",
      drive_id: 1,             // 当前网盘 ID
      drive_type: "115",       // 当前网盘类型（右键菜单入口）
      parent_id: "0",          // 当前目录 ID
      selected_file: {         // 右键的那一项（可能为 null）
        id: "file_id",
        name: "文件名",
        is_dir: false,
      },
      selected_files: [        // 右键菜单入口：多选时为全部选中项，否则只有右键的那一项
        { id: "file_id", name: "文件名", is_dir: false },
      ]
    }
  }
}
```

**宿主注入的 CSS 变量：**

| 变量 | 用途 |
|------|------|
| `--dc-primary` | 主色 |
| `--dc-primary-hover` | 主色悬停态 |
| `--dc-bg-card` | 卡片背景 |
| `--dc-bg-elevated` | 提升层背景 |
| `--dc-bg-surface` | 页面底色 |
| `--dc-text-primary` | 主文本色 |
| `--dc-text-secondary` | 次要文本色 |
| `--dc-text-tertiary` | 辅助文本色 |
| `--dc-border` | 边框色 |
| `--dc-error` | 错误色 |
| `--dc-success` | 成功色 |
| `--dc-warning` | 警告色 |

**宿主 → 插件：`host.token`（令牌续期）**

插件令牌 30 分钟有效。新版宿主在到期前 5 分钟自动重签并推送；插件发 `plugin.token.request` 时也会回复：

```js
{ protocol: "drivecat.plugin.v1", type: "host.token", pluginId: "abc123...",
  payload: { token: "eyJ...", expires_in: 1800 } }
// 主登录也已失效、重签失败时：payload: { token: null, error: "unauthorized" }
```

收到后用新令牌替换旧的；不会重新触发 `host.init`。宿主只向同源的插件页面发送这两条消息，插件也只应接受来自父窗口（`event.source === window.parent`）的宿主消息。

**插件 → 宿主：**

| 消息类型 | payload | 说明 |
|---------|---------|------|
| `plugin.toast` | `{ message, type }` | 在宿主显示 toast。`type` 可选 `"info"` / `"success"` / `"error"` / `"warning"` |
| `plugin.resize` | `{ height }` | 通知宿主调整 iframe 高度 |
| `plugin.close` | — | 通知宿主关闭插件面板 |
| `plugin.token.request` | — | 请求新的插件令牌（接口返回 401 时），宿主用 `host.token` 回复。10 秒内重复请求只会重发当前令牌 |

#### 5.4 使用共享 SDK

本仓库提供了 `plugins/_shared/sdk.js`，封装了上述通信协议。引入后即可使用：

```html
<script src="../_shared/sdk.js"></script>
<script>
  // 初始化回调
  DriveCat.onInit(function (ctx) {
    console.log(ctx.drive_id, ctx.parent_id, ctx.selected_file)
  })

  // API 调用（自动带 token 鉴权，令牌过期时自动续期重试）
  DriveCat.api('POST', '/my-plugin/action', { key: 'value' })
    .then(function (res) { /* ... */ })

  // 需要原始 Response（流式响应、自己解析错误信息）时用 DriveCat.fetch，同样自动续期
  DriveCat.fetch('/my-plugin/stream', { method: 'POST', body: '{}' })
    .then(function (resp) { /* resp.body.getReader() ... */ })

  // 宿主 toast
  DriveCat.toast('操作成功', 'success')

  // 调整 iframe 高度
  DriveCat.resize()

  // 关闭插件面板
  DriveCat.close()
</script>
```

SDK 会自动处理：
- `host.init` 握手和 token 管理
- CSS 变量注入（宿主主题同步）
- API 请求鉴权（Bearer token）
- 令牌续期：接收 `host.token`；`DriveCat.api` / `DriveCat.fetch` 遇到 401 时向宿主要新令牌并重试一次

自己拼请求时用 `DriveCat.getToken()` 在每次请求前取令牌，**不要缓存在自己的变量里**（会被续期替换）；遇到 401 可调用 `DriveCat.refreshToken()`（返回 Promise，拿到新令牌后再重试）。旧版 SDK 只在 `host.init` 时拿一次令牌，页面打开 30 分钟后请求会失败——插件随新版 SDK 重新打包即可。

#### 5.5 插件 API 路由

插件在 `on_load` 中通过 `context.register_router()` 注册的路由，最终路径为：

```
/api/plugins/{plugin_id}/{prefix}/...
```

UI 端通过 `DriveCat.api(method, path, body)` 调用，`path` 只需写 `/{prefix}/...` 部分。

**鉴权**：宿主默认要求这些路由登录——正式用户 token，或插件页面里 SDK 自动带上的插件 token（只能访问本插件自己的路由，访问其他插件返回 403）。插件页面里请用 `DriveCat.api` / `DriveCat.fetch` 调接口；确需自己用 `fetch` 时，每次请求前用 `DriveCat.getToken()` 取令牌（`Authorization: Bearer <token>`）。插件令牌绑定签发它的登录会话，用户退出登录或修改密码后立即失效。

- 确实需要免登录的接口（如接收外部服务回调），把它们放进单独的路由器，用 `register_router(router, prefix, public=True)` 注册；插件必须自己校验请求来源（签名、密钥等），宿主会记一条警告日志。
- 旧版宿主不会替插件加鉴权。官方插件都在路由器上再挂一层 `Depends(get_current_user)`（见各插件 `main.py` 的 `_auth_dependencies()`），保证在旧版宿主上同样需要登录；同一请求里 FastAPI 只执行一次，不会重复校验。

**被其他插件调用**：宿主 `api_version >= 3` 时，有 `plugin.call` 权限的插件（如 MCP 桥接，背后是 AI）可以调用你的插件里需要登录的接口，等同于用户在页面上操作：

- 不想被这样调用的接口（管理密钥、导出凭证、不可恢复的删除等），在路由上写 `openapi_extra={"plugin_api": False}`，它就不会出现在接口清单里，也调不到：

  ```python
  @router.get("/export-key", openapi_extra={"plugin_api": False})
  ```

  `include_in_schema=False` 只是不列进清单，知道地址仍能调用，不能用来禁止。

- 写好 `summary`（或函数的 docstring）和请求体模型：AI 靠它们判断接口做什么、参数怎么传。
- 需要区分来源时看 `get_current_user` 的返回值：跨插件调用得到的是占位用户，`getattr(user, "is_internal_plugin_call", False)` 为 `True`（登录用户没有这个属性），`username` 为 `plugin:<调用方插件 ID>`。
- 返回配置的接口不要带密码、令牌原文，返回「是否已设置」即可；保存时把「没有传密码」当作保留原值。
- **目标地址变了，不能沿用已保存的密码 / 令牌。** 保存配置时，如果服务地址的 origin（协议 + 主机 + 端口）和原来不同，又没有重新填写凭证，应当拒绝或清空旧凭证。否则只要把地址改成别人的服务器，就能把保存的密码骗过去。「测试连接」这类接受临时地址的接口也一样。

### 6. 注意事项

- **禁止相对导入** — 框架用 `spec_from_file_location` 加载入口模块，无包身份，`from .xxx import` 会报错。同目录模块用绝对导入 `from xxx import` 即可（前提是已将插件目录加入 `sys.path`）。
- **权限最小化** — 只声明实际需要的权限，未声明的方法调用会抛 `PermissionError`。
- **数据存储优先用 FileProxy** — 插件自身数据（模板、配置等）用 `context.get_fs()` 存在 `plugin_data/{plugin_id}/` 下，安全隔离。仅在需要查询宿主数据表时才用 `context.get_db()`。
- **沙箱执行** — 钩子 handler 在进程沙箱中执行：必须是可 pickle 的模块级同步函数，单次最长 30 秒，连续失败 3 次会被自动禁用；日志用 `ctx.logger`（见「日志」）。
- **卸载自动清理** — 框架会自动注销钩子和删除路由，`on_unload` 中只需清理插件自身资源。
- **元数据唯一来源** — `manifest.json` 是插件元数据的唯一真相源。`get_meta()` 应直接读取 manifest，避免硬编码导致版本号、描述等在两处漂移。

### 7. 第三方依赖规范

DriveCat 安装插件时只验证签名并解压 `plugin.zip`，**不会在运行时执行 `pip install`**。插件依赖应遵循以下原则：

1. **优先复用标准库与宿主已有依赖**
   - 宿主已内置 `fastapi`、`pydantic`、`aiohttp`、`apscheduler`、`loguru`、`PyYAML`、`cryptography` 等常用库，可直接导入。
2. **确需额外纯 Python 库时，采用 `_vendor/` 内嵌（Vendor）方式**
   - 将纯 Python 三方库源码放入插件目录下的 `_vendor/`（如 `plugins/my-plugin/_vendor/pypinyin/`），提交至仓库，由 `scripts/build.py` 一并打包并纳入 Ed25519 签名验证，确保离线、NAS、ARM64 等环境开箱即用。
   - **加载方式**：将 `_vendor/` **追加到 `sys.path` 末尾**（使用 `append`，不要 `insert(0, ...)`，避免覆盖宿主库）：
     ```python
     _vendor_dir = str(Path(__file__).resolve().parent / "_vendor")
     if _vendor_dir not in sys.path:
         sys.path.append(_vendor_dir)
     ```
     若钩子 handler 在沙箱子进程中也会用到内嵌库，请确保上述路径注入位于模块顶层或 handler 内，保证子进程加载时同样生效。
3. **内嵌约束**
   - **仅限纯 Python 库**：禁止依赖带 C/C++ 编译扩展（`.so` / `.pyd`）的包（如原生 `OpenCC`），避免跨架构（amd64 / arm64）及宿主 Python 升级时的 ABI 失效问题；此类需求应改用纯 Python 实现或静态词典文件。
   - **禁止内嵌宿主同名核心库**：不得在 `_vendor/` 中放入与宿主同名的包（如 `fastapi`、`pydantic`、`aiohttp`、`sqlalchemy`、`cryptography` 等），防止同进程下污染 `sys.modules` 引发版本冲突。
   - **精简与合规**：保留上游 `LICENSE` 并在插件文档中注明内嵌库版本与来源；移除测试、示例等非运行文件以控制 zip 体积。

## 本地开发与测试（Plugin Dev Runtime）

插件开发者无需安装 DriveCat 主服务，使用内置的 **Plugin Dev Runtime** 即可在本地测试插件 UI 和后端逻辑。

```bash
pip install -r requirements.txt
python devrt/server.py plugins/rename
# → 🐱 Plugin Dev Runtime — http://localhost:9000
```

> **切换插件**：把第一个参数换成目标插件目录即可（如 `python devrt/server.py plugins/dashboard-stats`）。同进程不支持热切换，需重启；想同时跑多个插件，开多个终端 + 不同 `--port`。

打开浏览器即可看到：
- **中央**：插件 UI（iframe 嵌入，自动注入 DriveCat 暗色主题变量）
- **DevTools 面板**：实时显示 Toast、Resize、API 调用日志（默认桌面展开、移动端折叠，header 上的 `DevTools` 按钮随时切换）
- **顶部**：入口模式切换（独立入口 / 右键入口 / 仪表盘卡片）+ 主题切换（深色 / 浅色）

### 入口模式（对应宿主三种 plugin position）

| 模式 | 模拟的宿主位置 | 容器形态 | 适用场景 |
|------|---------------|---------|---------|
| **独立入口（全屏）** | `PluginRuntimeView` (`/plugin-runtime/:id`) | 全宽 iframe，圆角 16px | 用户从插件列表点击进入插件主页面 |
| **右键入口（弹窗）** | `FileBrowser` 的 `n-modal` | 800×85vh modal，圆角 16px | 用户在文件上右键触发 `file.context_menu` |
| **仪表盘卡片** | `dashboard.widget` | dashboard grid 卡片（宿主提供卡片壳） | 仪表盘上的小组件，支持多卡（见 §5.2） |

> 容器尺寸、圆角、阴影、CSS 变量与真实 DriveCat 主应用一一对齐。DevRT 的仪表盘模式同时渲染两张卡片（对应多卡插件的 `uploads` / `quotas`），并支持左右位置互换以验证不同 grid 列宽下的适配效果。

### Dev Runtime 提供的能力

| 能力 | 说明 |
|------|------|
| Mock Drive | 内存虚拟文件系统，含动漫/电影示例文件；每个示例网盘各一份，在一个盘上改名 / 删除不影响其他盘 |
| FileProxy | 真实文件 I/O 沙箱（`devrt_data/{plugin_id}/`） |
| 路由注册 | 插件的 FastAPI 路由正常挂载（没有登录层，`public=True` 不起作用） |
| DriveProxy | 与宿主相同的权限映射；Mock Drive 支持分页 / 搜索 / 祖先链 / 移动 / 删除 / `ensure_dir` |
| 宿主能力方法 | `api_version = 3`、完整 `capabilities`；网盘健康、配额、日志、任务、同步 / 监控规则、定时任务、其他插件及其接口等返回 `devrt/mock_host.py` 的示例数据 |
| 事件总线 | `context.events` 与宿主语义一致；启动时发 `on_startup`、退出时发 `on_shutdown`；`POST /devrt/events/{name}`（body 为 data）手动发事件；`trigger_sync` / `create_transfer` 约 1 秒后自动发 `after_sync` / `after_transfer` |
| SSE 流式 | 支持 `StreamingResponse` |
| iframe 协议 | 完整的 `host.init` / `plugin.toast` / `plugin.resize` / `plugin.close` |
| DevTools 浮层 | 可切换显隐，桌面右侧固定面板、移动端底部抽屉，不挤压 iframe 空间 |
| 响应式断点 | `≤768px` 移动端布局；`≤380px` 小屏（如 iPhone SE）进一步紧凑 |

```bash
# 自定义端口
python devrt/server.py plugins/rename --port 8080
```

> **注意**：`devrt_data/` 已被 `.gitignore` 忽略，不会进入版本控制。

## 构建与发布

```bash
# 正式构建（生成 dist/，_shared/ 自动打入每个插件 zip）
python scripts/build.py

# 本地开发（将 _shared/ 同步到每个插件目录，使 iframe 相对路径可用）
python scripts/build.py --dev

# 签名（可选）
# 设置环境变量 SIGNING_KEY 或放置 keys/private.pem
```

构建后提交并推送，GitHub Pages 自动部署。

> **注意**：`--dev` 生成的 `plugins/*/_shared/` 副本已被 `.gitignore` 忽略，不会进入版本控制。

### 版本号（基于 Git Tag）

版本号完全由 git tag 驱动，**不需要** 在 manifest 中写 `version` 字段。

**Tag 命名规范**：`{插件目录名}/v{semver}`

```bash
# 发布 rename 插件 1.0.0
git tag rename/v1.0.0

# 发布 1.1.0
git tag rename/v1.1.0

# 推送 tag（会自动触发 CI 构建和部署；一次最多 3 个 tag）
git push origin rename/v1.1.0
```

| 操作 | Tag | 构建版本 |
|------|-----|---------|
| `git tag rename/v1.0.0` | `rename/v1.0.0` | `1.0.0` |
| `git tag rename/v1.0.1` | `rename/v1.0.1` | `1.0.1` |
| `git tag rename/v1.1.0` | `rename/v1.1.0` | `1.1.0` |

**没有 tag 的插件会被跳过**，build.py 会提示创建 tag。

构建时 zip 包内的 `manifest.json` 会被自动写入 tag 对应的版本号，运行时 `get_meta()` 返回的版本与市场一致。

### CI 触发机制

GitHub Actions 只在以下两种情况构建和部署（push 到 `main` **不会**触发）：

| 触发条件 | 场景 |
|---------|------|
| push 符合 `*/v*` 的 tag | 新插件/新版本发布，立即上线 |
| Actions 页面手动运行 | 重建所有已有 tag 的插件（如 build.py 本身改了），或补发漏触发的 tag |

每次构建都从**全部 tag** 重新打包，只发布打了 tag 的版本；市场显示的名称、描述、权限和图标也取自各插件的最新 tag，其它插件还没打 tag 的改动不会提前上线。

> **一次推送最多带 3 个 tag。** 超过 3 个时 GitHub 不会为这些 tag 产生推送事件，workflow 一次都不会运行。多个插件一起发版就分批推（每批最多 3 个）；漏了可以在 Actions 页面手动运行 Deploy to GitHub Pages。

**发布的完整流程：**

```bash
# 1. 开发完成，提交并推送 main
git push origin main
# 2. 打 tag（可以同时打多个插件）
git tag dashboard-stats/v1.0.0
git tag notify/v1.0.3
# 3. 推送 tag → CI 自动构建部署（每次最多 3 个，多了分批推）
git push origin dashboard-stats/v1.0.0 notify/v1.0.3
```

### Changelog 自动生成

`build.py` 的 changelog 生成逻辑：

1. `manifest.json` 中手写 `"changelog"` → **最高优先级**（手动 override）
2. 否则 → **自动从两个相邻 tag 之间的 git log 生成**

```
# 假设有两个 tag：rename/v1.0.0 和 rename/v1.1.0
# changelog 内容 = git log rename/v1.0.0..rename/v1.1.0 -- plugins/rename/

- feat: 支持文件夹批量重命名
- fix: 修复预览区不刷新
- refactor: 模板存储改用 FileProxy
```

如果只有一个 tag（首次发布），changelog 包含该 tag 之前的所有 commits。

`index.json` 中还会生成 `versions` 数组，包含所有历史版本及各自的 changelog，供市场前端展示版本选择器。