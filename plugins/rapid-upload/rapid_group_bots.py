"""群主侧 Bot 业务层（TG Bot / QQ OneBot v11 / Webhook）：播报、群公屏指令、私聊指令、/bind 与 /save 闭环。

网络收发见 rapid_group_bot_net（同 Token 共享一个 getUpdates、同端点共享一条 WS）。本模块：

- 配置存在群记录 bot_config（groups_index.json，本身就是私密文件）；对外视图不含 Token / access_token。
  一个 TG 群（chat_id）只能绑定一个 DC 群；只有 active 的群主会启用 Bot。
- 播报：event_listeners → 按 event_id 去重（last_notified_event_id）→ post_created / post_updated 播到公屏
  （正常显示片名与标签，不做脱敏；链接用不含 #i= / #k= 的公屏入口），TG 附「⚡ 秒存到我的 115」按钮；
  member_pending / provider_misbehaving 私聊发给群主自己绑定的外部账号（TG 带同意 / 拒绝按钮）。
  重连后 catch_up 补播离线期间的事件（超过 1 天的只推进游标不播）。
- 群公屏指令：/search <词>、@Bot 搜 <词>、/latest、/info <序号|ID>、/save <序号|ID>。
- 私聊指令（严格校验私聊，群里发只提示）：/bind <码>、/unbind、群主 /invite [次数] [天数]、/approve、/reject。
- /bind（M4）：拉取 Relay 上的加密绑定码 → group_cmd_key 解密 → 未过期且常量时间比对一致 →
  (platform:ext_id → member_id) 只存本地 bot_bindings.json；同一外部账号后绑覆盖先绑，并通知原成员的其他账号。
- /save：可信 from.id → 本地绑定 → §5.5 save_post 加密指令经 Relay /commands → 解密 §5.6 回执 → 回复。
  目标就是群主本人时直接在本机执行（同样遵守 remote_save_enabled 开关）。
- 角色：降为成员立刻停掉该群 Bot；升为群主时游标从当前 last_event_id 起步，避免历史刷屏。
"""

import asyncio
import base64
import hashlib
import hmac
import re
import secrets
from dataclasses import dataclass
from typing import Any, Awaitable, Callable, Dict, List, Optional, Set, Tuple
from urllib.parse import urlsplit

import rapid_crypto as rc
import rapid_group_crypto as gc
from rapid_common import UserError
from rapid_group_bot_net import BotApiError, BotNet, OneBotLink, TelegramPoller

CATCHUP_MAX_AGE = 86400
CATCHUP_PAGES = 10
LIST_LIMIT = 8
MAX_INVITE_USES = 1000
MAX_INVITE_DAYS = 30
TG_TOKEN_RE = re.compile(r"^[0-9]{3,20}:[A-Za-z0-9_-]{20,80}$")
TG_CHAT_RE = re.compile(r"^(-?[0-9]{1,20}|@[A-Za-z0-9_]{5,32})$")
SAVE_BUTTON = "⚡ 秒存到我的 115"
REPLY_TEXT = {
    "queued": "✅ 已加入秒存队列", "already_saved": "👌 已经存过了", "disabled": "⛔ 对方关闭了远程秒存",
    "no_target": "📁 对方还没设置这个群的默认秒存目录", "post_not_found": "❓ 群里没有这个资源",
    "expired": "⏱ 指令已过期（两端时钟相差超过 2 分钟）", "duplicate": "🔁 这条指令已经处理过",
    "unsupported": "对方的 DriveCat 版本不支持远程秒存", "error": "❌ 秒存失败",
}

Send = Callable[..., Awaitable[Any]]


@dataclass
class _Ctx:
    ext: str                 # "tg:<uid>" / "qq:<uin>"（来自平台的可信发送者 ID）
    private: bool
    gids: List[str]          # 这条消息可能属于的 DC 群
    send: Send               # send(text, buttons=None)


def _size(n: Any) -> str:
    n = float(n) if isinstance(n, (int, float)) else 0.0
    for unit in ("B", "KB", "MB", "GB", "TB"):
        if n < 1024 or unit == "TB":
            return f"{n:.0f} {unit}" if unit == "B" else f"{n:.1f} {unit}"
        n /= 1024
    return ""


def _url(value: Any, schemes: Tuple[str, ...], what: str) -> str:
    text = str(value or "").strip()
    if not text:
        return ""
    parts = urlsplit(text)
    if parts.scheme not in schemes or not parts.netloc or len(text) > 500:
        raise UserError(f"{what}地址不合法")
    return text.rstrip("/")


def parse_command(text: str, bot_name: str = "", self_at: str = "") -> Tuple[str, str]:
    """→ (指令名, 参数串)。支持 /cmd@BotName 与「@Bot 搜 词」；不是指令返回 ("", "")。"""
    text = (text or "").strip()
    for mention in ([f"@{bot_name}"] if bot_name else []) + ([self_at] if self_at else []):
        if text.lower().startswith(mention.lower()):
            rest = text[len(mention):].strip()
            if rest.startswith("搜"):
                return "search", rest[1:].strip()
            text = rest
            break
    if not text.startswith("/"):
        return "", ""
    head, _, rest = text.partition(" ")
    name, _, at = head[1:].partition("@")
    if at and bot_name and at.lower() != bot_name.lower():
        return "", ""                       # 发给同群另一个 Bot 的指令
    return name.lower(), rest.strip()


class BotManager:
    def __init__(self, svc: Any, net: Optional[BotNet] = None, *, shared_net: bool = False):
        self.svc = svc
        self.log = svc.log
        self.net = net or BotNet(svc.log, svc.clock)
        self._shared_net = shared_net
        self._uses: Dict[str, Dict[str, str]] = {}      # gid → {"tg": key, "ob": key}
        self._locks: Dict[str, asyncio.Lock] = {}
        self._tasks: Set[asyncio.Task] = set()
        self._closing = False

    # ── 生命周期 ──

    async def start(self) -> None:
        self.svc.event_listeners.append(self.on_event)
        self.svc.role_listeners.append(self.on_role)
        self.svc.auth_listeners.append(lambda gid, _entry: self._spawn(self.catch_up(gid)))
        deactivate_listeners = getattr(self.svc, "deactivate_listeners", None)
        if isinstance(deactivate_listeners, list):     # 2.3：被踢 / 退群 / 被拒后立即释放该群的 TG 轮询与 OneBot 连接
            deactivate_listeners.append(lambda gid, _status: self._spawn(self.deactivate(gid)))
        for gid in list(self.svc.groups):
            await self._activate(gid)

    async def close(self) -> None:
        self._closing = True
        tasks = list(self._tasks)
        for t in tasks:
            t.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
        self._tasks.clear()
        if self._shared_net:
            for gid in list(self._uses):
                await self.deactivate(gid)
        else:
            self._uses.clear()
            await self.net.close()                  # 先停全部轮询 / 连接，最后关 aiohttp 会话

    def _spawn(self, coro: Awaitable[Any]) -> None:
        if self._closing:
            getattr(coro, "close", lambda: None)()
            return

        async def guard() -> None:
            try:
                await coro
            except asyncio.CancelledError:
                raise
            except UserError as exc:
                self.log.info(f"[RapidUpload] Bot 任务未完成: {exc}")
            except Exception as exc:  # noqa: BLE001
                self.log.warning(f"[RapidUpload] Bot 任务异常: {type(exc).__name__}: {exc}")
        task = asyncio.get_running_loop().create_task(guard())
        self._tasks.add(task)
        task.add_done_callback(self._tasks.discard)

    # ── 配置 ──

    def _cfg(self, gid: str) -> Dict[str, Any]:
        cfg = (self.svc.groups.get(gid) or {}).get("bot_config")
        return cfg if isinstance(cfg, dict) else {}

    def _enabled(self, gid: str) -> bool:
        rec = self.svc.groups.get(gid) or {}
        cfg = self._cfg(gid)
        return rec.get("status") == "active" and rec.get("role") == "owner" and any(
            isinstance(cfg.get(k), dict) and cfg[k].get("enabled") for k in ("telegram", "onebot", "webhook"))

    MASKED_PATH = "/***"           # 2.17：Webhook 路径型凭证的脱敏占位

    @staticmethod
    def _mask_url(url: Any, *, mask_path: bool = False) -> str:
        """2.17：对外展示的端点地址脱敏——去掉 userinfo 与 # 片段，query 只保留参数名、值一律 ***。

        mask_path=True（用于 webhook.url）时，非空且非 "/" 的路径整体替换为 "/***"：
        https://example.org/hooks/<secret> 这类路径携带密钥的地址绝不回显。"""
        from urllib.parse import parse_qsl, urlunsplit
        if not isinstance(url, str) or not url:
            return ""
        try:
            p = urlsplit(url)
        except ValueError:
            return ""
        netloc = p.netloc.rpartition("@")[2]
        pairs = parse_qsl(p.query, keep_blank_values=True)
        query = "&".join(f"{k}=***" for k, _ in pairs) if pairs else ("***" if p.query else "")
        path = p.path
        if mask_path and path and path != "/":
            path = BotManager.MASKED_PATH
        return urlunsplit((p.scheme, netloc, path, query, ""))

    def public_config(self, gid: str) -> Dict[str, Any]:
        cfg = self._cfg(gid)
        tg, ob, wh = (dict(cfg.get(k) or {}) for k in ("telegram", "onebot", "webhook"))
        tg["token_set"] = bool(tg.pop("token", ""))
        ob["access_token_set"] = bool(ob.pop("access_token", ""))
        # 2.17：地址里的 query token / userinfo 凭证不回显；Webhook 连路径一起脱敏（路径型密钥）
        for part, key, mask_path in ((tg, "api_base", False), (ob, "ws_url", False), (ob, "http_url", False),
                                     (wh, "url", True)):
            if key in part:
                part[key] = self._mask_url(part.get(key), mask_path=mask_path)
        uses = self._uses.get(gid, {})
        poller = self.net.telegram.get(uses.get("tg", ""))
        link = self.net.onebot.get(uses.get("ob", ""))
        tg.update(running=bool(poller and poller.running), error=poller.error if poller else "",
                  bot_username=(poller.me.get("username") if poller else "") or "")
        ob.update(online=bool(link and link.online), error=link.error if link else "")
        return {"telegram": tg, "onebot": ob, "webhook": wh, "alert": cfg.get("alert") or "",
                "bindings": len(self.svc.gstore.load_bindings(gid))}

    # ── 2.17：端点地址校验（公网强制加密、局域网明确受信任、禁止 userinfo）与 2.15：chat_id 规范化 ──

    @staticmethod
    def _trusted_lan(host: str) -> bool:
        """只有字面量回环 / 私网 / 链路本地 IP（及 localhost）才算受信任局域网；域名一律按公网处理。"""
        import ipaddress
        h = (host or "").strip("[]").lower()
        if h == "localhost":
            return True
        try:
            ip = ipaddress.ip_address(h)
        except ValueError:
            return False
        return ip.is_loopback or ip.is_private or ip.is_link_local

    @classmethod
    def _endpoint(cls, value: Any, secure: str, plain: str, what: str, *, lan_plain: bool = False) -> str:
        text = str(value or "").strip()
        if not text:
            return ""
        parts = urlsplit(text)
        if parts.scheme not in (secure, plain) or not parts.netloc or not parts.hostname or len(text) > 500:
            raise UserError(f"{what}地址不合法")
        if parts.username or parts.password:
            raise UserError(f"{what}地址不能包含用户名或密码，请把凭证填到对应的 Token 字段")
        if parts.fragment:
            raise UserError(f"{what}地址不能包含 # 片段")
        if parts.scheme == plain and not (lan_plain and cls._trusted_lan(parts.hostname)):
            hint = "只有回环 / 局域网 IP 地址可以不加密" if lan_plain else "公网地址必须加密"
            raise UserError(f"{what}必须使用 {secure}://（{hint}）")
        return text.rstrip("/")

    @staticmethod
    def _origin(url: Any) -> str:
        if not isinstance(url, str) or not url:
            return ""
        p = urlsplit(url)
        return f"{p.scheme}://{p.netloc.lower()}"

    @staticmethod
    def _norm_chat(chat_id: Any) -> str:
        """TG chat_id 规范化：数字 ID 原样；@username 统一小写（Telegram 用户名不区分大小写）。"""
        c = str(chat_id or "").strip()
        return c.lower() if c.startswith("@") else c

    @staticmethod
    def _has_masked_path(url: Any) -> bool:
        """2.17：地址路径是否为脱敏占位 "/***"（说明前端提交的是脱敏展示值，而不是真实地址）。"""
        if not isinstance(url, str) or not url:
            return False
        try:
            return urlsplit(url.strip()).path == BotManager.MASKED_PATH
        except ValueError:
            return False

    @classmethod
    def _restore_masked(cls, parts: Any) -> None:
        """2.17：前端把 public_config() 脱敏后的地址原样提交回来 = 没改：还原为已保存的真实地址（不把 *** 写进配置）。

        parts: [(提交的 dict, 已保存的 dict, 键, 是否路径脱敏)]。路径脱敏的地址若带 "/***" 占位却与已保存地址的
        脱敏值不一致（改了 host / origin / query，或原本就没有已保存地址），绝不复用旧地址，要求重新填写。"""
        for part, prev, key, mask_path in parts:
            value, saved = part.get(key), prev.get(key)
            if not isinstance(value, str) or not value.strip():
                continue
            text = value.strip()
            if (isinstance(saved, str) and saved and text != saved
                    and text == cls._mask_url(saved, mask_path=mask_path)):
                part[key] = saved
            elif mask_path and cls._has_masked_path(text):
                raise UserError("Webhook 地址已脱敏显示，修改地址时请重新填写完整的 Webhook 地址（旧地址不会沿用）")

    async def configure(self, gid: str, body: Dict[str, Any]) -> Dict[str, Any]:
        rec = self.svc._require(gid)
        if rec.get("role") != "owner":
            raise UserError("只有群主可以配置 Bot", 403)
        old = self._cfg(gid)
        was_enabled = self._enabled(gid)
        tg_in, ob_in, wh_in = (body.get(k) if isinstance(body.get(k), dict) else {}
                               for k in ("telegram", "onebot", "webhook"))
        tg_old, ob_old = old.get("telegram") or {}, old.get("onebot") or {}
        tg_in, ob_in, wh_in = dict(tg_in), dict(ob_in), dict(wh_in)
        self._restore_masked(((tg_in, tg_old, "api_base", False), (ob_in, ob_old, "ws_url", False),
                              (ob_in, ob_old, "http_url", False), (wh_in, old.get("webhook") or {}, "url", True)))

        api_base = self._endpoint(tg_in.get("api_base", tg_old.get("api_base", "")), "https", "http", "TG API 反代")
        new_token = str(tg_in.get("token") or "").strip()
        token = new_token or tg_old.get("token", "")                     # 空串 = 不修改
        tg_enabled = bool(tg_in.get("enabled", tg_old.get("enabled")))
        if not new_token and token and self._origin(api_base) != self._origin(tg_old.get("api_base", "")):
            # 2.17：API 地址换了 origin：旧 Token 绝不发往新地址
            token = ""
            if tg_enabled:
                raise UserError("修改了 TG API 地址，请重新填写 Bot Token（旧 Token 不会发往新地址）")
        chat_id = self._norm_chat(tg_in.get("chat_id", tg_old.get("chat_id", "")))
        tg = {"enabled": tg_enabled, "token": token, "chat_id": chat_id, "api_base": api_base}
        if tg["enabled"]:
            if not TG_TOKEN_RE.match(token):
                raise UserError("TG Bot Token 格式不对（形如 123456:ABC…）")
            if not TG_CHAT_RE.match(chat_id):
                raise UserError("TG 群 chat_id 不合法（形如 -100123… 或 @频道名）")
            for other, orec in self.svc.groups.items():
                otg = (orec.get("bot_config") or {}).get("telegram") or {}
                if other == gid or not otg.get("enabled"):
                    continue
                if self._norm_chat(otg.get("chat_id")) == chat_id:
                    raise UserError("这个 TG 群已经绑定了另一个 DriveCat 群（一个 TG 群只能绑定一个群）", 409)
                if otg.get("token") == token and str(otg.get("api_base") or "").rstrip("/") != api_base:
                    # 2.15：同一 Token 只能有一个 getUpdates：不同 API 地址会双轮询导致 409
                    raise UserError("这个 Bot Token 已在另一个群使用不同的 TG API 地址，请统一 API 地址", 409)
            conflict_fn = getattr(self.net, "tg_conflict", None)
            if callable(conflict_fn) and conflict_fn(token, api_base, ignore_owner="groups"):
                raise UserError("这个 Bot Token 已在个人接收渠道中使用不同的 TG API 地址，请统一 API 地址", 409)

        ws_url = self._endpoint(ob_in.get("ws_url", ob_old.get("ws_url", "")), "wss", "ws", "OneBot WebSocket ",
                                lan_plain=True)
        http_url = self._endpoint(ob_in.get("http_url", ob_old.get("http_url", "")), "https", "http", "OneBot HTTP ",
                                  lan_plain=True)
        new_access = str(ob_in.get("access_token") or "").strip()
        access = new_access or ("" if ob_in.get("clear_access_token") else ob_old.get("access_token", ""))
        moved = (self._origin(ws_url) != self._origin(ob_old.get("ws_url", ""))
                 or self._origin(http_url) != self._origin(ob_old.get("http_url", "")))
        if access and not new_access and moved:
            # 2.17：OneBot 端点换了 origin：旧 access_token 不能沿用，必须重填或显式清除
            raise UserError("修改了 OneBot 地址，请重新填写 access_token（或勾选清除），旧凭证不会发往新地址")
        qq_group = ob_in.get("group_id", ob_old.get("group_id"))
        ob = {"enabled": bool(ob_in.get("enabled", ob_old.get("enabled"))), "access_token": access,
              "ws_url": ws_url, "http_url": http_url,
              "group_id": qq_group if rc.is_int(qq_group) and qq_group > 0 else None}
        if ob["enabled"] and not (ob["ws_url"] or ob["http_url"]):
            raise UserError("请填写 OneBot 正向 WebSocket 或 HTTP 地址")
        wh_old = old.get("webhook") or {}
        wh = {"enabled": bool(wh_in.get("enabled", wh_old.get("enabled"))),
              "url": self._endpoint(wh_in.get("url", wh_old.get("url", "")), "https", "http", "Webhook ",
                                    lan_plain=True)}
        if wh["enabled"] and not wh["url"]:
            raise UserError("请填写 Webhook 地址")

        rec["bot_config"] = {"telegram": tg, "onebot": ob, "webhook": wh}   # 重新配置即清掉旧告警
        if not was_enabled:
            self._reset_cursor(gid)
        self.svc._save_index()
        await self._activate(gid)
        return self.public_config(gid)

    def _reset_cursor(self, gid: str) -> None:
        """新启用 / 新群主：从群当前 last_event_id 起播，不刷历史。"""
        last = (self.svc.cache(gid).get("info") or {}).get("last_event_id")
        self.svc.groups[gid]["last_notified_event_id"] = last if rc.is_int(last) else 0

    def _alert(self, key: str, kind: str, message: str) -> None:
        for gid, uses in self._uses.items():
            if uses.get(kind) == key and gid in self.svc.groups:
                self.svc.groups[gid].setdefault("bot_config", {})["alert"] = message
        self.svc._save_index()

    # ── 启停（共享连接按引用计数释放） ──

    def _offset_slot(self, key: str) -> str:
        return hashlib.sha256(key.encode()).hexdigest()[:16]

    def _offset_load(self, key: str) -> int:
        value = (self.svc.gstore.load_config().get("tg_offsets") or {}).get(self._offset_slot(key))
        return value if rc.is_int(value) else 0

    def _offset_save(self, key: str, offset: int) -> None:
        config = self.svc.gstore.load_config()
        offsets = config.get("tg_offsets") if isinstance(config.get("tg_offsets"), dict) else {}
        offsets[self._offset_slot(key)] = offset
        config["tg_offsets"] = offsets
        self.svc.gstore.save_config(config)

    async def _activate(self, gid: str) -> None:
        await self.deactivate(gid)
        if self._closing or not self._enabled(gid):
            return
        cfg, uses = self._cfg(gid), {}
        tg, ob = cfg.get("telegram") or {}, cfg.get("onebot") or {}
        if tg.get("enabled") and tg.get("token"):
            key = self.net.tg_key(tg["token"], tg.get("api_base", ""))
            try:
                tg_fn = getattr(self.net, "tg_subscribe", None)
                if callable(tg_fn):
                    poller = tg_fn("groups", tg["token"], tg.get("api_base", ""), handler=self._on_tg,
                                   offset_load=lambda k=key: self._offset_load(k),
                                   offset_save=lambda off, k=key: self._offset_save(k, off),
                                   on_alert=lambda m, k=key: self._alert(k, "tg", m))
                else:
                    poller = self.net.tg(tg["token"], tg.get("api_base", ""), handler=self._on_tg,
                                         offset_load=lambda k=key: self._offset_load(k),
                                         offset_save=lambda off, k=key: self._offset_save(k, off),
                                         on_alert=lambda m, k=key: self._alert(k, "tg", m))
            except BotApiError as exc:
                # 2.15：同一 Token 已在别的群用不同 API 地址轮询：本群不启动 TG（避免双轮询 409），写告警
                poller = None
                rec = self.svc.groups.get(gid)
                if isinstance(rec, dict) and isinstance(rec.get("bot_config"), dict):
                    rec["bot_config"]["alert"] = exc.message
                    self.svc._save_index()
                self.log.warning(f"[RapidUpload] 群 {gid} 的 TG Bot 未启动：{exc.message}")
            if poller is not None:
                uses["tg"] = key
                poller.restart() if poller.stopped and not cfg.get("alert") else poller.start()
        if ob.get("enabled"):
            link = await self.net.ob(ws_url=ob.get("ws_url", ""), http_url=ob.get("http_url", ""),
                                     access_token=ob.get("access_token", ""), handler=self._on_qq,
                                     on_alert=lambda m, k=(ob.get("ws_url") or ob.get("http_url")): self._alert(k, "ob", m))
            uses["ob"] = (ob.get("ws_url") or ob.get("http_url") or "").strip()
            link.start()
        self._uses[gid] = uses

    async def deactivate(self, gid: str) -> None:
        uses = self._uses.pop(gid, {})
        still = {(k, v) for u in self._uses.values() for k, v in u.items()}
        if uses.get("tg") and ("tg", uses["tg"]) not in still:
            unsub = getattr(self.net, "tg_unsubscribe", None)
            if callable(unsub):
                await unsub("groups", uses["tg"])
            else:
                await self.net.release_tg(uses["tg"])
        if uses.get("ob") and ("ob", uses["ob"]) not in still:
            await self.net.release_ob(uses["ob"])

    async def purge_group(self, gid: str) -> None:
        """2.6：群身份 / 密钥 / Relay 变化（覆盖导入）时彻底清除该群的 Bot 状态，绝不让旧配置串到新身份：
        停掉该群的 TG 轮询 / OneBot 连接，清除 bot_config 与播报游标，清空外部账号绑定。
        tg_offsets 按 Token 槽位存储（不属于某个群），由仍在使用该 Token 的群继续维护，这里不动。"""
        await self.deactivate(gid)
        self.forget_active(gid)                     # P0-03：身份覆盖后旧身份的 active 成员集合立即作废
        rec = self.svc.groups.get(gid)
        changed = False
        if isinstance(rec, dict):
            for key in ("bot_config", "last_notified_event_id"):
                if rec.pop(key, None) is not None:
                    changed = True
        if changed:
            self.svc._save_index()
        try:
            if self.svc.gstore.load_bindings(gid):
                self.svc.gstore.save_bindings(gid, {})
        except Exception as exc:  # noqa: BLE001 - 绑定文件随群缓存目录一并删除，这里失败只记日志
            self.log.warning(f"[RapidUpload] 清除群 {gid} 的 Bot 绑定失败: {type(exc).__name__}")
        lock = self._locks.get(gid)
        if lock is not None and not lock.locked():
            self._locks.pop(gid, None)

    def on_role(self, gid: str, old: str, new: str) -> None:
        if new == "owner":
            self._reset_cursor(gid)
            self.svc._save_index()
        self._spawn(self._activate(gid))         # 降为成员时 _enabled 为假：只停不启（防同 Token 409）

    # ── 播报 ──

    def on_event(self, gid: str, event: Dict[str, Any]) -> None:
        if self._enabled(gid):
            self._spawn(self._handle_event(gid, event))

    MAX_NOTIFY_RETRIES = 3                     # 2.15：同一事件播报连续失败的最多次数（之后跳过并写本地告警）

    async def catch_up(self, gid: str) -> None:
        """按事件顺序补播；某条发送失败就停下（游标停在它之前），下次从它开始重试。"""
        if not self._enabled(gid):
            return
        catching = getattr(self, "_catching", None)
        if catching is None:
            catching = self._catching = set()
        if gid in catching:
            return                             # 已有补播在跑：不重复拉事件
        catching.add(gid)
        try:
            client = await self.svc.client(gid)
            for _ in range(CATCHUP_PAGES):
                after = self.svc.groups[gid].get("last_notified_event_id") or 0
                data = await self.svc._relay(gid, client.list_events(gid, after, 100))
                for ev in data["events"]:
                    if not isinstance(ev, dict):
                        continue
                    if ev.get("event_type") == "provider_misbehaving":
                        # 2.3：补播见到 M3 举报也写本地告警栏（复用 1 小时去重），不只发私聊
                        alert = getattr(self.svc, "_alert_misbehaving", None)
                        if callable(alert):
                            alert(gid, ev)
                    if not await self._handle_event(gid, ev, catchup=True):
                        return
                if not data.get("has_more"):
                    break
        finally:
            catching.discard(gid)

    async def _handle_event(self, gid: str, ev: Dict[str, Any], *, catchup: bool = False) -> bool:
        """处理一条事件；返回游标是否已越过它（True）或因发送失败停在它之前（False）。

        2.15：游标只在「已发送成功」或「无需发送」后推进，绝不在 finally 里吞掉发送失败；
        有待重试事件时实时事件不越过它，而是触发按顺序的 catch_up；同一事件连续失败
        MAX_NOTIFY_RETRIES 次后跳过并写本地告警，避免一条坏消息永久卡住游标。"""
        eid = ev.get("event_id")
        if not rc.is_int(eid):
            return True
        async with self._locks.setdefault(gid, asyncio.Lock()):
            rec = self.svc.groups.get(gid)
            if rec is None or eid <= (rec.get("last_notified_event_id") or 0) or not self._enabled(gid):
                return True
            retry = rec.get("notify_retry") if isinstance(rec.get("notify_retry"), dict) else None
            if retry and not catchup:
                self._spawn(self.catch_up(gid))     # 先按顺序补播失败的事件，实时事件不越过它
                return False
            created = ev.get("created_at")
            fresh = not catchup or not rc.is_int(created) or created >= self.svc.clock() - CATCHUP_MAX_AGE
            ok = True
            if fresh:
                try:
                    ok = await self._announce(gid, str(ev.get("event_type") or ""), ev)
                except asyncio.CancelledError:
                    raise
                except Exception as exc:  # noqa: BLE001 - 播报异常按发送失败处理
                    self.log.warning(f"[RapidUpload] 群 {gid} 播报事件异常: {type(exc).__name__}")
                    ok = False
            if not ok:
                n = (retry.get("n", 0) if retry and retry.get("event_id") == eid else 0) + 1
                if n < self.MAX_NOTIFY_RETRIES:
                    rec["notify_retry"] = {"event_id": eid, "n": n, "at": int(self.svc.clock())}
                    self.svc._save_index()
                    return False
                self.svc.add_alert(gid, "bot_notify_failed",
                                   f"Bot 播报事件 #{eid} 连续 {n} 次发送失败，已跳过，请检查 Bot 配置与网络",
                                   dedup_key=str(eid))
            rec.pop("notify_retry", None)
            rec["last_notified_event_id"] = eid
            self.svc._save_index()
            return True

    def _posts(self, gid: str) -> List[Tuple[str, Dict[str, Any]]]:
        posts = self.svc.cache(gid).get("posts") or {}
        out = [(p, e) for p, e in posts.items() if isinstance(e, dict) and isinstance(e.get("card"), dict)]
        return sorted(out, key=lambda pe: pe[1].get("seq") or 0, reverse=True)

    def _find(self, gid: str, ref: str) -> Optional[Tuple[str, Dict[str, Any]]]:
        ref = ref.strip().lstrip("#")
        for pid, entry in self._posts(gid):
            if pid == ref or (ref.isdigit() and entry.get("seq") == int(ref)):
                return pid, entry
        return None

    def _line(self, entry: Dict[str, Any]) -> str:
        card = entry["card"]
        tags = " ".join(f"#{t}" for t in card.get("tags") or [] if isinstance(t, str))
        return f"#{entry.get('seq')} {card.get('title') or '（无标题）'}" + (f"  {tags}" if tags else "")

    def _card_text(self, gid: str, pid: str, entry: Dict[str, Any], head: str) -> str:
        card = entry["card"]
        lines = [f"{head} {self._line(entry)}",
                 f"{card.get('file_count', 0)} 个文件 · {_size(card.get('total_size'))}"]
        if card.get("change_summary") and head.startswith("🔄"):
            lines.append(f"更新：{card['change_summary']}")
        lines.append(gc.group_public_link(self.svc.groups[gid]["relay"], gid, pid))
        return "\n".join(lines)

    def _name(self, gid: str) -> str:
        profile = self.svc.cache(gid).get("profile") or {}
        return profile.get("name") or gid

    async def _announce(self, gid: str, kind: str, ev: Dict[str, Any]) -> bool:
        """播报一条事件。返回 True = 已发送成功或无需发送；False = 有渠道发送失败（2.15：游标不推进，稍后重试）。"""
        ref = ev.get("ref_id") if isinstance(ev.get("ref_id"), str) else ""
        if kind in ("post_created", "post_updated"):
            try:
                await self.svc.sync_posts(gid)    # 事件可能先于卡片到达
            except UserError as exc:
                self.log.info(f"[RapidUpload] 播报前同步群 {gid} 失败: {exc}")
            entry = (self.svc.cache(gid).get("posts") or {}).get(ref)
            if not isinstance(entry, dict) or not isinstance(entry.get("card"), dict):
                return True                    # 帖子已撤回 / 读不到卡片：无需播报
            head = "🆕 新资源" if kind == "post_created" else f"🔄 资源更新(r{entry.get('revision')})"
            text = self._card_text(gid, ref, entry, head)
            # 2.15：按钮 callback_data 带签发时间与短 HMAC 签名（24 小时有效）
            buttons = [[{"text": SAVE_BUTTON, "callback_data": self._cb("s", gid, ref)}]]
            return await self._broadcast(gid, text, buttons, {"event_type": kind, "post_id": ref,
                                                              "seq": entry.get("seq"), "card": entry["card"]})
        if kind == "member_pending" and gc.is_ident(ref):
            text = f"🙋 群「{self._name(gid)}」有新的入群申请：成员 {ref}"
            buttons = [[{"text": "✅ 同意", "callback_data": self._cb("a", gid, ref)},
                        {"text": "❌ 拒绝", "callback_data": self._cb("r", gid, ref)}]]
            _, failed = await self._dm(gid, self.svc.groups[gid]["member_id"], text, buttons,
                                       qq_hint=f"\n私聊回复 /approve {ref} 或 /reject {ref}")
            return failed == 0
        if kind == "provider_misbehaving" and gc.is_ident(ref):
            _, failed = await self._dm(gid, self.svc.groups[gid]["member_id"],
                                       f"⚠️ 群「{self._name(gid)}」成员 {ref} 的保种数据被多名成员举报校验失败，请留意")
            return failed == 0
        return True

    async def _broadcast(self, gid: str, text: str, buttons: Any = None,
                         payload: Optional[Dict[str, Any]] = None) -> bool:
        """发到公屏渠道（TG 群 / QQ 群 / Webhook）。全部成功或没有可用渠道时返回 True。"""
        cfg, uses = self._cfg(gid), self._uses.get(gid, {})
        tg, ob, wh = (cfg.get(k) or {} for k in ("telegram", "onebot", "webhook"))
        jobs: List[Awaitable[Any]] = []
        poller = self.net.telegram.get(uses.get("tg", ""))
        if tg.get("enabled") and poller and tg.get("chat_id"):
            jobs.append(poller.send_message(tg["chat_id"], text, buttons=buttons))
        link = self.net.onebot.get(uses.get("ob", ""))
        if ob.get("enabled") and link and ob.get("group_id"):
            jobs.append(link.send_group(ob["group_id"], text))
        if wh.get("enabled") and wh.get("url"):
            jobs.append(self.net.post_webhook(wh["url"], {"group_id": gid, "text": text, **(payload or {})}))
        ok = True
        for res in await asyncio.gather(*jobs, return_exceptions=True):
            if isinstance(res, BaseException):
                if isinstance(res, asyncio.CancelledError):
                    raise res
                ok = False
                self.log.warning(f"[RapidUpload] 群 {gid} 播报失败: {getattr(res, 'message', type(res).__name__)}")
        return ok

    async def _dm(self, gid: str, mid: str, text: str, buttons: Any = None, *,
                  qq_hint: str = "", skip: str = "") -> Tuple[int, int]:
        """私聊发给某成员绑定的全部外部账号；返回 (发出条数, 失败条数)。没有绑定账号时为 (0, 0)。"""
        uses, sent, failed = self._uses.get(gid, {}), 0, 0
        for ext, m in self.svc.gstore.load_bindings(gid).items():
            if m != mid or ext == skip:
                continue
            platform, _, uid = ext.partition(":")
            try:
                if platform == "tg" and uses.get("tg") in self.net.telegram:
                    await self.net.telegram[uses["tg"]].send_message(int(uid), text, buttons=buttons)
                elif platform == "qq" and uses.get("ob") in self.net.onebot:
                    await self.net.onebot[uses["ob"]].send_private(int(uid), text + qq_hint)
                else:
                    continue
                sent += 1
            except (BotApiError, ValueError) as exc:
                failed += 1
                self.log.info(f"[RapidUpload] 私聊 {platform} 用户失败: {getattr(exc, 'message', exc)}")
        return sent, failed

    async def _to_member(self, gid: str, mid: str, text: str, buttons: Any = None, *,
                         qq_hint: str = "", skip: str = "") -> int:
        """私聊发给某成员绑定的全部外部账号；返回发出的条数。"""
        sent, _ = await self._dm(gid, mid, text, buttons, qq_hint=qq_hint, skip=skip)
        return sent

    # ── 入站：Telegram / OneBot → 统一指令入口 ──

    _PRIVATE_ONLY = frozenset({"bind", "unbind", "invite", "approve", "reject"})
    _QQ_AT = "@bot"
    _BIND_FAIL_LIMIT = 5                       # 每个外部账号 10 分钟内最多猜错 5 次（防暴力枚举 8 位码）
    _BIND_FAIL_WINDOW = 600
    _HELP = ("DriveCat 秒传群 Bot\n"
             "群里：/latest 最新资源 · /search <词> 搜索 · /info <序号> 详情 · /save <序号> 秒存到你的 115\n"
             "私聊：/bind <绑定码> 绑定 DriveCat · /unbind 解除绑定\n"
             "群主私聊：/invite [次数] [天数] · /approve <成员ID> · /reject <成员ID>")

    def _tg_gids(self, poller: TelegramPoller, chat: Optional[Dict[str, Any]] = None) -> List[str]:
        """chat=None（私聊）：用这个 Token 的全部群；否则只取 chat_id 绑定到该 TG 群的 DC 群。"""
        key = next((k for k, p in self.net.telegram.items() if p is poller), None)
        ids: Set[str] = set()
        if chat is not None:
            ids.add(str(chat.get("id")))
            if isinstance(chat.get("username"), str):
                ids.add("@" + chat["username"].lower())
        out = []
        for gid, uses in self._uses.items():
            if key is None or uses.get("tg") != key or not self._enabled(gid):
                continue
            bound = str((self._cfg(gid).get("telegram") or {}).get("chat_id") or "").lower()
            if chat is None or bound in ids:
                out.append(gid)
        return out

    def _qq_gids(self, link: OneBotLink, group_id: Optional[int] = None) -> List[str]:
        key = next((k for k, v in self.net.onebot.items() if v is link), None)
        return [gid for gid, uses in self._uses.items()
                if key is not None and uses.get("ob") == key and self._enabled(gid)
                and (group_id is None or (self._cfg(gid).get("onebot") or {}).get("group_id") == group_id)]

    async def _on_tg(self, poller: TelegramPoller, update: Dict[str, Any]) -> None:
        if isinstance(update.get("callback_query"), dict):
            return await self._on_tg_callback(poller, update["callback_query"])
        msg = update.get("message")
        if not isinstance(msg, dict):
            return
        chat = msg.get("chat") if isinstance(msg.get("chat"), dict) else {}
        sender = msg.get("from") if isinstance(msg.get("from"), dict) else {}
        text = msg.get("text")
        if not isinstance(text, str) or not isinstance(sender.get("id"), int) or sender.get("is_bot"):
            return
        name, args = parse_command(text, poller.me.get("username") or "")
        if not name:
            return
        private = chat.get("type") == "private"     # 私聊判定只信平台给的 chat.type
        gids = self._tg_gids(poller, None if private else chat)
        if not gids:
            return
        chat_id, reply_to = chat.get("id"), msg.get("message_id")

        async def send(t: str, buttons: Any = None) -> None:
            await poller.send_message(chat_id, t, buttons=buttons, reply_to=reply_to)
        await self._command(_Ctx(f"tg:{sender['id']}", private, gids, send), name, args)

    # ── 2.15：TG 按钮 callback_data 签名（签发时间 + 短 HMAC，按签发时间判断有效期） ──

    CALLBACK_TTL = 86400               # 按钮有效期 24 小时（按签发时间计，绝不用原消息 message.date）
    CALLBACK_SKEW = 300                # 允许的时钟回拨（秒）
    _CB_DOMAIN = b"dc115-tg-callback-v1"
    _CB_ACTIONS = frozenset({"s", "a", "r"})
    _CB_STALE = "按钮已失效，请重新发送 /info <序号> 或 /latest 获取新按钮"

    @staticmethod
    def _b36(n: int) -> str:
        digits = "0123456789abcdefghijklmnopqrstuvwxyz"
        out = ""
        while True:
            n, r = divmod(n, 36)
            out = digits[r] + out
            if n == 0:
                return out

    def _cb_sig(self, gid: str, body: str) -> str:
        """按钮签名：密钥由该群 group_cmd_key 按独立域派生，与远程指令密文互不复用；6 字节截断 → 8 字符。"""
        key = hmac.new(self.svc.keys(gid).cmd, self._CB_DOMAIN, hashlib.sha256).digest()
        mac = hmac.new(key, body.encode("utf-8"), hashlib.sha256).digest()[:6]
        return base64.urlsafe_b64encode(mac).decode("ascii")

    def _cb(self, action: str, gid: str, ref: str) -> str:
        """签发一个按钮的 callback_data：action|gid|ref|签发时间(36 进制)|签名（≤ 64 字节）。"""
        body = f"{action}|{gid}|{ref}|{self._b36(int(self.svc.clock()))}"
        return f"{body}|{self._cb_sig(gid, body)}"

    def _cb_parse(self, data: str) -> Tuple[Optional[Tuple[str, str, str]], str]:
        """校验 callback_data → ((action, gid, ref), "") 或 (None, 给点击者看的原因)。
        格式不对 / 旧版无签名按钮 / 签名不符 / 过期一律拒绝且不执行任何操作。"""
        parts = data.split("|")
        if len(parts) != 5 or parts[0] not in self._CB_ACTIONS:
            return None, self._CB_STALE
        action, gid, ref, t36, sig = parts
        if (gid not in self.svc.groups or not gc.is_ident(gid) or not gc.is_ident(ref)
                or not re.fullmatch(r"[0-9a-z]{1,10}", t36)):
            return None, self._CB_STALE
        try:
            expected = self._cb_sig(gid, "|".join(parts[:4]))
        except Exception:  # noqa: BLE001 - 群密钥不可用时按失效处理
            return None, self._CB_STALE
        if not hmac.compare_digest(expected, sig):
            return None, "按钮校验失败，请重新发送 /info <序号> 获取新按钮"
        issued, now = int(t36, 36), self.svc.clock()
        if issued > now + self.CALLBACK_SKEW or now - issued > self.CALLBACK_TTL:
            return None, "按钮已过期（超过 24 小时），请重新发送 /info <序号> 获取新按钮"
        return (action, gid, ref), ""

    async def _on_tg_callback(self, poller: TelegramPoller, cq: Dict[str, Any]) -> None:
        sender = cq.get("from") if isinstance(cq.get("from"), dict) else {}
        data, cid = cq.get("data"), cq.get("id")
        if not isinstance(sender.get("id"), int) or not isinstance(data, str) or not isinstance(cid, str):
            return
        parsed, why = self._cb_parse(data)
        if parsed is None:
            return await poller.answer_callback(cid, why, alert=True)
        action, gid, ref = parsed
        if gid not in self._tg_gids(poller):
            return await poller.answer_callback(cid, "这个群的 Bot 已停用", alert=True)
        ext = f"tg:{sender['id']}"
        if action == "s":
            return await poller.answer_callback(cid, await self._save(gid, ext, ref), alert=True)
        if action in ("a", "r"):
            message = cq.get("message") if isinstance(cq.get("message"), dict) else {}
            chat = message.get("chat") if isinstance(message.get("chat"), dict) else {}
            if chat.get("type") != "private":
                return await poller.answer_callback(cid, "请在私聊里审批", alert=True)
            if not self._is_owner(gid, ext):
                return await poller.answer_callback(cid, "只有群主绑定的账号才能审批", alert=True)
            text = await self._review(gid, ref, action == "a") or "没有找到这个入群申请"
            return await poller.answer_callback(cid, text, alert=True)
        await poller.answer_callback(cid)

    @classmethod
    def _qq_text(cls, data: Dict[str, Any], self_id: Optional[int]) -> str:
        """OneBot 消息 → 纯文本；@本 Bot 换成 _QQ_AT，其余 CQ 码（图片 / 回复等）丢弃。"""
        msg = data.get("message")
        if isinstance(msg, list):                   # 数组格式消息段
            parts = []
            for seg in msg:
                if not isinstance(seg, dict):
                    continue
                d = seg.get("data") if isinstance(seg.get("data"), dict) else {}
                if seg.get("type") == "text":
                    parts.append(str(d.get("text") or ""))
                elif seg.get("type") == "at" and self_id is not None and str(d.get("qq")) == str(self_id):
                    parts.append(cls._QQ_AT + " ")
            return "".join(parts).strip()
        raw = data.get("raw_message") if isinstance(data.get("raw_message"), str) else msg
        if not isinstance(raw, str):
            return ""
        if self_id is not None:
            raw = raw.replace(f"[CQ:at,qq={self_id}]", cls._QQ_AT + " ")
        raw = re.sub(r"\[CQ:[^\]]*\]", "", raw)
        for esc, ch in (("&#91;", "["), ("&#93;", "]"), ("&#44;", ","), ("&amp;", "&")):
            raw = raw.replace(esc, ch)
        return raw.strip()

    async def _on_qq(self, link: OneBotLink, data: Dict[str, Any]) -> None:
        uid, mtype = data.get("user_id"), data.get("message_type")
        if not isinstance(uid, int) or uid == link.self_id:
            return
        name, args = parse_command(self._qq_text(data, link.self_id), "", self._QQ_AT)
        if not name:
            return
        if mtype == "group":
            qq_group = data.get("group_id")
            if not isinstance(qq_group, int):
                return
            gids, private = self._qq_gids(link, qq_group), False

            async def send(t: str, buttons: Any = None) -> None:
                await link.send_group(qq_group, t)
        elif mtype == "private":
            gids, private = self._qq_gids(link), True

            async def send(t: str, buttons: Any = None) -> None:
                await link.send_private(uid, t)
        else:
            return
        if gids:
            await self._command(_Ctx(f"qq:{uid}", private, gids, send), name, args)

    async def _command(self, ctx: _Ctx, name: str, args: str) -> None:
        buttons = None
        if name in self._PRIVATE_ONLY and not ctx.private:
            note = ""
            if name == "bind":
                try:                                # 绑定码在群里公开了：直接作废，不拿它绑定
                    if await self._match_bind(ctx.gids, gc.normalize_bind_code(args)):
                        note = "。刚才的绑定码已作废，请在插件里重新生成"
                except gc.GroupCryptoError:
                    pass
            text = f"请私聊我使用 /{name}{note}"
        elif name in ("start", "help"):
            text = self._HELP
        elif name == "bind":
            text = await self._bind(ctx, args)
        elif name == "unbind":
            text = self._unbind(ctx)
        elif name == "invite":
            text = await self._invite(ctx, args)
        elif name in ("approve", "reject"):
            text = await self._review_cmd(ctx, args, name == "approve")
        elif name in ("search", "latest", "info", "save"):
            gid, deny = await self._query_gid(ctx)
            if gid is None:
                text = deny
            elif name == "search":
                text = self._search(gid, args)
            elif name == "latest":
                text = self._latest(gid)
            elif name == "info":
                text, buttons = self._info(gid, args)
            else:
                text = await self._save(gid, ctx.ext, args, public=not ctx.private)
        else:
            return                                  # 未知指令：同群可能还有别的 Bot，不回复
        await ctx.send(text, buttons)

    # ── 查询鉴权（P0-03） ──

    _ACTIVE_TTL = 30                           # 成员 active 集合缓存秒数
    _NOT_BOUND = ("你还没有绑定 DriveCat：在秒传插件「群设置 → 绑定 TG/QQ」里生成绑定码，"
                  "再私聊我发送 /bind <绑定码>")

    async def _query_gid(self, ctx: _Ctx) -> Tuple[Optional[str], str]:
        """查询类指令的目标群。

        群聊：ctx.gids 已按配置的群聊 chat_id 精确匹配，只允许恰好对应一个 DC 群。
        私聊：只考虑发送者已绑定且仍是该群 active 成员的群；未绑定 / 非 active 一律拒绝，
        绝不因为 Token 只关联一个群就回退放行。
        """
        if not ctx.private:
            if len(ctx.gids) != 1:
                return None, "这个群聊关联了多个 DC 群，请联系群主检查 Bot 配置"
            return ctx.gids[0], ""
        allowed: List[str] = []
        for gid in ctx.gids:
            mid = self.svc.gstore.load_bindings(gid).get(ctx.ext)
            # P0-03：私聊资源读取（/latest、/search、/info、/save）强制向 Relay 复核，不依赖旧授权缓存
            if mid and await self._member_active(gid, mid, fresh=True):
                allowed.append(gid)
        if not allowed:
            return None, self._NOT_BOUND
        if len(allowed) > 1:
            return None, "你绑定了多个群，请在对应的群里发这个指令"
        return allowed[0], ""

    async def _member_active(self, gid: str, mid: Any, *, fresh: bool = False) -> bool:
        """绑定的成员是否仍是该群 active 成员。拉不到成员列表时按不通过处理（fail closed）。

        P0-03：fresh=True（私聊查询 / 秒存等敏感操作）时跳过缓存、强制拉取最新成员列表，
        撤权事件丢失也不会沿用旧授权；成员变动 / 踢人 / 停群 / resync / 身份覆盖时由 forget_active() 作废缓存。
        """
        rec = self.svc.groups.get(gid) or {}
        if rec.get("status") != "active" or not gc.is_ident(mid):
            return False
        if mid == rec.get("member_id"):
            # P0-03：本机身份仅在非敏感路径直接放行；fresh=True（私聊查询 / 秒存）时同样实时向 Relay 复核，
            # 防止另一设备已解散群 / 转让后移除旧群主、而本机 WS 尚未收到撤权事件时继续放行
            if not fresh:
                return True
            try:
                client = await self.svc.client(gid)
                me = await self.svc._relay(gid, client.me(gid))   # 403/410 等撤权错误由 _relay 触发本地失效
            except UserError as exc:
                self.log.info(f"[RapidUpload] 群 {gid} 本机身份实时复核失败，拒绝 Bot 操作: {exc}")
                return False
            except Exception as exc:  # noqa: BLE001 - 网络失败等任何异常都不放行（fail closed）
                self.log.warning(f"[RapidUpload] 群 {gid} 本机身份实时复核异常: {type(exc).__name__}")
                return False
            status = me.get("status") if isinstance(me, dict) else None
            if status == "active":
                return True
            if status in ("kicked", "left", "rejected", "dissolved", "not_found"):
                self.svc._deactivate(gid, status)   # 已被异地撤权 / 解散：立即本地失效
            return False
        cache = getattr(self, "_active_cache", None)
        if cache is None:
            cache = self._active_cache = {}
        now = self.svc.clock()
        hit = None if fresh else cache.get(gid)
        if hit is None or now - hit[0] > self._ACTIVE_TTL or now < hit[0]:
            try:
                members = await self.svc.manage.list_members(gid)
            except UserError as exc:
                self.log.info(f"[RapidUpload] 群 {gid} 读取成员列表失败，拒绝 Bot 查询: {exc}")
                return False
            except Exception as exc:  # noqa: BLE001 - 任何异常都不放行
                self.log.warning(f"[RapidUpload] 群 {gid} 读取成员列表异常: {type(exc).__name__}")
                return False
            active = frozenset(m.get("member_id") for m in members
                               if isinstance(m, dict) and m.get("status") == "active")
            hit = cache[gid] = (now, active)
        return mid in hit[1]

    def forget_active(self, gid: Optional[str] = None) -> None:
        """成员变动（踢人 / 退群 / 审批）或群停用时清掉 active 缓存。"""
        cache = getattr(self, "_active_cache", None)
        if cache:
            if gid is None:
                cache.clear()
            else:
                cache.pop(gid, None)

    # ── 群公屏指令 ──

    def _search(self, gid: str, kw: str) -> str:
        kw = kw.strip()
        if not kw:
            return "用法：/search <关键词>"
        needle, hits = kw.casefold(), []
        for _, entry in self._posts(gid):
            card = entry["card"]
            hay = " ".join([str(card.get("title") or ""), str(card.get("description") or ""),
                             *(str(t) for t in card.get("tags") or [])]).casefold()
            if needle in hay:
                hits.append(entry)
        if not hits:
            return f"没有找到「{kw}」相关的资源"
        more = f"\n…共 {len(hits)} 条，换个更具体的关键词试试" if len(hits) > LIST_LIMIT else ""
        return (f"🔍「{kw}」：\n" + "\n".join(self._line(e) for e in hits[:LIST_LIMIT]) + more
                + "\n/info <序号> 查看详情，/save <序号> 秒存")

    def _latest(self, gid: str) -> str:
        posts = self._posts(gid)[:LIST_LIMIT]
        if not posts:
            return "群里还没有资源"
        return (f"📚 群「{self._name(gid)}」最新资源：\n" + "\n".join(self._line(e) for _, e in posts)
                + "\n/info <序号> 查看详情，/save <序号> 秒存\n"
                + gc.group_public_link(self.svc.groups[gid]["relay"], gid))

    def _info(self, gid: str, ref: str) -> Tuple[str, Any]:
        if not ref.strip():
            return "用法：/info <序号|ID>（序号见 /latest）", None
        found = self._find(gid, ref)
        if found is None:
            return "群里没有这个资源（序号见 /latest）", None
        pid, entry = found
        text = self._card_text(gid, pid, entry, "📦")
        desc = entry["card"].get("description")
        if isinstance(desc, str) and desc.strip():
            desc = desc.strip()
            text += "\n\n" + (desc if len(desc) <= 500 else desc[:499] + "…")
        # 2.15：按钮 callback_data 带签发时间与短 HMAC 签名（24 小时有效）
        return text, [[{"text": SAVE_BUTTON, "callback_data": self._cb("s", gid, pid)}]]

    async def _save(self, gid: str, ext: str, ref: str, *, public: bool = False) -> str:
        """/save 与「⚡ 秒存」按钮：可信 ext → 本地绑定 → active 成员复核 → 查帖 → §5.5 加密指令 → §5.6 回执。

        P0-03：先鉴权再查帖子（未绑定者不能借 /save 探测资源）；public=True（群公屏）时只返回标准化结果，
        不带远端回执 message（可能含目标网盘名 / 目录）与内部错误详情。按钮回调走 answer_callback 弹窗，
        只有点击者本人可见，保留详情。
        """
        if not ref.strip():
            return "用法：/save <序号|ID>（序号见 /latest）"
        rec = self.svc.groups[gid]
        mid = self.svc.gstore.load_bindings(gid).get(ext)
        if not mid:
            return self._NOT_BOUND
        if not await self._member_active(gid, mid, fresh=True):   # P0-03：秒存为敏感操作，强制复核不走缓存
            return "你绑定的 DriveCat 成员已不是该群的有效成员（可能已退群或被移出），请重新入群并绑定"
        found = self._find(gid, ref)
        if found is None:
            return "群里没有这个资源（序号见 /latest）"
        pid, entry = found
        cmd_id = secrets.token_hex(8)
        seq = entry["seq"] if rc.is_int(entry.get("seq")) and entry["seq"] >= 1 else 1
        cmd = gc.build_save_cmd(cmd_id, pid, seq, int(self.svc.clock()))
        try:
            if mid == rec["member_id"]:             # 群主本人：本机直接执行，同样遵守开关
                if not rec.get("remote_save_enabled"):
                    code, message = "disabled", "请先在插件群设置里打开「允许远程秒存」"
                else:
                    code, message = await self.svc.ledger.remote_save(gid, pid, cmd)
            else:
                keys = self.svc.keys(gid)
                sealed = gc.seal("cmd", keys.cmd, gc.aad_cmd(gid, mid, cmd_id), cmd)
                client = await self.svc.client(gid)
                raw = await self.svc._relay(gid, client.command(gid, mid, cmd_id, sealed))
                try:
                    reply = gc.validate_reply(
                        gc.open_sealed("reply", keys.cmd, gc.aad_reply(gid, mid, cmd_id), raw), cmd_id)
                except gc.GroupCryptoError:
                    return "❌ 对方的回执无法解密"
                code, message = reply["code"], reply["message"]
        except UserError as exc:
            if public:                              # 群公屏不暴露内部错误详情
                self.log.info(f"[RapidUpload] 群 {gid} Bot 远程秒存 {pid} 失败: {exc}")
                return REPLY_TEXT["error"] + "（详情请私聊我发送 /save 查看）"
            return f"❌ 秒存失败：{exc}"
        self.log.info(f"[RapidUpload] 群 {gid} Bot 远程秒存 {pid} → 成员 {mid}：{code}")
        head = REPLY_TEXT.get(code, REPLY_TEXT["error"])
        if public or not isinstance(message, str) or not message.strip():
            return head                             # P0-03：群公屏只给标准化结果，不带网盘名 / 目录
        return head + "\n" + message.strip()[:500]

    # ── 私聊指令 ──

    def _is_owner(self, gid: str, ext: str) -> bool:
        rec = self.svc.groups.get(gid) or {}
        return bool(rec.get("member_id")) and self.svc.gstore.load_bindings(gid).get(ext) == rec["member_id"]

    async def _match_bind(self, gids: List[str], code: str) -> Optional[Tuple[str, str]]:
        """在这些群的待核销绑定码里找一致且未过期的；找到即核销（一次性）并返回 (gid, member_id)。"""
        now = int(self.svc.clock())
        for gid in gids:
            try:
                client = await self.svc.client(gid)
                codes = await self.svc._relay(gid, client.list_bind_codes(gid))
            except UserError as exc:
                self.log.info(f"[RapidUpload] 拉取群 {gid} 绑定码失败: {exc}")
                continue
            keys = self.svc.keys(gid)
            for b in codes:
                mid = b.get("member_id")
                if not gc.is_ident(mid):
                    continue
                try:
                    bind = gc.validate_bind(gc.open_sealed("bind", keys.cmd, gc.aad_bind(gid, mid),
                                                           b.get("encrypted_bind")))
                except gc.GroupCryptoError:
                    continue
                if gc.bind_code_expired(bind, now) or not gc.bind_code_equal(bind["code"], code):
                    continue
                # P0-04：原子一次性核销——必须回传 Relay 给出的 digest，且只有 Relay 返回 204 才算成功。
                # 404 bind_code_not_found（已被并发核销 / 已被新码覆盖 / 已过期 / 成员不再 active）、
                # 网络错误或任何 Relay 错误一律拒绝绑定，绝不落盘。
                try:
                    await self.svc._relay(gid, client.delete_bind_code(gid, mid, b.get("digest")))
                except UserError as exc:
                    self.log.info(f"[RapidUpload] 核销群 {gid} 绑定码失败: {exc}")
                    return self._BIND_CONSUME_FAILED
                except Exception as exc:  # noqa: BLE001 - 任何未确认的核销都不得落盘绑定
                    self.log.warning(f"[RapidUpload] 核销群 {gid} 绑定码异常: {type(exc).__name__}")
                    return self._BIND_CONSUME_FAILED
                return gid, mid
        return None

    # 绑定码匹配成功但 Relay 未确认核销（非 204）：拒绝绑定，且不计入「输错码」次数
    _BIND_CONSUME_FAILED: Tuple[str, str] = ("", "")

    _BIND_FAIL_MAX_KEYS = 2000                 # P2-03：失败计数表的全局键数上限
    _BIND_PRUNE_EVERY = 60                     # P2-03：过期记录的清理间隔（秒）

    def _bind_table(self) -> Dict[str, List[float]]:
        fails = getattr(self, "_bind_fails", None)
        if fails is None:
            fails = self._bind_fails = {}
        return fails

    def _bind_prune(self, now: float) -> None:
        """P2-03：定期清掉窗口外的失败记录，并把键数压到上限以内（先淘汰最早活跃的账号）。"""
        fails = self._bind_table()
        last = getattr(self, "_bind_pruned_at", None)
        if last is not None and now - last < self._BIND_PRUNE_EVERY and len(fails) < self._BIND_FAIL_MAX_KEYS:
            return
        self._bind_pruned_at = now
        cutoff = now - self._BIND_FAIL_WINDOW
        for ext in list(fails):
            kept = [t for t in fails[ext] if t > cutoff]
            if kept:
                fails[ext] = kept
            else:
                fails.pop(ext, None)
        if len(fails) >= self._BIND_FAIL_MAX_KEYS:
            for ext in sorted(fails, key=lambda k: max(fails[k]))[:len(fails) - self._BIND_FAIL_MAX_KEYS + 1]:
                fails.pop(ext, None)

    def _bind_reserve(self, ext: str) -> Optional[float]:
        """P2-03：在核对绑定码之前原子预占一次失败计数（同步执行、中间无 await），并发猜码也受限。
        超过上限返回 None；否则返回本次预占的时间戳（成功 / 非猜错时用 _bind_release 退回）。"""
        now = self.svc.clock()
        self._bind_prune(now)
        fails = self._bind_table()
        cutoff = now - self._BIND_FAIL_WINDOW
        recent = [t for t in fails.get(ext, []) if t > cutoff]
        if len(recent) >= self._BIND_FAIL_LIMIT:
            fails[ext] = recent
            return None
        recent.append(now)
        fails[ext] = recent
        return now

    def _bind_release(self, ext: str, stamp: float) -> None:
        fails = self._bind_table()
        entries = fails.get(ext)
        if entries and stamp in entries:
            entries.remove(stamp)
            if not entries:
                fails.pop(ext, None)

    def _bind_allowed(self, ext: str) -> bool:
        """只读检查（兼容旧调用）：不预占计数。"""
        now = self.svc.clock()
        cutoff = now - self._BIND_FAIL_WINDOW
        return len([t for t in self._bind_table().get(ext, []) if t > cutoff]) < self._BIND_FAIL_LIMIT

    async def _bind(self, ctx: _Ctx, args: str) -> str:
        try:
            code = gc.normalize_bind_code(args)
        except gc.GroupCryptoError:
            return "用法：/bind <8 位绑定码>（在秒传插件「群设置 → 绑定 TG/QQ」里生成，10 分钟有效）"
        stamp = self._bind_reserve(ctx.ext)
        if stamp is None:
            return "尝试次数太多，请 10 分钟后再试"
        try:
            hit = await self._match_bind(ctx.gids, code)
        except BaseException:
            self._bind_release(ctx.ext, stamp)      # 异常 / 取消：不计入猜错次数
            raise
        if hit is None:
            return "❌ 绑定码不对或已过期（10 分钟有效），请在插件里重新生成"   # 预占的计数保留
        self._bind_release(ctx.ext, stamp)
        if hit == self._BIND_CONSUME_FAILED:
            return "❌ 绑定未完成：绑定码可能已被使用或已被新码覆盖，或暂时无法连接 Relay。请在插件里重新生成绑定码后再试"
        gid, mid = hit
        bindings = self.svc.gstore.load_bindings(gid)
        prev = bindings.get(ctx.ext)
        bindings[ctx.ext] = mid                     # 同一外部账号后绑覆盖先绑
        self.svc.gstore.save_bindings(gid, bindings)
        if prev and prev != mid:
            sent = await self._to_member(gid, prev, f"ℹ️ 你在群「{self._name(gid)}」绑定的一个外部账号已被另一位成员重新绑定，"
                                                    f"从这个账号发的 /save 不会再存到你的 115", skip=ctx.ext)
            add_alert = getattr(self.svc, "add_alert", None)
            if sent == 0 and callable(add_alert):
                # P2-04：原成员没有其他可通知的绑定账号：写本地告警（脱敏：只记平台与成员 ID，不含外部账号）
                platform = ctx.ext.partition(":")[0].upper()
                add_alert(gid, "binding_overwritten",
                          f"成员 {prev} 绑定的一个 {platform} 账号已被成员 {mid} 重新绑定，"
                          f"该账号发出的 /save 将存到新成员的 115",
                          dedup_key=f"{prev}:{mid}", member_id=prev)
        self.log.info(f"[RapidUpload] 群 {gid} 成员 {mid} 绑定了 {ctx.ext.partition(':')[0]} 账号")
        return (f"✅ 已绑定群「{self._name(gid)}」。在群里发 /save <序号> 就会存到你的 115"
                f"（需在插件里打开「允许远程秒存」并设置默认目录）")

    def _unbind(self, ctx: _Ctx) -> str:
        n = 0
        for gid in ctx.gids:
            bindings = self.svc.gstore.load_bindings(gid)
            if bindings.pop(ctx.ext, None) is not None:
                self.svc.gstore.save_bindings(gid, bindings)
                n += 1
        return f"✅ 已解除 {n} 个群的绑定" if n else "你还没有绑定任何群"

    async def _invite(self, ctx: _Ctx, args: str) -> str:
        owned = [g for g in ctx.gids if self._is_owner(g, ctx.ext)]
        if not owned:
            return "只有群主绑定的账号才能发邀请（先在插件里生成绑定码，再私聊 /bind）"
        nums = args.split()
        try:
            uses = int(nums[0]) if nums else 1
            days = int(nums[1]) if len(nums) > 1 else 7
        except ValueError:
            return "用法：/invite [次数] [天数]，例如 /invite 5 3（次数 0 表示不限）"
        if not (0 <= uses <= MAX_INVITE_USES and 1 <= days <= MAX_INVITE_DAYS):
            return f"次数要在 0~{MAX_INVITE_USES} 之间，天数要在 1~{MAX_INVITE_DAYS} 之间"
        limit = "不限次数" if uses == 0 else f"{uses} 次"
        lines = []
        for gid in owned:
            try:
                out = await self.svc.manage.create_invite(gid, max_uses=uses, ttl_seconds=days * 86400)
            except UserError as exc:
                lines.append(f"群「{self._name(gid)}」生成邀请失败：{exc}")
                continue
            link = out.get("link") or out.get("invite_link") or out.get("url") or "（Relay 没有返回链接）"
            lines.append(f"群「{self._name(gid)}」邀请链接（{limit}，{days} 天有效；含群密钥，只发给信任的人）：\n{link}")
        return "\n\n".join(lines)

    async def _review_cmd(self, ctx: _Ctx, args: str, approve: bool) -> str:
        mid = args.strip()
        if not gc.is_ident(mid):
            return f"用法：/{'approve' if approve else 'reject'} <成员ID>"
        owned = [g for g in ctx.gids if self._is_owner(g, ctx.ext)]
        if not owned:
            return "只有群主绑定的账号才能审批"
        for gid in owned:
            text = await self._review(gid, mid, approve)
            if text:
                return text
        return "没有找到这个入群申请"

    async def _review(self, gid: str, mid: str, approve: bool) -> Optional[str]:
        """审批幂等：已不是 pending 只提示「已处理」；该群没有这个成员返回 None。"""
        try:
            members = await self.svc.manage.list_members(gid)
        except UserError as exc:
            return f"❌ 读取成员列表失败：{exc}"
        member = next((m for m in members if m.get("member_id") == mid), None)
        if member is None:
            return None
        if member.get("status") != "pending":
            return f"这个申请已处理过（当前状态：{member.get('status')}）"
        try:
            await (self.svc.manage.approve if approve else self.svc.manage.reject)(gid, mid)
        except UserError as exc:
            if exc.status == 409:
                return "这个申请已处理过"
            return f"❌ 审批失败：{exc}"
        verb = "✅ 已同意" if approve else "❌ 已拒绝"
        return f"{verb}群「{self._name(gid)}」成员 {mid} 的入群申请"
