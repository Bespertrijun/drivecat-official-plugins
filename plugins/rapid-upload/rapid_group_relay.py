"""群组 Relay HTTP 客户端（GROUPS_PROTOCOL.md §9）。

- 复用 rapid_relay.RelayClient 的请求、限长读取与错误处理；成员接口一律带 X-Member-Secret。
- 是否可信按「当前」设置实时判断（不持久化）：与设置中的 Relay 同源走普通会话；否则先 check_relay_url
  （必须 https 且解析出的全部地址都是公网）再走带 GuardedResolver 的会话（防 SSRF / DNS 重绑定）。
- Relay 视为不可信输入（P0-01）：计数 / 版本 / 时间戳一律按严格非负整数校验（拒绝 bool、字符串、浮点、负数
  与越界值），ID 按安全字符集校验，枚举按协议取值校验，只保留协议字段；不合法时整体抛 bad_response，
  绝不写进本地缓存。
- 成员列表与绑定码列表按 (created_at, member_id) 游标循环拉全（§9.4 / §9.8，2.18）；帖子列表支持全量快照
  游标 ?cursor=（§9.5，2.2；翻页循环与 reset / 无进展检测由 rapid_groups 负责）。
- 绑定码核销必须回传 digest，只有 Relay 返回 204 才算成功（§9.8，P0-04）。
- 不记录 member_secret / invite_code / handoff_token / mac / 建群口令 / 密文等敏感字段。
"""

import json
import re
from typing import Any, Callable, Dict, Iterable, List, Optional, Tuple
from urllib.parse import quote

from rapid_relay import RelayClient, RelayError, describe_relay_error, session_for  # noqa: F401 - 供群组模块复用

POST_TIMEOUT = 60            # 发帖 / 拉清单（最大 2 MiB 密文）
CHALLENGE_TIMEOUT = 40       # Relay 最多等保种方 28 秒
COMMAND_TIMEOUT = 30         # Relay 最多等目标成员 15 秒

# 整数上限：版本号 / 事件 ID / 时间戳不超过 JS 安全整数，计数类远低于此
MAX_SAFE_INT = (1 << 53) - 1
MAX_COUNT = 1_000_000_000
MAX_USES_LIMIT = 10_000          # §9.3 max_uses
MAX_POSTS_LIMIT = 1_000_000      # max_posts / max_posts_limit
MAX_BYTES = 1 << 50
MAX_ONLINE = 100_000             # 单帖在线保种人数
MAX_LIST_ITEMS = 10_000          # 单页数组 / 映射条目上限
MAX_TOKEN_LEN = 4096

MEMBER_PAGE_LIMIT = 1000         # §9.4 单页最大
BIND_PAGE_LIMIT = 500            # §9.8 单页最大
MAX_MEMBER_PAGES = 200
MAX_BIND_PAGES = 100

ROLES = ("owner", "member")
MEMBER_STATUSES = ("active", "pending", "kicked", "left", "rejected")
CLIENT_TYPES = ("plugin", "web")
JOIN_STATUSES = ("active", "pending")

# ID：可打印 ASCII，排除空白与 " & ' < > `（即使 UI 漏转义也拼不出标签 / 属性）
_ID_RE = re.compile(r"^[!#-%(-;=?-_a-~]{1,128}$")
_WORD_RE = re.compile(r"^[a-z][a-z0-9_]{0,63}$")      # event_type / reason
_DIGEST_RE = re.compile(r"^[0-9a-f]{64}$")
_CURSOR_RE = re.compile(r"^[A-Za-z0-9._-]{1,128}$")    # 快照游标：不透明，只限字符集与长度

GROUP_ERROR_TEXT = {
    "group_create_disabled": "这个 Relay 没有开放建群（站长需要配置 GROUP_CREATE_TOKEN 或 ALLOW_OPEN_GROUP_CREATE=true）",
    "invalid_create_token": "建群口令错误",
    "invalid_member_secret": "群成员凭证无效（可能已被移出群，或本地凭证已损坏）",
    "member_pending": "正在等待群主审批",
    "member_kicked": "你已被移出这个群",
    "member_left": "你已退出这个群",
    "member_rejected": "入群申请被群主拒绝",
    "member_inactive": "操作时你已不是该群的有效成员（可能刚被移出或已退群），请刷新后重试",
    "owner_only": "只有群主可以这样做",
    "not_author": "只有发布者本人可以这样做",
    "invalid_invite": "邀请码无效、已过期、已作废或已用完",
    "invalid_handoff_token": "交接令牌无效或已过期",
    "clock_skew": "保种方与 Relay 的时钟相差超过 5 分钟",
    "group_not_found": "群不存在",
    "post_not_found": "资源不存在或已被删除",
    "member_not_found": "成员不存在",
    "invite_not_found": "邀请不存在",
    "bind_code_not_found": "绑定码无效、已过期、已被新码覆盖或已被使用",
    "already_exists": "ID 冲突，请重试",
    "version_conflict": "资源已被更新，请刷新后重试",
    "not_pending": "该成员不在待审批状态（可能已被处理）",
    "invalid_target": "目标成员不符合条件（只能转让给在线使用插件的正式成员）",
    "owner_cannot_leave": "群主不能直接退群，请先转让群主或解散群",
    "group_dissolved": "群已解散",
    "too_many_pending": "待审批人数已达上限，请联系群主处理",
    "seed_offline": "当前没有在线的保种者",
    "target_offline": "目标成员当前不在线",
    "command_timeout": "等待目标成员响应超时",
}

# 这些 HTTP 错误说明本机已经不是该群的有效成员：调用方应更新本地状态、停止保种
MEMBERSHIP_ERRORS = {
    "invalid_member_secret": "not_found",
    "member_kicked": "kicked",
    "member_left": "left",
    "member_rejected": "rejected",
    "member_pending": "pending",
    "group_dissolved": "dissolved",
    "group_not_found": "not_found",
}

# 写事务内复核失败（§9.0）：真实状态未知，调用方应调 GET …/me 复核，而不是直接改本地状态
RECHECK_ERRORS = frozenset({"member_inactive"})

# §10.2 group_auth_ack.rejected[].reason → (本地成员状态 或 None 表示不改状态, 是否永久失效)
WS_REJECT_REASONS: Dict[str, Tuple[Optional[str], bool]] = {
    "kicked": ("kicked", True),
    "left": ("left", True),
    "rejected": ("rejected", True),
    "pending": ("pending", False),       # 仍待审批：保留身份，审批后重连即可
    "dissolved": ("dissolved", True),
    "not_found": ("not_found", True),    # 群不存在或凭证错误（Relay 不区分）
    "not_plugin": (None, True),          # 该身份不是插件成员：停止对该群认证，不改成员状态
    "too_many_groups": (None, False),    # 单连接群数超限：临时，下次重连再试
    # 2.3：§10.2 临时拒绝——认证限流 / 授权代次冲突：保留凭证、记录告警并退避重试，绝不停群
    "rate_limited": (None, False),
    "retry_later": (None, False),
}

# 2.3：临时拒绝原因（绝不调用 _deactivate()，保留凭证退避重试）
WS_TEMPORARY_REASONS = frozenset({"too_many_groups", "rate_limited", "retry_later"})

WS_REJECT_TEXT = {
    "rate_limited": "认证请求过于频繁，Relay 暂时限流，稍后自动重试",
    "retry_later": "Relay 暂时无法完成认证（授权状态变化中），稍后自动重试",
    "kicked": "你已被移出这个群",
    "left": "你已退出这个群",
    "rejected": "入群申请被群主拒绝",
    "pending": "正在等待群主审批",
    "dissolved": "群已解散",
    "not_found": "群不存在或本地成员凭证无效",
    "not_plugin": "该成员身份不是插件成员，不能在插件里保种",
    "too_many_groups": "单条连接认证的群数超过 Relay 上限，稍后重试",
}


def ws_reject_reason(reason: Any) -> Tuple[Optional[str], bool]:
    """WS 认证拒绝原因 → (本地状态, 是否永久)。未知原因按临时失败处理（不改状态、可重试），
    避免恶意或新版 Relay 用未知取值让本地群失效。"""
    if isinstance(reason, str) and reason in WS_REJECT_REASONS:
        return WS_REJECT_REASONS[reason]
    return None, False


def describe_group_error(err: RelayError) -> str:
    return GROUP_ERROR_TEXT.get(err.code) or describe_relay_error(err)


def _seg(value: str) -> str:
    return quote(str(value), safe="")


# ---------------------------------------------------------------- 校验工具

def _bad(what: str) -> RelayError:
    return RelayError(200, "bad_response", what)


def uint(value: Any, field: str, maximum: int = MAX_SAFE_INT) -> int:
    """严格非负整数：type 必须恰好是 int（拒绝 bool / float / 字符串），且 0 <= value <= maximum。"""
    if type(value) is not int or value < 0 or value > maximum:
        raise _bad(f"{field} 不是合法的非负整数")
    return value


def ident(value: Any, field: str, *, empty_ok: bool = False) -> str:
    if empty_ok and (value is None or value == ""):
        return ""
    if not isinstance(value, str) or not _ID_RE.match(value):
        raise _bad(f"{field} 格式不对")
    return value


def _ints(*keys: str, maximum: int = MAX_SAFE_INT) -> Dict[str, int]:
    return {k: maximum for k in keys}


def _fields(src: Dict[str, Any], *, ints: Optional[Dict[str, int]] = None, nullable: Iterable[str] = (),
            flags: Iterable[str] = (), ids: Iterable[str] = (), opt_ids: Iterable[str] = (),
            texts: Iterable[str] = ()) -> Dict[str, Any]:
    """只取白名单字段并逐项校验；缺失字段不出现在结果里，出现但不合法则整体抛 bad_response。"""
    out: Dict[str, Any] = {}
    nullable = set(nullable)
    for key, maximum in (ints or {}).items():
        if key in src and not (src[key] is None and key in nullable):
            out[key] = uint(src[key], key, maximum)
    for key in flags:
        if key in src and src[key] is not None:
            if not isinstance(src[key], bool):
                raise _bad(f"{key} 不是布尔值")
            out[key] = src[key]
    for key in ids:
        if key in src:
            out[key] = ident(src[key], key)
    for key in opt_ids:
        if key in src:
            out[key] = ident(src[key], key, empty_ok=True)
    for key in texts:
        if key in src:
            value = "" if src[key] is None else src[key]
            if not isinstance(value, str):
                raise _bad(f"{key} 不是字符串")
            out[key] = value
    return out


def _enum(src: Dict[str, Any], key: str, allowed: Tuple[str, ...], out: Dict[str, Any], *,
          required: bool = False) -> None:
    value = src.get(key)
    if value is None:
        if required:
            raise _bad(f"缺少 {key}")
        return
    if not isinstance(value, str) or value not in allowed:
        raise _bad(f"{key} 取值不对")
    out[key] = value


def _require(out: Dict[str, Any], *keys: str, what: str) -> None:
    for key in keys:
        if key not in out:
            raise _bad(f"{what}缺少 {key}")


def _as_dict(value: Any, what: str) -> Dict[str, Any]:
    if not isinstance(value, dict):
        raise _bad(f"{what}格式不对")
    return value


def _as_list(value: Any, what: str, *, none_ok: bool = True) -> List[Any]:
    if value is None and none_ok:
        return []
    if not isinstance(value, list) or len(value) > MAX_LIST_ITEMS:
        raise _bad(f"{what}格式不对")
    return value


# ---------------------------------------------------------------- 各类响应的规范化

_GROUP_INTS = {
    **_ints("profile_version", "posts_ver", "last_event_id", "created_at", "updated_at"),
    **_ints("max_posts", "max_posts_limit", maximum=MAX_POSTS_LIMIT),
    **_ints("max_storage_bytes", "used_storage_bytes", maximum=MAX_BYTES),
    **_ints("post_count", "member_count", "pending_count", maximum=MAX_COUNT),
}

_POST_INTS = {
    **_ints("seq", "revision", "change_ver", "created_at", "updated_at"),
    "manifest_size": MAX_BYTES,
    "invalid_reports": MAX_COUNT,
    "online_seeders": MAX_ONLINE,
}


def normalize_group_info(data: Any) -> Dict[str, Any]:
    """GET / PATCH /v1/groups/{gid}（§9.1）。策略字段缺失时不补默认值，避免误覆盖群策略（P0-02）。"""
    data = _as_dict(data, "群资料")
    out = _fields(data, ints=_GROUP_INTS, flags=("require_approval", "allow_member_invite"),
                  ids=("group_id", "owner_member_id"), texts=("encrypted_profile",))
    _require(out, "encrypted_profile", "profile_version", what="群资料")
    if out["profile_version"] < 1:
        raise _bad("profile_version 不是合法的版本号")
    return out


def normalize_post(data: Any, *, with_manifest: bool = False) -> Dict[str, Any]:
    """帖子列表项 / 详情（§9.5）。"""
    data = _as_dict(data, "帖子条目")
    texts = ("encrypted_card", "encrypted_manifest") if with_manifest else ("encrypted_card",)
    out = _fields(data, ints=_POST_INTS, flags=("my_report",), ids=("post_id", "author_member_id"), texts=texts)
    _require(out, "post_id", "revision", *(("encrypted_manifest",) if with_manifest else ()), what="帖子")
    if out["revision"] < 1:
        raise _bad("revision 不是合法的版本号")
    return out


def normalize_posts_page(data: Any) -> Dict[str, Any]:
    """GET …/posts 一页（§9.5）。reset / has_more / full 缺失视为 false（兼容旧 Relay）。"""
    data = _as_dict(data, "帖子列表")
    out = _fields(data, ints=_ints("posts_ver", "next_since_ver", "snapshot_ver", "tomb_gc_ver"),
                  flags=("reset", "has_more", "full"))
    _require(out, "posts_ver", what="帖子列表")
    for key in ("reset", "has_more", "full"):
        out.setdefault(key, False)
    out["posts"] = [normalize_post(p) for p in _as_list(data.get("posts"), "posts", none_ok=False)]
    out["deleted_post_ids"] = [ident(x, "deleted_post_ids")
                               for x in _as_list(data.get("deleted_post_ids"), "deleted_post_ids")]
    online = data.get("online")
    if online is None:
        online = {}
    if not isinstance(online, dict) or len(online) > MAX_LIST_ITEMS:
        raise _bad("online 格式不对")
    out["online"] = {ident(k, "online"): uint(v, "online", MAX_ONLINE) for k, v in online.items()}
    cursor = data.get("next_cursor")
    if cursor not in (None, ""):
        if not isinstance(cursor, str) or not _CURSOR_RE.match(cursor):
            raise _bad("next_cursor 格式不对")
        out["next_cursor"] = cursor
    return out


def normalize_invite(data: Any) -> Dict[str, Any]:
    data = _as_dict(data, "邀请条目")
    out = _fields(data, ints={"max_uses": MAX_USES_LIMIT, "used_count": MAX_COUNT,
                              **_ints("expire_at", "created_at")},
                  nullable=("expire_at",), flags=("revoked",), ids=("invite_id",), opt_ids=("created_by",))
    _require(out, "invite_id", what="邀请")
    out.setdefault("revoked", False)
    return out


def normalize_member(data: Any, *, require_id: bool = True) -> Dict[str, Any]:
    """成员列表项 / GET …/me（§9.2、§9.4）。online 只接受 bool，缺失为 False。"""
    data = _as_dict(data, "成员条目")
    out = _fields(data, ints=_ints("created_at", "approved_at", "last_seen_at"),
                  nullable=("approved_at", "last_seen_at"), flags=("online",),
                  ids=("member_id",), opt_ids=("invite_id",), texts=("encrypted_profile",))
    _enum(data, "role", ROLES, out, required=True)
    _enum(data, "status", MEMBER_STATUSES, out, required=True)
    _enum(data, "client_type", CLIENT_TYPES, out)
    if require_id:
        _require(out, "member_id", what="成员")
    out.setdefault("online", False)
    return out


def normalize_bind_code(data: Any) -> Dict[str, Any]:
    """GET …/bind-codes 条目（§9.8）：digest 必须是 64 位小写 hex，核销时原样回传。"""
    data = _as_dict(data, "绑定码条目")
    out = _fields(data, ints=_ints("expire_at", "created_at"), ids=("member_id",), texts=("encrypted_bind",))
    digest = data.get("digest")
    if not isinstance(digest, str) or not _DIGEST_RE.match(digest):
        raise _bad("绑定码 digest 格式不对")
    out["digest"] = digest
    _require(out, "member_id", "encrypted_bind", what="绑定码")
    return out


def normalize_event(data: Any) -> Dict[str, Any]:
    """事件条目（§9.7）。meta 只保留协议列出的非敏感字段。"""
    data = _as_dict(data, "事件条目")
    out = _fields(data, ints=_ints("event_id", "created_at"), opt_ids=("ref_id",))
    _require(out, "event_id", what="事件")
    etype = data.get("event_type")
    if not isinstance(etype, str) or not _WORD_RE.match(etype):
        raise _bad("event_type 格式不对")
    out["event_type"] = etype
    out.setdefault("ref_id", "")
    meta = data.get("meta")
    if isinstance(meta, str):
        try:
            meta = json.loads(meta) if meta else {}
        except ValueError:
            raise _bad("事件 meta 格式不对") from None
    if meta is None:
        meta = {}
    meta = _as_dict(meta, "事件 meta ")
    clean = _fields(meta, ints={**_ints("seq", "revision"), "count": MAX_COUNT},
                    opt_ids=("author_member_id",))
    reason = meta.get("reason")
    if reason is not None:
        if not isinstance(reason, str) or not _WORD_RE.match(reason):
            raise _bad("事件 reason 格式不对")
        clean["reason"] = reason
    out["meta"] = clean
    return out


def parse_ack_frame(msg: Any, *, with_post: bool) -> Tuple[List[Dict[str, Any]], List[Dict[str, Any]], bool]:
    """解析一帧 group_auth_ack（with_post=False）/ group_register_ack（with_post=True）。

    §10.2 分帧：每帧独立处理，more=true 表示后面还有帧。单条不合法的条目直接丢弃（不影响同帧其他条目）；
    返回 (accepted, rejected, more)。rejected[].reason 不合法时记为 \"unknown\"（按临时失败处理）。
    """
    if not isinstance(msg, dict):
        return [], [], False
    keys = ("group_id", "post_id") if with_post else ("group_id",)

    def items(key: str) -> List[Any]:
        value = msg.get(key)
        return value[:MAX_LIST_ITEMS] if isinstance(value, list) else []

    accepted: List[Dict[str, Any]] = []
    for raw in items("accepted"):
        if not isinstance(raw, dict):
            continue
        try:
            if with_post:
                entry = _fields(raw, ids=keys)
            else:
                entry = _fields(raw, ints=_ints("posts_ver", "profile_version", "last_event_id"),
                                ids=("group_id", "member_id"))
                _enum(raw, "role", ROLES, entry)
            _require(entry, *keys, what="回执")
        except RelayError:
            continue
        accepted.append(entry)
    rejected: List[Dict[str, Any]] = []
    for raw in items("rejected"):
        if not isinstance(raw, dict):
            continue
        try:
            entry = _fields(raw, ids=keys)
            _require(entry, *keys, what="回执")
        except RelayError:
            continue
        reason = raw.get("reason")
        entry["reason"] = reason if isinstance(reason, str) and _WORD_RE.match(reason) else "unknown"
        rejected.append(entry)
    return accepted, rejected, msg.get("more") is True


# ---------------------------------------------------------------- 客户端

class GroupRelayClient(RelayClient):
    """一个群成员身份对应一个客户端（member_secret 只放在请求头里）。"""

    def __init__(self, session: Any, base_url: str, member_secret: str = ""):
        super().__init__(session, base_url)
        self._secret = member_secret

    def __repr__(self) -> str:          # 不把凭证带进日志 / 异常信息
        return f"GroupRelayClient({self.base_url})"

    def _auth(self) -> Dict[str, str]:
        return {"X-Member-Secret": self._secret}

    @staticmethod
    def _path(group_id: str, *parts: str) -> str:
        return "/v1/groups/" + _seg(group_id) + "".join("/" + _seg(p) for p in parts)

    async def _call(self, method: str, path: str, body: Optional[Dict[str, Any]] = None, *,
                    auth: bool = True, timeout: float = 20, headers: Optional[Dict[str, str]] = None) -> Any:
        hdrs = dict(self._auth()) if auth else {}
        if headers:
            hdrs.update(headers)
        _, data = await self._request(method, path, body=body, headers=hdrs, timeout=timeout)
        return data

    async def _obj(self, method: str, path: str, body: Optional[Dict[str, Any]] = None, **kw) -> Dict[str, Any]:
        return self._require_dict(await self._call(method, path, body, **kw))

    async def _paged(self, group_id: str, resource: str, key: str, normalize: Callable[[Any], Dict[str, Any]],
                     limit: int, max_pages: int) -> List[Dict[str, Any]]:
        """按 (created_at, member_id) 游标循环拉全（§9.4 / §9.8）。游标必须严格前进，页数有上限；
        任一条件不满足即抛 bad_response，绝不把半份列表当成完整结果。"""
        found: Dict[str, Dict[str, Any]] = {}
        cursor: Optional[Tuple[int, str]] = None
        for _ in range(max_pages):
            query = f"?limit={int(limit)}"
            if cursor is not None:
                query += f"&after_created_at={cursor[0]}&after_member_id={_seg(cursor[1])}"
            data = await self._obj("GET", self._path(group_id, resource) + query)
            raw = _as_list(data.get(key), key)
            for item in raw:
                entry = normalize(item)
                found[entry["member_id"]] = entry
            more = data.get("has_more")
            if more is not None and not isinstance(more, bool):
                raise _bad("has_more 不是布尔值")
            if not more:
                return list(found.values())
            nc = _as_dict(data.get("next_cursor"), "next_cursor ")
            nxt = (uint(nc.get("after_created_at"), "after_created_at"),
                   ident(nc.get("after_member_id"), "after_member_id"))
            if not raw or (cursor is not None and nxt <= cursor):
                raise _bad("分页游标没有前进，列表未拉全")
            cursor = nxt
        raise _bad("分页次数超过上限，列表未拉全")

    # §9.1 群

    async def create_group(self, body: Dict[str, Any], create_token: str = "") -> Dict[str, Any]:
        headers = {"X-Group-Create-Token": create_token} if create_token else None
        data = await self._obj("POST", "/v1/groups", body, auth=False, headers=headers)
        secret = data.get("member_secret")
        if not isinstance(secret, str) or not secret or len(secret) > MAX_TOKEN_LEN:
            raise RelayError(201, "bad_response", "缺少 member_secret")
        out = _fields(data, ints={**_ints("profile_version", "created_at"), "max_posts": MAX_POSTS_LIMIT},
                      ids=("group_id", "member_id"))
        _enum(data, "role", ROLES, out)
        out["member_secret"] = secret
        return out

    async def get_group(self, group_id: str) -> Dict[str, Any]:
        return normalize_group_info(await self._obj("GET", self._path(group_id)))

    async def patch_group(self, group_id: str, body: Dict[str, Any]) -> Dict[str, Any]:
        return normalize_group_info(await self._obj("PATCH", self._path(group_id), body))

    async def dissolve(self, group_id: str) -> None:
        await self._call("DELETE", self._path(group_id))

    # §9.2 入群与本人

    async def join(self, group_id: str, body: Dict[str, Any]) -> Dict[str, Any]:
        data = await self._obj("POST", self._path(group_id, "join"), body, auth=False)
        secret = data.get("member_secret")
        if not isinstance(secret, str) or not secret or len(secret) > MAX_TOKEN_LEN:
            raise RelayError(201, "bad_response", "缺少 member_secret")
        out = _fields(data, ids=("member_id",))
        _enum(data, "role", ROLES, out)
        _enum(data, "status", JOIN_STATUSES, out, required=True)
        out["member_secret"] = secret
        return out

    async def me(self, group_id: str) -> Dict[str, Any]:
        return normalize_member(await self._obj("GET", self._path(group_id, "me")), require_id=False)

    async def patch_me(self, group_id: str, encrypted_member_profile: str) -> None:
        await self._call("PATCH", self._path(group_id, "me"), {"encrypted_member_profile": encrypted_member_profile})

    async def leave(self, group_id: str, delete_posts: bool = False) -> None:
        await self._call("POST", self._path(group_id, "leave"), {"delete_posts": bool(delete_posts)})

    # §9.3 邀请

    async def list_invites(self, group_id: str) -> List[Dict[str, Any]]:
        data = await self._obj("GET", self._path(group_id, "invites"))
        return [normalize_invite(i) for i in _as_list(data.get("invites"), "invites")]

    async def create_invite(self, group_id: str, max_uses: int, ttl_seconds: int) -> Dict[str, Any]:
        data = await self._obj("POST", self._path(group_id, "invites"),
                               {"max_uses": max_uses, "ttl_seconds": ttl_seconds})
        code = data.get("invite_code")
        if not isinstance(code, str) or not code or len(code) > MAX_TOKEN_LEN:
            raise RelayError(201, "bad_response", "缺少 invite_code")
        out = _fields(data, ints={"max_uses": MAX_USES_LIMIT, **_ints("expire_at", "created_at")},
                      nullable=("expire_at",), ids=("invite_id",))
        _require(out, "invite_id", what="邀请")
        out["invite_code"] = code
        return out

    async def revoke_invite(self, group_id: str, invite_id: str) -> None:
        await self._call("DELETE", self._path(group_id, "invites", invite_id))

    # §9.4 成员

    async def list_members(self, group_id: str) -> List[Dict[str, Any]]:
        """循环拉全全部页（2.18）。"""
        return await self._paged(group_id, "members", "members", normalize_member,
                                 MEMBER_PAGE_LIMIT, MAX_MEMBER_PAGES)

    async def approve(self, group_id: str, member_id: str) -> None:
        await self._call("POST", self._path(group_id, "members", member_id, "approve"))

    async def reject(self, group_id: str, member_id: str) -> None:
        await self._call("POST", self._path(group_id, "members", member_id, "reject"))

    async def kick(self, group_id: str, member_id: str, *, delete_posts: bool, revoke_invite: bool) -> None:
        query = f"?delete_posts={'true' if delete_posts else 'false'}&revoke_invite={'true' if revoke_invite else 'false'}"
        await self._call("DELETE", self._path(group_id, "members", member_id) + query)

    async def transfer_owner(self, group_id: str, member_id: str) -> None:
        await self._call("POST", self._path(group_id, "transfer-owner"), {"member_id": member_id})

    # §9.5 帖子

    async def list_posts(self, group_id: str, since_ver: int, limit: int = 200,
                         cursor: Optional[str] = None) -> Dict[str, Any]:
        """取一页。带 cursor 时为全量快照翻页（Relay 忽略 since_ver）；返回值已按 normalize_posts_page 校验。"""
        if cursor:
            if not isinstance(cursor, str) or not _CURSOR_RE.match(cursor):
                raise _bad("快照游标格式不对")
            query = f"?cursor={_seg(cursor)}&limit={int(limit)}"
        else:
            query = f"?since_ver={uint(since_ver, 'since_ver')}&limit={int(limit)}"
        data = await self._obj("GET", self._path(group_id, "posts") + query, timeout=POST_TIMEOUT)
        return normalize_posts_page(data)

    async def create_post(self, group_id: str, body: Dict[str, Any]) -> Dict[str, Any]:
        data = await self._obj("POST", self._path(group_id, "posts"), body, timeout=POST_TIMEOUT)
        out = _fields(data, ints=_ints("seq", "revision", "change_ver"), ids=("post_id",))
        out["evicted_post_ids"] = [ident(x, "evicted_post_ids")
                                   for x in _as_list(data.get("evicted_post_ids"), "evicted_post_ids")]
        return out

    async def get_post(self, group_id: str, post_id: str) -> Dict[str, Any]:
        data = await self._obj("GET", self._path(group_id, "posts", post_id), timeout=POST_TIMEOUT)
        return normalize_post(data, with_manifest=True)

    async def update_post(self, group_id: str, post_id: str, body: Dict[str, Any]) -> Dict[str, Any]:
        data = await self._obj("PUT", self._path(group_id, "posts", post_id), body, timeout=POST_TIMEOUT)
        return _fields(data, ints=_ints("revision", "change_ver"))

    async def delete_post(self, group_id: str, post_id: str) -> None:
        await self._call("DELETE", self._path(group_id, "posts", post_id))

    async def report_invalid(self, group_id: str, post_id: str, add: bool) -> None:
        await self._call("POST" if add else "DELETE", self._path(group_id, "posts", post_id, "report-invalid"))

    async def handoff_token(self, group_id: str, post_id: str) -> Dict[str, Any]:
        data = await self._obj("POST", self._path(group_id, "posts", post_id, "handoff-token"))
        token = data.get("handoff_token")
        if not isinstance(token, str) or not token or len(token) > MAX_TOKEN_LEN:
            raise _bad("缺少 handoff_token")
        out = _fields(data, ints=_ints("expire_at"))
        out["handoff_token"] = token
        return out

    # §9.6 群 challenge

    async def challenge(self, group_id: str, post_id: str, item_id: str, start: int, end: int, ts: int, mac: str,
                        avoid: Optional[List[str]] = None) -> Tuple[str, str]:
        body: Dict[str, Any] = {"item_id": item_id, "start": start, "end": end, "ts": ts, "mac": mac}
        if avoid:
            body["avoid"] = list(avoid)[:6]
        data = await self._obj("POST", self._path(group_id, "posts", post_id, "challenge"), body,
                               timeout=CHALLENGE_TIMEOUT)
        sha1, ref = data.get("sha1"), data.get("provider_ref")
        if (not isinstance(sha1, str) or len(sha1) != 40 or not isinstance(ref, str) or not _ID_RE.match(ref)
                or any(c not in "0123456789abcdefABCDEF" for c in sha1)):
            raise RelayError(200, "bad_response", "challenge 响应格式不对")
        return sha1.lower(), ref

    async def challenge_feedback(self, group_id: str, post_id: str, provider_ref: str) -> None:
        await self._call("POST", self._path(group_id, "posts", post_id, "challenge-feedback"),
                         {"provider_ref": provider_ref})

    # §9.7 事件

    async def list_events(self, group_id: str, after_id: int, limit: int = 100) -> Dict[str, Any]:
        data = await self._obj("GET", self._path(group_id, "events")
                               + f"?after_id={uint(after_id, 'after_id')}&limit={int(limit)}")
        out = _fields(data, ints=_ints("last_event_id"), flags=("has_more", "truncated"))
        out["events"] = [normalize_event(e) for e in _as_list(data.get("events"), "events", none_ok=False)]
        out.setdefault("has_more", False)
        out.setdefault("truncated", False)
        return out

    # §9.8 远程指令与绑定码

    async def command(self, group_id: str, target_member_id: str, cmd_id: str, encrypted_cmd: str) -> str:
        data = await self._obj("POST", self._path(group_id, "commands"),
                               {"target_member_id": target_member_id, "cmd_id": cmd_id,
                                "encrypted_cmd": encrypted_cmd}, timeout=COMMAND_TIMEOUT)
        reply = data.get("encrypted_reply")
        if not isinstance(reply, str) or not reply:
            raise RelayError(200, "bad_response", "缺少 encrypted_reply")
        return reply

    async def put_bind_code(self, group_id: str, encrypted_bind: str) -> None:
        await self._call("POST", self._path(group_id, "bind-codes"), {"encrypted_bind": encrypted_bind})

    async def list_bind_codes(self, group_id: str) -> List[Dict[str, Any]]:
        """循环拉全全部页（2.18）；每条都带已校验的 digest，供 delete_bind_code 原样回传。"""
        return await self._paged(group_id, "bind-codes", "bind_codes", normalize_bind_code,
                                 BIND_PAGE_LIMIT, MAX_BIND_PAGES)

    async def delete_bind_code(self, group_id: str, member_id: str, digest: str) -> None:
        """原子一次性核销（§9.8，P0-04）：只有 Relay 返回 204 才算成功。

        404 bind_code_not_found（已核销 / 已覆盖 / 已过期 / 成员不再 active）与网络错误都以 RelayError 抛出；
        其他 2xx 也视为未确认，调用方不得落盘绑定。
        """
        if not isinstance(digest, str) or not _DIGEST_RE.match(digest):
            raise RelayError(400, "invalid_request", "绑定码摘要格式不对")
        status, _ = await self._request("DELETE", self._path(group_id, "bind-codes", member_id) + "?digest=" + digest,
                                        headers=self._auth())
        if status != 204:
            raise RelayError(status, "bad_response", "绑定码核销未得到 Relay 确认")
