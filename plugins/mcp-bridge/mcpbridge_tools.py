"""统一工具注册表：MCP tools/list + tools/call 与 REST /v1/tools 共用。

每个工具：名称、权限档（见 mcpbridge_keys.TIERS）、参数模型（pydantic，生成 inputSchema 并校验）、
需要的宿主能力（context.capabilities）、执行函数。

高风险操作分两种，真正执行的工具都标了 destructiveHint，Paseo 来问权限时，无人值守的回合一律拒绝：
- 删除文件、启用会删 / 移本地文件的监控规则、触发已停用或镜像同步、触发 / 恢复自定义任务：第一次调用只生成
  确认单（confirm_token，5 分钟、一次性、绑定密钥与参数），只能通过 confirm_action 执行；
- 调用其他插件的写接口（call_plugin_api）、启停插件（set_plugin_enabled）：没有确认单，密钥有「控制插件」权限
  就立即执行，这一档默认关闭。
"""

import asyncio
import json
import secrets
import time
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Any, Awaitable, Callable, Dict, List, Literal, Optional, Tuple, Type, Union
from urllib.parse import unquote

from pydantic import BaseModel, ConfigDict, Field, ValidationError, field_validator

from mcpbridge_common import (
    ToolError, clip, dumps, find_placeholder, fit_payload, map_exception, redact, redact_text,
)
from mcpbridge_events import events_for_key, wake_filter

MAX_RESULT_CHARS = 20000
CONFIRM_TTL = 300
TIER_LABELS = {"read": "只读诊断", "organize": "网盘整理", "control": "调度控制", "delete": "物理删除",
               "plugin_read": "查看插件", "plugin_control": "控制插件"}


class ArgsError(Exception):
    """参数不合法 / 未知工具：MCP 里回 JSON-RPC -32602，REST 回 400 / 404。"""

    def __init__(self, message: str, unknown_tool: bool = False):
        super().__init__(message)
        self.message = message
        self.unknown_tool = unknown_tool


class Args(BaseModel):
    model_config = ConfigDict(extra="forbid")


def _strip_titles(schema: Any) -> Any:
    if isinstance(schema, dict):
        return {k: _strip_titles(v) for k, v in schema.items() if k != "title"}
    if isinstance(schema, list):
        return [_strip_titles(v) for v in schema]
    return schema


def schema_of(model: Type[BaseModel]) -> Dict[str, Any]:
    schema = _strip_titles(model.model_json_schema())
    schema.setdefault("properties", {})
    schema["type"] = "object"
    return schema


@dataclass
class ToolSpec:
    name: str
    title: str
    tier: str
    description: str
    args: Type[Args]
    run: Callable[["CallCtx", Any], Awaitable[Any]]
    caps: Tuple[str, ...] = ()
    any_caps: Tuple[str, ...] = ()
    annotations: Dict[str, Any] = field(default_factory=dict)


@dataclass
class CallCtx:
    bridge: Any
    key: Dict[str, Any]

    @property
    def context(self) -> Any:
        ctx = self.bridge.context
        if ctx is None:
            raise ToolError("插件已停用", "forbidden")
        return ctx


# ── 确认单 ──


class ConfirmBook:
    def __init__(self, clock: Callable[[], float] = time.monotonic):
        self._clock = clock
        self._items: Dict[str, Dict[str, Any]] = {}

    def _prune(self) -> None:
        now = self._clock()
        for token in [t for t, e in self._items.items() if e["expires"] <= now]:
            self._items.pop(token, None)

    def issue(self, key: Dict[str, Any], tier: str, tool: str, description: str, risk: str,
              run: Callable[[], Awaitable[Any]], preview: Any = None) -> Dict[str, Any]:
        self._prune()
        if len(self._items) > 200:  # 防止无限堆积
            self._items.pop(next(iter(self._items)))
        token = "cf_" + secrets.token_urlsafe(18)
        self._items[token] = {
            "key_id": key["id"], "tier": tier, "tool": tool, "description": description,
            "run": run, "expires": self._clock() + CONFIRM_TTL,
        }
        result = {
            "needs_confirmation": True,
            "tool": tool,
            "risk": risk,
            "description": description,
            "confirm_token": token,
            "expires_in": CONFIRM_TTL,
            "how_to_confirm": "这是高风险操作，尚未执行。请先把 description 和 risk 原样告诉用户并得到明确同意，"
                              "再调用 confirm_action，参数 confirm_token 与 description 原样传回。"
                              "无人值守（自动唤醒）时不要确认，留给用户处理。",
        }
        if preview is not None:
            result["preview"] = preview
        return result

    def take(self, key: Dict[str, Any], token: str, description: str) -> Dict[str, Any]:
        self._prune()
        entry = self._items.get(token)
        if entry is None:
            raise ToolError("确认单不存在或已过期（5 分钟有效、只能用一次），请重新发起操作", "not_found")
        if entry["key_id"] != key["id"]:
            raise ToolError("确认单不属于当前密钥", "forbidden")
        if " ".join(str(description).split()) != " ".join(entry["description"].split()):
            raise ToolError(
                "description 与确认单不一致，请原样传回发起操作时返回的 description：" + entry["description"],
                "invalid_params",
            )
        self._items.pop(token, None)
        return entry


# ── 小工具 ──


def _iso(ts: Any) -> Any:
    if isinstance(ts, (int, float)) and ts > 0:
        try:
            return datetime.fromtimestamp(ts, timezone.utc).isoformat(timespec="seconds")
        except (OverflowError, OSError, ValueError):
            return ts
    return ts


def _file(f: Any, with_location: bool = False) -> Dict[str, Any]:
    item = {
        "id": str(getattr(f, "id", "")),
        "name": getattr(f, "name", ""),
        "is_dir": bool(getattr(f, "is_dir", False)),
        "size": getattr(f, "size", 0) or 0,
    }
    modified = getattr(f, "modified_at", None)
    if modified is not None:
        item["modified_at"] = _iso(modified)
    if with_location:
        item["parent_id"] = getattr(f, "parent_id", None)
        location = getattr(f, "location", None)
        if location:
            item["location"] = location
    return item


def _caps(bridge: Any) -> frozenset:
    return frozenset(getattr(bridge.context, "capabilities", None) or frozenset()) if bridge.context else frozenset()


def _need_cap(ctx: CallCtx, cap: str, what: str) -> None:
    if cap not in _caps(ctx.bridge):
        raise ToolError(f"当前 DriveCat 版本不支持{what}，请升级 DriveCat", "host_too_old")


async def _drive(ctx: CallCtx, drive_id: int) -> Tuple[Any, Dict[str, Any]]:
    try:
        drives = ctx.context.list_drives()
    except Exception as exc:
        raise map_exception(exc)
    info = next((d for d in drives if int(d.get("id")) == int(drive_id)), None)
    if info is None:
        ids = ", ".join(f"{d.get('id')}={d.get('name')}" for d in drives)
        raise ToolError(f"网盘 {drive_id} 不存在。可用网盘：{ids or '无'}", "not_found")
    try:
        return await ctx.context.get_drive(int(drive_id)), info
    except Exception as exc:
        raise map_exception(exc)


async def _folder_path(drive: Any, folder_id: str) -> Optional[str]:
    if folder_id in (None, "", "0", "root"):
        return "/"
    try:
        chain = await drive.get_ancestors(folder_id)
    except Exception:
        return None
    return "/" + "/".join(str(c.get("name", c.get("id", "?"))) for c in chain or [])


async def _list_folder(drive: Any, folder_id: str) -> Dict[str, Any]:
    try:
        return {str(f.id): f for f in await drive.list_files(folder_id)}
    except Exception as exc:
        raise map_exception(exc)


def _name_error(name: str) -> Optional[str]:
    if not isinstance(name, str) or not name.strip():
        return "名称不能为空"
    if "/" in name or "\x00" in name:
        return "名称不能包含 / 或空字符"
    if name in (".", ".."):
        return "名称不能是 . 或 .."
    if len(name) > 255:
        return "名称过长"
    return None


def _names(items: List[Dict[str, Any]], limit: int = 10) -> str:
    shown = [f"{i['name']}{'/' if i.get('is_dir') else ''}" for i in items[:limit]]
    more = f" 等 {len(items)} 项" if len(items) > limit else ""
    return "、".join(shown) + more


async def _host(coro: Awaitable[Any]) -> Any:
    try:
        return await coro
    except ToolError:
        raise
    except Exception as exc:
        raise map_exception(exc)


# ── 参数模型 ──

DriveId = Field(description="网盘 ID（drives_status 里的 id）")


class DrivesStatusArgs(Args):
    probe: bool = Field(False, description="true 时实际检查各网盘凭证（较慢，每盘最多 15 秒）；默认读缓存状态")


class ListDirArgs(Args):
    drive_id: int = DriveId
    folder_id: str = Field("0", description="目录 ID，根目录为 \"0\"")
    page_token: Optional[str] = Field(None, description="翻页：上一页返回的 next_page_token")
    limit: int = Field(50, ge=1, le=200)
    order_by: Literal["name", "size", "modified_at"] = "name"
    order_dir: Literal["asc", "desc"] = "asc"


class SearchArgs(Args):
    drive_id: int = DriveId
    keyword: str = Field(min_length=1, max_length=200, description="文件名关键词")
    limit: int = Field(30, ge=1, le=200)


class QueryLogsArgs(Args):
    level: Optional[Union[str, List[str]]] = Field(None, description="日志级别，如 ERROR 或 [\"WARNING\",\"ERROR\"]")
    module: Optional[str] = Field(None, description="模块名（list_modules=true 可列出可选值）")
    keyword: Optional[str] = Field(None, max_length=200)
    start_time: Optional[str] = Field(None, description="起始时间 YYYY-MM-DD HH:MM:SS（DriveCat 所在容器的本地时间）")
    end_time: Optional[str] = Field(None, description="结束时间 YYYY-MM-DD HH:MM:SS")
    limit: int = Field(50, ge=1, le=200, description="返回最新的多少条（按时间旧→新排列）")
    cursor: Optional[str] = Field(None, description="翻更早一页：上一次返回的 next_cursor")
    list_modules: bool = Field(False, description="true 时只返回可选的模块名列表")


class ListTasksArgs(Args):
    view: Literal["history", "active", "batch"] = Field(
        "history", description="history=活动记录（新→旧）；active=进行中任务的实时进度；batch=某个批次的子任务")
    type: Optional[Literal["upload", "transfer"]] = Field(None, description="history 视图按类型过滤")
    status: Optional[str] = Field(
        None, description="按状态过滤：pending/running/success/failed/skipped/quota_pending/cancelled/deferred")
    keyword: str = Field("", max_length=200)
    batch_id: Optional[Union[int, str]] = Field(None, description="batch 视图必填，形如 batch-12 或 12")
    limit: int = Field(20, ge=1, le=100)
    cursor: Optional[str] = Field(None, description="history 翻页：上一次的 next_cursor")
    offset: int = Field(0, ge=0, description="batch 视图翻页偏移")


class ListRulesArgs(Args):
    kind: Literal["sync", "watch", "jobs"] = Field(
        description="sync=同步规则；watch=本地监控规则（含监控服务状态）；jobs=定时任务")


class RecentEventsArgs(Args):
    ids: Optional[List[int]] = Field(None, max_length=100, description="按事件 id 取详情（唤醒消息里给出的 id）")
    after_id: Optional[int] = Field(None, ge=0, description="取这个 id 之后的事件")
    limit: int = Field(20, ge=1, le=100)
    wake_only: bool = Field(False, description="只看需要关注的事件（错误、同步完成等）")


class MakeDirArgs(Args):
    drive_id: int = DriveId
    parent_id: str = Field("0", description="在哪个目录下创建，根目录为 \"0\"")
    path: str = Field(min_length=1, max_length=1000, description="要确保存在的目录，可多级，如 \"电影/2026\"（已存在则复用）")


class RenameItem(Args):
    file_id: str = Field(min_length=1, max_length=200)
    new_name: str = Field(min_length=1, max_length=255)


class RenameArgs(Args):
    drive_id: int = DriveId
    folder_id: str = Field(description="这些文件所在的目录 ID（用来核对原名、检查重名）")
    items: List[RenameItem] = Field(min_length=1, max_length=50)
    dry_run: bool = Field(True, description="默认只预览；确认无误后传 false 才真正改名")


class MoveArgs(Args):
    drive_id: int = DriveId
    folder_id: str = Field(description="这些文件当前所在的目录 ID")
    file_ids: List[str] = Field(min_length=1, max_length=50)
    target_folder_id: str = Field(description="目标目录 ID")
    dry_run: bool = Field(True, description="默认只预览；确认无误后传 false 才真正移动")


class DeleteArgs(Args):
    drive_id: int = DriveId
    folder_id: str = Field(description="这些文件所在的目录 ID")
    file_ids: List[str] = Field(min_length=1, max_length=20)


class TriggerSyncArgs(Args):
    rule_id: int
    allow_disabled: bool = Field(False, description="规则已停用时仍要运行（会要求确认）")


class TransferArgs(Args):
    source_drive_id: int
    target_drive_id: int
    source_path: str = Field(min_length=1, max_length=2000, description="源文件在源网盘上的绝对路径，如 /电影/a.mkv（只支持单个文件）")
    target_path: str = Field("/", max_length=2000, description="目标目录的绝对路径（不存在会自动创建）")
    prefer_server_side_copy: bool = False


class TaskActionArgs(Args):
    action: Literal["cancel", "retry", "retry_batch_failed"] = Field(
        description="cancel=取消（upload-N/transfer-N/batch-N）；retry=重试一条失败任务（upload-N/transfer-N）；"
                    "retry_batch_failed=重试批次里全部失败的子任务（batch-N）")
    item_id: str = Field(min_length=1, max_length=100)


class WatchRuleArgs(Args):
    rule_id: int
    enabled: bool


class JobActionArgs(Args):
    job_id: str = Field(min_length=1, max_length=200)
    action: Literal["pause", "resume", "trigger"]


PluginId = Field(min_length=1, max_length=64, description="插件 ID（list_plugins 里的 plugin_id）")


class ListPluginsArgs(Args):
    pass


class ListPluginApisArgs(Args):
    plugin_id: str = PluginId
    path: Optional[str] = Field(None, max_length=2000, description="不传：列出全部接口的方法、路径、说明。"
                                "传清单里的某个 path（原样，保留 {参数}）：返回该接口的参数和请求体结构")


class ReadPluginApiArgs(Args):
    plugin_id: str = PluginId
    path: str = Field(max_length=2000, description="接口路径，以 / 开头，如 /tasks/12：把清单里的 {参数} 换成实际值"
                                                   "（值里的 / 写成 %2F）；查询参数放 query，不要写在路径里")
    query: Dict[str, Any] = Field(default_factory=dict, description="查询参数，如 {\"limit\": 20}")
    timeout: float = Field(30, ge=1, le=60, description="最多等待多少秒")

    @field_validator("query", mode="before")
    @classmethod
    def _null_query(cls, value: Any) -> Any:
        return {} if value is None else value


class CallPluginApiArgs(ReadPluginApiArgs):
    method: Literal["POST", "PUT", "PATCH", "DELETE"]
    # 写明类型：Codex 等客户端把没有 type 的参数当成字符串传；OpenAI 要求 array 必须带 items
    body: Any = Field(None, description="JSON 请求体，结构以 list_plugin_apis 返回的 body_schema 为准",
                      json_schema_extra={"type": ["object", "array"], "items": {}})

    @field_validator("body", mode="before")
    @classmethod
    def _json_body(cls, value: Any) -> Any:
        """仍有客户端把对象写成 JSON 文本：还原成对象。原样传过去，有的插件会当作没带参数，照默认值执行。"""
        if isinstance(value, str):
            try:
                value = json.loads(value)
            except (ValueError, RecursionError):
                raise ValueError("不是有效的 JSON")
        if value is not None and not isinstance(value, (dict, list)):
            raise ValueError("要传 JSON 对象或数组")
        return value


class SetPluginEnabledArgs(Args):
    plugin_id: str = PluginId
    enabled: bool


class ConfirmArgs(Args):
    confirm_token: str = Field(min_length=4, max_length=100)
    description: str = Field(min_length=1, max_length=4000, description="发起操作时返回的 description，原样传回")


# ── 只读诊断 ──


async def t_drives_status(ctx: CallCtx, a: DrivesStatusArgs) -> Any:
    caps = _caps(ctx.bridge)
    c = ctx.context
    try:
        drives = c.list_drives()
    except Exception as exc:
        raise map_exception(exc)
    health = await _host(c.get_drives_health(probe=a.probe)) if "drives.health" in caps else {}
    quota = await _host(c.get_daily_quota_usage()) if "drives.daily_quota" in caps else {}
    items = []
    for d in drives:
        key = str(d.get("id"))
        h = health.get(key) or {}
        q = quota.get(key) or {}
        item = {"id": d.get("id"), "name": d.get("name"), "drive_type": d.get("drive_type"),
                "is_active": d.get("is_active")}
        if h:
            item["health"] = {"status": h.get("status"), "message": clip(redact(h.get("message")), 300),
                              "since": h.get("since")}
        if q:
            item["today_upload"] = {k: q.get(k) for k in
                                    ("date", "used_bytes", "limit_bytes", "remaining_bytes", "exhausted")}
        items.append(item)
    result: Dict[str, Any] = {"drives": items}
    if "balance_rules.list" in caps:
        result["balance_rules"] = await _host(c.list_balance_rules())
    return result


async def _fit_page(fetch: Callable[[int], Awaitable[Dict[str, Any]]], limit: int) -> Dict[str, Any]:
    """能翻页的工具：一页超过返回上限时用更小的 limit 重新向宿主要（而不是事后砍掉一部分），
    保证返回的条目和翻页标记对得上，不会跳过数据。"""
    size = limit
    while True:
        result = await fetch(size)
        if size == 1 or len(dumps(result)) <= MAX_RESULT_CHARS - 300:
            break
        size = max(1, size // 2)
    if size < limit:
        result["limit_reduced_to"] = size
        result["note"] = f"内容太多，本页只取了 {size} 条；翻页标记与本页对应，可以照常继续翻页"
    return result


async def t_list_dir(ctx: CallCtx, a: ListDirArgs) -> Any:
    _need_cap(ctx, "drive.list_files_page", "分页列目录")
    drive, info = await _drive(ctx, a.drive_id)
    folder_path = await _folder_path(drive, a.folder_id)

    async def fetch(limit: int) -> Dict[str, Any]:
        page = await _host(drive.list_files_page(a.folder_id, a.page_token, limit, a.order_by, a.order_dir))
        files = getattr(page, "files", None)
        if files is None and isinstance(page, dict):
            files = page.get("files", [])
        next_token = (getattr(page, "next_page_token", None) if not isinstance(page, dict)
                      else page.get("next_page_token"))
        return {
            "drive": {"id": info.get("id"), "name": info.get("name")},
            "folder_id": a.folder_id,
            "folder_path": folder_path,
            "items": [_file(f) for f in (files or [])[:limit]],
            "next_page_token": next_token,
        }

    return await _fit_page(fetch, a.limit)


async def t_search_files(ctx: CallCtx, a: SearchArgs) -> Any:
    _need_cap(ctx, "drive.search_files", "搜索文件")
    drive, info = await _drive(ctx, a.drive_id)
    found = await _host(drive.search_files(a.keyword))
    found = list(found or [])
    return {
        "drive": {"id": info.get("id"), "name": info.get("name")},
        "total": len(found),
        "items": [_file(f, with_location=True) for f in found[: a.limit]],
        "hint": "要看某个结果的完整路径，用 list_dir 打开它的 parent_id（返回 folder_path）",
    }


async def t_query_logs(ctx: CallCtx, a: QueryLogsArgs) -> Any:
    _need_cap(ctx, "logs.query", "查询日志")
    c = ctx.context
    if a.list_modules:
        return {"modules": await _host(c.list_log_modules())}

    async def fetch(limit: int) -> Dict[str, Any]:
        result = await _host(c.query_logs(level=a.level, module=a.module, keyword=a.keyword,
                                          start_time=a.start_time, end_time=a.end_time, limit=limit, cursor=a.cursor))
        items = []
        for item in result.get("items") or []:
            item = dict(item)
            item["message"] = clip(redact_text(item.get("message") or ""), 1500)
            items.append(item)
        result = dict(result)
        result["items"] = items
        return result

    return await _fit_page(fetch, a.limit)


_ACTIVITY_FIELDS = ("id", "task_type", "filename", "source", "target", "file_size", "status", "error_message",
                    "retry_count", "origin_type", "origin_label", "created_at", "completed_at", "rel_path",
                    "drive_name")
_BATCH_FIELDS = ("kind", "phase", "name", "files_total", "bytes_total", "bytes_done", "counts", "error_message",
                 "scanned_files")


def _activity_item(item: Dict[str, Any]) -> Dict[str, Any]:
    out = {k: item.get(k) for k in _ACTIVITY_FIELDS if item.get(k) not in (None, "")}
    if out.get("error_message"):
        out["error_message"] = clip(redact_text(out["error_message"]), 400)
    batch = item.get("batch")
    if isinstance(batch, dict):
        out["batch"] = {k: batch.get(k) for k in _BATCH_FIELDS if batch.get(k) not in (None, "", {}, 0)}
    return out


async def t_list_tasks(ctx: CallCtx, a: ListTasksArgs) -> Any:
    c = ctx.context
    if a.view == "active":
        _need_cap(ctx, "tasks.progress", "查看实时进度")
        active = await _host(c.get_active_progress())
        return {"active": list(active or [])[: a.limit], "total": len(active or [])}
    _need_cap(ctx, "tasks.activity", "查看活动记录")
    if a.view == "batch":
        if a.batch_id in (None, ""):
            raise ToolError("view=batch 需要 batch_id", "invalid_params")

        async def fetch_batch(limit: int) -> Dict[str, Any]:
            page = await _host(c.list_batch_items(a.batch_id, status=a.status, keyword=a.keyword,
                                                  offset=a.offset, limit=limit))
            items = [_activity_item(i) for i in page.get("items") or []]
            return {"batch_id": str(a.batch_id), "total": page.get("total"), "items": items,
                    "next_offset": a.offset + len(items)}

        return await _fit_page(fetch_batch, a.limit)

    async def fetch(limit: int) -> Dict[str, Any]:
        page = await _host(c.list_activity(type=a.type, status=a.status, keyword=a.keyword, limit=limit,
                                           cursor=a.cursor))
        return {"items": [_activity_item(i) for i in page.get("items") or []],
                "next_cursor": page.get("next_cursor"), "status_counts": page.get("status_counts")}

    return await _fit_page(fetch, a.limit)


async def t_list_rules(ctx: CallCtx, a: ListRulesArgs) -> Any:
    c = ctx.context
    if a.kind == "sync":
        _need_cap(ctx, "sync.rules", "同步规则")
        return {"sync_rules": await _host(c.list_sync_rules())}
    if a.kind == "watch":
        _need_cap(ctx, "watcher.rules", "监控规则")
        return {"watcher": await _host(c.get_watcher_status()), "watch_rules": await _host(c.list_watch_rules())}
    _need_cap(ctx, "scheduler.jobs", "定时任务")
    return {"jobs": await _host(c.list_jobs())}


def _keep_newest(result: Dict[str, Any]) -> Dict[str, Any]:
    """查最近的事件时超过返回上限：从最旧的开始去掉（通用裁剪砍的是列表末尾，正好是最新的那些）。"""
    events = result["events"]
    room = MAX_RESULT_CHARS - 300 - len(dumps({**result, "events": []}))
    kept = 0
    for event in reversed(events):
        room -= len(dumps(event)) + 1
        if room < 0:
            break
        kept += 1
    if kept == len(events):
        return result
    return {**result, "events": events[len(events) - kept:], "truncated": True, "omitted_items": len(events) - kept}


async def t_recent_events(ctx: CallCtx, a: RecentEventsArgs) -> Any:
    store = ctx.bridge.store
    if store is None or not store.is_open:
        raise ToolError("事件记录不可用（当前 DriveCat 版本不支持事件总线或插件未就绪）", "host_too_old")
    where = wake_filter(ctx.key) if a.wake_only else "1"
    if a.ids:
        rows = await asyncio.to_thread(store.by_ids, a.ids, where)
    elif a.after_id is not None:
        rows = await asyncio.to_thread(store.after, a.after_id, a.limit, where)
    else:
        rows = await asyncio.to_thread(store.latest, a.limit, where)
    events = events_for_key(ctx.key, [{k: v for k, v in r.items() if k != "gap_before"} for r in rows])
    oldest, latest = await asyncio.to_thread(store.bounds)
    result = {"events": events, "oldest_id": oldest, "latest_id": latest}
    return result if a.ids or a.after_id is not None else _keep_newest(result)


# ── 网盘整理 ──


async def t_make_dir(ctx: CallCtx, a: MakeDirArgs) -> Any:
    parts = [p for p in a.path.strip().strip("/").split("/") if p]
    if not parts:
        raise ToolError("path 不能为空", "invalid_params")
    if len(parts) > 10:
        raise ToolError("一次最多创建 10 级目录", "invalid_params")
    for p in parts:
        err = _name_error(p)
        if err:
            raise ToolError(f"目录名「{p}」不合法：{err}", "invalid_params")
    drive, info = await _drive(ctx, a.drive_id)
    current = a.parent_id
    for p in parts:
        current = await _host(drive.ensure_dir(current, p))
    return {"drive": {"id": info.get("id"), "name": info.get("name")}, "folder_id": str(current),
            "folder_path": await _folder_path(drive, str(current))}


async def t_rename_items(ctx: CallCtx, a: RenameArgs) -> Any:
    drive, info = await _drive(ctx, a.drive_id)
    listing = await _list_folder(drive, a.folder_id)
    renamed_ids = {i.file_id for i in a.items}
    taken = {f.name for fid, f in listing.items() if fid not in renamed_ids}
    # 本批其他项改名前的名字：逐个执行时它们还在，改成这些名字会撞名（例如 A↔B 互换）
    batch_old = {f.name: fid for fid, f in listing.items() if fid in renamed_ids}
    plan, seen_new = [], set()
    for item in a.items:
        f = listing.get(item.file_id)
        entry = {"file_id": item.file_id, "new_name": item.new_name}
        if f is None:
            entry.update(ok=False, reason="该目录下没有这个文件 ID")
        else:
            entry["old_name"] = f.name
            entry["is_dir"] = bool(f.is_dir)
            err = _name_error(item.new_name)
            if err:
                entry.update(ok=False, reason=err)
            elif item.new_name == f.name:
                entry.update(ok=False, reason="新旧名称相同")
            elif item.new_name in taken or item.new_name in seen_new:
                entry.update(ok=False, reason="目标名称已存在")
            elif batch_old.get(item.new_name, item.file_id) != item.file_id:
                entry.update(ok=False, reason="与本批另一项改名前的名称相同（如互换名称），请分两次改名")
            else:
                entry["ok"] = True
                seen_new.add(item.new_name)
        plan.append(entry)
    result = {"drive": {"id": info.get("id"), "name": info.get("name")},
              "folder_path": await _folder_path(drive, a.folder_id), "dry_run": a.dry_run, "plan": plan}
    if a.dry_run:
        result["hint"] = "这是预览，未改名。确认无误后同样参数加 dry_run=false 执行（跳过 ok=false 的项）。"
        return result
    done = 0
    for entry in plan:
        if not entry.get("ok"):
            continue
        try:
            ok = await drive.rename(entry["file_id"], entry["new_name"])
            entry["result"] = "renamed" if ok else "failed"
            done += 1 if ok else 0
        except Exception as exc:
            entry["result"] = "failed"
            entry["error"] = map_exception(exc).message
    result["renamed"] = done
    return result


async def t_move_items(ctx: CallCtx, a: MoveArgs) -> Any:
    _need_cap(ctx, "drive.move", "移动文件")
    drive, info = await _drive(ctx, a.drive_id)
    if a.target_folder_id == a.folder_id:
        raise ToolError("目标目录与当前目录相同", "invalid_params")
    listing = await _list_folder(drive, a.folder_id)
    target_chain: List[Dict[str, Any]] = []
    if a.target_folder_id not in ("0", "root"):
        try:
            target_chain = await drive.get_ancestors(a.target_folder_id) or []
        except Exception as exc:
            raise map_exception(exc)
        if not target_chain:
            raise ToolError(f"目标目录 {a.target_folder_id} 不存在或无法访问", "not_found")
    target_ids = {str(c.get("id")) for c in target_chain} | {a.target_folder_id}
    target_path = "/" + "/".join(str(c.get("name")) for c in target_chain)
    plan = []
    for fid in dict.fromkeys(a.file_ids):
        f = listing.get(fid)
        entry: Dict[str, Any] = {"file_id": fid}
        if f is None:
            entry.update(ok=False, reason="该目录下没有这个文件 ID")
        else:
            entry.update(name=f.name, is_dir=bool(f.is_dir))
            if f.is_dir and fid in target_ids:
                entry.update(ok=False, reason="不能把目录移动到它自己或它的子目录里")
            else:
                entry["ok"] = True
        plan.append(entry)
    result = {"drive": {"id": info.get("id"), "name": info.get("name")},
              "from_path": await _folder_path(drive, a.folder_id), "to_path": target_path,
              "dry_run": a.dry_run, "plan": plan}
    if a.dry_run:
        result["hint"] = "这是预览，未移动。确认无误后同样参数加 dry_run=false 执行（跳过 ok=false 的项）。"
        return result
    done = 0
    for entry in plan:
        if not entry.get("ok"):
            continue
        try:
            ok = await drive.move(entry["file_id"], a.target_folder_id)
            entry["result"] = "moved" if ok else "failed"
            done += 1 if ok else 0
        except Exception as exc:
            entry["result"] = "failed"
            entry["error"] = map_exception(exc).message
    result["moved"] = done
    return result


# ── 物理删除（只生成确认单） ──


async def t_delete_items(ctx: CallCtx, a: DeleteArgs) -> Any:
    drive, info = await _drive(ctx, a.drive_id)
    listing = await _list_folder(drive, a.folder_id)
    items, missing = [], []
    for fid in dict.fromkeys(a.file_ids):
        f = listing.get(fid)
        if f is None:
            missing.append(fid)
        else:
            items.append({"file_id": fid, "name": f.name, "is_dir": bool(f.is_dir), "size": f.size})
    if missing:
        raise ToolError(f"该目录下没有这些文件 ID：{', '.join(missing)}（请先 list_dir 确认）", "not_found")
    path = await _folder_path(drive, a.folder_id) or a.folder_id
    dirs = sum(1 for i in items if i["is_dir"])
    description = (f"删除网盘「{info.get('name')}」(id={info.get('id')}) 中「{path}」下的 {len(items)} 项："
                   f"{_names(items)}" + (f"（其中 {dirs} 个目录，会连同里面的全部内容一起删除）" if dirs else ""))
    drive_id, file_ids = a.drive_id, [i["file_id"] for i in items]

    async def run() -> Any:
        d, _ = await _drive(ctx, drive_id)
        results = []
        for item in items:
            try:
                ok = await d.delete(item["file_id"])
                results.append({"file_id": item["file_id"], "name": item["name"], "deleted": bool(ok)})
            except Exception as exc:
                results.append({"file_id": item["file_id"], "name": item["name"], "deleted": False,
                                "error": map_exception(exc).message})
        return {"deleted": sum(1 for r in results if r["deleted"]), "results": results}

    return ctx.bridge.confirms.issue(
        ctx.key, "delete", "delete_items", description,
        "删除后无法通过 DriveCat 恢复（是否进网盘回收站取决于网盘本身）。", run,
        preview={"items": items, "file_ids": file_ids})


# ── 调度控制 ──


async def t_trigger_sync(ctx: CallCtx, a: TriggerSyncArgs) -> Any:
    _need_cap(ctx, "sync.rules", "同步规则")
    c = ctx.context
    rules = await _host(c.list_sync_rules())
    rule = next((r for r in rules if int(r.get("id")) == a.rule_id), None)
    if rule is None:
        raise ToolError(f"同步规则 {a.rule_id} 不存在", "not_found")
    enabled = bool(rule.get("is_enabled"))
    if not enabled and not a.allow_disabled:
        raise ToolError(f"同步规则「{rule.get('name')}」已停用（用户可能是有意停用的）；确需运行请传 "
                        f"allow_disabled=true，之后还需要用户确认", "rejected")
    risks = []
    if not enabled:
        risks.append("该规则已被停用，用户可能是有意停用的")
    if rule.get("sync_direction") == "mirror":
        risks.append("这是镜像同步（mirror）：目标端多出来的文件会被删除")

    async def run() -> Any:
        result = await _host(c.trigger_sync(a.rule_id, allow_disabled=not enabled))
        if result.get("status") == "started":  # already_running：这一轮是别的入口开的，不算 AI 的
            ctx.bridge.ai.record(f"AI 触发了同步规则 #{a.rule_id}「{rule.get('name')}」",
                                 sync_rule_id=a.rule_id, batch_id=result.get("batch_id"))
        return result

    if risks:
        target = f"{rule.get('target_name') or ''}{rule.get('target_path') or ''}"
        description = (f"运行同步规则 #{a.rule_id}「{rule.get('name')}」"
                       f"（{rule.get('source_drive_name')}{rule.get('source_path')} → {target}，"
                       f"方向 {rule.get('sync_direction')}）")
        return ctx.bridge.confirms.issue(ctx.key, "control", "trigger_sync", description, "；".join(risks), run)
    return await run()


async def t_create_transfer(ctx: CallCtx, a: TransferArgs) -> Any:
    _need_cap(ctx, "transfer.create", "发起转存")
    result = await _host(ctx.context.create_transfer(a.source_drive_id, a.target_drive_id, a.source_path,
                                                     a.target_path, a.prefer_server_side_copy))
    ctx.bridge.ai.record(f"AI 发起了转存 {result.get('id')}（{a.source_path}）", task_id=result.get("task_id"))
    return result


async def t_task_action(ctx: CallCtx, a: TaskActionArgs) -> Any:
    c = ctx.context
    if a.action == "cancel":
        _need_cap(ctx, "tasks.cancel", "取消任务")
        return await _host(c.cancel_task(a.item_id))
    _need_cap(ctx, "tasks.retry", "重试任务")
    if a.action == "retry":
        result = await _host(c.retry_task(a.item_id))
        field_name = "upload_task_id" if a.item_id.startswith("upload-") else "task_id"
        ctx.bridge.ai.record(f"AI 重试了 {a.item_id}", **{field_name: a.item_id})
        return result
    result = await _host(c.retry_batch_failed(a.item_id))
    ctx.bridge.ai.record(f"AI 重试了批次 {a.item_id} 的失败子任务", batch_id=a.item_id)
    return result


async def t_set_watch_rule(ctx: CallCtx, a: WatchRuleArgs) -> Any:
    _need_cap(ctx, "watcher.rules", "监控规则")
    c = ctx.context
    rules = await _host(c.list_watch_rules())
    rule = next((r for r in rules if int(r.get("id")) == a.rule_id), None)
    if rule is None:
        raise ToolError(f"监控规则 {a.rule_id} 不存在", "not_found")

    async def run() -> Any:
        return await _host(c.set_watch_rule_enabled(a.rule_id, a.enabled))

    if a.enabled and not rule.get("is_enabled"):
        risks = []
        if rule.get("post_action") == "delete":
            risks.append("上传成功后会删除本地文件")
        elif rule.get("post_action") == "move":
            risks.append(f"上传成功后会把本地文件移动到 {rule.get('archive_path') or '归档目录'}")
        if rule.get("delete_excluded"):
            risks.append("会删除被排除规则命中的本地文件")
        if risks:
            if rule.get("existing_files_policy") == "upload":
                risks.append("启用时还会上传目录里已有的文件")
            description = f"启用监控规则 #{a.rule_id}「{rule.get('name')}」（本地目录 {rule.get('local_path')}）"
            return ctx.bridge.confirms.issue(ctx.key, "control", "set_watch_rule", description, "；".join(risks), run)
    return await run()


async def t_job_action(ctx: CallCtx, a: JobActionArgs) -> Any:
    _need_cap(ctx, "scheduler.jobs", "定时任务")
    c = ctx.context
    jobs = await _host(c.list_jobs())
    job = next((j for j in jobs if str(j.get("id")) == a.job_id), None)
    if job is None:
        raise ToolError(f"定时任务 {a.job_id} 不存在", "not_found")
    if not job.get("controllable"):
        hint = "；同步请用 trigger_sync" if job.get("kind") == "sync" else ""
        raise ToolError(f"定时任务「{job.get('name')}」（{job.get('kind')}）只读{hint}", "forbidden")
    fn = {"pause": c.pause_job, "resume": c.resume_job, "trigger": c.trigger_job}[a.action]

    async def run() -> Any:
        return await _host(fn(a.job_id))

    if job.get("kind") == "custom" and a.action in ("trigger", "resume"):
        verb = "立即执行" if a.action == "trigger" else "恢复"
        description = f"{verb}自定义定时任务「{job.get('name')}」(id={a.job_id})"
        return ctx.bridge.confirms.issue(ctx.key, "control", "job_action", description,
                                         "自定义任务会运行用户自己编写的代码，效果无法预先检查", run)
    return await run()


# ── 其他插件 ──


async def _plugin_host(coro: Awaitable[Any]) -> Any:
    """宿主跨插件方法的异常 → ToolError。不用 map_exception：它的说法是给网盘操作写的。"""
    try:
        return await coro
    except NotImplementedError as exc:
        before = bool(getattr(exc, "before_execution", False))
        msg = ("该插件接口返回流式数据，暂不支持跨插件调用（未执行）"
               if before else "该插件接口返回流式或二进制数据，暂不支持跨插件调用")
        raise ToolError(msg, "unsupported", before_execution=before)
    except TimeoutError:
        raise ToolError("插件接口没有在限定时间内返回，请缩小查询范围，或调大 timeout（最多 60 秒）后再试", "busy")
    except Exception as exc:
        codes = ((PermissionError, "forbidden"), (LookupError, "not_found"), (ValueError, "rejected"))
        code = next((c for cls, c in codes if isinstance(exc, cls)), "host_error")
        raise ToolError(redact_text(str(exc)) or type(exc).__name__, code)


def _plugin_reply(result: Dict[str, Any]) -> Dict[str, Any]:
    """插件接口的返回：内容脱敏并裁剪到工具结果上限，状态码等外层字段始终保留。"""
    if "data" not in result:  # 写操作超时，没有内容
        return result
    reply = {k: v for k, v in result.items() if k != "data"}
    data = redact(result["data"])
    room = MAX_RESULT_CHARS - len(dumps(reply)) - 200
    if isinstance(data, str) and len(data) > room // 2:  # 纯文本直接截断；换行、引号转义后会变长，留一半余量
        fitted = {"data": clip(data, room // 2), "truncated": True}
    else:
        fitted = fit_payload({"data": data}, room)
    if fitted.get("truncated"):
        reply.setdefault("message", "内容过长，只返回了一部分，不能用来写回；可以用 query 缩小范围")
    return {**reply, **fitted}


async def t_list_plugins(ctx: CallCtx, a: ListPluginsArgs) -> Any:
    return {"plugins": await _plugin_host(ctx.context.list_plugins())}


async def t_list_plugin_apis(ctx: CallCtx, a: ListPluginApisArgs) -> Any:
    # 不脱敏：参数名叫 password 的字段说明不是密码
    return {"plugin_id": a.plugin_id,
            "apis": await _plugin_host(ctx.context.list_plugin_routes(a.plugin_id, path=a.path))}


async def _call_plugin(
    ctx: CallCtx, a: ReadPluginApiArgs, method: str, body: Any = None
) -> Tuple[Dict[str, Any], bool]:
    raw = await _plugin_host(
        ctx.context.call_plugin_api(a.plugin_id, method, a.path, query=a.query, body=body, timeout=a.timeout))
    before_execution = bool(raw.get("before_execution"))
    if "before_execution" in raw:
        raw = {k: v for k, v in raw.items() if k != "before_execution"}
    return await asyncio.to_thread(_plugin_reply, raw), before_execution  # 内容最多 1 MiB，处理要几百毫秒，不能占着主事件循环


async def t_read_plugin_api(ctx: CallCtx, a: ReadPluginApiArgs) -> Any:
    reply, _ = await _call_plugin(ctx, a, "GET")
    return reply


# 宿主在插件执行之前就拒绝了（没有权限、没有这个接口、参数不合法……）
_NOT_STARTED = ("forbidden", "not_found", "rejected")


async def t_call_plugin_api(ctx: CallCtx, a: CallPluginApiArgs) -> Any:
    where = next(filter(None, (find_placeholder(getattr(a, name), name) for name in ("body", "query", "path"))), None)
    if not where:
        where = find_placeholder(unquote(a.path), "path")
    if where:
        raise ToolError(f"{clip(where, 200)} 里是打码或截断留下的占位内容，不是真实值，写进去会盖掉原来的设置，已拒绝。"
                        "也不要去掉这个字段再试：除非接口说明写了不传就保留原值，否则原来的值会被清空。"
                        "请用户提供真实值，或让用户到该插件的页面里改", "invalid_params")
    # 先登记再调用：接口执行期间插件就可能上报事件。没有执行到就撤回，否则该插件之后的事件都会算到 AI 头上
    mark = ctx.bridge.ai.record(f"AI 调用了该插件的接口 {a.method} {clip(a.path, 100)}", plugin_id=a.plugin_id)
    try:
        result, before_execution = await _call_plugin(ctx, a, a.method, a.body)
    except ToolError as exc:
        if exc.code in _NOT_STARTED or exc.before_execution:
            ctx.bridge.ai.forget(mark)
        if exc.code == "unsupported" and not exc.before_execution:
            raise ToolError(f"{exc.message}。接口返回之前做的操作可能已经生效，请先查询状态", exc.code)
        raise
    if before_execution:
        ctx.bridge.ai.forget(mark)  # 宿主标记请求在进入目标接口前被拒绝（如参数校验 422）
    return result


async def t_set_plugin_enabled(ctx: CallCtx, a: SetPluginEnabledArgs) -> Any:
    mark = ctx.bridge.ai.record(f"AI {'启用' if a.enabled else '停用'}了该插件", plugin_id=a.plugin_id)
    try:
        result = await _plugin_host(ctx.context.set_plugin_enabled(a.plugin_id, a.enabled))
    except ToolError as exc:
        if exc.code in _NOT_STARTED:
            ctx.bridge.ai.forget(mark)
        raise
    if not result["changed"]:  # 本来就是这个状态
        ctx.bridge.ai.forget(mark)
    return result


async def t_confirm_action(ctx: CallCtx, a: ConfirmArgs) -> Any:
    entry = ctx.bridge.confirms.take(ctx.key, a.confirm_token, a.description)
    if not ctx.key.get("tiers", {}).get(entry["tier"]):
        raise ToolError(f"当前密钥没有「{TIER_LABELS.get(entry['tier'], entry['tier'])}」权限", "forbidden")
    result = await entry["run"]()
    return {"confirmed": True, "tool": entry["tool"], "description": entry["description"], "result": result}


# ── 注册表 ──

_RO = {"readOnlyHint": True, "destructiveHint": False, "openWorldHint": False}
_RW = {"readOnlyHint": False, "destructiveHint": False, "openWorldHint": False}
_DESTRUCTIVE = {"readOnlyHint": False, "destructiveHint": True, "openWorldHint": False}

TOOLS: List[ToolSpec] = [
    ToolSpec("drives_status", "网盘状态", "read",
             "列出全部网盘：凭证健康状态（ok/auth_expired/error/disabled/unknown）、今日上传用量与限额，以及均衡组。"
             "排查上传 / 转存失败时先看这里。", DrivesStatusArgs, t_drives_status, annotations=_RO),
    ToolSpec("list_dir", "列目录", "read",
             "分页列出网盘某个目录下的文件和子目录（含目录完整路径 folder_path）。", ListDirArgs, t_list_dir,
             caps=("drive.list_files_page",), annotations=_RO),
    ToolSpec("search_files", "搜索文件", "read", "按文件名关键词在整个网盘里搜索。", SearchArgs, t_search_files,
             caps=("drive.search_files",), annotations=_RO),
    ToolSpec("query_logs", "查日志", "read",
             "查询 DriveCat 系统日志（最新的 limit 条，旧→新，已脱敏）。可按级别、模块、关键词、时间过滤，"
             "next_cursor 翻更早的页。", QueryLogsArgs, t_query_logs, caps=("logs.query",), annotations=_RO),
    ToolSpec("list_tasks", "任务与活动记录", "read",
             "查看上传 / 转存任务：history=活动记录（含失败原因、重试次数）；active=进行中任务的实时进度；"
             "batch=文件夹转存 / 同步批次里的子任务。", ListTasksArgs, t_list_tasks,
             any_caps=("tasks.activity", "tasks.progress"), annotations=_RO),
    ToolSpec("list_rules", "规则与定时任务", "read",
             "列出同步规则（sync）、本地监控规则及监控服务状态（watch）、定时任务（jobs）。", ListRulesArgs,
             t_list_rules, any_caps=("sync.rules", "watcher.rules", "scheduler.jobs"), annotations=_RO),
    ToolSpec("recent_events", "最近事件", "read",
             "查看 DriveCat 最近的事件（错误、同步完成、文件夹转存完成、启动、其他插件上报的事件等），"
             "或按唤醒消息里的事件 id 取详情。",
             RecentEventsArgs, t_recent_events, caps=("events",), annotations=_RO),
    ToolSpec("make_dir", "创建目录", "organize",
             "在网盘上确保目录存在（可多级，已存在则复用，不会重复创建）。", MakeDirArgs, t_make_dir,
             annotations={**_RW, "idempotentHint": True}),
    ToolSpec("rename_items", "批量重命名", "organize",
             "重命名同一目录下的文件 / 目录（一次最多 50 个）。默认 dry_run=true 只预览，确认后再传 false 执行。",
             RenameArgs, t_rename_items, annotations=_RW),
    ToolSpec("move_items", "批量移动", "organize",
             "把同一目录下的文件 / 目录移动到另一个目录（一次最多 50 个）。默认 dry_run=true 只预览。",
             MoveArgs, t_move_items, caps=("drive.move",), annotations=_RW),
    ToolSpec("trigger_sync", "触发同步", "control",
             "立即在后台运行一轮同步规则。已停用或镜像（mirror）规则需要用户确认。同一规则同一时间只跑一轮："
             "status=already_running 表示已有一轮在跑，不会再开。batch_id 只作关联参考（可能为空、是已结束的那轮"
             "或紧接着的下一轮），是否在跑以 list_rules(kind=sync) 的 running 和 list_tasks 为准。",
             TriggerSyncArgs, t_trigger_sync, caps=("sync.rules",), annotations=_RW),
    ToolSpec("create_transfer", "单文件转存", "control",
             "把一个文件从一个网盘转存到另一个网盘（按路径，只支持单个文件）。", TransferArgs, t_create_transfer,
             caps=("transfer.create",), annotations=_RW),
    ToolSpec("task_action", "取消 / 重试任务", "control",
             "取消任务，或重试失败的上传 / 转存（单条或整个批次的失败项）。同一文件已有进行中的任务、"
             "本地文件已变化等情况会被拒绝（批次重试时列在 skipped 里），按给出的原因处理。同一问题不要反复自动重试。",
             TaskActionArgs, t_task_action, any_caps=("tasks.cancel", "tasks.retry"), annotations=_RW),
    ToolSpec("set_watch_rule", "启停监控规则", "control",
             "启用或停用本地监控规则。启用会删除 / 移动本地文件的规则需要用户确认。"
             "结果里 active=false 表示监控没能启动（如本地目录不可用，可查日志），修好后再启用一次会重试。"
             "停用后还没建成任务的待上传文件会丢弃，已建成的上传任务（pending / quota_pending）仍会执行，"
             "不想传就用 task_action 取消。",
             WatchRuleArgs, t_set_watch_rule,
             caps=("watcher.rules",), annotations=_RW),
    ToolSpec("job_action", "控制定时任务", "control",
             "暂停、恢复或立即执行内置 / 自定义定时任务。触发或恢复自定义任务需要用户确认。", JobActionArgs,
             t_job_action, caps=("scheduler.jobs",), annotations=_RW),
    ToolSpec("delete_items", "删除文件", "delete",
             "删除同一目录下的文件 / 目录（一次最多 20 个）。只生成确认单，不会直接删除；需要用户同意后用 "
             "confirm_action 执行。", DeleteArgs, t_delete_items, annotations=_RW),
    ToolSpec("list_plugins", "插件列表", "plugin_read",
             "列出已安装的 DriveCat 插件：ID、名称、版本、是否启用（is_enabled）、是否加载成功（is_loaded）、可调用的接口数。"
             "已启用但没有加载成功的，用 query_logs 查原因。", ListPluginsArgs, t_list_plugins,
             caps=("plugins.read",), annotations=_RO),
    ToolSpec("list_plugin_apis", "插件接口清单", "plugin_read",
             "列出一个插件可以调用的接口。先不传 path 看清单，再传其中一个 path 看它的参数和请求体结构，然后才调用，不要猜。",
             ListPluginApisArgs, t_list_plugin_apis, caps=("plugins.read",), annotations=_RO),
    ToolSpec("read_plugin_api", "查询插件接口", "plugin_read",
             "调用其他插件的 GET 接口读取数据（设置、状态、任务等）。status_code / ok 是该接口的响应状态，data 是内容，"
             "密码、令牌等显示为 <redacted>；truncated=true 表示内容不完整。", ReadPluginApiArgs, t_read_plugin_api,
             caps=("plugins.call",), annotations=_RO),
    ToolSpec("call_plugin_api", "调用插件写接口", "plugin_control",
             "调用其他插件的写接口（POST / PUT / PATCH / DELETE），可能修改设置、触发任务或删除数据。立即执行，没有预览和确认单，"
             "只在用户明确要求时使用。修改设置要先用 read_plugin_api 读出完整内容，改好后整体写回；truncated=true 的结果"
             "不完整，禁止写回；含 <redacted> 的请求会被拒绝，也不要去掉那个字段再写回（可能清空已保存的密码）。"
             "返回 timed_out=true 表示结果未知，先查询状态，不要直接重试。",
             CallPluginApiArgs, t_call_plugin_api, caps=("plugins.call",), annotations=_DESTRUCTIVE),
    ToolSpec("set_plugin_enabled", "启用 / 停用插件", "plugin_control",
             "启用或停用一个已安装的插件，立即执行，没有确认单，只在用户明确要求时使用。停用会中断它正在做的事。"
             "不能停用 MCP 桥接自己，也不能安装、卸载插件。", SetPluginEnabledArgs, t_set_plugin_enabled,
             caps=("plugins.manage",), annotations=_DESTRUCTIVE),
    ToolSpec("confirm_action", "确认高风险操作", "confirm",
             "执行此前返回 needs_confirmation 的高风险操作。必须先把 description 与 risk 告诉用户并得到明确同意；"
             "无人值守时不要调用。", ConfirmArgs, t_confirm_action, annotations=_DESTRUCTIVE),
]

TOOL_MAP = {t.name: t for t in TOOLS}
RISKY_TIERS = ("organize", "control", "delete")  # 会产生确认单的档


def audit_arguments(tool: str, arguments: Any) -> Any:
    """调用记录里写哪些参数。插件写接口的请求体里什么都可能有（密码、Cookie……），只记字段名，不记值。"""
    if not isinstance(arguments, dict):
        arguments = {"arguments": arguments}
    if tool != "call_plugin_api" and "body" not in arguments:
        return arguments
    view: Dict[str, Any] = {}
    for name, value in arguments.items():
        if name in ("plugin_id", "method", "path") and isinstance(value, str):
            view[name] = clip(value.split("?", 1)[0], 200)
        elif isinstance(value, dict):
            view[f"{name}_fields"] = [str(k) for k in value]
        elif value is not None and name != "timeout":
            view[f"{name}_type"] = type(value).__name__
    return view


def _outcome(result: Any) -> Tuple[bool, Optional[str], Optional[str]]:
    """工具正常返回后怎么记调用记录：(是否成功, 失败原因, 备注)。"""
    if not isinstance(result, dict):
        return True, None, None
    if result.get("needs_confirmation"):
        return True, None, "needs_confirmation"
    if result.get("timed_out"):
        return False, "执行超时，结果未知", None
    if "status_code" in result:  # 插件接口的响应
        status = f"HTTP {result['status_code']}"
        return (True, None, status) if result.get("ok") else (False, f"接口返回 {status}", None)
    return True, None, None


class ToolRegistry:
    def __init__(self, bridge: Any):
        self.bridge = bridge

    def _host_supports(self, spec: ToolSpec) -> bool:
        caps = _caps(self.bridge)
        if spec.caps and not all(c in caps for c in spec.caps):
            return False
        if spec.any_caps and not any(c in caps for c in spec.any_caps):
            return False
        if spec.name == "recent_events" and (self.bridge.store is None or not self.bridge.store.is_open):
            return False
        return True

    @staticmethod
    def key_allows(key: Dict[str, Any], spec: ToolSpec) -> bool:
        tiers = key.get("tiers") or {}
        if spec.tier == "confirm":
            return any(tiers.get(t) for t in RISKY_TIERS)
        return bool(tiers.get(spec.tier))

    def available(self, key: Dict[str, Any]) -> List[ToolSpec]:
        return [t for t in TOOLS if self.key_allows(key, t) and self._host_supports(t)]

    def catalog(self) -> List[Dict[str, Any]]:
        """管理页用：全部工具与是否被当前宿主支持。"""
        return [{"name": t.name, "title": t.title, "tier": t.tier, "description": t.description,
                 "supported": self._host_supports(t), "destructive": bool(t.annotations.get("destructiveHint"))}
                for t in TOOLS]

    @staticmethod
    def describe(spec: ToolSpec) -> Dict[str, Any]:
        return {"name": spec.name, "title": spec.title, "description": spec.description,
                "inputSchema": schema_of(spec.args), "annotations": {"title": spec.title, **spec.annotations}}

    async def call(self, key: Dict[str, Any], name: str, arguments: Any) -> Any:
        started = time.monotonic()

        def rejected(exc: Exception) -> Exception:
            """执行前就被拒绝（无权限、未知工具、参数不合法……）也记一条调用记录。"""
            self.bridge.audit(key, clip(str(name), 80), arguments, ok=False, error=getattr(exc, "message", str(exc)),
                              ms=int((time.monotonic() - started) * 1000))
            return exc

        spec = TOOL_MAP.get(name) if isinstance(name, str) else None
        if spec is None:
            raise rejected(ArgsError(f"未知工具：{clip(str(name), 80)}", unknown_tool=True))
        if not self.key_allows(key, spec):
            label = TIER_LABELS.get(spec.tier, "高风险操作")
            raise rejected(ToolError(
                f"当前密钥没有「{label}」权限，不能调用 {name}（在 DriveCat 的 MCP 桥接插件页面里开启）", "forbidden"))
        if not self._host_supports(spec):
            raise rejected(ToolError(f"当前 DriveCat 版本不支持 {name}，请升级 DriveCat", "host_too_old"))
        if arguments is None:
            arguments = {}
        if not isinstance(arguments, dict):
            raise rejected(ArgsError("arguments 必须是 JSON 对象"))
        try:
            args = spec.args.model_validate(arguments)
        except ValidationError as exc:
            problems = "; ".join(f"{'.'.join(str(p) for p in e['loc']) or '参数'}: {e['msg']}"
                                 for e in exc.errors()[:8])
            raise rejected(ArgsError(f"{name} 参数不合法：{problems}"))
        ctx = CallCtx(self.bridge, key)
        try:
            result = await spec.run(ctx, args)
        except Exception as exc:
            err = map_exception(exc)
            self.bridge.audit(key, name, arguments, ok=False, error=err.message,
                              ms=int((time.monotonic() - started) * 1000))
            raise err
        ok, error, note = _outcome(result)
        self.bridge.audit(key, name, arguments, ok=ok, error=error, note=note,
                          ms=int((time.monotonic() - started) * 1000))
        return fit_payload(result, MAX_RESULT_CHARS)


def result_text(result: Any) -> str:
    return dumps(result)
