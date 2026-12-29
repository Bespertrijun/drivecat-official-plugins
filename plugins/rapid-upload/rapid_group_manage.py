"""群生命周期（GROUPS_PROTOCOL.md §1、§2、§4、§9.1–§9.4）：建群、加群、刷新本人状态、邀请、成员管理、
转让、退群、解散、群资料 / 策略修改、本机设置。

- group_key 只在本机生成与保存（groups_index.json），从不发给 Relay；群资料 / 成员资料按 §4 加密。
- 客户端生成的 ID 碰撞（409 already_exists）时换 ID 重试（§1）。
- 群资料防回滚（§4）：profile_version 低于本地已见过的最高值时拒绝，保留本地缓存。
- 不记录 member_secret / invite_code / 群密钥 / 建群口令。

由 rapid_groups.GroupService 持有（svc），本模块不反向导入 rapid_groups，避免循环导入。
"""

import asyncio
import base64
import hashlib
import time
from typing import Any, Dict, List, Optional

import rapid_crypto as rc
import rapid_group_crypto as gc
from rapid_common import UserError, require_115_drive
from rapid_group_relay import GroupRelayClient, RelayError, describe_group_error
from rapid_group_store import export_backup as _export_backup, import_backup as _import_backup
from rapid_netguard import RelayAddressError, normalize_relay_url
from rapid_relay import session_for

ID_RETRIES = 3
INFO_KEYS = ("owner_member_id", "require_approval", "allow_member_invite", "max_posts", "max_posts_limit",
             "max_storage_bytes", "used_storage_bytes", "post_count", "posts_ver", "last_event_id",
             "member_count", "pending_count", "created_at", "updated_at")
MEMBER_KEYS = ("member_id", "role", "status", "client_type", "online", "created_at", "approved_at", "last_seen_at")
INACTIVE = ("kicked", "left", "rejected", "dissolved", "not_found")
LOCAL_BOOL = ("remote_save_enabled", "remote_save_auto_follow", "auto_seed")


def _b64u(raw: bytes) -> str:
    return base64.urlsafe_b64encode(raw).rstrip(b"=").decode("ascii")


def _status(err: RelayError) -> int:
    if err.status in (401, 403):
        return 403
    if err.status in (404, 409, 410, 429):
        return err.status
    return 400 if 400 <= err.status < 500 else 502


def _crypto_error(exc: gc.GroupCryptoError) -> UserError:
    return UserError(str(exc) or "内容不合法")


class GroupManager:
    def __init__(self, svc: Any):
        self.svc = svc
        self.log = svc.log

    # ── 基础 ──

    def _configured(self) -> str:
        return self.svc.get_settings().get("relay_url", "") or ""

    def _relay_url(self, raw: Optional[str]) -> str:
        raw = raw or self._configured()
        if not raw:
            raise UserError("请先在设置中配置 Relay 地址")
        try:
            return normalize_relay_url(raw)
        except RelayAddressError as exc:
            raise UserError(str(exc)) from None

    def _create_token_for(self, relay: str, config: Dict[str, Any]) -> str:
        """P0-05 A：建群口令严格按规范化 origin 取用，绝不把一个 Relay 的口令发给另一个 Relay。

        - relay 是当前默认 Relay：设置里的 group_create_token 优先，为空时才用该 origin 的缓存；
        - 其他 Relay：只用该 origin 自己的缓存口令，全局口令一律不发送；
        - 默认 Relay 未配置或不合法时，同样不发送全局口令。
        """
        cached = config.get("create_tokens", {}).get(relay, "")
        cached = cached.strip() if isinstance(cached, str) else ""
        try:
            default = normalize_relay_url(self._configured()) if self._configured() else ""
        except RelayAddressError:
            default = ""
        if default and default == relay:
            setting = str(self.svc.get_settings().get("group_create_token", "") or "").strip()
            return setting or cached
        return cached

    async def _client(self, relay: str, secret: str = "") -> GroupRelayClient:
        try:
            session = await session_for(self.svc.sessions, relay, self._configured())
        except RelayAddressError as exc:
            raise UserError(str(exc)) from None
        return GroupRelayClient(session, relay, secret)

    def _rec(self, gid: Any, *, statuses: Optional[tuple] = ("active",)) -> Dict[str, Any]:
        rec = self.svc.groups.get(gid) if isinstance(gid, str) else None
        if rec is None:
            raise UserError("群不存在", 404)
        if statuses is not None and rec.get("status") not in statuses:
            raise UserError("这个群当前不可用", 403)
        return rec

    async def _member_client(self, gid: str, *, statuses: Optional[tuple] = ("active",)) -> GroupRelayClient:
        rec = self._rec(gid, statuses=statuses)
        return await self._client(rec["relay"], rec["member_secret"])

    def _member_profile(self, nickname: str, join_note: str = "") -> Dict[str, Any]:
        try:
            return gc.validate_member_profile({"v": 1, "nickname": (nickname or "").strip(),
                                               "join_note": (join_note or "").strip()})
        except gc.GroupCryptoError as exc:
            raise _crypto_error(exc) from None

    async def _connect(self, relay: str, gid: str) -> None:
        """成为 active 成员后：确保有到该 Relay 的连接；已连上时立即对这个群发 group_auth。"""
        await self.svc.hub.reconcile()
        await self.svc.hub.group_auth(relay, [gid])

    def _apply_info(self, gid: str, info: Dict[str, Any]) -> bool:
        """写入 GET / PATCH 群的响应。返回群资料是否可读（解密失败多半是群密钥不对）。"""
        rec = self.svc.groups[gid]
        cache = self.svc.cache(gid)
        readable = True
        ver = info.get("profile_version")
        if rc.is_int(ver):
            if ver < cache["profile_version"]:
                self.log.warning(f"[RapidUpload] Relay 返回了群 {gid} 资料的旧版本 v{ver}，已忽略")
            elif ver > cache["profile_version"] or cache["profile"] is None:
                try:
                    cache["profile"] = gc.validate_profile(gc.open_sealed(
                        "profile", self.svc.keys(gid).meta, gc.aad_profile(gid, ver), info.get("encrypted_profile")))
                    cache["profile_version"] = ver
                except gc.GroupCryptoError as exc:
                    readable = False
                    self.log.warning(f"[RapidUpload] 群 {gid} 的资料无法读取: {exc.code}")
        cache["info"] = {k: info[k] for k in INFO_KEYS if k in info}
        owner = info.get("owner_member_id")
        if gc.is_ident(owner):
            # 统一走 set_role：转让群主后旧群主的 Bot 会经 role_listeners 立即停掉
            self.svc.set_role(gid, "owner" if owner == rec["member_id"] else "member")
        self.svc._save_cache(gid)
        return readable

    # ── §9.1 建群 ──

    async def create_group(self, *, name: str, nickname: str, description: str = "", announcement: str = "",
                           require_approval: bool = False, allow_member_invite: bool = False,
                           relay: Optional[str] = None, create_token: str = "") -> Dict[str, Any]:
        relay = self._relay_url(relay)
        try:
            profile = gc.validate_profile({"v": 1, "name": (name or "").strip(),
                                           "description": description or "", "announcement": announcement or ""})
        except gc.GroupCryptoError as exc:
            raise _crypto_error(exc) from None
        member_profile = self._member_profile(nickname)
        config = self.svc.gstore.load_config()
        create_token = (create_token or "").strip()
        token = create_token or self._create_token_for(relay, config)
        group_key = gc.new_group_key()
        keys = gc.derive_group_keys(group_key)
        client = await self._client(relay)
        data: Dict[str, Any] = {}
        gid = mid = ""
        for attempt in range(ID_RETRIES):
            gid, mid = gc.new_ident(), gc.new_ident()
            body = {
                "group_id": gid, "member_id": mid,
                "encrypted_profile": gc.seal("profile", keys.meta, gc.aad_profile(gid, 1), profile),
                "encrypted_member_profile": gc.seal("member", keys.meta, gc.aad_member(gid, mid), member_profile),
                "require_approval": bool(require_approval), "allow_member_invite": bool(allow_member_invite),
            }
            try:
                data = await client.create_group(body, token)
                break
            except RelayError as err:
                if err.code == "already_exists" and attempt + 1 < ID_RETRIES:
                    continue
                raise UserError(describe_group_error(err), _status(err)) from None
        if data.get("group_id", gid) != gid or data.get("member_id", mid) != mid:
            raise UserError("Relay 返回的建群结果与请求不一致", 502)
        if create_token and config["create_tokens"].get(relay) != create_token:
            config["create_tokens"][relay] = create_token
            self.svc.gstore.save_config(config)
        self.svc.groups[gid] = {
            "group_id": gid, "relay": relay, "member_id": mid, "member_secret": data["member_secret"],
            "key_b64u": _b64u(group_key), "role": "owner", "nickname": member_profile["nickname"],
            "joined_at": int(time.time()), "status": "active",
            "remote_save_enabled": False, "remote_save_auto_follow": False, "auto_seed": True,
            "identity_id": gc.new_ident(),         # 2.6 ⑪：不可复用的本地身份标识
        }
        self.svc._save_index()
        cache = self.svc.cache(gid)
        cache["profile"], cache["profile_version"] = profile, 1
        cache["info"] = {"owner_member_id": mid, "require_approval": bool(require_approval),
                         "allow_member_invite": bool(allow_member_invite),
                         **{k: data[k] for k in ("max_posts", "created_at") if k in data}}
        self.svc._save_cache(gid)
        self.log.info(f"[RapidUpload] 已创建群 {gid}（Relay {relay}）")
        await self._connect(relay, gid)
        # 宿主卸载插件会清空 plugin_data：群主凭证丢了就永久失去群主身份，前端必须强提示导出备份
        return {**self.svc.public_group(gid), "backup_required": True}

    # ── §9.2 入群与本人 ──

    async def join_group(self, *, text: str, nickname: str, join_note: str = "") -> Dict[str, Any]:
        link = gc.parse_group_link((text or "").strip())
        if "error" in link:
            raise UserError(gc.LINK_ERRORS.get(link["error"], "无法识别的群链接"))
        if link.get("kind") != "group_invite":
            raise UserError("这是群的公开链接，入群需要群主或成员发给你的邀请链接")
        gid = link["group_id"]
        old = self.svc.groups.get(gid)
        if old is not None and old.get("status") in ("active", "pending"):
            raise UserError("你已经在这个群里了" if old["status"] == "active" else "已经申请过，正在等待群主审批", 409)
        relay = self._relay_url(link.get("relay"))
        member_profile = self._member_profile(nickname, join_note)
        keys = gc.derive_group_keys_b64u(link["key_b64u"])
        client = await self._client(relay)
        data: Dict[str, Any] = {}
        mid = ""
        for attempt in range(ID_RETRIES):
            mid = gc.new_ident()
            body = {"invite_code": link["invite_code"], "member_id": mid, "client_type": "plugin",
                    "encrypted_member_profile": gc.seal("member", keys.meta, gc.aad_member(gid, mid), member_profile)}
            try:
                data = await client.join(gid, body)
                break
            except RelayError as err:
                if err.code == "already_exists" and attempt + 1 < ID_RETRIES:
                    continue
                raise UserError(describe_group_error(err), _status(err)) from None
        status = data.get("status") if data.get("status") in ("active", "pending") else "active"
        # R2-P2-04：退群未 forget 直接重加同群也会生成全新的 member_id / identity_id，统一隔离旧身份台账与订阅
        next_epoch = 0
        if old is not None:
            next_epoch = self.svc.identity_epoch(gid) + 1
            await self._isolate_identity(gid, old)
        rec = {
            "group_id": gid, "relay": relay, "member_id": mid, "member_secret": data["member_secret"],
            "key_b64u": link["key_b64u"], "role": "member", "nickname": member_profile["nickname"],
            "joined_at": int(time.time()), "status": status,
            "remote_save_enabled": False,
            "remote_save_auto_follow": False,
            "auto_seed": bool(old.get("auto_seed", True)) if old else True,
            # 2.6 ⑪：每次加群都新生成不可复用的本地身份标识（退群 + forget 后重新加入同群也不会复用）
            "identity_id": gc.new_ident(),
        }
        if next_epoch > 0:
            rec["identity_epoch"] = next_epoch
        self.svc.groups[gid] = rec
        self.svc._keys.pop(gid, None)
        self.svc._save_index()
        out: Dict[str, Any] = {}
        if status == "active":
            out = await self.refresh(gid)
            await self._connect(relay, gid)
        return {**self.svc.public_group(gid), **out}

    async def refresh(self, gid: str) -> Dict[str, Any]:
        """刷新本人状态（待审批 → 已通过时自动开始连接）与群资料。
        2.6：导入后尚未核验（verifying，或带 needs_verify 标记的 pending）的群改走 verify_identity：
        群资料可解密才激活，绝不绕过核验直接激活。"""
        rec = self._rec(gid, statuses=("active", "pending", "verifying"))
        if rec.get("status") == "verifying" or (rec.get("status") == "pending" and rec.get("needs_verify")):
            return await self.verify_identity(gid)
        client = await self._client(rec["relay"], rec["member_secret"])
        me = await self.svc._relay(gid, client.me(gid))
        status = me.get("status")
        became_active = status == "active" and rec["status"] == "pending"
        if status in INACTIVE:
            self.svc._deactivate(gid, status)
            return {"status": status}
        if status in ("active", "pending") and status != rec["status"]:
            rec["status"] = status
            self.svc._save_index()
        if me.get("role") in ("owner", "member"):
            self.svc.set_role(gid, me["role"])       # 角色没变时不落盘、不通知
        if rec["status"] != "active":
            return {"status": rec["status"]}
        readable = self._apply_info(gid, await self.svc._relay(gid, client.get_group(gid)))
        if became_active:
            await self._connect(rec["relay"], gid)
        out: Dict[str, Any] = {"status": "active"}
        if not readable:
            out["key_warning"] = "群资料无法解密：邀请链接里的群密钥可能不完整或被改动"
        return out

    async def set_nickname(self, gid: str, nickname: str) -> Dict[str, Any]:
        rec = self._rec(gid)
        profile = self._member_profile(nickname)
        sealed = gc.seal("member", self.svc.keys(gid).meta, gc.aad_member(gid, rec["member_id"]), profile)
        client = await self._member_client(gid)
        await self.svc._relay(gid, client.patch_me(gid, sealed))
        rec["nickname"] = profile["nickname"]
        self.svc._save_index()
        return self.svc.public_group(gid)

    async def leave(self, gid: str, delete_posts: bool = False) -> Dict[str, Any]:
        """退群；pending 成员调用即撤回入群申请（§9.2）。
        2.6：导入后尚未核验（verifying）的群同样可以退群（只需成员凭证，不依赖群密钥是否正确）。"""
        client = await self._member_client(gid, statuses=("active", "pending", "verifying"))
        await self.svc._relay(gid, client.leave(gid, delete_posts))
        self.svc._deactivate(gid, "left")
        return self.svc.public_group(gid)

    def forget(self, gid: str) -> None:
        """清除本机凭证与缓存（仅限已不是有效成员的群，避免误删群主身份）。
        2.6：verifying 可能只是网络原因尚未核验完成，同样不允许直接清除，请先退群。"""
        rec = self._rec(gid, statuses=None)
        if rec.get("status") in ("active", "pending", "verifying"):
            raise UserError("请先退群（群主请先转让或解散），再清除本机记录", 409)
        # 2.6 ⑪：清除本机记录前先取消该群全部排队 / 运行中的旧接收任务
        receiver = getattr(self.svc, "receiver", None)
        cancel_tasks = getattr(receiver, "cancel_group_tasks", None) if receiver is not None else None
        if callable(cancel_tasks):
            try:
                cancel_tasks(gid)
            except Exception as exc:  # noqa: BLE001 - 取消失败不能阻止清除（matches_identity 仍会拦截）
                self.log.warning(f"[RapidUpload] 取消群 {gid} 的旧接收任务失败: {type(exc).__name__}")
        self.svc.groups.pop(gid, None)
        self.svc._save_index()
        self.svc.seed.forget_group(gid)
        ledger = getattr(self.svc, "ledger", None)
        if ledger is not None:
            ledger.forget_group(gid)           # group_saved.json 是全局文件，delete_group 不会清它
        self.svc._keys.pop(gid, None)
        self.svc._caches.pop(gid, None)
        self.svc.gstore.delete_group(gid)

    # ── §9.1 群资料 / 策略（群主） ──

    async def update_group(self, gid: str, *, name: Optional[str] = None, description: Optional[str] = None,
                           announcement: Optional[str] = None, require_approval: Optional[bool] = None,
                           allow_member_invite: Optional[bool] = None,
                           max_posts: Optional[int] = None) -> Dict[str, Any]:
        self._rec(gid)
        body: Dict[str, Any] = {}
        if name is not None or description is not None or announcement is not None:
            cache = self.svc.cache(gid)
            cur = cache["profile"] or {}
            try:
                profile = gc.validate_profile({
                    "v": 1,
                    "name": name.strip() if name is not None else cur.get("name", ""),
                    "description": description if description is not None else cur.get("description", ""),
                    "announcement": announcement if announcement is not None else cur.get("announcement", ""),
                })
            except gc.GroupCryptoError as exc:
                raise _crypto_error(exc) from None
            ver = cache["profile_version"] + 1
            body["encrypted_profile"] = gc.seal("profile", self.svc.keys(gid).meta, gc.aad_profile(gid, ver), profile)
            body["profile_version"] = ver
        for key, value in (("require_approval", require_approval), ("allow_member_invite", allow_member_invite)):
            if value is not None:
                body[key] = bool(value)
        if max_posts is not None:
            if not rc.is_int(max_posts) or max_posts < 1:
                raise UserError("帖子上限必须是正整数")
            body["max_posts"] = max_posts
        if not body:
            raise UserError("没有要修改的内容")
        client = await self._member_client(gid)
        self._apply_info(gid, await self.svc._relay(gid, client.patch_group(gid, body)))
        return self.svc.public_group(gid)

    async def dissolve(self, gid: str) -> Dict[str, Any]:
        client = await self._member_client(gid)
        await self.svc._relay(gid, client.dissolve(gid))
        self.svc._deactivate(gid, "dissolved")
        return self.svc.public_group(gid)

    # ── §9.3 邀请 ──

    INVITE_TTL_MIN = 3600              # P2-09：与 GROUPS_PROTOCOL.md §9.3 一致
    INVITE_TTL_MAX = 30 * 86400        # 2592000 秒

    async def create_invite(self, gid: str, max_uses: int = 0, ttl_seconds: int = 7 * 86400) -> Dict[str, Any]:
        rec = self._rec(gid)
        if not rc.is_int(max_uses) or max_uses < 0:
            raise UserError("邀请次数必须是非负整数（0 表示不限）")
        # P2-09：ttl_seconds == 0 表示长期邀请；否则必须在 1 小时 ~ 30 天之间
        if not rc.is_int(ttl_seconds) or not (ttl_seconds == 0
                                              or self.INVITE_TTL_MIN <= ttl_seconds <= self.INVITE_TTL_MAX):
            raise UserError("邀请有效期必须是 0（长期有效）或 3600 ~ 2592000 秒（1 小时 ~ 30 天）")
        client = await self._member_client(gid)
        data = await self.svc._relay(gid, client.create_invite(gid, max_uses, ttl_seconds))
        # 邀请链接含群密钥：只返回给调用方，不落盘、不写日志
        link = gc.group_invite_link(rec["relay"], gid, data["invite_code"], rec["key_b64u"])
        out = {k: data[k] for k in ("invite_id", "max_uses", "used_count", "expire_at", "created_at") if k in data}
        return {**out, "link": link}

    async def list_invites(self, gid: str) -> List[Dict[str, Any]]:
        client = await self._member_client(gid)
        invites = await self.svc._relay(gid, client.list_invites(gid))
        return [{k: v for k, v in i.items() if k != "invite_code"} for i in invites]

    async def revoke_invite(self, gid: str, invite_id: str) -> None:
        if not gc.is_ident(invite_id):
            raise UserError("邀请 ID 不合法")
        client = await self._member_client(gid)
        await self.svc._relay(gid, client.revoke_invite(gid, invite_id))

    # ── §9.4 成员管理 ──

    async def list_members(self, gid: str) -> List[Dict[str, Any]]:
        client = await self._member_client(gid)
        members = await self.svc._relay(gid, client.list_members(gid))
        meta = self.svc.keys(gid).meta
        out: List[Dict[str, Any]] = []
        nicknames: Dict[str, str] = {}
        for m in members:
            mid = m.get("member_id")
            if not gc.is_ident(mid):
                continue
            entry = {k: m.get(k) for k in MEMBER_KEYS}
            sealed = m.get("encrypted_member_profile", m.get("encrypted_profile"))
            try:
                profile = gc.validate_member_profile(gc.open_sealed("member", meta, gc.aad_member(gid, mid), sealed))
                entry.update(nickname=profile["nickname"], join_note=profile["join_note"], profile_error=False)
                nicknames[mid] = profile["nickname"]
            except gc.GroupCryptoError:
                entry.update(nickname="", join_note="", profile_error=True)
            out.append(entry)
        cache = self.svc.cache(gid)
        cache["members"] = nicknames
        self.svc._save_cache(gid)
        return out

    async def _member_action(self, gid: str, member_id: str, action: str, **kw: Any) -> None:
        if not gc.is_ident(member_id):
            raise UserError("成员 ID 不合法")
        client = await self._member_client(gid)
        await self.svc._relay(gid, getattr(client, action)(gid, member_id, **kw))

    async def approve(self, gid: str, member_id: str) -> None:
        await self._member_action(gid, member_id, "approve")

    async def reject(self, gid: str, member_id: str) -> None:
        await self._member_action(gid, member_id, "reject")

    async def kick(self, gid: str, member_id: str, *, delete_posts: bool = False,
                   revoke_invite: bool = True) -> None:
        # 设计 §4.2 第 5 条：踢人默认同时作废其邀请码
        await self._member_action(gid, member_id, "kick", delete_posts=bool(delete_posts),
                                  revoke_invite=bool(revoke_invite))
        self.svc._forget_active(gid)                  # P0-03：踢人成功立即作废 Bot 的 active 成员缓存

    async def transfer_owner(self, gid: str, member_id: str) -> Dict[str, Any]:
        await self._member_action(gid, member_id, "transfer_owner")
        # 转让成功：本机立即降为普通成员，role_listeners 会停掉该群的 Bot（不等 refresh / 事件帧）
        self.svc.set_role(gid, "member")
        try:
            await self.refresh(gid)
        except UserError as exc:
            self.log.info(f"[RapidUpload] 转让群主后刷新群资料失败: {exc}")
        return self.svc.public_group(gid)

    # ── §5.7 /bind 绑定码（成员侧） ──

    async def create_bind_code(self, gid: str) -> Dict[str, Any]:
        """生成 8 位一次性绑定码（10 分钟有效）：用 group_cmd_key 加密登记到 Relay，群主 Bot 收到私聊
        /bind <码> 时拉取解密核销。每个成员同时只有一条，重新生成会覆盖上一条。
        明文只返回给本机界面，不落盘、不写日志。"""
        rec = self._rec(gid)
        code = gc.new_bind_code()
        now = int(self.svc.clock())
        sealed = gc.seal("bind", self.svc.keys(gid).cmd, gc.aad_bind(gid, rec["member_id"]),
                         gc.build_bind(code, now))
        client = await self._member_client(gid)
        await self.svc._relay(gid, client.put_bind_code(gid, sealed))
        return {"code": code, "created_at": now, "expire_at": now + gc.BIND_CODE_TTL}

    # ── 本机设置（不发给 Relay） ──

    def set_local(self, gid: str, **opts: Any) -> Dict[str, Any]:
        rec = self._rec(gid, statuses=None)
        updates: Dict[str, Any] = {}
        for key in LOCAL_BOOL:
            if opts.get(key) is not None:
                updates[key] = bool(opts[key])
        cleared_default = False
        if "default_drive_id" in opts:
            drive_id = opts["default_drive_id"]
            if drive_id is None:
                cleared_default = True
                updates["default_drive_id"] = None
                updates["default_parent_id"] = "0"
                updates["default_target_label"] = ""
            else:
                if not rc.is_int(drive_id) or drive_id < 1:
                    raise UserError("默认网盘不合法")
                if not callable(getattr(self.svc.ctx, "list_drives", None)):
                    raise UserError("当前宿主不支持读取网盘列表，无法设置默认目录", 501)
                try:
                    require_115_drive(self.svc.ctx, drive_id)
                except UserError:
                    raise
                except Exception as exc:  # noqa: BLE001 - 无法确认网盘状态时拒绝写入
                    self.log.warning(f"[RapidUpload] 读取网盘列表校验默认网盘失败: {type(exc).__name__}")
                    raise UserError("无法读取网盘列表以校验目标网盘，请稍后重试", 502) from None
                updates["default_drive_id"] = drive_id
                if drive_id != rec.get("default_drive_id"):
                    updates["default_parent_id"] = "0"
                    updates["default_target_label"] = ""
        if not cleared_default:
            for key in ("default_parent_id", "default_target_label"):
                if opts.get(key) is not None:
                    value = str(opts[key])
                    if len(value) > 1000:
                        raise UserError("默认目录信息过长")
                    updates[key] = (value or "0") if key == "default_parent_id" else value
        rec.update(updates)
        self.svc._save_index()
        return self.svc.public_group(gid)

    # ── 凭证加密备份导出 / 导入 ──

    async def export_backup(self, passphrase: str) -> Dict[str, Any]:
        """导出本机全部群的核心凭证（scrypt + AES-256-GCM，在线程里算避免阻塞事件循环）。"""
        records = [dict(rec) for rec in self.svc.groups.values()]
        if not records:
            raise UserError("当前没有可导出的群组记录")
        try:
            return await asyncio.to_thread(_export_backup, records, passphrase)
        except ValueError as exc:
            raise UserError(str(exc)) from None

    # 2.6：覆盖导入后重置为默认值的本机设置（身份变化时绝不继承旧身份的远程秒存授权与目录）
    LOCAL_DEFAULTS = (("remote_save_enabled", False), ("remote_save_auto_follow", False), ("auto_seed", True),
                      ("default_drive_id", None), ("default_parent_id", "0"), ("default_target_label", ""))

    @staticmethod
    def _identity(rec: Dict[str, Any]) -> tuple:
        """(relay, group_id, member_id, 群密钥指纹)：任何一项变化都视为新身份。指纹只在内存比较，不落盘。"""
        key = rec.get("key_b64u")
        fp = hashlib.sha256(key.encode("utf-8")).hexdigest() if isinstance(key, str) else ""
        return (rec.get("relay"), rec.get("group_id"), rec.get("member_id"), fp)

    async def _isolate_identity(self, gid: str, old: Dict[str, Any]) -> None:
        """2.6：旧身份的全部业务状态与运行状态一律清除，避免串到新身份：
        Bot（轮询 / 连接 / 配置 / 绑定）→ 旧 Relay 路由注销 → 保种映射 → 连载 / 追更配置 → 已存台账 →
        群缓存（posts / max_rev / card_digests / info / members / alerts / 清单）→ 单帖锁与删除代次。
        2.6 ⑪：最先取消该群全部排队 / 运行中的旧接收任务，避免旧身份任务与后续清理并发。"""
        receiver = getattr(self.svc, "receiver", None)
        cancel_tasks = getattr(receiver, "cancel_group_tasks", None) if receiver is not None else None
        if callable(cancel_tasks):
            try:
                cancel_tasks(gid)
            except Exception as exc:  # noqa: BLE001 - 取消旧任务失败不能阻止身份隔离（matches_identity 仍会拦截）
                self.log.warning(f"[RapidUpload] 取消群 {gid} 的旧接收任务失败: {type(exc).__name__}")
        bots = getattr(self.svc, "bots", None)
        if bots is not None:
            try:
                await bots.purge_group(gid)
            except Exception as exc:  # noqa: BLE001 - Bot 清理失败不能阻止身份隔离
                self.log.warning(f"[RapidUpload] 清除群 {gid} 的旧 Bot 状态失败: {type(exc).__name__}")
        if isinstance(old.get("relay"), str) and old["relay"]:
            # 2.5：先清旧连接上该群的待确认认证/保种登记，避免旧身份的迟到 ACK 作用到新身份
            clear_pending = getattr(self.svc.hub, "clear_group_pending", None)
            if callable(clear_pending):
                clear_pending(old["relay"], gid)
            if old.get("status") in ("active", "verifying"):
                try:
                    await self.svc.hub.group_unregister(old["relay"], gid)    # 用旧连接释放旧身份的保种路由
                except Exception as exc:  # noqa: BLE001
                    self.log.info(f"[RapidUpload] 注销群 {gid} 旧身份的保种路由失败: {type(exc).__name__}")
        self.svc.seed.purge_group(gid)
        sync = getattr(self.svc, "sync", None)
        if sync is not None:
            sync.purge_group(gid)
        ledger = getattr(self.svc, "ledger", None)
        if ledger is not None:
            ledger.forget_group(gid)
        self.svc._keys.pop(gid, None)
        self.svc._caches.pop(gid, None)
        self.svc.gstore.delete_group(gid)
        for store in (getattr(self.svc, "_post_locks", {}), getattr(self.svc, "_deleted_gen", {})):
            for key in [k for k in store if k[0] == gid]:
                store.pop(key, None)
        self.log.info(f"[RapidUpload] 群 {gid} 导入了不同的成员身份 / 密钥 / Relay，已清除旧身份的本机状态")

    async def verify_identity(self, gid: str) -> Dict[str, Any]:
        """2.6：恢复 / 覆盖导入的凭证（status=verifying 或带 needs_verify 的 pending）先与 Relay 核验：
        me → get_group，群资料能用当前群密钥解密才激活并连接；解密失败保持 verifying 并告警，绝不复用旧缓存。"""
        rec = self._rec(gid, statuses=("verifying", "pending"))
        client = await self._client(rec["relay"], rec["member_secret"])
        me = await self.svc._relay(gid, client.me(gid))
        status = me.get("status")
        if status in INACTIVE:
            rec.pop("needs_verify", None)
            self.svc._deactivate(gid, status)
            return {"status": status}
        if me.get("role") in ("owner", "member"):
            self.svc.set_role(gid, me["role"])
        if status != "active":
            # 2.6 ②：恢复中的待审批身份保留 needs_verify，审批通过后必须回到 verify_identity 解密核验
            rec["status"] = "pending"
            rec["needs_verify"] = True
            rec.pop("verify_error", None)
            self.svc._save_index()
            return {"status": "pending"}
        readable = self._apply_info(gid, await self.svc._relay(gid, client.get_group(gid)))
        if not readable:
            message = "恢复的群密钥无法解密群资料：备份可能与该成员身份不匹配，群暂不启用，请导入正确的备份"
            rec["status"] = "verifying"
            rec["needs_verify"] = True
            rec["verify_error"] = message
            self.svc._save_index()
            self.svc.add_alert(gid, "key_mismatch", message, dedup_key="import")
            return {"status": "verifying", "key_warning": message}
        rec["status"] = "active"
        rec.pop("needs_verify", None)
        rec.pop("verify_error", None)
        self.svc._save_index()
        bots = getattr(self.svc, "bots", None)
        if bots is not None:
            try:
                await bots._activate(gid)              # 同身份覆盖时保留的 Bot 配置在核验通过后才启用
            except Exception as exc:  # noqa: BLE001
                self.log.warning(f"[RapidUpload] 启用群 {gid} 的 Bot 失败: {type(exc).__name__}")
        await self._connect(rec["relay"], gid)
        return {"status": "active"}

    async def import_backup(self, backup: Any, passphrase: str, *, overwrite: bool = False) -> Dict[str, Any]:
        """解密并恢复群凭证：已存在的群默认跳过（overwrite=True 时覆盖凭证）。

        2.6：覆盖前比较 (relay, group_id, member_id, 密钥指纹)，身份变化先隔离旧状态并递增 identity_epoch；
        导入的群一律先标 verifying，经 verify_identity 与 Relay 核验、群资料可解密后才激活。"""
        try:
            records = await asyncio.to_thread(_import_backup, backup, passphrase)
        except ValueError as exc:
            raise UserError(str(exc)) from None
        imported: List[str] = []
        skipped: List[str] = []
        reset: List[str] = []
        for rec in records:
            gid = rec["group_id"]
            existing = self.svc.groups.get(gid)
            if existing is not None and not overwrite:
                skipped.append(gid)
                continue
            if existing is not None and self._identity(existing) != self._identity(rec):
                await self._isolate_identity(gid, existing)
                epoch = existing.get("identity_epoch")
                merged = {**rec, "identity_epoch": (epoch if rc.is_int(epoch) and epoch > 0 else 0) + 1}
                merged.update(self.LOCAL_DEFAULTS)
                merged["identity_id"] = gc.new_ident()     # 2.6 ⑪：换身份即新生成不可复用的本地身份标识
                reset.append(gid)
            else:
                merged = dict(existing or {})
                merged.update(rec)
                for key, default in self.LOCAL_DEFAULTS:
                    merged.setdefault(key, default)
                # 2.6 ⑪：同一身份覆盖沿用原标识（旧索引缺字段时用确定性指纹兜底，旧任务不误判失效）；
                # 本机原本没有的群新生成标识
                old_ident = existing.get("identity_id") if existing is not None else None
                if isinstance(old_ident, str) and old_ident:
                    merged["identity_id"] = old_ident
                elif existing is not None:
                    merged["identity_id"] = self.svc._fallback_identity_id(existing) or gc.new_ident()
                else:
                    merged["identity_id"] = gc.new_ident()
            merged["status"] = "verifying"
            merged["needs_verify"] = True
            for key in ("auth_error", "verify_error"):
                merged.pop(key, None)
            self.svc.groups[gid] = merged
            self.svc._keys.pop(gid, None)
            imported.append(gid)
        results: List[Dict[str, Any]] = []
        if imported:
            self.svc._save_index()
            await self.svc.hub.reconcile()
            for gid in imported:
                try:
                    results.append({"group_id": gid, **await self.verify_identity(gid)})
                except UserError as exc:
                    rec = self.svc.groups.get(gid)
                    if rec is not None and rec.get("status") == "verifying":
                        rec["verify_error"] = str(exc)
                        self.svc._save_index()
                    results.append({"group_id": gid, "status": (rec or {}).get("status"), "error": str(exc)})
        return {"imported": len(imported), "skipped": len(skipped), "group_ids": imported,
                "identity_reset": reset, "verified": sum(1 for r in results if r.get("status") == "active"),
                "results": results}
