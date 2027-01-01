"""群组服务核心（GROUPS_PROTOCOL.md）：本机创建 / 加入的群的运行时状态与 Relay 交互。

- 群记录在 groups_index.json（含 member_secret 与群密钥，私密！），密钥按群缓存派生，repr 不含密钥。
- 与 ShareService 共用同一个 ProviderHub（attach_groups）：本类实现应答连接需要的全部群回调
  （group_credentials / group_relays / on_group_* ），群 challenge 交给 SeedManager 做 7 步校验。
- 帖子列表按 since_ver 增量同步，处理 reset；每个帖子记住见过的最高 revision（max_rev），
  Relay 返回更旧的版本时拒绝并保留本地缓存（§4 防回滚）。
- 清单按需拉取、在线程里解密校验（卡片与清单的文件数 / 总大小必须一致），缓存到 manifests/{pid}.json。
- 接收方入口：challenge（带 avoid，MAC 用 post_mac_key）与 challenge_feedback（失败只记日志）。
- 远程指令（§5.5）：解密 → 时间窗 ±120 秒 → 10 分钟内 cmd_id 防重放 → remote_save_enabled 开关 →
  交给 remote_save 回调入队，回执用独立域 dc115-g-cmd-reply-v1 加密。
- 保种注册每 FLUSH_INTERVAL 秒攒批发送一次（M1：绝不逐文件发帧）。
- 事件帧（§10.2 group_event，字段 event_type）：post_* 触发增量同步；成员 / 资料 / 群主变化触发一次合并的
  群资料刷新（待审人数、公告、角色）；全部事件再转给 event_listeners（群主侧 Bot 播报见 rapid_group_bots）。
- 角色变化统一走 set_role（触发 role_listeners：转让群主后旧群主立即停掉该群 Bot）。

邀请 / 审批 / 发帖 / 已存台账等管理接口见 rapid_group_manage / rapid_group_posts / rapid_group_ledger。
"""

import asyncio
import hashlib
import time
from typing import Any, Awaitable, Callable, Dict, Iterable, List, Optional, Set, Tuple

import rapid_crypto as rc
import rapid_group_crypto as gc
from rapid_common import UserError
from rapid_group_relay import (MEMBERSHIP_ERRORS, WS_REJECT_TEXT, GroupRelayClient, RelayError,
                               describe_group_error, parse_ack_frame, ws_reject_reason)
from rapid_group_ledger import SavedLedger, sha1_set
from rapid_group_manage import GroupManager
from rapid_group_posts import PostManager
from rapid_group_seed import SeedManager
from rapid_group_sync import MAX_ALERTS, SyncManager
from rapid_group_store import GroupStore
from rapid_netguard import RelayAddressError
from rapid_relay import session_for
from rapid_store import JsonStore

FLUSH_INTERVAL = 30            # 保种注册攒批间隔（秒）
MANIFEST_CACHE_TTL = 7200      # manifests 本地明文缓存未访问 2 小时后自动过期清理
MANIFEST_PRUNE_INTERVAL = 600  # 维护循环每 10 分钟检查一次过期 manifests 缓存
SYNC_PAGE_LIMIT = 200
MAX_SYNC_PAGES = 100           # 单次同步最多翻页数，防止 Relay 返回异常分页时死循环
MANIFESTS = "manifests"
MAX_REPLY_MESSAGE = 200

STATUS_TEXT = {
    "active": "正常",
    "pending": "等待群主审批",
    "verifying": "正在核验恢复的凭证",      # 2.6：导入备份后尚未与 Relay 核验（群资料可解密后才转为正常）
    "kicked": "已被移出群",
    "left": "已退出",
    "rejected": "入群申请被拒绝",
    "dissolved": "群已解散",
    "not_found": "群不存在或凭证已失效",
}

# remote_save(gid, post_id, cmd) → (reply_code, message)；reply_code 取 §5.6 的取值
RemoteSave = Callable[[str, str, Dict[str, Any]], Awaitable[Tuple[str, str]]]
EventListener = Callable[[str, Dict[str, Any]], None]
AuthListener = Callable[[str, Dict[str, Any]], None]          # (gid, group_auth_ack 的 accepted 条目)
RoleListener = Callable[[str, str, str], None]                 # (gid, 旧角色, 新角色)
TaskListener = Callable[[Dict[str, Any], List[Dict[str, Any]]], None]

# 这些事件说明群资料（待审人数 / 成员数 / 公告 / 群主）变了：合并成一次 refresh
REFRESH_EVENTS = frozenset({"member_pending", "member_joined", "member_rejected", "member_left", "member_kicked",
                            "owner_transferred", "profile_updated"})
REFRESH_DELAY = 1.0


def _http_status(err: RelayError) -> int:
    """Relay 状态码 → 插件 HTTP 状态码。2.1：409 冲突（not_pending / version_conflict / invalid_target /
    owner_cannot_leave / already_exists）原样保留，Bot 审批与 UI 据此走幂等分支；413 too_large 同样保留。"""
    if err.status in (404, 409, 413, 429):
        return err.status
    if err.status in (401, 403):
        return 403
    return 400 if 400 <= err.status < 500 else 502


def _entries(msg: Dict[str, Any], key: str) -> List[Dict[str, Any]]:
    raw = msg.get(key)
    if not isinstance(raw, list):
        return []
    return [e for e in raw if isinstance(e, dict) and isinstance(e.get("group_id"), str)]


def _open_post(enc_key: bytes, gid: str, pid: str, author: str, rev: int,
               enc_card: Any, enc_manifest: Any) -> Tuple[Dict[str, Any], Dict[str, Any]]:
    """CPU 活（base64 + AES-GCM + 限长 gunzip + 校验），由调用方放进线程。"""
    card = gc.validate_card(gc.open_sealed("card", enc_key, gc.aad_card(gid, pid, author, rev), enc_card))
    manifest = gc.validate_group_manifest(
        gc.open_sealed("manifest", enc_key, gc.aad_manifest(gid, pid, author, rev), enc_manifest))
    gc.check_card_matches_manifest(card, manifest)
    return card, manifest


class GroupService:
    def __init__(self, context: Any, store: JsonStore, sessions: Any,
                 get_settings: Callable[[], Dict[str, Any]], logger: Any, hub: Any):
        self.ctx = context
        self.sessions = sessions
        self.get_settings = get_settings
        self.log = logger
        self.hub = hub
        self.gstore = GroupStore(store, logger)
        self.groups: Dict[str, Dict[str, Any]] = {}
        self.clock: Callable[[], float] = time.time
        self.remote_save: Optional[RemoteSave] = None
        self.event_listeners: List[EventListener] = []
        # 2.3：本机失去某群有效成员身份（kicked / left / rejected 等）时通知，参数 (gid, new_status)；群主 Bot 据此释放该群连接
        self.deactivate_listeners: List[Callable[[str, str], None]] = []
        self.auth_listeners: List[AuthListener] = []
        self.role_listeners: List[RoleListener] = []
        self.task_listeners: List[TaskListener] = []
        self.bots: Any = None                  # BotManager（rapid_group_bots.py），由 main.py 注入
        self.seed = SeedManager(self)
        self.sync = SyncManager(self)          # 连载事件总线 / 单资源自动追更（rapid_group_sync.py）
        self.receiver: Any = None              # ReceiveService，由 main.py 注入（自动追更建任务用）
        self.publisher = PostManager(self)    # 发帖 / 更新 / 撤回（rapid_group_posts.py）
        self.manage = GroupManager(self)      # 建群 / 加群 / 邀请 / 成员管理（rapid_group_manage.py）
        self.ledger = SavedLedger(self)       # 已存台账 / 增量秒存 / 远程秒存执行（rapid_group_ledger.py）
        self.remote_save = self.ledger.remote_save
        self._keys: Dict[str, gc.GroupKeys] = {}
        self._caches: Dict[str, Dict[str, Any]] = {}
        self._sync_locks: Dict[str, asyncio.Lock] = {}
        self._post_locks: Dict[Tuple[str, str], asyncio.Lock] = {}   # 2.7：单帖缓存写回锁
        self._deleted_gen: Dict[Tuple[str, str], int] = {}           # 2.7：单帖删除代次（forget_post 递增）
        self._seen_cmds: Dict[str, float] = {}
        self._refreshing: Set[str] = set()
        self._tasks: Set[asyncio.Task] = set()
        self._loop_task: Optional[asyncio.Task] = None
        # 2.3：WS 临时认证拒绝（rate_limited / retry_later / too_many_groups）的退避重试：gid → (已重试次数, TimerHandle)
        self._auth_retry: Dict[str, Tuple[int, Any]] = {}
        self._started = False
        self._closing = False

    # ── 生命周期 ──

    def is_ready_for_commits(self) -> bool:
        """P0-1：仅在 start() 加载完 groups_index.json（或测试显式预填 groups）后才允许消费群组待落账任务。"""
        return self._started or bool(self.groups)

    async def start(self) -> None:
        self.groups = self.gstore.load_index()
        migrate = getattr(self.gstore, "migrate_saved_if_needed", None)
        if callable(migrate):
            try:
                migrate()
            except Exception as exc:  # noqa: BLE001 - 迁移失败不阻断启动，保留原数据下次再试
                self.log.warning(f"[RapidUpload] 启动迁移群组已存台账失败: {exc}")
        self._started = True
        self.hub.attach_groups(self)
        self.sync.start()                      # 宿主要求首次 subscribe 在事件循环里（on_load 内）
        self._loop_task = asyncio.create_task(self._maintain())
        await self.hub.reconcile()
        # P0-R3：先重放重启/异常中断前尚未落账的群组终态任务，再恢复自动追更，避免旧台账漏跳过名单
        replay = getattr(self.receiver, "replay_pending_group_commits", None) if self.receiver is not None else None
        if callable(replay):
            try:
                replay()
            except Exception as exc:  # noqa: BLE001
                self.log.warning(f"[RapidUpload] 启动重放待落账群组任务失败: {exc}")
        # 2.13：插件重启后恢复消费已持久化、尚未追上的 pending_revision
        self._spawn(self.sync.recover_pending_follows())

    async def close(self) -> None:
        if self._closing:
            return
        self._closing = True
        for _count, handle in list(self._auth_retry.values()):   # 2.3：取消尚未触发的退避重认证
            if handle is not None:
                handle.cancel()
        self._auth_retry.clear()
        await self.sync.close()
        tasks = [t for t in (self._loop_task, *self._tasks) if t is not None]
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
        self._tasks.clear()
        self.seed.flush_files()

    async def _maintain(self) -> None:
        last_manifest_prune = 0.0
        while True:
            await asyncio.sleep(FLUSH_INTERVAL)
            try:
                await self.seed.flush()
                self.seed.flush_files()
                self.seed.prune()
                self._prune_cmds()
                now_mono = time.monotonic()
                if now_mono - last_manifest_prune >= MANIFEST_PRUNE_INTERVAL:
                    last_manifest_prune = now_mono
                    self.prune_manifests()
            except asyncio.CancelledError:
                raise
            except Exception as exc:  # noqa: BLE001 - 维护循环不能因为单次失败退出
                self.log.warning(f"[RapidUpload] 群组维护失败: {type(exc).__name__}: {exc}")

    def prune_manifests(self, *, now: Optional[float] = None) -> int:
        prune_fn = getattr(self.gstore, "prune_expired_manifests", None)
        if not callable(prune_fn):
            return 0
        keep = set(getattr(self.sync, "_scanning", ()))
        return prune_fn(MANIFEST_CACHE_TTL, now=now, keep=keep)

    def _spawn(self, coro: Awaitable[Any]) -> None:
        if self._closing:
            close = getattr(coro, "close", None)
            if close is not None:
                close()
            return
        task = asyncio.get_running_loop().create_task(self._guard(coro))
        self._tasks.add(task)
        task.add_done_callback(self._tasks.discard)

    async def _guard(self, coro: Awaitable[Any]) -> None:
        try:
            await coro
        except asyncio.CancelledError:
            raise
        except UserError as exc:
            self.log.info(f"[RapidUpload] 群组后台任务未完成: {exc}")
        except Exception as exc:  # noqa: BLE001
            self.log.warning(f"[RapidUpload] 群组后台任务异常: {type(exc).__name__}: {exc}")

    # ── 群记录、密钥、缓存 ──

    def _save_index(self) -> None:
        self.gstore.save_index(self.groups)

    def _require(self, gid: Any, *, active: bool = True) -> Dict[str, Any]:
        rec = self.groups.get(gid) if isinstance(gid, str) else None
        if rec is None:
            raise UserError("群不存在", 404)
        if active and rec.get("status") != "active":
            raise UserError(f"这个群当前不可用：{STATUS_TEXT.get(rec.get('status'), rec.get('status'))}", 403)
        return rec

    def _owns(self, gid: Any, relay: str) -> bool:
        rec = self.groups.get(gid) if isinstance(gid, str) else None
        return rec is not None and rec.get("status") == "active" and rec.get("relay") == relay

    def keys(self, gid: str) -> gc.GroupKeys:
        keys = self._keys.get(gid)
        if keys is None:
            keys = gc.derive_group_keys_b64u(self.groups[gid]["key_b64u"])
            self._keys[gid] = keys
        return keys

    def cache(self, gid: str) -> Dict[str, Any]:
        cache = self._caches.get(gid)
        if cache is None:
            cache = self.gstore.load_cache(gid)
            self._caches[gid] = cache
        return cache

    def _save_cache(self, gid: str) -> None:
        if gid in self._caches:
            self.gstore.save_cache(gid, self._caches[gid])

    def known_revision(self, gid: str, pid: str) -> int:
        entry = self.cache(gid)["posts"].get(pid)
        rev = entry.get("revision") if isinstance(entry, dict) else None
        return rev if rc.is_int(rev) else 0

    MAX_TOMBSTONES = 2000              # 2.7：本地删除墓碑上限（按插入顺序淘汰最早的）

    def forget_post(self, gid: str, pid: str, *, save: bool = True) -> None:
        """帖子已删除：去掉卡片与清单缓存（max_rev 保留，防止 Relay 回放旧版本）。

        2.7：写删除墓碑 deleted[pid] = 删除时已知的最高 revision，并递增单帖删除代次——删除期间仍在解密的
        load_manifest 写回前复检会发现代次变化而丢弃结果；Relay 之后回放 rev <= 墓碑的旧版本一律忽略。"""
        cache = self.cache(gid)
        removed = cache["posts"].pop(pid, None) is not None
        cache["online"].pop(pid, None)
        key = (gid, pid)
        self._deleted_gen[key] = self._deleted_gen.get(key, 0) + 1
        tomb = max(cache["max_rev"].get(pid, 0), self._deleted_rev(cache, pid))
        changed = removed
        if tomb > 0:
            deleted = cache.get("deleted")
            if not isinstance(deleted, dict):
                deleted = cache["deleted"] = {}
            if deleted.get(pid) != tomb:
                deleted.pop(pid, None)
                deleted[pid] = tomb
                for old in list(deleted)[:-self.MAX_TOMBSTONES]:
                    deleted.pop(old, None)
                changed = True
        for name in ("file_names", "card_digests"):
            store = cache.get(name)
            if isinstance(store, dict) and store.pop(pid, None) is not None:
                changed = True
        self.gstore.delete_post_file(gid, MANIFESTS, pid)
        if changed and save:
            self._save_cache(gid)

    async def client(self, gid: str) -> GroupRelayClient:
        rec = self._require(gid)
        configured = self.get_settings().get("relay_url", "")
        try:
            session = await session_for(self.sessions, rec["relay"], configured)
        except RelayAddressError as exc:
            raise UserError(str(exc)) from None
        return GroupRelayClient(session, rec["relay"], rec["member_secret"])

    def _user_error(self, gid: str, err: RelayError) -> UserError:
        status = MEMBERSHIP_ERRORS.get(err.code)
        if status:
            self._deactivate(gid, status)
        return UserError(describe_group_error(err), _http_status(err))

    async def _relay(self, gid: str, call: Awaitable[Any]) -> Any:
        try:
            return await call
        except RelayError as err:
            raise self._user_error(gid, err) from None

    def _forget_active(self, gid: Optional[str] = None) -> None:
        """P0-03：成员变动 / 踢人 / 停群 / resync / 身份覆盖时立即作废 Bot 的 active 成员缓存。"""
        bots = getattr(self, "bots", None)
        forget = getattr(bots, "forget_active", None)
        if callable(forget):
            try:
                forget(gid)
            except Exception as exc:  # noqa: BLE001 - 清缓存失败不能影响主流程
                self.log.warning(f"[RapidUpload] 清除群 {gid} 成员缓存失败: {type(exc).__name__}")

    def _deactivate(self, gid: str, status: str) -> None:
        """本机已不是该群的有效成员：落盘新状态、停止保种、释放该群的 Relay 路由。"""
        self._forget_active(gid)
        self._clear_auth_retry(gid)                    # 2.3：群已停用，取消待触发的退避重认证
        rec = self.groups.get(gid)
        if rec is None or rec.get("status") == status:
            return
        was_active = rec.get("status") == "active"
        rec["status"] = status
        self._save_index()
        self.seed.forget_group(gid)
        self.log.info(f"[RapidUpload] 群 {gid} 状态变为 {status}，已停止保种")
        for listener in list(self.deactivate_listeners):   # 2.3：通知群主 Bot 等释放该群的连接 / 轮询
            try:
                listener(gid, status)
            except Exception as exc:  # noqa: BLE001 - 监听方出错不能影响停用流程
                self.log.warning(f"[RapidUpload] 通知群停用失败: {type(exc).__name__}")
        if was_active:
            self._spawn(self._release(rec["relay"], gid))

    async def _release(self, relay: str, gid: str) -> None:
        await self.hub.group_unregister(relay, gid)
        await self.hub.reconcile()

    def set_role(self, gid: str, role: str) -> bool:
        """角色变化的唯一入口：落盘并通知 role_listeners（转让群主后旧群主立即停掉该群 Bot）。
        返回角色是否真的变了；未知角色 / 未知群直接忽略。"""
        rec = self.groups.get(gid) if isinstance(gid, str) else None
        if rec is None or role not in ("owner", "member"):
            return False
        old = rec.get("role", "member")
        if old == role:
            return False
        rec["role"] = role
        self._save_index()
        self.log.info(f"[RapidUpload] 群 {gid} 本机角色 {old} → {role}")
        for listener in list(self.role_listeners):
            try:
                listener(gid, old, role)
            except Exception as exc:  # noqa: BLE001 - 监听方出错不能影响角色落盘
                self.log.warning(f"[RapidUpload] 处理角色变化失败: {type(exc).__name__}: {exc}")
        return True

    # ── ProviderHub / RelayConnection 回调 ──

    @staticmethod
    def _authable(rec: Dict[str, Any]) -> bool:
        """可以发 group_auth 的群：active，且没有被 Relay 永久拒绝（auth_error，如 not_plugin）。"""
        return rec.get("status") == "active" and not rec.get("auth_error")

    def group_relays(self) -> Iterable[str]:
        return {rec["relay"] for rec in self.groups.values() if self._authable(rec)}

    def group_credentials(self, relay: str) -> Iterable[Tuple[str, str]]:
        return [(gid, rec["member_secret"]) for gid, rec in self.groups.items()
                if self._authable(rec) and rec.get("relay") == relay]

    def on_group_auth_ack(self, conn: Any, msg: Dict[str, Any]) -> None:
        """处理一帧 group_auth_ack（§10.2）。

        2.4：ack 可能分多帧（非尾帧带 more: true），每帧独立处理，不假设一次认证只有一帧。
        2.5：只处理本连接所属 Relay 的群。
        2.3：拒绝原因走 WS 专用映射——kicked / left / rejected / pending / dissolved / not_found 改本地状态；
        not_plugin 永久失效但不改成员状态（记 auth_error，停止对该群认证）；too_many_groups 与未知原因按临时失败，
        不改状态，等下次重连。
        """
        relay = conn.relay_url
        accepted_raw, rejected, _more = parse_ack_frame(msg, with_post=False)
        entries = [e for e in accepted_raw if self._owns(e["group_id"], relay)]
        for entry in entries:
            gid = entry["group_id"]
            self._clear_auth_retry(gid)                   # 2.3：认证成功，退避重试归零
            rec = self.groups.get(gid)
            if rec is not None and rec.pop("auth_error", None) is not None:
                self._save_index()
            # 先记 last_event_id：离线期间成了新群主时，on_role 会从这里起播，不刷历史
            last = entry.get("last_event_id")
            if rc.is_int(last):
                cache = self.cache(gid)
                info = cache.get("info") if isinstance(cache.get("info"), dict) else {}
                if self._owner_active(gid):
                    # 2.3：覆盖 last_event_id 前先用本地旧值初始化群主补拉水位，离线期间的 M3 事件不会被跳过
                    self._init_owner_watermark(gid, info.get("last_event_id"))
                if not rc.is_int(info.get("last_event_id")) or last > info["last_event_id"]:
                    info["last_event_id"] = last
                    cache["info"] = info
                    self._save_cache(gid)
            if entry.get("role") in ("owner", "member"):
                self.set_role(gid, entry["role"])
            for listener in list(self.auth_listeners):
                try:
                    listener(gid, entry)          # Bot：补播离线期间的事件
                except Exception as exc:  # noqa: BLE001 - 监听方出错不能影响认证后续流程
                    self.log.warning(f"[RapidUpload] 处理群认证回执失败: {type(exc).__name__}: {exc}")
        if entries:
            self._spawn(self._after_auth(relay, entries))
        for entry in rejected:
            gid = entry["group_id"]
            if not self._owns(gid, relay):
                continue
            reason = entry["reason"]
            status, permanent = ws_reject_reason(reason)
            text = WS_REJECT_TEXT.get(reason, "未知原因")
            if status:
                self._deactivate(gid, status)
            elif permanent:
                # not_plugin：身份本身不能在插件里认证，停止重试但保留成员记录（UI 展示 auth_error）
                rec = self.groups.get(gid)
                if rec is not None and rec.get("auth_error") != reason:
                    rec["auth_error"] = reason
                    self._save_index()
                    self.seed.forget_group(gid)
                    self._spawn(self._release(rec["relay"], gid))
                self.log.warning(f"[RapidUpload] 群 {gid} 认证被拒绝（永久）：{text}")
            else:
                # 2.3：临时拒绝（rate_limited / retry_later / too_many_groups / 未知原因）：保留凭证，绝不 _deactivate()；
                # 写本地告警（同原因 1 小时去重）并按指数退避对该群单独重发 group_auth
                code = str(reason)[:64]
                self.add_alert(gid, "auth_retry", f"Relay 暂时拒绝了群认证：{text}，插件会自动重试",
                               dedup_key=code, reason=code)
                delay = self._schedule_auth_retry(relay, gid)
                self.log.info(f"[RapidUpload] 群 {gid} 认证暂时被拒绝：{text}，{delay} 秒后重试")

    AUTH_RETRY_BASE = 5                # 2.3：临时认证拒绝的首次退避秒数
    AUTH_RETRY_MAX = 300               # 2.3：退避上限秒数

    def _schedule_auth_retry(self, relay: str, gid: str) -> int:
        """2.3：临时认证拒绝后按指数退避对该群单独重发 group_auth；已有待触发的重试先取消再按新次数排队。
        用 loop.call_later 计时（不占 _tasks），close() 时统一取消。返回本次退避秒数（关闭中返回 0、不排队）。"""
        count, handle = self._auth_retry.get(gid, (0, None))
        if handle is not None:
            handle.cancel()
        if self._closing:
            self._auth_retry.pop(gid, None)
            return 0
        delay = min(self.AUTH_RETRY_MAX, self.AUTH_RETRY_BASE * (2 ** min(count, 10)))
        handle = asyncio.get_running_loop().call_later(delay, self._fire_auth_retry, relay, gid)
        self._auth_retry[gid] = (count + 1, handle)
        return delay

    def _fire_auth_retry(self, relay: str, gid: str) -> None:
        """2.3：退避到期：群仍归属该 Relay 且可认证时重发 group_auth（连接不在时 hub 忽略，重连后会全量认证）。"""
        count, _handle = self._auth_retry.get(gid, (0, None))
        if self._closing or not self._owns(gid, relay) or not self._authable(self.groups[gid]):
            self._auth_retry.pop(gid, None)
            return
        self._auth_retry[gid] = (count, None)          # 保留次数：再次被临时拒绝时继续加大退避
        self._spawn(self.hub.group_auth(relay, [gid]))

    def _clear_auth_retry(self, gid: str) -> None:
        """2.3：认证成功 / 群停用后清除退避状态并取消待触发的重试。"""
        _count, handle = self._auth_retry.pop(gid, (0, None))
        if handle is not None:
            handle.cancel()

    async def _after_auth(self, relay: str, entries: List[Dict[str, Any]]) -> None:
        """认证成功后：注册保种；只对版本有变化的群做 HTTP 拉取（§10.2，避免多群重连集中请求触发 429）。

        - posts_ver 与本地同步水位不同（或 Relay 未给出）→ 增量同步帖子；
        - profile_version 高于本地（或本地群资料为空）→ 刷新群资料 / 角色 / 待审人数。
        """
        gids = [e["group_id"] for e in entries]
        await self.seed.register_groups(relay, gids)
        for entry in entries:
            gid = entry["group_id"]
            if not self._owns(gid, relay):
                continue
            cache = self.cache(gid)
            remote_posts = entry.get("posts_ver")
            if remote_posts is None or remote_posts != cache.get("posts_ver"):
                try:
                    await self.sync_posts(gid)
                except UserError as exc:
                    self.log.info(f"[RapidUpload] 同步群 {gid} 的资源失败: {exc}")
            remote_profile = entry.get("profile_version")
            local_profile = cache.get("profile_version")
            if (cache.get("profile") is None or remote_profile is None
                    or not rc.is_int(local_profile) or remote_profile > local_profile):
                try:
                    await self.manage.refresh(gid)
                except UserError as exc:
                    self.log.info(f"[RapidUpload] 刷新群 {gid} 的资料失败: {exc}")
            # 2.3：群主本机 last_event_id 领先本地 owner_event_id 水位 → 独立补拉遗漏的 provider_misbehaving（不依赖 Bot）
            remote_last = entry.get("last_event_id")
            owner_mark = self.cache(gid).get("owner_event_id")
            if (self._owner_active(gid) and rc.is_int(remote_last)
                    and (not rc.is_int(owner_mark) or remote_last > owner_mark)):
                try:
                    await self.catch_up_owner_events(gid)
                except UserError as exc:
                    self.log.info(f"[RapidUpload] 补拉群 {gid} 的事件失败: {exc}")
            # 2.13：重连认证后补查该群持久化待追版本（即使 posts_ver 未变也能恢复中断的追更）
            self._spawn(self.sync.recover_pending_follows(gid))

    def on_group_register_ack(self, conn: Any, msg: Dict[str, Any]) -> None:
        # 2.5：只处理本连接所属 Relay 的群；条目已由连接按待确认集合过滤并附上发送时 revision，
        # 保种模块再核对本地 revision 一致才删除映射 / 触发校对
        relay = conn.relay_url
        raw = msg.get("rejected") if isinstance(msg.get("rejected"), list) else []
        rejected = [e for e in raw if isinstance(e, dict) and isinstance(e.get("group_id"), str)
                    and self._owns(e["group_id"], relay)]
        for gid, pid in self.seed.on_register_ack(dict(msg, rejected=rejected)):
            self._spawn(self.seed.revalidate(gid, pid))

    def on_group_resync(self, conn: Any, gid: str) -> None:
        """2.3：Relay 因发送队列满丢了事件（§10.2）：补帖子（since_ver）、群资料 / 角色 / 待审人数，
        并通知认证监听方按 after_id 补拉事件流（群主 Bot 的 catch_up 挂在 auth_listeners 上）。"""
        if not self._owns(gid, conn.relay_url):
            return
        self._forget_active(gid)                      # P0-03：丢过事件 = 可能漏了撤权，立即作废 active 缓存
        self._spawn(self.sync_posts(gid))
        self._schedule_refresh(gid)
        self._spawn(self.catch_up_owner_events(gid))  # 2.3：群主本机独立补拉遗漏的 M3 告警（不依赖 Bot）
        for listener in list(self.auth_listeners):
            try:
                listener(gid, {"group_id": gid, "resync": True})
            except Exception as exc:  # noqa: BLE001 - 监听方出错不能影响连接
                self.log.warning(f"[RapidUpload] 处理群 resync 失败: {type(exc).__name__}")

    def add_alert(self, gid: str, kind: str, message: str, *, dedup_key: str = "",
                  dedup_window: int = 3600, **fields: Any) -> bool:
        """写入群本地告警栏（cache.alerts，GET /groups/{gid}/alerts 返回）。同 kind + dedup_key 在窗口内只记一次。"""
        if gid not in self.groups:
            return False
        cache = self.cache(gid)
        alerts = cache.get("alerts") if isinstance(cache.get("alerts"), list) else []
        now = int(self.clock())
        if dedup_key and any(isinstance(a, dict) and a.get("type") == kind and a.get("key") == dedup_key
                             and rc.is_int(a.get("at")) and now - a["at"] < dedup_window for a in alerts):
            return False
        entry = {"type": kind, "message": message, "at": now, **fields}
        if dedup_key:
            entry["key"] = dedup_key
        alerts.append(entry)
        del alerts[:-MAX_ALERTS]
        cache["alerts"] = alerts
        self._save_cache(gid)
        return True

    def _alert_misbehaving(self, gid: str, event: Dict[str, Any]) -> None:
        """2.3：群主专属 provider_misbehaving（§9.6，ref_id = 被举报 member_id）写入本地告警栏，
        未启用 Bot 也能在 UI 看到。只记成员 ID；同一成员 1 小时内只记一次。"""
        rec = self.groups.get(gid)
        if rec is None or rec.get("role") != "owner":
            return
        ref = event.get("ref_id")
        if not isinstance(ref, str) or not gc.is_ident(ref):
            return
        if self.add_alert(gid, "provider_misbehaving",
                          f"成员 {ref} 的保种数据被多名成员举报校验失败，请留意",
                          dedup_key=ref, member_id=ref):
            self.log.warning(f"[RapidUpload] 群 {gid} 成员 {ref} 被多名成员举报保种校验失败")

    OWNER_EVENT_PAGES = 20             # 2.3：群主本地补拉事件单轮最多页数（每页 100 条）

    def _owner_active(self, gid: str) -> bool:
        rec = self.groups.get(gid)
        return rec is not None and rec.get("status") == "active" and rec.get("role") == "owner"

    def _init_owner_watermark(self, gid: str, value: Any) -> None:
        """2.3：首次需要 owner_event_id 时从给定的本地 last_event_id 起算（不回放历史，避免旧事件被当成新告警）。"""
        cache = self.cache(gid)
        if not rc.is_int(cache.get("owner_event_id")) and rc.is_int(value) and value >= 0:
            cache["owner_event_id"] = value
            self._save_cache(gid)

    OWNER_CATCH_RERUNS = 3             # 2.3 ⑨：补拉期间又收到补拉请求时，结束后最多追加的复检轮数（防死循环）

    async def catch_up_owner_events(self, gid: str) -> int:
        """2.3：群主本机独立补拉离线 / resync 期间遗漏的事件（不依赖 Bot 是否启用）。

        按持久化在 cache 的 owner_event_id 水位分页拉取 GET /events?after_id=…，把 provider_misbehaving
        全部喂给 _alert_misbehaving()（复用 1 小时去重）。水位只在整页处理完后推进并落盘；身份代次变化或
        本机不再是群主时立即停止。返回本轮处理的 provider_misbehaving 事件数。

        2.3 ⑨：补拉进行中再次收到 group_resync 等补拉请求时登记 _event_catch_dirty 后返回；当前补拉结束时
        若发现待复检标记，立即从最新持久化水位再补拉一轮（最多 OWNER_CATCH_RERUNS 轮），
        不丢最后一页快照之后新产生的 M3 告警。"""
        if not self._owner_active(gid):
            return 0
        catching = getattr(self, "_owner_catching", None)
        if catching is None:
            catching = self._owner_catching = set()
        dirty: Set[str] = getattr(self, "_event_catch_dirty", None)
        if dirty is None:
            dirty = self._event_catch_dirty = set()
        if gid in catching:
            dirty.add(gid)                             # 已有补拉在跑：登记待复检，由它结束后再补一轮
            return 0
        catching.add(gid)
        epoch = self.identity_epoch(gid)
        alerted = 0
        try:
            for _ in range(self.OWNER_CATCH_RERUNS + 1):
                dirty.discard(gid)                     # 本轮开始后到达的请求会重新登记
                alerted += await self._catch_up_owner_round(gid, epoch)
                if gid not in dirty:
                    break
                if self.identity_epoch(gid) != epoch or not self._owner_active(gid):
                    break                              # 身份已变 / 不再是群主：不再复检
            else:
                if gid in dirty:
                    self.log.info(f"[RapidUpload] 群 {gid} 事件补拉复检达到上限，剩余请求留待下次认证 / resync")
        finally:
            catching.discard(gid)
            dirty.discard(gid)
        return alerted

    async def _catch_up_owner_round(self, gid: str, epoch: Any) -> int:
        """2.3：从当前持久化 owner_event_id 水位补拉一轮（最多 OWNER_EVENT_PAGES 页），返回处理的告警数。"""
        alerted = 0
        cache = self.cache(gid)
        after = cache.get("owner_event_id")
        if not rc.is_int(after) or after < 0:
            info = cache.get("info") if isinstance(cache.get("info"), dict) else {}
            self._init_owner_watermark(gid, info.get("last_event_id") if rc.is_int(info.get("last_event_id")) else 0)
            return 0
        client = await self.client(gid)
        for _ in range(self.OWNER_EVENT_PAGES):
            data = await self._relay(gid, client.list_events(gid, after, 100))
            if self.identity_epoch(gid) != epoch or not self._owner_active(gid):
                break                                  # 身份已变 / 不再是群主：不写新身份的告警与水位
            top = after
            for ev in data.get("events") or []:
                eid = ev.get("event_id") if isinstance(ev, dict) else None
                if not rc.is_int(eid) or eid <= after:
                    continue
                if ev.get("event_type") == "provider_misbehaving":
                    self._alert_misbehaving(gid, ev)
                    alerted += 1
                top = max(top, eid)
            if top <= after:
                break                                  # 没有进展：防止恶意 Relay 让我们原地翻页
            after = top
            cache = self.cache(gid)
            cache["owner_event_id"] = after
            self._save_cache(gid)
            if data.get("has_more") is not True:
                break
        return alerted

    def on_group_revoked(self, conn: Any, gid: str, reason: str) -> None:
        if not self._owns(gid, conn.relay_url):
            return
        status = MEMBERSHIP_ERRORS.get(reason) or (reason if reason in STATUS_TEXT and reason != "active" else None)
        if status:
            self._deactivate(gid, status)
        else:
            self.log.warning(f"[RapidUpload] 群 {gid} 的认证被 Relay 撤销：{reason or '未知原因'}")

    def on_group_event(self, conn: Any, msg: Dict[str, Any]) -> None:
        gid = msg.get("group_id")
        if not self._owns(gid, conn.relay_url):
            return
        event = msg.get("event") if isinstance(msg.get("event"), dict) else msg
        kind = str(event.get("event_type") or event.get("type") or event.get("kind") or "")
        if kind.startswith("post_") or kind == "posts_bulk_deleted":   # 2.3：批量删帖（踢人 / 退群 / 淘汰）也要补帖子
            self._spawn(self.sync_posts(gid))
        if kind in REFRESH_EVENTS:
            self._forget_active(gid)                  # P0-03：踢人 / 退群 / 拒绝 / 转让后立即作废 active 缓存
            self._schedule_refresh(gid)
        if kind == "provider_misbehaving":
            self._alert_misbehaving(gid, event)
        for listener in list(self.event_listeners):
            try:
                listener(gid, event)
            except Exception as exc:  # noqa: BLE001 - 监听方出错不能影响连接
                self.log.warning(f"[RapidUpload] 处理群事件失败: {type(exc).__name__}: {exc}")

    def _schedule_refresh(self, gid: str) -> None:
        """成员 / 资料 / 群主类事件：REFRESH_DELAY 秒内合并成一次 manage.refresh（待审人数、公告、角色）。"""
        if self._closing or gid in self._refreshing:
            return
        self._refreshing.add(gid)
        self._spawn(self._delayed_refresh(gid))

    async def _delayed_refresh(self, gid: str) -> None:
        try:
            await asyncio.sleep(REFRESH_DELAY)
        finally:
            self._refreshing.discard(gid)      # 先清标记：刷新期间到达的新事件会再排一次，不会漏
        rec = self.groups.get(gid)
        if rec is None or rec.get("status") not in ("active", "pending"):
            return
        await self.manage.refresh(gid)          # UserError / 异常由 _guard 记日志

    async def on_group_challenge(self, conn: Any, msg: Dict[str, Any]) -> Dict[str, Any]:
        # 只应答「该群所在 Relay」转来的请求：别的 Relay 不能借本机的映射探测文件
        if not self._owns(msg.get("group_id"), conn.relay_url):
            return {"ok": False, "code": "not_found", "message": "item not found"}
        return await self.seed.answer(msg)

    # ── 帖子同步与清单 ──

    async def sync_posts(self, gid: str) -> List[str]:
        """按 §9.5 同步帖子卡片，返回新出现或 revision 变化的帖子。

        - 增量：since_ver = 本地水位，按 next_since_ver 翻页；
        - 全量快照（since_ver=0 / reset / 带 cursor）：丢弃本地列表 → 跟随 next_cursor 直到 has_more=false →
          记下最后一页的 next_since_ver（= snapshot_ver）；旧 Relay 不给 next_cursor 时退回 next_since_ver 翻页；
        - 2.2：连续两页 reset、游标 / 水位没有前进、或翻页数超限时中止并抛 UserError：不推进水位（快照中途
          失败则水位归零，下次重新全量），缓存写 sync_incomplete 供 UI 展示，绝不把未完成的同步当成功。
        """
        self._require(gid)
        async with self._sync_locks.setdefault(gid, asyncio.Lock()):
            client = await self.client(gid)
            cache = self.cache(gid)
            since = cache["posts_ver"] if rc.is_int(cache.get("posts_ver")) else 0
            # 2.2：上一轮全量快照因单轮翻页预算中止时持久化了 snapshot_cursor：从断点继续翻页，不从第 1 页重头拉
            saved_cursor = cache.get("snapshot_cursor")
            cursor: Optional[str] = (saved_cursor if since == 0 and isinstance(saved_cursor, str) and saved_cursor
                                     else None)
            # 2.2 ⑧：续传时先取出前序轮次累计的变更集合（_clear_snapshot 会一并清掉）
            carried = self._snapshot_changed(cache) if cursor else []
            if cursor is None:
                self._clear_snapshot(cache)
            snap_ver = cache.get("snapshot_ver") if cursor and rc.is_int(cache.get("snapshot_ver")) else None
            snapshot = since == 0
            last_reset = False
            changed: List[str] = list(carried)              # 跨轮累计：不漏前序页面里的自动追更
            done = False
            for _ in range(MAX_SYNC_PAGES):
                extra = {"cursor": cursor} if cursor else {}
                data = await self._relay(gid, client.list_posts(gid, since, SYNC_PAGE_LIMIT, **extra))
                reset = data.get("reset") is True
                if reset:
                    if last_reset:
                        raise self._sync_incomplete(gid, cache, "Relay 连续两页要求重置", snapshot=True)
                    cache["posts"].clear()
                    self._clear_snapshot(cache)            # 2.2：重开新快照，旧断点与累计变更作废
                    cursor, snapshot, snap_ver = None, True, None
                    changed = []                           # 2.2 ⑧：reset 后重新累计
                last_reset = reset
                if snapshot:
                    # 2.2 ⑧：快照版本优先用 Relay 单独返回的固定 snapshot_ver，缺失时回退 posts_ver
                    ver = data.get("snapshot_ver")
                    ver = ver if rc.is_int(ver) else data.get("posts_ver")
                    if rc.is_int(ver):
                        snap_ver = ver
                for post in data.get("posts") or []:
                    pid = self._apply_post(gid, cache, post) if isinstance(post, dict) else None
                    if pid:
                        changed.append(pid)
                for pid in data.get("deleted_post_ids") or []:
                    if isinstance(pid, str) and gc.is_ident(pid):
                        self.forget_post(gid, pid, save=False)
                        if self.seed.get(gid, pid) is not None:
                            self.seed.remove(gid, pid)
                online = data.get("online")
                if isinstance(online, dict):
                    cache["online"] = {k: v for k, v in online.items()
                                       if gc.is_ident(k) and rc.is_int(v) and v > 0}
                nxt = data.get("next_since_ver")
                nxt = nxt if rc.is_int(nxt) else data.get("posts_ver")
                if not rc.is_int(nxt):
                    raise self._sync_incomplete(gid, cache, "Relay 没有给出同步水位", snapshot=snapshot)
                if data.get("has_more") is not True:
                    since, done = nxt, True
                    break
                next_cursor = data.get("next_cursor")
                if isinstance(next_cursor, str) and next_cursor:
                    if next_cursor == cursor:
                        raise self._sync_incomplete(gid, cache, "快照游标没有前进", snapshot=True)
                    cursor, snapshot = next_cursor, True
                elif data.get("full") is True and since == 0 and not reset and cursor is None and nxt <= since:
                    raise self._sync_incomplete(gid, cache, "快照分页缺少游标", snapshot=True)
                else:
                    if cursor is not None or (nxt <= since and not reset):
                        raise self._sync_incomplete(gid, cache, "同步水位没有前进", snapshot=snapshot)
                    since = nxt
            if not done:
                if snapshot and cursor:
                    # 2.2：合法大群单轮翻页预算用完但快照未结束：持久化断点，下一轮从 snapshot_cursor 继续，
                    # 水位保持 0（本地列表尚不完整），绝不把进度归零重头拉
                    cache["posts_ver"] = 0
                    cache["snapshot_cursor"] = cursor
                    if rc.is_int(snap_ver):
                        cache["snapshot_ver"] = snap_ver
                    else:
                        cache.pop("snapshot_ver", None)
                    # 2.2 ⑧：持久化跨轮累计变更（去重保序），下一轮续传合并；完成前中途重启也不丢
                    pending = self._dedup(changed)
                    if pending:
                        cache["snapshot_changed"] = pending
                    else:
                        cache.pop("snapshot_changed", None)
                    cache["sync_incomplete"] = {"reason": "翻页次数超过单轮上限，下次从断点继续",
                                                "at": int(self.clock()), "resumable": True}
                    self._save_cache(gid)
                    self._mark_snapshot_pending(gid, pending)   # 已开自动追更的帖子同步登记 pending_revision
                    self.log.info(f"[RapidUpload] 群 {gid} 全量快照本轮已拉取 {MAX_SYNC_PAGES} 页，下次从断点继续")
                    raise UserError("资源列表较大，本轮同步未完成，下次将从断点继续", 502)
                raise self._sync_incomplete(gid, cache, "翻页次数超过上限", snapshot=snapshot)
            cache["posts_ver"] = since
            self._clear_snapshot(cache)                     # 2.2：最终页 has_more=false 才清断点 / 累计变更并提交水位
            cache.pop("sync_incomplete", None)
            self._save_cache(gid)
            changed = self._dedup(changed)
            if changed:
                # 2.2 ⑧：对完整的跨轮累计变更集合触发单资源自动追更
                self._spawn(self.sync.on_posts_changed(gid, changed))
            return changed

    @staticmethod
    def _dedup(pids: List[str]) -> List[str]:
        """去重并保留首次出现顺序。"""
        seen: Set[str] = set()
        out: List[str] = []
        for pid in pids:
            if isinstance(pid, str) and pid not in seen:
                seen.add(pid)
                out.append(pid)
        return out

    @staticmethod
    def _snapshot_changed(cache: Dict[str, Any]) -> List[str]:
        """2.2 ⑧：读取上一轮未完成快照持久化的累计变更集合（只保留合法帖子 ID）。"""
        raw = cache.get("snapshot_changed")
        if not isinstance(raw, list):
            return []
        return [pid for pid in raw if isinstance(pid, str) and gc.is_ident(pid)]

    def _mark_snapshot_pending(self, gid: str, pids: List[str]) -> None:
        """2.2 ⑧：快照断点保存时，为已开启自动追更且有新 revision 的帖子登记 pending_revision，
        确保快照完成前进程重启，recover_pending_follows() 也能发现并补追。"""
        if not pids:
            return
        try:
            saved = self.ledger.live_saved()
            receiver = getattr(self, "receiver", None)
            for pid in pids:
                entry = saved.get(f"{gid}:{pid}")
                if not isinstance(entry, dict) or not entry.get("auto_follow"):
                    continue
                rev = self.known_revision(gid, pid)
                cancelled_rev = self.sync._cancelled_follow_rev(entry, receiver)
                if rc.is_int(rev) and rev > 0 and rev > cancelled_rev:
                    self.sync._mark_pending(gid, pid, rev)
        except Exception as exc:  # noqa: BLE001 - 登记失败不能影响断点保存
            self.log.warning(f"[RapidUpload] 群 {gid} 登记快照待追版本失败: {type(exc).__name__}")

    @staticmethod
    def _clear_snapshot(cache: Dict[str, Any]) -> None:
        """2.2：丢弃未完成全量快照的断点（snapshot_cursor / snapshot_ver / snapshot_changed）。"""
        cache.pop("snapshot_cursor", None)
        cache.pop("snapshot_ver", None)
        cache.pop("snapshot_changed", None)

    def _sync_incomplete(self, gid: str, cache: Dict[str, Any], reason: str, *, snapshot: bool) -> UserError:
        """同步中止：快照进行中则水位归零（本地列表不完整，下次必须重新全量）；记录原因并落盘。
        2.2：异常中止（游标不前进 / 连续 reset 等）同时丢弃断点，下次重开新快照。"""
        if snapshot:
            cache["posts_ver"] = 0
            self._clear_snapshot(cache)
        cache["sync_incomplete"] = {"reason": reason, "at": int(self.clock())}
        self._save_cache(gid)
        self.log.warning(f"[RapidUpload] 群 {gid} 资源同步未完成：{reason}")
        return UserError(f"资源列表同步未完成：{reason}，请稍后重试", 502)

    # ── 2.7：版本单调 / 删除墓碑 / 身份代次 / 同版本密文摘要 ──

    NAME_INDEX_MAX = rc.MAX_ITEMS      # 2.19：每帖文件名索引最多条目（仍受 NAME_INDEX_CHARS 限制）
    NAME_INDEX_CHARS = 256 * 1024      # 2.19：每帖文件名索引总字符上限

    @staticmethod
    def _sha256(value: Any) -> str:
        return hashlib.sha256(value.encode("utf-8")).hexdigest() if isinstance(value, str) and value else ""

    def identity_epoch(self, gid: str) -> int:
        """群身份代次（2.6）：覆盖导入换了成员 / 密钥 / Relay 时递增，旧身份发起的异步结果一律作废。"""
        rec = self.groups.get(gid) if isinstance(gid, str) else None
        epoch = rec.get("identity_epoch") if isinstance(rec, dict) else None
        return epoch if rc.is_int(epoch) and epoch > 0 else 0

    @staticmethod
    def _fallback_identity_id(rec: Dict[str, Any]) -> str:
        """2.6 ⑪：旧索引缺 identity_id 时按 (member_id, 群密钥指纹) 计算确定性指纹兜底（不含密钥本身）。"""
        mid = rec.get("member_id")
        key = rec.get("key_b64u")
        if not isinstance(mid, str) or not mid:
            return ""
        fp = hashlib.sha256(key.encode("utf-8")).hexdigest() if isinstance(key, str) else ""
        return "fp:" + hashlib.sha256(f"{mid}:{fp}".encode("utf-8")).hexdigest()[:32]

    def identity_id(self, gid: str) -> str:
        """2.6 ⑪：本地群身份的不可复用标识。建群 / 加群 / 覆盖导入换身份时随机新生成；
        退群 + forget 后重新加入同一个群也会得到新的 identity_id，旧任务无法借代次复用通过校验。"""
        rec = self.groups.get(gid) if isinstance(gid, str) else None
        if not isinstance(rec, dict):
            return ""
        ident = rec.get("identity_id")
        if isinstance(ident, str) and ident:
            return ident
        return self._fallback_identity_id(rec)

    def identity_snapshot(self, gid: str) -> Dict[str, Any]:
        """2.6 ⑪：当前群身份的完整快照；异步步骤返回后用 matches_identity() 复核（不只比 identity_epoch），
        退群 + forget + 重加同群（epoch 回到 0 但 identity_id 已变）也能识别。"""
        rec = self.groups.get(gid) if isinstance(gid, str) else None
        mid = rec.get("member_id") if isinstance(rec, dict) else None
        return {"group_id": gid, "identity_epoch": self.identity_epoch(gid),
                "identity_id": self.identity_id(gid) or None,
                "member_id": mid if isinstance(mid, str) and mid else None}

    def _post_lock(self, gid: str, pid: str) -> asyncio.Lock:
        return self._post_locks.setdefault((gid, pid), asyncio.Lock())

    @staticmethod
    def _deleted_rev(cache: Dict[str, Any], pid: str) -> int:
        deleted = cache.get("deleted")
        rev = deleted.get(pid) if isinstance(deleted, dict) else None
        return rev if rc.is_int(rev) and rev > 0 else 0

    @staticmethod
    def _digests(cache: Dict[str, Any]) -> Dict[str, Any]:
        store = cache.get("card_digests")
        if not isinstance(store, dict):
            store = cache["card_digests"] = {}
        return store

    def _digest_ok(self, gid: str, cache: Dict[str, Any], pid: str, rev: int, **digests: str) -> bool:
        """同一 revision 已验证过的密文摘要必须一致；冲突时拒绝覆盖并告警（与 Relay Web 端 group_state.mjs 一致）。"""
        rec = self._digests(cache).get(pid)
        if not isinstance(rec, dict) or rec.get("revision") != rev:
            return True
        for kind, digest in digests.items():
            known = rec.get(kind)
            if digest and isinstance(known, str) and known and known != digest:
                self.log.warning(f"[RapidUpload] 群 {gid} 资源 {pid} r{rev} 的 {kind} 密文与已验证版本不一致，已拒绝覆盖")
                self.add_alert(gid, "digest_conflict",
                               f"资源 {pid} 的第 {rev} 版出现了内容不同的两份密文，已拒绝覆盖（Relay 可能异常）",
                               dedup_key=f"{pid}:{rev}", post_id=pid)
                return False
        return True

    def _record_digests(self, cache: Dict[str, Any], pid: str, rev: int, **digests: str) -> None:
        store = self._digests(cache)
        rec = store.get(pid)
        if not isinstance(rec, dict) or rec.get("revision") != rev:
            rec = {"revision": rev}
        rec.update({k: v for k, v in digests.items() if v})
        store[pid] = rec

    def _index_names(self, cache: Dict[str, Any], pid: str, rev: int, manifest: Dict[str, Any]) -> None:
        """2.19：已解密清单的文件路径精简索引（限条数 / 总字符），供本地文件名搜索；不含 sha1 / pickcode。"""
        names: List[str] = []
        total = 0
        for item in manifest.get("items") or []:
            path = item.get("path") if isinstance(item, dict) else None
            if not isinstance(path, str) or not path:
                continue
            if len(names) >= self.NAME_INDEX_MAX or total + len(path) > self.NAME_INDEX_CHARS:
                break
            names.append(path)
            total += len(path)
        index = cache.get("file_names")
        if not isinstance(index, dict):
            index = cache["file_names"] = {}
        index[pid] = {"revision": rev, "names": names}

    def _check_fresh(self, gid: str, pid: str, rev: int, snap: Dict[str, Any], gen: int) -> Dict[str, Any]:
        """异步步骤之后、写回缓存之前的复检（2.7）：身份未变、帖子未删除、版本不回滚。返回当前缓存。
        2.6 ⑪：用完整身份快照 matches_identity(snap) 复核（不只比 identity_epoch）。"""
        if gid not in self.groups or not self.matches_identity(snap):
            raise UserError("群身份已变化，已丢弃按旧身份读取的资源详情，请重试", 409)
        cache = self.cache(gid)
        tomb = self._deleted_rev(cache, pid)
        if self._deleted_gen.get((gid, pid), 0) != gen or (tomb and rev <= tomb):
            raise UserError("这个资源已被撤回或删除", 404)
        if rev < cache["max_rev"].get(pid, 0):
            raise UserError("Relay 返回了这个资源的旧版本，已拒绝（本地保留较新的版本）", 502)
        return cache

    def _apply_post(self, gid: str, cache: Dict[str, Any], post: Dict[str, Any]) -> Optional[str]:
        pid, author, rev = post.get("post_id"), post.get("author_member_id"), post.get("revision")
        if not gc.is_ident(pid) or not gc.is_ident(author) or not rc.is_int(rev) or rev < 1:
            return None
        if rev < cache["max_rev"].get(pid, 0):
            self.log.warning(f"[RapidUpload] Relay 返回了帖子 {pid} 的旧版本 r{rev}，已忽略")
            return None
        tomb = self._deleted_rev(cache, pid)
        if tomb and rev <= tomb:
            self.log.warning(f"[RapidUpload] 帖子 {pid} 已删除，忽略 Relay 回放的 r{rev}")
            return None
        card_digest = self._sha256(post.get("encrypted_card"))
        if not self._digest_ok(gid, cache, pid, rev, card=card_digest):
            return None
        old = cache["posts"].get(pid)
        old = old if isinstance(old, dict) else None
        if old and old.get("revision") == rev and old.get("author_member_id") == author \
                and isinstance(old.get("card"), dict):
            card = old["card"]
        else:
            enc_key, _ = self.keys(gid).post_keys(gid, pid)
            try:
                card = gc.validate_card(gc.open_sealed(
                    "card", enc_key, gc.aad_card(gid, pid, author, rev), post.get("encrypted_card")))
            except gc.GroupCryptoError as exc:
                self.log.warning(f"[RapidUpload] 帖子 {pid} 的卡片无法读取，已跳过: {exc}")
                return None
        self._record_digests(cache, pid, rev, card=card_digest)
        cache["max_rev"][pid] = rev
        cache["posts"][pid] = {
            "post_id": pid, "author_member_id": author, "revision": rev, "card": card,
            **{k: post.get(k) for k in ("seq", "change_ver", "manifest_size", "invalid_reports", "my_report",
                                        "created_at", "updated_at")},
        }
        if old is not None and old.get("revision") == rev:
            return None
        if old is not None and self.seed.get(gid, pid) is not None:
            self._spawn(self.seed.revalidate(gid, pid))
        return pid

    async def load_manifest(self, gid: str, pid: str) -> Tuple[Dict[str, Any], Dict[str, Any]]:
        """拉取并解密帖子当前清单，返回 (帖子信息, 清单)。帖子已删除时抛 404。

        2.7：异步解密完成后在单帖锁内复检身份代次 / 删除墓碑 / max_rev，任何一项不满足都拒绝写回缓存；
        同一 revision 的卡片 / 清单密文 SHA-256 摘要必须与已验证的一致；只有摘要一致才复用本地清单缓存。"""
        self._require(gid)
        if not gc.is_ident(pid):
            raise UserError("资源 ID 不合法")
        snap, gen = self.identity_snapshot(gid), self._deleted_gen.get((gid, pid), 0)   # 2.6 ⑪：完整身份快照
        client = await self.client(gid)
        try:
            post = await client.get_post(gid, pid)
        except RelayError as err:
            if not self.matches_identity(snap):     # 2.6 ⑪：身份已变化，绝不进入 forget_post / 停群副作用
                raise UserError("群身份已变化，已丢弃按旧身份读取的资源详情，请重试", 409) from None
            if err.code == "post_not_found":
                self.forget_post(gid, pid)
            raise self._user_error(gid, err) from None
        author, rev = post.get("author_member_id"), post.get("revision")
        if not gc.is_ident(author) or not rc.is_int(rev) or rev < 1:
            raise UserError("Relay 返回的资源格式不对", 502)
        enc_card, enc_manifest = post.get("encrypted_card"), post.get("encrypted_manifest")
        digests = {"card": self._sha256(enc_card), "manifest": self._sha256(enc_manifest)}
        cache = self._check_fresh(gid, pid, rev, snap, gen)
        if not self._digest_ok(gid, cache, pid, rev, **digests):
            raise UserError("Relay 返回的资源内容与已验证的同版本不一致，已拒绝", 502)
        cached = self.gstore.load_post_file(gid, MANIFESTS, pid)
        entry = cache["posts"].get(pid)
        known = self._digests(cache).get(pid)
        reuse = bool(cached and cached.get("revision") == rev and cached.get("author_member_id") == author
                     and isinstance(cached.get("manifest"), dict) and isinstance(entry, dict)
                     and entry.get("revision") == rev and isinstance(entry.get("card"), dict)
                     and isinstance(known, dict) and known.get("revision") == rev
                     and digests["manifest"] and known.get("manifest") == digests["manifest"])
        if reuse:
            card, manifest = entry["card"], cached["manifest"]
        else:
            enc_key, _ = self.keys(gid).post_keys(gid, pid)
            try:
                card, manifest = await asyncio.to_thread(
                    _open_post, enc_key, gid, pid, author, rev, enc_card, enc_manifest)
            except gc.GroupCryptoError as exc:
                raise UserError(f"无法读取资源清单：{exc}", 502) from None
        async with self._post_lock(gid, pid):
            cache = self._check_fresh(gid, pid, rev, snap, gen)
            if not self._digest_ok(gid, cache, pid, rev, **digests):
                raise UserError("Relay 返回的资源内容与已验证的同版本不一致，已拒绝", 502)
            cache_dirty = False
            if not reuse:
                self.gstore.save_post_file(gid, MANIFESTS, pid,
                                           {"revision": rev, "author_member_id": author, "manifest": manifest})
                cache_dirty = True
            else:
                touch_fn = getattr(self.gstore, "touch_post_file", None)
                if callable(touch_fn):
                    touch_fn(gid, MANIFESTS, pid)
            self._record_digests(cache, pid, rev, **digests)
            fnames = cache.get("file_names")
            has_names = isinstance(fnames, dict) and isinstance(fnames.get(pid), dict) and fnames[pid].get("revision") == rev
            if not reuse or not has_names:
                self._index_names(cache, pid, rev, manifest)
                cache_dirty = True
            if rev > cache["max_rev"].get(pid, 0):
                cache["max_rev"][pid] = rev
                cache_dirty = True
            entry = cache["posts"].get(pid)
            prev = entry if isinstance(entry, dict) else {}
            new_entry = {**prev, "post_id": pid, "author_member_id": author, "revision": rev, "card": card,
                         **{k: post[k] for k in ("seq", "change_ver", "manifest_size", "invalid_reports",
                                                 "my_report", "created_at", "updated_at") if k in post}}
            if new_entry != prev:
                cache["posts"][pid] = new_entry
                cache_dirty = True
            seeders = post.get("online_seeders")
            if rc.is_int(seeders):
                if seeders > 0:
                    if cache["online"].get(pid) != seeders:
                        cache["online"][pid] = seeders
                        cache_dirty = True
                elif pid in cache["online"]:
                    cache["online"].pop(pid, None)
                    cache_dirty = True
            if cache_dirty:
                self._save_cache(gid)
        info = {"post_id": pid, "revision": rev, "author_member_id": author, "seq": post.get("seq"),
                "card": card, "online_seeders": seeders if rc.is_int(seeders) else 0}
        return info, manifest

    # ── 接收方：群 challenge（§9.6） ──

    async def challenge(self, gid: str, pid: str, item_id: str, start: int, end: int,
                        avoid: Optional[List[str]] = None) -> Tuple[str, str]:
        """返回 (sha1, provider_ref)。RelayError 原样抛出，由接收引擎按错误码决定重试 / 失败。"""
        snap = self.identity_snapshot(gid)          # 2.6 ⑪：旧身份请求的成员错误不得停用新身份
        client = await self.client(gid)
        _, mac_key = self.keys(gid).post_keys(gid, pid)
        ts = int(self.clock())
        mac = gc.group_challenge_mac(mac_key, gid, pid, item_id, start, end, ts)
        try:
            return await client.challenge(gid, pid, item_id, start, end, ts, mac, avoid)
        except RelayError as err:
            status = MEMBERSHIP_ERRORS.get(err.code)
            if status and self.matches_identity(snap):
                self._deactivate(gid, status)
            raise

    async def challenge_feedback(self, gid: str, pid: str, provider_ref: str) -> None:
        """举报坏保种者。Relay 始终回 204；网络等失败只记日志，不影响换下一个保种者。"""
        try:
            client = await self.client(gid)
            await client.challenge_feedback(gid, pid, provider_ref)
        except asyncio.CancelledError:
            raise
        except Exception as exc:  # noqa: BLE001
            self.log.info(f"[RapidUpload] 提交保种者反馈失败: {type(exc).__name__}")

    # ── 接收侧：已存台账与自动保种（设计 §4.1 group_saved.json、§4.2 第 4 条） ──

    def matches_identity(self, source: Dict[str, Any]) -> bool:
        """2.6 ①：校验任务来源是否仍属于该群的当前身份代次（覆盖导入换身份后旧任务不得继续或回写）。"""
        if not isinstance(source, dict):
            return False
        if source.get("identity_invalidated"):      # 2.6 ⑪：退群 forget / 换身份时已持久化标记失效
            return False
        gid = source.get("group_id")
        if not isinstance(gid, str) or gid not in self.groups:
            return False
        epoch = source.get("identity_epoch")
        if epoch is None:
            if self.identity_epoch(gid) != 0:       # 兼容旧版未写字段的任务：身份未更换（epoch=0）时才允许
                return False
        elif not (rc.is_int(epoch) and epoch == self.identity_epoch(gid)):
            return False
        # 2.6 ⑪：不可复用的本地身份标识。退群 + forget 后重新加入同群时代次会回到 0，
        # 但 identity_id 是新生成的，旧任务据此被拒绝
        ident = source.get("identity_id")
        if ident is not None:
            return isinstance(ident, str) and bool(ident) and ident == self.identity_id(gid)
        mid = source.get("member_id")
        if isinstance(mid, str) and mid:            # 兼容未写 identity_id 的旧任务：至少成员身份一致
            return mid == self.groups[gid].get("member_id")
        # 2.6 ⑪：identity_id 与 member_id 都缺失 / 为空 —— 没有任何有效身份依据，绝不仅凭相同 epoch 放行
        return False

    def record_saved(self, task: Dict[str, Any], items: List[Dict[str, Any]]) -> bool:
        """群来源接收任务结束（含中断）的唯一入口：先写已存台账 / 保种映射，成功后再通知 task_listeners
        （自动追更补追、个人「追更完成」通知等）。
        P0-1：群索引尚未加载完成前绝不将未加载的群误判为身份失效而返回 True，而是返回 False 保留 pending。
        P0-R3 / P1-2：若 _record_saved（含取消追更版本落盘）写盘失败则绝不触发 task_listeners，
        并返回 False 保留 group_commit_pending 供后续自动重放并持续阻断同帖自动追更。
        2.6 ①：身份代次不匹配（覆盖导入换了身份）的旧任务既不写回新身份台账/保种，也不触发后续追更/通知。"""
        if not self.is_ready_for_commits():
            return False
        source = task.get("source") if isinstance(task, dict) else None
        if not self.matches_identity(source or {}):
            return True
        try:
            self._record_saved(task, items)
        except Exception as exc:  # noqa: BLE001 - 台账写失败绝不触发追更监听，保留待落账状态稍后重放
            self.log.warning(f"[RapidUpload] 写入群组已存台账失败，暂缓触发后续追更: {type(exc).__name__}: {exc}")
            return False
        for listener in list(self.task_listeners):
            try:
                listener(task, items)
            except Exception as exc:  # noqa: BLE001 - 通知失败不能影响任务终态
                self.log.warning(f"[RapidUpload] 处理任务结束通知失败: {type(exc).__name__}: {exc}")
        return True

    def _record_saved(self, task: Dict[str, Any], items: List[Dict[str, Any]]) -> None:
        """成功 / 已存在的文件记进已存台账；该群开了 auto_seed 时
        更新本机保种映射并立即攒成一批 group_register（M1：绝不逐文件发帧）。"""
        # P1-01 / P1-2：主动取消的任务绝不落账或开启追更；若为自动追更取消，在此同步持久化 cancelled_follow_revision，
        # 使写盘失败能被 record_saved() 捕获并保留 group_commit_pending 供重放。中断 / 登录失效等可恢复终态保留 source
        status = task.get("status")
        if status == "cancelled":
            if task.get("auto_follow") and hasattr(self.sync, "record_cancelled_follow"):
                self.sync.record_cancelled_follow(task)
            return
        if status in ("interrupted", "auth_expired"):
            return
        source = task.get("source") or {}
        if not self.matches_identity(source):
            return
        gid, pid, rev = source.get("group_id"), source.get("post_id"), source.get("revision")
        rec = self.groups.get(gid) if isinstance(gid, str) else None
        if rec is None or not gc.is_ident(pid) or not rc.is_int(rev) or rev < 1:
            return
        # P1-04：单帖 clear() 生命周期保护——清除前创建的旧任务不得复活台账 / 追更 / 保种
        cur_clear_gen = self.ledger.clear_gen(gid, pid)
        src_clear_gen = source.get("clear_gen")
        if src_clear_gen is None:
            if cur_clear_gen > 0:
                return
        elif not rc.is_int(src_clear_gen) or src_clear_gen != cur_clear_gen:
            return
        # 2.6 ⑪：异步校对复核原任务的完整身份快照（不只 epoch），等待期间退群重加同群也能识别
        identity_snap = {k: source.get(k) for k in ("group_id", "identity_epoch", "identity_id", "member_id",
                                                     "identity_invalidated")}
        done = [i for i in items if i.get("status") in ("success", "skipped") and rc.is_sha1_lower(i.get("sha1"))]
        if not done:
            return
        target = task.get("target") or {}
        total = source.get("total_items")
        key = f"{gid}:{pid}"
        loader_one = getattr(self.gstore, "load_saved_entry", None)
        raw_old = loader_one(gid, pid, include_sha1s=True) if callable(loader_one) else self.gstore.load_saved().get(key)
        old = self.ledger._live_entry(key, raw_old) if hasattr(self.ledger, "_live_entry") else (
            raw_old if isinstance(raw_old, dict) else None
        )
        old = old if isinstance(old, dict) else {}
        if old.get("sidecar_corrupt") and source.get("full_selection") is not True:
            self.log.warning(
                f"[RapidUpload] 群 {gid} 资源 {pid} 的已存/跳过名单旁路文件损坏，拒绝以非全选任务覆盖旧台账"
            )
            try:
                self.add_alert(
                    gid, "saved_sidecar_corrupt",
                    f"资源 {pid} 的已存/跳过名单旁路文件缺失或损坏，已暂停覆盖更新，请检查或重新全选保存",
                    dedup_key=f"saved_corrupt:{pid}", post_id=pid,
                )
            except Exception:  # noqa: BLE001
                pass
            return
        was_manual_marked = bool(old.get("manual_marked"))
        old_rev = old.get("saved_revision") if rc.is_int(old.get("saved_revision")) else 0
        # P2-02：真实保存落地后以真实保存版本为准并清除手动标记，避免假完整或掩盖待补追的新版本
        saved_rev = rev if was_manual_marked else max(old_rev, rev)
        old_sha1s = sha1_set(old.get("saved_sha1s"), self.log, f"{key}.saved_sha1s")
        sha1s = set(old_sha1s)
        sha1s.update(i["sha1"] for i in done)
        sha1s_changed = sha1s != old_sha1s

        # P1-02 / P1-03：接收侧首次转存勾选自动追更（3A：完成且至少 1 个文件成功/已存在时原子生效）；
        # 通过统一单调递增的 intent_gen（建任务前、显式 PUT、clear() 共享）防护并发覆写；
        # 远程 /save 自动追更是默认策略：绝不覆盖用户显式关闭（auto_follow_disabled），也不推进显式代次
        cur_follow_gen = old.get("auto_follow_gen") if rc.is_int(old.get("auto_follow_gen")) else 0
        src_follow = source.get("enable_auto_follow")
        src_follow_gen = source.get("auto_follow_gen")
        follow_gen_ok = (
            (src_follow_gen is None and cur_follow_gen == 0)
            or (rc.is_int(src_follow_gen) and src_follow_gen >= cur_follow_gen)
        )
        apply_follow = isinstance(src_follow, bool) and follow_gen_ok
        is_remote_default = source.get("remote_default_follow") is True
        if apply_follow and is_remote_default and old.get("auto_follow_disabled"):
            apply_follow = False

        auto_follow = bool(old.get("auto_follow"))
        auto_follow_disabled = bool(old.get("auto_follow_disabled"))
        new_follow_gen = cur_follow_gen
        if apply_follow:
            auto_follow = bool(src_follow)
            auto_follow_disabled = not auto_follow
            if not is_remote_default and rc.is_int(src_follow_gen) and src_follow_gen > new_follow_gen:
                new_follow_gen = src_follow_gen

        # R2-P1-01 / P1-03 / P2-01 / P2-04：文件选择权限（skipped_gen）与追更开关权限（auto_follow_gen）解耦；
        # 并发显式 PUT 开启追更时 auto_follow 仍为 True，只要 selection_gen 未过期就保留本次部分勾选跳过名单；
        # 新全选保存清掉旧跳过名单，旧全选任务不得覆盖更新的部分跳过结果；已实际保存成功的 sha1 始终移出跳过名单
        cur_skipped_gen = old.get("skipped_gen") if rc.is_int(old.get("skipped_gen")) else 0
        src_sel_gen = source.get("selection_gen")
        sel_gen_ok = (
            (src_sel_gen is None and cur_skipped_gen == 0)
            or (rc.is_int(src_sel_gen) and src_sel_gen >= cur_skipped_gen)
        )
        old_skipped = sha1_set(old.get("skipped_sha1s"), self.log, f"{key}.skipped_sha1s")
        new_skipped_gen = cur_skipped_gen
        if source.get("full_selection") is True and sel_gen_ok:
            old_skipped = set()
            if rc.is_int(src_sel_gen) and src_sel_gen > new_skipped_gen:
                new_skipped_gen = src_sel_gen
        elif auto_follow and src_follow is True and sel_gen_ok and "skipped_sha1s" in source:
            old_skipped.update(sha1_set(source.get("skipped_sha1s"), self.log, f"{key}.src_skipped_sha1s"))
            if rc.is_int(src_sel_gen) and src_sel_gen > new_skipped_gen:
                new_skipped_gen = src_sel_gen
        new_skipped = sorted(old_skipped - sha1s)

        # R2-P1-05：目标目录受 target_gen 顺序保护，旧保存任务中断恢复后只合并 SHA1，不把追更目录改回旧选择
        cur_target_gen = old.get("target_gen") if rc.is_int(old.get("target_gen")) else 0
        src_target_gen = source.get("target_gen")
        has_existing_target = rc.is_int(old.get("drive_id"))
        update_target = (
            (not has_existing_target)
            or (src_target_gen is None and cur_target_gen == 0)
            or (rc.is_int(src_target_gen) and src_target_gen >= cur_target_gen)
        )
        new_target_gen = cur_target_gen
        if update_target and rc.is_int(src_target_gen) and src_target_gen > new_target_gen:
            new_target_gen = src_target_gen
        keep_total = (
            total if (rc.is_int(total) and (was_manual_marked or rev >= old_rev or not rc.is_int(old.get("total_items"))))
            else old.get("total_items", len(done))
        )

        entry_new: Dict[str, Any] = {
            **old,
            "saved_revision": saved_rev,
            "saved_sha1s": sorted(sha1s),
            "total_items": keep_total,
            "drive_id": target.get("drive_id") if update_target else old.get("drive_id"),
            "drive_name": target.get("drive_name", "") if update_target else old.get("drive_name", ""),
            "parent_id": target.get("parent_id", "0") if update_target else old.get("parent_id", "0"),
            "target_label": target.get("label", "") if update_target else old.get("target_label", ""),
            "last_saved_at": int(self.clock()),
            "manual_marked": False,
            "auto_follow": auto_follow,
        }
        if cur_clear_gen > 0:
            entry_new["clear_gen"] = cur_clear_gen
        if new_follow_gen > 0:
            entry_new["auto_follow_gen"] = new_follow_gen
        if new_skipped_gen > 0:
            entry_new["skipped_gen"] = new_skipped_gen
        if new_target_gen > 0:
            entry_new["target_gen"] = new_target_gen
        if auto_follow_disabled:
            entry_new["auto_follow_disabled"] = True
        else:
            entry_new.pop("auto_follow_disabled", None)
        if not auto_follow:
            entry_new.pop("pending_revision", None)
        elif (apply_follow and src_follow is True) or (auto_follow and src_follow is True and sel_gen_ok):
            # 首存/部分勾选开启追更执行期间若帖子已发新版本，原子记下 pending_revision，由随后的 _on_task_done / 重启恢复立刻补追
            known_rev = self.known_revision(gid, pid)
            if known_rev > saved_rev:
                old_pend = old.get("pending_revision") if rc.is_int(old.get("pending_revision")) else 0
                entry_new["pending_revision"] = max(old_pend, known_rev)
        if rc.is_int(entry_new.get("pending_revision")) and entry_new["pending_revision"] <= saved_rev:
            entry_new.pop("pending_revision", None)
        if rc.is_int(entry_new.get("cancelled_follow_revision")) and entry_new["cancelled_follow_revision"] <= saved_rev:
            entry_new.pop("cancelled_follow_revision", None)
        if new_skipped:
            entry_new["skipped_sha1s"] = new_skipped
        else:
            entry_new.pop("skipped_sha1s", None)
        # P1-7：在本地清单缓存可用（或全选且全部完成）时持久化与 saved_rev 绑定的精确计数，
        # 避免 2h manifest TTL 到期后用累计去重 SHA1 数误判“已全部保存”
        exact_written = False
        try:
            cached_m = self.gstore.load_post_file(gid, "manifests", pid)
        except Exception:  # noqa: BLE001
            cached_m = None
        if (isinstance(cached_m, dict) and cached_m.get("revision") == saved_rev
                and isinstance(cached_m.get("manifest"), dict)
                and isinstance(cached_m["manifest"].get("items"), list)):
            m_items = [it for it in cached_m["manifest"]["items"] if isinstance(it, dict) and rc.is_sha1_lower(it.get("sha1"))]
            entry_new["exact_revision"] = saved_rev
            entry_new["exact_saved_count"] = sum(1 for it in m_items if it["sha1"] in sha1s)
            entry_new["exact_total_items"] = len(m_items)
            exact_written = True
        elif (source.get("full_selection") is True and rev == saved_rev
                and rc.is_int(total) and total >= 0 and len(done) == total):
            entry_new["exact_revision"] = saved_rev
            entry_new["exact_saved_count"] = total
            entry_new["exact_total_items"] = total
            exact_written = True
        if not exact_written and (entry_new.get("exact_revision") != saved_rev or sha1s_changed or was_manual_marked):
            # P1-5：manifest TTL 过期且本次新增了 SHA1（或切换了版本/清除手动标记）无法重证精确交集时，使旧精确计数失效
            entry_new.pop("exact_revision", None)
            entry_new.pop("exact_saved_count", None)
            entry_new.pop("exact_total_items", None)
        saver_one = getattr(self.gstore, "save_saved_entry", None)
        if callable(saver_one):
            saver_one(gid, pid, entry_new, update_sha1s=True)
        else:
            saved = self.gstore.load_saved()
            saved[key] = entry_new
            self.gstore.save_saved(saved)
        if rec.get("status") != "active" or not rec.get("auto_seed"):
            return
        drive_id = target.get("drive_id")
        entries = {
            i["id"]: {"drive_id": drive_id, "pickcode": i["pickcode"], "size": i["size"], "sha1": i["sha1"],
                      "path": i["path"], "file_id": i.get("file_id", ""), "parent_id": i.get("parent_id", "")}
            for i in done if gc.is_item_id(i.get("id")) and isinstance(i.get("pickcode"), str) and i["pickcode"]
        }
        if not entries or not rc.is_int(drive_id) or not rc.is_int(total):
            return
        data = self.seed.get(gid, pid)
        if (data is None or data["revision"] == rev) and self.known_revision(gid, pid) <= rev:
            # 版本一致（常见情况）：同步写入映射，插件随即卸载也能经 flush_files 落盘；注册仍攒批
            self.seed.upsert(gid, pid, rev, total, entries)
            self._spawn(self.seed.flush())
        else:
            self._spawn(self._seed_saved_reconciled(gid, pid, entries, identity_snap))

    async def _seed_saved_reconciled(self, gid: str, pid: str, entries: Dict[str, Dict[str, Any]],
                                     identity_snap: Dict[str, Any]) -> None:
        """任务所用 revision 与本机映射 / 已知最新 revision 不一致（任务进行中帖子升级了）。

        直接 upsert 会出错：映射已是新版本时 upsert(旧版本) 被忽略，本次存下的文件不保种；
        映射是旧版本而本次是新版本时，upsert 会丢掉旧映射里仍然有效的全部条目（自动追更只存新增文件）。
        所以先把旧映射按当前清单自愈迁移，再把本次条目按当前清单逐项核对 (item_id, size, sha1) 后合并——
        item_id 永久绑定内容（§5.4），核对通过的条目在新 revision 下依然有效。

        2.6 ⑪：identity_snap 为原任务来源的完整身份快照；进入时、每次 await（load_manifest / revalidate）返回后
        以及 upsert 前都用 matches_identity() 复核，不匹配（退群 / forget / 重加同群换了 identity_id）立即返回，
        绝不把旧任务的文件写进新身份的保种映射。"""
        if not self.matches_identity(identity_snap):
            return
        data = self.seed.get(gid, pid)
        post, manifest = await self.load_manifest(gid, pid)
        if not self.matches_identity(identity_snap):
            return
        cur = post["revision"]
        if data is not None and data["revision"] != cur:
            await self.seed.revalidate(gid, pid, identity=identity_snap)   # 2.6 ⑪：透传同一份身份快照
            if not self.matches_identity(identity_snap):
                return
        by_id = {i["id"]: i for i in manifest["items"]}
        kept = {k: dict(v, path=by_id[k]["path"]) for k, v in entries.items()
                if k in by_id and by_id[k]["size"] == v["size"] and by_id[k]["sha1"] == v["sha1"]}
        if kept:
            if not self.matches_identity(identity_snap):
                return
            self.seed.upsert(gid, pid, cur, len(manifest["items"]), kept)
        await self.seed.flush()

    # ── 远程指令（§5.5 / §5.6） ──

    def _load_seen(self) -> Dict[str, float]:
        """2.16：首次使用时把落盘的防重放记录并入内存（插件重启后时间窗内的旧指令仍会被拒绝）。"""
        if not getattr(self, "_seen_loaded", False):
            try:
                disk = self.gstore.load_seen_cmds()
            except Exception as exc:  # noqa: BLE001 - 读不了就只靠内存记录，不能阻断指令处理
                self.log.warning(f"[RapidUpload] 读取远程指令防重放记录失败: {type(exc).__name__}")
                disk = {}
            disk.update(self._seen_cmds)
            self._seen_cmds = disk
            self._seen_loaded = True
        return self._seen_cmds

    def _persist_seen(self) -> None:
        try:
            self.gstore.save_seen_cmds(self._seen_cmds)
        except Exception as exc:  # noqa: BLE001 - 写盘失败保留内存记录，下次再写
            self.log.warning(f"[RapidUpload] 保存远程指令防重放记录失败: {type(exc).__name__}")

    def _prune_cmds(self) -> None:
        """按 TTL（CMD_DEDUP_SECONDS）清理过期的防重放记录；有变化时落盘。"""
        seen = self._load_seen()
        cutoff = self.clock() - gc.CMD_DEDUP_SECONDS
        stale = [k for k, t in seen.items() if t < cutoff]
        for key in stale:
            seen.pop(key, None)
        if stale:
            self._persist_seen()

    def _claim_cmd(self, gid: str, mid: str, cmd_id: str, now: float) -> bool:
        """2.16：以 (gid, target_mid, cmd_id) 为键原子登记一条远程指令（同步执行、中间无 await）。
        首次见到返回 True 并立即落盘；时间窗内已处理过返回 False。"""
        self._prune_cmds()
        key = f"{gid}:{mid}:{cmd_id}"
        if key in self._seen_cmds:
            return False
        self._seen_cmds[key] = float(now)
        self._persist_seen()
        return True

    async def on_group_cmd(self, conn: Any, msg: Dict[str, Any]) -> Optional[str]:
        gid, cmd_id = msg.get("group_id"), msg.get("cmd_id")
        if not self._owns(gid, conn.relay_url) or not gc.is_cmd_id(cmd_id):
            return None
        rec = self.groups[gid]
        keys = self.keys(gid)
        mid = rec["member_id"]
        now = int(self.clock())

        def reply(ok: bool, code: str, message: str = "") -> str:
            code = code if code in gc.REPLY_CODES else "error"
            body = gc.build_reply(cmd_id, ok, code, str(message)[:MAX_REPLY_MESSAGE])
            return gc.seal("reply", keys.cmd, gc.aad_reply(gid, mid, cmd_id), body)

        try:
            cmd = gc.validate_cmd(
                gc.open_sealed("cmd", keys.cmd, gc.aad_cmd(gid, mid, cmd_id), msg.get("encrypted_cmd")), cmd_id)
        except gc.GroupCryptoError as exc:
            if exc.code == "unsupported":
                return reply(False, "unsupported", "不支持的指令")
            return reply(False, "error", "指令无法解密或格式不对")
        if cmd.get("cmd") != "save_post":
            return reply(False, "unsupported", "不支持的指令")
        if not gc.cmd_ts_ok(cmd["ts"], now):
            return reply(False, "expired", "指令已过期（两端时钟相差超过 2 分钟）")
        # 2.16：防重放键为 (gid, target_mid, cmd_id)，落盘带 TTL，插件重启后时间窗内仍拒绝重放
        if not self._claim_cmd(gid, mid, cmd_id, now):
            return reply(False, "duplicate", "这条指令已经处理过")
        if not rec.get("remote_save_enabled") or self.remote_save is None:
            return reply(False, "disabled", "对方关闭了远程秒存")
        try:
            code, message = await self.remote_save(gid, cmd["post_id"], cmd)
        except asyncio.CancelledError:
            raise
        except UserError as exc:
            return reply(False, "error", str(exc))
        except Exception as exc:  # noqa: BLE001
            self.log.warning(f"[RapidUpload] 远程秒存失败: {type(exc).__name__}: {exc}")
            return reply(False, "error", "秒存失败")
        return reply(code in ("queued", "already_saved"), code, message)

    # ── 只读视图（不含 member_secret / 群密钥） ──

    def _read_stats(self, gid: str, rec: Dict[str, Any], cache: Dict[str, Any]) -> Dict[str, Any]:
        """2.19：群列表徽标统计（纯本地，不请求 Relay）。
        unread_count = change_ver 高于本地已读水位、且不是本人发布的帖子数；
        pending_count = 待审人数（仅群主可见）；has_update = 已存过的帖子里有出了新版本的。"""
        last = rec.get("last_read_ver")
        last = last if rc.is_int(last) and last > 0 else 0
        posts = cache.get("posts") if isinstance(cache.get("posts"), dict) else {}
        unread = sum(1 for e in posts.values()
                     if isinstance(e, dict) and rc.is_int(e.get("change_ver")) and e["change_ver"] > last
                     and e.get("author_member_id") != rec.get("member_id"))
        info = cache.get("info") if isinstance(cache.get("info"), dict) else {}
        pending = info.get("pending_count")
        pending = pending if rec.get("role") == "owner" and rc.is_int(pending) and pending > 0 else 0
        has_update = False
        try:
            prefix = f"{gid}:"
            for key, entry in self.ledger.live_saved().items():
                if not key.startswith(prefix) or not isinstance(entry, dict):
                    continue
                pid = key[len(prefix):]
                saved_rev = entry.get("saved_revision")
                saved_rev = saved_rev if rc.is_int(saved_rev) else 0
                # 先做廉价预判：已知版本不领先于已存版本的帖子不可能“有更新”
                if pid in posts and self.known_revision(gid, pid) > saved_rev \
                        and self.ledger.state(gid, pid, entry).get("has_update"):
                    has_update = True
                    break
        except Exception as exc:  # noqa: BLE001 - 统计失败不能影响群列表
            self.log.info(f"[RapidUpload] 统计群 {gid} 的已存更新失败: {type(exc).__name__}")
        return {"unread_count": unread, "pending_count": pending, "has_update": has_update,
                "last_read_ver": last, "last_read_at": rec.get("last_read_at")}

    def mark_read(self, gid: str) -> Dict[str, Any]:
        """2.19：POST /groups/{gid}/mark-read —— 把本地已读水位推进到当前已同步的最高 change_ver（只增不减）。"""
        rec = self._require(gid, active=False)
        cache = self.cache(gid)
        posts = cache.get("posts") if isinstance(cache.get("posts"), dict) else {}
        vers = [e["change_ver"] for e in posts.values() if isinstance(e, dict) and rc.is_int(e.get("change_ver"))]
        if rc.is_int(cache.get("posts_ver")):
            vers.append(cache["posts_ver"])
        old = rec.get("last_read_ver")
        old = old if rc.is_int(old) and old > 0 else 0
        rec["last_read_ver"] = max([old, *vers])
        rec["last_read_at"] = int(self.clock())
        self._save_index()
        return self.public_group(gid)

    def _drive_map(self) -> Dict[int, Dict[str, Any]]:
        list_drives = getattr(self.ctx, "list_drives", None)
        if not callable(list_drives):
            return {}
        try:
            drives = list_drives() or []
        except Exception:  # noqa: BLE001 - 展示辅助信息不能阻断群列表
            return {}
        return {d["id"]: d for d in drives if isinstance(d, dict) and rc.is_int(d.get("id"))}

    def public_group(self, gid: str, *, _drives: Optional[Dict[int, Dict[str, Any]]] = None) -> Dict[str, Any]:
        rec = self.groups[gid]
        cache = self.cache(gid)
        raw_drive = rec.get("default_drive_id")
        drive_id = raw_drive if rc.is_int(raw_drive) and raw_drive > 0 else None
        drive_info = ((_drives if _drives is not None else self._drive_map()).get(drive_id)
                      if drive_id is not None else None)
        drive_name = str(drive_info.get("name") or "") if isinstance(drive_info, dict) else ""
        drive_available = bool(
            isinstance(drive_info, dict)
            and str(drive_info.get("drive_type")) == "115"
            and drive_info.get("is_active", True)
        ) if drive_id is not None else False
        return {
            **self._read_stats(gid, rec, cache),
            "verify_error": rec.get("verify_error") or "",
            "group_id": gid,
            "relay": rec["relay"],
            "member_id": rec["member_id"],
            "role": rec.get("role", "member"),
            "nickname": rec.get("nickname", ""),
            "status": rec.get("status"),
            "status_text": STATUS_TEXT.get(rec.get("status"), ""),
            "online": rec.get("status") == "active" and self.hub.group_online(rec["relay"], gid),
            "profile": cache.get("profile"),
            "post_count": len(cache["posts"]),
            "posts_ver": cache["posts_ver"],
            "remote_save_enabled": bool(rec.get("remote_save_enabled")),
            "remote_save_auto_follow": bool(rec.get("remote_save_auto_follow")),
            "auto_seed": bool(rec.get("auto_seed")),
            "default_drive_id": drive_id,
            "default_drive_name": drive_name,
            "default_drive_available": drive_available,
            "default_parent_id": str(rec.get("default_parent_id") or "0") if drive_id is not None else "0",
            "default_target_label": str(rec.get("default_target_label") or "") if drive_id is not None else "",
            "joined_at": rec.get("joined_at"),
        }

    def list_groups(self) -> List[Dict[str, Any]]:
        drives = self._drive_map()
        return [self.public_group(gid, _drives=drives) for gid in sorted(self.groups)]
