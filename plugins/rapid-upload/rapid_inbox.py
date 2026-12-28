"""个人外部渠道接收分享：Telegram Bot 私聊 + 通用入站 Webhook（public=True）。

- Telegram Bot：与群 Bot（BotManager）共享插件级同一个 BotNet，同 Token 共用一条 getUpdates 轮询，
  不触发 409 Conflict。只响应白名单用户的私聊消息，自动提取消息里的分享链接与提取码，入队保存到
  「默认接收目录」，任务结束后回执结果。
- 通用入站 Webhook：独立免登录路由（POST /rapid-inbox/receive），仅接受常量时间校验通过的 Bearer /
  X-Inbox-Token 密钥（本地只存 SHA-256 摘要，生成时明文只展示一次），带每 IP 失败次数限流与请求频率
  上限，供 iOS 快捷指令、企业微信/飞书/钉钉转发脚本等外部工具调用。
"""

import asyncio
import hashlib
import hmac
import re
import secrets
import time
from collections import deque
from dataclasses import dataclass
from typing import Any, Awaitable, Callable, Deque, Dict, List, Optional, Set, Tuple

import rapid_crypto as rc
from rapid_codec import looks_like_codes
from rapid_common import UserError
from rapid_group_bot_net import BotApiError, BotNet, TelegramPoller
from rapid_group_bots import TG_TOKEN_RE, BotManager, _size, parse_command

INBOX_CONFIG_FILE = "inbox_config.json"
TOKEN_PREFIX = "dcr_"
MAX_WEBHOOK_TEXT = 65536
MAX_ALLOWED_USERS = 50
AUTH_FAIL_WINDOW = 600
AUTH_FAIL_LIMIT = 10
WEBHOOK_RATE_WINDOW = 60
WEBHOOK_RATE_LIMIT = 30
SKIP_NOTIFY_STATUSES = frozenset({"cancelled", "interrupted", "queued", "running"})

# 仅在群 Bot 处理的私聊指令，个人接收端安静忽略，避免双回执
_GROUP_PRIVATE_COMMANDS = frozenset({"bind", "unbind", "invite", "approve", "reject", "help"})

# 从聊天文案中提取 dc115:// 或网页短链 https?://.../s/{12位}#...
_LINK_CANDIDATE_RE = re.compile(
    r"(?:dc115://|https?://)[^\s<>\"'()\[\]{}，。！？、；：]+",
    re.IGNORECASE,
)
# 带标签的提取码（提取码 / 密码 / 口令 / pwd / code）
_LABELED_PWD_RE = re.compile(
    r"(?:提取码|访问码|密码|口令|pwd|password|code)\s*[:：=]?\s*([^\s\r\n]{1,64})",
    re.IGNORECASE,
)
_LEGACY_LINE_RE = re.compile(r"^\s*115://", re.IGNORECASE)

_endpoint = BotManager._endpoint
_origin = BotManager._origin
_mask_url = BotManager._mask_url
_restore_masked = BotManager._restore_masked


@dataclass
class _ReplyTarget:
    channel: str                  # "telegram" | "webhook"
    chat_id: Optional[int] = None
    reply_to: Optional[int] = None
    poller_key: str = ""
    notify_url: str = ""
    notify_tg: bool = False


def _token_digest(secret: str) -> str:
    return hashlib.sha256(secret.encode("utf-8")).hexdigest()


def extract_share_payload(text: str, explicit_password: str = "") -> Optional[Tuple[str, str]]:
    """从任意转发文本中提取 (分享链接或旧分享码文本, 提取码)；没有合法链接时返回 None。

    支持：
    - 一行或多行旧格式 `115://名称|大小|SHA1[|preid]`
    - `https://{relay}/s/{share_id}#k={key}` 与 `dc115://{share_id}[?r=...]#{key}`
    - 同条消息里附带的 `提取码：xxxx` / `密码: xxxx` 或紧跟链接后的单个短提取码
    """
    raw = (text or "").strip()
    if not raw:
        return None

    # 1. 旧格式 115:// 分享码（可能混杂普通说明文字，抽出所有 115:// 行）
    legacy_lines = [line.strip() for line in raw.splitlines() if _LEGACY_LINE_RE.match(line)]
    if legacy_lines and looks_like_codes("\n".join(legacy_lines)):
        return "\n".join(legacy_lines), ""

    # 2. dc115-v1 链接
    matched_link = ""
    matched_span: Optional[Tuple[int, int]] = None
    for m in _LINK_CANDIDATE_RE.finditer(raw):
        cand = m.group(0).rstrip(".,;:!?，。；：！？")
        parsed = rc.parse_link(cand)
        if "error" not in parsed:
            matched_link = cand
            matched_span = m.span()
            break
    if not matched_link or matched_span is None:
        return None

    if explicit_password:
        return matched_link, rc.normalize_password(explicit_password)

    rest = (raw[: matched_span[0]] + "\n" + raw[matched_span[1] :]).strip()
    if not rest:
        return matched_link, ""

    m_pwd = _LABELED_PWD_RE.search(rest)
    if m_pwd:
        return matched_link, rc.normalize_password(m_pwd.group(1))

    # 兜底：去掉链接后只剩一个简短非命令 token（例如“链接\nabc123”或“链接 abc123”）
    tokens = [tok for tok in re.split(r"[\t\n\v\f\r ]+", rest) if tok]
    if len(tokens) == 1:
        cand_pwd = tokens[0]
        if 1 <= len(cand_pwd) <= 32 and not cand_pwd.startswith(("/", "http://", "https://", "dc115://")):
            return matched_link, rc.normalize_password(cand_pwd)

    return matched_link, ""


def parse_allowed_users(raw: Any) -> List[int]:
    """解析白名单 TG 用户 ID（支持整型列表或逗号/空格/换行分隔的字符串）。"""
    if raw is None or raw == "":
        return []
    items: List[Any]
    if isinstance(raw, str):
        items = [s for s in re.split(r"[\s,，;；]+", raw.strip()) if s]
    elif isinstance(raw, list):
        items = raw
    else:
        raise UserError("白名单用户 ID 格式不对")
    out: List[int] = []
    seen: Set[int] = set()
    for item in items:
        if isinstance(item, bool):
            raise UserError("白名单用户 ID 必须是正整数")
        if isinstance(item, int):
            uid = item
        elif isinstance(item, str) and item.strip().isdigit():
            uid = int(item.strip())
        else:
            raise UserError(f"白名单用户 ID 格式不对：{item!r}（请填写纯数字 Telegram 用户 ID）")
        if uid <= 0:
            raise UserError("白名单用户 ID 必须是正整数")
        if uid not in seen:
            seen.add(uid)
            out.append(uid)
    if len(out) > MAX_ALLOWED_USERS:
        raise UserError(f"白名单最多允许 {MAX_ALLOWED_USERS} 个用户 ID")
    return out


class _SlidingGuard:
    """按客户端 IP 的轻量滑动窗口限流 / 鉴权失败锁定（内存态）。"""

    def __init__(self, limit: int, window: float, clock: Callable[[], float]):
        self.limit = limit
        self.window = window
        self.clock = clock
        self._hits: Dict[str, Deque[float]] = {}

    def _trim(self, key: str, now: float) -> Deque[float]:
        q = self._hits.get(key)
        if q is None:
            return deque()
        cutoff = now - self.window
        while q and q[0] <= cutoff:
            q.popleft()
        if not q:
            self._hits.pop(key, None)
        return q

    def blocked(self, key: str) -> Tuple[bool, int]:
        now = self.clock()
        q = self._trim(key, now)
        if len(q) >= self.limit:
            retry = max(1, int(self.window - (now - q[0])) + 1)
            return True, retry
        return False, 0

    def record(self, key: str) -> None:
        now = self.clock()
        q = self._trim(key, now)
        if len(self._hits) > 2048 and key not in self._hits:
            self._hits.clear()
        q.append(now)
        self._hits[key] = q

    def allow(self, key: str) -> Tuple[bool, int]:
        blocked, retry = self.blocked(key)
        if blocked:
            return False, retry
        self.record(key)
        return True, 0


class InboxManager:
    """个人外部渠道接收管理器（Telegram Bot 私聊 + 通用入站 Webhook）。"""

    def __init__(self, plugin: Any, net: Optional[BotNet] = None, *, shared_net: bool = False,
                 clock: Callable[[], float] = time.time):
        self.plugin = plugin
        self.log = (plugin.context.logger if getattr(plugin, "context", None) else None) or BotNet.__module__
        if isinstance(self.log, str):
            import logging
            self.log = logging.getLogger("rapid-upload.inbox")
        self.clock = clock
        self.net = net or BotNet(self.log, clock)
        self._shared_net = shared_net
        self._cfg: Dict[str, Any] = self._default_cfg()
        self._tg_key: str = ""
        self._replies: Dict[str, _ReplyTarget] = {}
        self._tasks: Set[asyncio.Task] = set()
        self._closing = False
        self._auth_fails = _SlidingGuard(AUTH_FAIL_LIMIT, AUTH_FAIL_WINDOW, clock)
        self._rate = _SlidingGuard(WEBHOOK_RATE_LIMIT, WEBHOOK_RATE_WINDOW, clock)

    @staticmethod
    def _default_cfg() -> Dict[str, Any]:
        return {
            "telegram": {
                "enabled": False,
                "token": "",
                "api_base": "",
                "allowed_users": [],
                "reply_result": True,
                "alert": "",
            },
            "webhook": {
                "enabled": False,
                "token_hash": "",
                "token_prefix": "",
                "notify_url": "",
                "notify_telegram": False,
            },
        }

    # ── 生命周期 ──

    async def start(self) -> None:
        self._cfg = self._load_cfg()
        if getattr(self.plugin, "receiver", None) is not None:
            self.plugin.receiver.task_listeners.append(self.on_task_finished)
        await self._activate()

    async def close(self) -> None:
        self._closing = True
        tasks = list(self._tasks)
        for t in tasks:
            t.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
        self._tasks.clear()
        await self._deactivate_tg()
        if not self._shared_net:
            await self.net.close()

    def _spawn(self, coro: Awaitable[Any]) -> None:
        if self._closing:
            getattr(coro, "close", lambda: None)()
            return

        async def guard() -> None:
            try:
                await coro
            except asyncio.CancelledError:
                raise
            except Exception as exc:  # noqa: BLE001
                self.log.warning(f"[RapidUpload] 外部接收回调异常: {type(exc).__name__}: {exc}")

        task = asyncio.get_running_loop().create_task(guard())
        self._tasks.add(task)
        task.add_done_callback(self._tasks.discard)

    # ── 配置持久化 ──

    def _load_cfg(self) -> Dict[str, Any]:
        base = self._default_cfg()
        raw = self.plugin.store.read(INBOX_CONFIG_FILE, {}, expect=dict)
        if isinstance(raw.get("telegram"), dict):
            tg = raw["telegram"]
            base["telegram"].update({
                "enabled": bool(tg.get("enabled")),
                "token": str(tg.get("token") or ""),
                "api_base": str(tg.get("api_base") or ""),
                "allowed_users": [u for u in (tg.get("allowed_users") or []) if isinstance(u, int) and u > 0],
                "reply_result": bool(tg.get("reply_result", True)),
                "alert": str(tg.get("alert") or ""),
            })
        if isinstance(raw.get("webhook"), dict):
            wh = raw["webhook"]
            base["webhook"].update({
                "enabled": bool(wh.get("enabled")),
                "token_hash": str(wh.get("token_hash") or ""),
                "token_prefix": str(wh.get("token_prefix") or ""),
                "notify_url": str(wh.get("notify_url") or ""),
                "notify_telegram": bool(wh.get("notify_telegram", False)),
            })
        return base

    def _save_cfg(self) -> None:
        self.plugin.store.write(INBOX_CONFIG_FILE, self._cfg)

    def public_config(self) -> Dict[str, Any]:
        tg = dict(self._cfg["telegram"])
        wh = dict(self._cfg["webhook"])
        tg["token_set"] = bool(tg.pop("token", ""))
        tg["api_base"] = _mask_url(tg.get("api_base"))
        poller = self.net.telegram.get(self._tg_key) if self._tg_key else None
        tg.update(
            running=bool(poller and poller.running),
            error=poller.error if poller else "",
            bot_username=(poller.me.get("username") if poller else "") or "",
        )
        wh["token_set"] = bool(wh.pop("token_hash", ""))
        wh["notify_url"] = _mask_url(wh.get("notify_url"), mask_path=True)
        plugin_id = getattr(getattr(self.plugin, "context", None), "plugin_id", "") or ""
        wh["public_available"] = bool(getattr(self.plugin, "public_inbox_enabled", False))
        wh["public_error"] = str(getattr(self.plugin, "public_inbox_error", "") or "")
        wh["endpoint_path"] = f"/api/plugins/{plugin_id}/rapid-inbox/receive" if plugin_id else ""
        return {"telegram": tg, "webhook": wh}

    async def configure(self, body: Dict[str, Any]) -> Dict[str, Any]:
        tg_in = dict(body.get("telegram")) if isinstance(body.get("telegram"), dict) else {}
        wh_in = dict(body.get("webhook")) if isinstance(body.get("webhook"), dict) else {}
        tg_old, wh_old = self._cfg["telegram"], self._cfg["webhook"]
        _restore_masked((
            (tg_in, tg_old, "api_base", False),
            (wh_in, wh_old, "notify_url", True),
        ))

        api_base = _endpoint(tg_in.get("api_base", tg_old.get("api_base", "")), "https", "http", "TG API 反代")
        new_token = str(tg_in.get("token") or "").strip()
        clear_tg = tg_in.get("clear_token") is True
        token = "" if clear_tg else (new_token or tg_old.get("token", ""))
        tg_enabled = bool(tg_in.get("enabled", tg_old.get("enabled")))
        if not new_token and token and _origin(api_base) != _origin(tg_old.get("api_base", "")):
            token = ""
            if tg_enabled:
                raise UserError("修改了 TG API 地址，请重新填写 Bot Token（旧 Token 不会发往新地址）")
        allowed_users = parse_allowed_users(
            tg_in["allowed_users"] if "allowed_users" in tg_in else tg_old.get("allowed_users", [])
        )
        reply_result = bool(tg_in.get("reply_result", tg_old.get("reply_result", True)))

        if tg_enabled:
            if not TG_TOKEN_RE.match(token):
                raise UserError("TG Bot Token 格式不对（形如 123456:ABC…）")
            if not allowed_users:
                raise UserError("启用 Telegram 接收前请至少填写一个允许投递的 Telegram 用户 ID（白名单）")
            conflict_fn = getattr(self.net, "tg_conflict", None)
            if callable(conflict_fn) and conflict_fn(token, api_base, ignore_owner="inbox"):
                raise UserError("这个 Bot Token 已在群 Bot 中使用不同的 TG API 地址，请统一 API 地址", 409)

        wh_enabled = bool(wh_in.get("enabled", wh_old.get("enabled")))
        notify_url = _endpoint(
            wh_in.get("notify_url", wh_old.get("notify_url", "")), "https", "http", "回调通知 Webhook ",
            lan_plain=True,
        )
        notify_telegram = bool(wh_in.get("notify_telegram", wh_old.get("notify_telegram", False)))
        token_hash = wh_old.get("token_hash", "")
        token_prefix = wh_old.get("token_prefix", "")
        if wh_in.get("clear_token") is True:
            token_hash = ""
            token_prefix = ""
        if wh_enabled and not token_hash:
            raise UserError("启用入站 Webhook 前请先生成 Webhook 密钥")

        self._cfg = {
            "telegram": {
                "enabled": tg_enabled,
                "token": token,
                "api_base": api_base,
                "allowed_users": allowed_users,
                "reply_result": reply_result,
                "alert": "",
            },
            "webhook": {
                "enabled": wh_enabled,
                "token_hash": token_hash,
                "token_prefix": token_prefix,
                "notify_url": notify_url,
                "notify_telegram": notify_telegram,
            },
        }
        self._save_cfg()
        await self._activate()
        return self.public_config()

    def rotate_webhook_token(self) -> Dict[str, Any]:
        """生成（或轮换）新的入站 Webhook 密钥，明文只在本次返回一次。"""
        secret = TOKEN_PREFIX + secrets.token_urlsafe(32)
        self._cfg["webhook"]["token_hash"] = _token_digest(secret)
        self._cfg["webhook"]["token_prefix"] = secret[: len(TOKEN_PREFIX) + 6]
        self._save_cfg()
        return {"token": secret, "token_prefix": self._cfg["webhook"]["token_prefix"],
                "config": self.public_config()}

    # ── TG 轮询启停（共享 BotNet） ──

    def _offset_slot(self, key: str) -> str:
        return hashlib.sha256(key.encode()).hexdigest()[:16]

    def _offset_load(self, key: str) -> int:
        groups = getattr(self.plugin, "groups", None)
        if groups is not None and getattr(groups, "gstore", None) is not None:
            val = (groups.gstore.load_config().get("tg_offsets") or {}).get(self._offset_slot(key))
            return val if rc.is_int(val) else 0
        raw = self.plugin.store.read("inbox_offsets.json", {}, expect=dict)
        val = raw.get(self._offset_slot(key))
        return val if rc.is_int(val) else 0

    def _offset_save(self, key: str, offset: int) -> None:
        groups = getattr(self.plugin, "groups", None)
        if groups is not None and getattr(groups, "gstore", None) is not None:
            cfg = groups.gstore.load_config()
            offsets = cfg.get("tg_offsets") if isinstance(cfg.get("tg_offsets"), dict) else {}
            offsets[self._offset_slot(key)] = offset
            cfg["tg_offsets"] = offsets
            groups.gstore.save_config(cfg)
            return
        raw = self.plugin.store.read("inbox_offsets.json", {}, expect=dict)
        raw[self._offset_slot(key)] = offset
        self.plugin.store.write("inbox_offsets.json", raw)

    def _on_tg_alert(self, message: str) -> None:
        self._cfg["telegram"]["alert"] = message
        self._save_cfg()

    async def _deactivate_tg(self) -> None:
        key = self._tg_key
        self._tg_key = ""
        if not key:
            return
        unsub = getattr(self.net, "tg_unsubscribe", None)
        if callable(unsub):
            await unsub("inbox", key)
        else:
            await self.net.release_tg(key)

    async def _activate(self) -> None:
        await self._deactivate_tg()
        if self._closing:
            return
        tg = self._cfg["telegram"]
        if not (tg.get("enabled") and tg.get("token") and tg.get("allowed_users")):
            return
        key = self.net.tg_key(tg["token"], tg.get("api_base", ""))
        try:
            sub = getattr(self.net, "tg_subscribe", None)
            if callable(sub):
                poller = sub(
                    "inbox", tg["token"], tg.get("api_base", ""),
                    handler=self._on_tg,
                    offset_load=lambda k=key: self._offset_load(k),
                    offset_save=lambda off, k=key: self._offset_save(k, off),
                    on_alert=self._on_tg_alert,
                )
            else:
                poller = self.net.tg(
                    tg["token"], tg.get("api_base", ""),
                    handler=self._on_tg,
                    offset_load=lambda k=key: self._offset_load(k),
                    offset_save=lambda off, k=key: self._offset_save(k, off),
                    on_alert=self._on_tg_alert,
                )
        except BotApiError as exc:
            self._on_tg_alert(exc.message)
            self.log.warning(f"[RapidUpload] 个人接收 TG Bot 未启动：{exc.message}")
            return
        self._tg_key = key
        poller.restart() if poller.stopped and not tg.get("alert") else poller.start()

    # ── 默认保存目录解析 ──

    def _default_target(self) -> Tuple[int, str, str]:
        settings = self.plugin.settings
        drive_id = int(settings.get("default_receive_drive_id") or 0)
        parent_id = str(settings.get("default_receive_parent_id") or "0")
        label = str(settings.get("default_receive_target_label") or "")
        drives = [
            d for d in self.plugin.context.list_drives()
            if str(d.get("drive_type")) == "115" and bool(d.get("is_active", True))
        ]
        if not drives:
            raise UserError("没有可用的 115 网盘，请先在 DriveCat 绑定并启用 115", 400)
        if drive_id <= 0:
            raise UserError("请先在「115 秒传 → 设置」中配置默认接收网盘和目录", 400)
        if not any(int(d["id"]) == drive_id for d in drives):
            raise UserError("默认接收网盘不存在或未启用，请在「115 秒传 → 设置」重新选择", 400)
        return drive_id, parent_id, label or "/"

    # ── 统一入队入口 ──

    async def enqueue_text(self, text: str, *, password: str = "",
                           reply: Optional[_ReplyTarget] = None) -> Dict[str, Any]:
        extracted = extract_share_payload(text, explicit_password=password)
        if extracted is None:
            raise UserError("未在消息中识别到有效的 115 秒传链接或 115:// 分享码", 400)
        link_text, pwd = extracted
        drive_id, parent_id, label = self._default_target()
        task = await self.plugin.receiver.create_task(
            text=link_text,
            password=pwd,
            drive_id=drive_id,
            parent_id=parent_id,
            target_label=label,
        )
        if reply is not None:
            tid = task["id"]
            self._replies[tid] = reply
            # 防止极快同步完成漏掉回执
            cur = self.plugin.receiver.tasks.get(tid)
            if cur is not None and cur.get("status") not in ("queued", "running"):
                items = (self.plugin.receiver._items.get(tid) or {}).get("items") or []
                self.on_task_finished(cur, items)
        return task

    # ── Telegram 私聊入站 ──

    async def _on_tg(self, poller: TelegramPoller, update: Dict[str, Any]) -> None:
        tg = self._cfg["telegram"]
        if not tg.get("enabled"):
            return
        msg = update.get("message")
        if not isinstance(msg, dict):
            return
        chat = msg.get("chat") if isinstance(msg.get("chat"), dict) else {}
        sender = msg.get("from") if isinstance(msg.get("from"), dict) else {}
        if chat.get("type") != "private":
            return
        uid = sender.get("id")
        if not isinstance(uid, int) or sender.get("is_bot") or uid not in set(tg.get("allowed_users") or []):
            return
        text = msg.get("text") or msg.get("caption")
        if not isinstance(text, str) or not text.strip():
            return

        chat_id, reply_to = chat.get("id"), msg.get("message_id")
        cmd, args = parse_command(text, poller.me.get("username") or "")
        if cmd in _GROUP_PRIVATE_COMMANDS:
            return
        if cmd in ("inbox", "status"):
            try:
                _, _, label = self._default_target()
                target_tip = f"默认目录：{label}"
            except UserError as exc:
                target_tip = f"默认目录未就绪（{exc.message}）"
            await poller.send_message(
                chat_id,
                f"📥 115 秒传个人接收已开启\n{target_tip}\n直接发送分享链接（可附带提取码）或 115:// 分享码即可自动秒存。",
                reply_to=reply_to,
            )
            return

        payload_text = args if cmd in ("receive", "save") else text
        extracted = extract_share_payload(payload_text)
        if extracted is None:
            if cmd in ("receive", "save"):
                await poller.send_message(
                    chat_id, "❓ 未识别到有效的分享链接，请发送 https://…/s/…#k=…、dc115://… 或 115://…",
                    reply_to=reply_to,
                )
            return

        reply_target = _ReplyTarget(
            channel="telegram",
            chat_id=int(chat_id),
            reply_to=int(reply_to) if isinstance(reply_to, int) else None,
            poller_key=self._tg_key,
        ) if tg.get("reply_result", True) else None

        try:
            task = await self.enqueue_text(payload_text, reply=reply_target)
        except UserError as exc:
            await poller.send_message(chat_id, f"❌ 无法接收：{exc.message}", reply_to=reply_to)
            return

        target = task.get("target") or {}
        await poller.send_message(
            chat_id,
            f"⏳ 已加入秒存队列：{task.get('title') or '未命名分享'}\n"
            f"{task.get('total', 0)} 个文件 · {_size(task.get('total_size'))}\n"
            f"保存到：{target.get('drive_name') or ''} {target.get('label') or '/'}",
            reply_to=reply_to,
        )

    # ── 通用 Webhook 入站 ──

    def authenticate_webhook(self, *, client_ip: str, token: str) -> None:
        wh = self._cfg["webhook"]
        if not wh.get("enabled") or not wh.get("token_hash"):
            raise UserError("外部 Webhook 接收未启用", 403)
        blocked, retry = self._auth_fails.blocked(client_ip)
        if blocked:
            raise UserError("认证失败次数过多，请稍后再试", 429, extra={"retry_after": retry})
        given = (token or "").strip()
        if not given or not hmac.compare_digest(_token_digest(given), wh["token_hash"]):
            self._auth_fails.record(client_ip)
            raise UserError("Webhook 密钥无效", 401)
        ok, retry = self._rate.allow(client_ip)
        if not ok:
            raise UserError("请求过于频繁，请稍后再试", 429, extra={"retry_after": retry})

    async def handle_webhook(self, *, client_ip: str, token: str, text: str,
                             password: str = "") -> Dict[str, Any]:
        self.authenticate_webhook(client_ip=client_ip, token=token)
        if not isinstance(text, str) or not text.strip():
            raise UserError("text 不能为空", 400)
        if len(text) > MAX_WEBHOOK_TEXT:
            raise UserError(f"text 不能超过 {MAX_WEBHOOK_TEXT} 个字符", 413)
        wh = self._cfg["webhook"]
        reply = None
        if wh.get("notify_url") or wh.get("notify_telegram"):
            reply = _ReplyTarget(
                channel="webhook",
                notify_url=str(wh.get("notify_url") or ""),
                notify_tg=bool(wh.get("notify_telegram")),
            )
        task = await self.enqueue_text(text, password=password, reply=reply)
        return {
            "ok": True,
            "task_id": task["id"],
            "title": task.get("title") or "",
            "total": task.get("total", 0),
            "total_size": task.get("total_size", 0),
            "target": task.get("target") or {},
            "status": task.get("status"),
        }

    # ── 任务终态回执 ──

    @staticmethod
    def build_result_message(task: Dict[str, Any], items: List[Dict[str, Any]]) -> Tuple[str, Dict[str, int]]:
        counts = {"success": 0, "skipped": 0, "unavailable": 0, "share_offline": 0, "failed": 0, "auth_expired": 0}
        for it in items:
            st = it.get("status")
            if st in counts:
                counts[st] += 1
        title = task.get("title") or "未命名分享"
        status = task.get("status")
        target = task.get("target") or {}
        dest = f"{target.get('drive_name') or ''} {target.get('label') or '/'}".strip()
        if status == "auth_expired":
            head = f"🔑 秒存已暂停（115 登录失效）：{title}"
        elif status == "failed" or counts["failed"] or counts["share_offline"] or counts["unavailable"]:
            head = f"⚠️ 秒存结束（部分未成功）：{title}"
        else:
            head = f"✅ 秒存完成：{title}"
        parts = []
        labels = (
            ("success", "成功"), ("skipped", "已存在"), ("share_offline", "分享方离线"),
            ("unavailable", "115 无此文件"), ("failed", "失败"), ("auth_expired", "登录失效"),
        )
        for key, label in labels:
            if counts[key]:
                parts.append(f"{label} {counts[key]}")
        lines = [head]
        if parts:
            lines.append(" · ".join(parts))
        if dest:
            lines.append(f"目录：{dest}")
        if task.get("message"):
            lines.append(f"说明：{task['message']}")
        return "\n".join(lines), counts

    def on_task_finished(self, task: Dict[str, Any], items: List[Dict[str, Any]]) -> None:
        if self._closing:
            return
        tid = task.get("id")
        if not isinstance(tid, str):
            return
        target = self._replies.pop(tid, None)
        if target is None or task.get("status") in SKIP_NOTIFY_STATUSES:
            return
        text, counts = self.build_result_message(task, items)
        payload = {
            "event": "rapid_receive_finished",
            "task_id": tid,
            "title": task.get("title") or "",
            "status": task.get("status"),
            "counts": counts,
            "target": task.get("target") or {},
            "text": text,
        }
        self._spawn(self._send_reply(target, text, payload))

    async def _send_reply(self, target: _ReplyTarget, text: str, payload: Dict[str, Any]) -> None:
        if target.channel == "telegram" and target.chat_id is not None:
            poller = self.net.telegram.get(target.poller_key)
            if poller is None:
                tg = self._cfg["telegram"]
                if tg.get("token"):
                    poller = TelegramPoller(self.net, tg["token"], tg.get("api_base", ""),
                                            handler=self._on_tg, offset_load=lambda: 0,
                                            offset_save=lambda _: None, on_alert=lambda _: None)
            if poller is not None:
                await poller.send_message(target.chat_id, text, reply_to=target.reply_to)
            return

        if target.channel == "webhook":
            jobs: List[Awaitable[Any]] = []
            if target.notify_url:
                jobs.append(self.net.post_webhook(target.notify_url, payload))
            if target.notify_tg:
                tg = self._cfg["telegram"]
                users = tg.get("allowed_users") or []
                if tg.get("token") and users:
                    poller = self.net.telegram.get(self._tg_key) or TelegramPoller(
                        self.net, tg["token"], tg.get("api_base", ""),
                        handler=self._on_tg, offset_load=lambda: 0,
                        offset_save=lambda _: None, on_alert=lambda _: None,
                    )
                    jobs.append(poller.send_message(users[0], text))
            if jobs:
                results = await asyncio.gather(*jobs, return_exceptions=True)
                for res in results:
                    if isinstance(res, BaseException) and not isinstance(res, asyncio.CancelledError):
                        self.log.warning(f"[RapidUpload] Webhook 结果回执失败: {res}")

    async def send_test(self) -> Dict[str, Any]:
        """测试当前已启用的个人接收渠道（向白名单首位 TG 用户 / Webhook 回调 URL 发送测试消息）。"""
        tg = self._cfg["telegram"]
        wh = self._cfg["webhook"]
        sent: List[str] = []
        if tg.get("enabled") and tg.get("token") and tg.get("allowed_users"):
            poller = self.net.telegram.get(self._tg_key) or TelegramPoller(
                self.net, tg["token"], tg.get("api_base", ""),
                handler=self._on_tg, offset_load=lambda: 0,
                offset_save=lambda _: None, on_alert=lambda _: None,
            )
            try:
                await poller.send_message(tg["allowed_users"][0], "✅ DriveCat 115 秒传个人接收测试：通道正常")
            except BotApiError as exc:
                raise UserError(f"Telegram 测试失败：{exc.message}", 502) from None
            sent.append("telegram")
        if wh.get("notify_url"):
            try:
                await self.net.post_webhook(
                    wh["notify_url"],
                    {"event": "rapid_inbox_test", "text": "DriveCat 115 秒传个人接收测试：回调正常"},
                )
            except BotApiError as exc:
                raise UserError(f"Webhook 回调测试失败：{exc.message}", 502) from None
            sent.append("webhook_notify")
        if not sent:
            raise UserError("请先启用 Telegram 接收或填写 Webhook 回调通知地址", 400)
        return {"ok": True, "channels": sent}
