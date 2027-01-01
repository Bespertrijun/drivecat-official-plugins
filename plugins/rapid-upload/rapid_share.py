"""分享方 A：创建 / 列出 / 暂停 / 恢复 / 撤销分享，以及 challenge 应答（PROTOCOL.md §4.1、§4.2、§5.6）。"""

import asyncio
import os
import re
import time
from typing import Any, Callable, Dict, List, Optional, Tuple

from rapid_common import (
    HostTooOld,
    UserError,
    hash_item_range,
    host_method,
    is_auth_error,
    is_rate_limit_error,
    require_115_drive,
    scan_selection,
)
from rapid_crypto import (
    MAX_PAYLOAD_BYTES,
    MAX_TITLE_CHARS,
    TS_WINDOW_SECONDS,
    ManifestError,
    b64u_encode,
    compact_code,
    derive_keys,
    encrypt_manifest,
    is_int,
    normalize_password,
    payload_size,
    validate_manifest,
    verify_challenge_mac,
    web_link,
)
from rapid_provider import REJECT_EXPIRED, ProviderHub
from rapid_relay import RelayClient, RelayError, describe_relay_error, session_for
from rapid_store import JsonStore, safe_name

TTL_MIN = 3600
TTL_MAX = 2592000
MAX_RANGE_BYTES = 1024 * 1024
RANGE_WINDOW_SECONDS = 3600
HASH_TIMEOUT = 25            # Relay 只等 28 秒，算不完的结果没有意义
MAINTENANCE_SECONDS = 30
MAX_PASSWORD_CHARS = 64

_SHA1_RE = re.compile(r"[0-9a-fA-F]{40}")
_SHARE_ID_RE = re.compile(r"[A-Za-z0-9]{12}")

INDEX_FILE = "shares_index.json"


def _fail(code: str, message: str) -> Dict[str, Any]:
    return {"ok": False, "code": code, "message": message}


def record_problem(share_id: Any, rec: Any) -> Optional[str]:
    """shares_index.json 里的一条记录缺了运行必需的字段时返回原因（这样的记录跳过，不让插件加载失败）。"""
    if not isinstance(share_id, str) or not _SHARE_ID_RE.fullmatch(share_id):
        return "分享 ID 不合法"
    if not isinstance(rec, dict):
        return "记录不是对象"
    if rec.get("share_id") != share_id:
        return "share_id 与索引键不一致"
    for key in ("relay_url", "owner_secret", "key_b64u"):
        if not isinstance(rec.get(key), str) or not rec[key]:
            return f"缺少 {key}"
    if rec.get("expire_at") is not None and not is_int(rec["expire_at"]):
        return "expire_at 不是整数"
    for key in ("created_at", "max_challenges", "used_challenges"):
        if rec.get(key) is not None and not is_int(rec[key]):
            return f"{key} 不是整数"
    return None


def default_title(names: List[str]) -> str:
    names = [n for n in names if n]
    if not names:
        return ""
    title = names[0] if len(names) == 1 else f"{names[0]} 等 {len(names)} 项"
    return title[:MAX_TITLE_CHARS]


def _seal_manifest(enc_key: bytes, manifest: Dict[str, Any]) -> Tuple[str, int]:
    """校验 + 加密清单（在线程里执行）。返回 (密文, 解码后的封包字节数)。"""
    validate_manifest(manifest)
    encrypted = encrypt_manifest(enc_key, manifest)
    return encrypted, payload_size(encrypted)


class ShareService:
    def __init__(self, context: Any, store: JsonStore, sessions: Any,
                 get_settings: Callable[[], Dict[str, Any]], logger: Any,
                 clock: Callable[[], float] = time.time):
        self.ctx = context
        self.store = store
        self.sessions = sessions
        self.get_settings = get_settings
        self.log = logger
        self.clock = clock
        self.shares: Dict[str, Dict[str, Any]] = self._load_index()
        self._items: Dict[str, Dict[str, Dict[str, Any]]] = {}
        self.pending = 0
        self._inflight: Dict[str, int] = {}
        self._ranges: Dict[Tuple[str, str], Dict[Tuple[int, int], float]] = {}
        self._dirty = False
        self._maint_task: Optional[asyncio.Task] = None
        self._background: set = set()
        self.hub = ProviderHub(
            lambda: self.sessions.get(True), self.active_by_relay,
            self.handle_challenge, self.on_register_rejected, logger,   # 2.5：回调带 relay_url，核对分享归属
            session_for=self._provider_session,
        )

    async def _provider_session(self, relay: str) -> Any:
        """应答连接的会话：每次建连按当前设置判定是否可信（不持久化 trust 状态）。"""
        return await session_for(self.sessions, relay, self.get_settings().get("relay_url", ""))

    # ── 生命周期 ──

    async def start(self) -> None:
        self._expire_due()
        await self.hub.reconcile()
        if self._maint_task is None:
            self._maint_task = asyncio.create_task(self._maintenance(), name="rapid-share-maint")

    async def close(self) -> None:
        # 先让 hub 拒绝新连接，再取消维护循环与 _on_rejected 派生的 reconcile 任务；
        # 每一步都用 finally 兜底，前一步出错也要断开连接、保存状态。
        self.hub.closed = True
        tasks = [t for t in (self._maint_task, *self._background) if t is not None]
        self._maint_task = None
        self._background.clear()
        for task in tasks:
            task.cancel()
        try:
            if tasks:
                await asyncio.gather(*tasks, return_exceptions=True)
        finally:
            try:
                await self.hub.close()
            finally:
                self.flush()

    async def _maintenance(self) -> None:
        while True:
            await asyncio.sleep(MAINTENANCE_SECONDS)
            try:
                expired = self._expire_due()
                for relay, ids in expired.items():
                    await self.hub.unregister(relay, ids)
                await self.hub.reconcile()
                self.flush()
            except asyncio.CancelledError:
                raise
            except Exception as exc:  # noqa: BLE001 - 维护循环不能死
                self.log.warning(f"[RapidUpload] 分享维护出错: {exc}")

    def _load_index(self) -> Dict[str, Dict[str, Any]]:
        raw = self.store.read(INDEX_FILE, {}, expect=dict)      # 损坏时已另存为 .corrupt-*
        shares: Dict[str, Dict[str, Any]] = {}
        bad: List[str] = []
        for share_id, rec in raw.items():
            problem = record_problem(share_id, rec)
            if problem:
                bad.append(f"{str(share_id)[:20]}（{problem}）")
                continue
            shares[share_id] = rec
        if bad:
            # 原文件留档后再继续：下一次保存会去掉这些记录
            self.store.quarantine(INDEX_FILE, f"有 {len(bad)} 条分享记录不完整", keep_original=True)
            self.log.warning(f"[RapidUpload] 已跳过不完整的分享记录：{'、'.join(bad[:20])}")
        return shares

    def flush(self) -> None:
        if self._dirty:
            self._save()

    def _save(self) -> None:
        # 写成功后才清掉脏标记：写失败时保持"脏"，维护循环（每 30 秒 flush）会重试
        self._dirty = True
        self.store.write(INDEX_FILE, self.shares)
        self._dirty = False

    # ── 状态 ──

    def is_active(self, rec: Dict[str, Any], now: Optional[float] = None) -> bool:
        now = self.clock() if now is None else now
        if rec.get("status") != "active" or rec.get("paused"):
            return False
        expire_at = rec.get("expire_at")
        return expire_at is None or expire_at > now

    def active_by_relay(self) -> Dict[str, List[Tuple[str, str]]]:
        now = self.clock()
        out: Dict[str, List[Tuple[str, str]]] = {}
        for share_id, rec in self.shares.items():
            if self.is_active(rec, now):
                out.setdefault(rec["relay_url"], []).append((share_id, rec["owner_secret"]))
        return out

    def _expire_due(self) -> Dict[str, List[str]]:
        now = self.clock()
        expired: Dict[str, List[str]] = {}
        for share_id, rec in self.shares.items():
            expire_at = rec.get("expire_at")
            if rec.get("status") == "active" and expire_at is not None and expire_at <= now:
                rec["status"] = "expired"
                expired.setdefault(rec["relay_url"], []).append(share_id)
        if expired:
            self._save()
        return expired

    def _on_rejected(self, share_id: str, reason: str) -> None:
        """兼容旧的本地调用：按分享自身记录的 Relay 处理（不经 WS 回执，来源可信）。"""
        rec = self.shares.get(share_id)
        if rec is None:
            return
        self.on_register_rejected(rec.get("relay_url", ""), share_id, reason)

    def on_register_rejected(self, relay_url: str, share_id: str, reason: str) -> None:
        """Relay 拒绝认领。只有 not_found_or_expired 才标记失效；其他原因（too_many_shares、
        未知值）都保留分享（§5.2）——RelayConnection 已经过滤，这里再兜底一次。

        2.5：回执必须来自该分享所属的 Relay（relay_url 与本地记录一致）才标记 expired；
        其他 Relay 伪造 / 串号的回执一律忽略，绝不让旧普通分享被错误失效。"""
        if reason != REJECT_EXPIRED:
            return
        rec = self.shares.get(share_id)
        if rec is None or rec.get("status") != "active":
            return
        if not isinstance(relay_url, str) or not relay_url or rec.get("relay_url") != relay_url:
            self.log.warning(f"[RapidUpload] 忽略非所属 Relay 对分享 {share_id} 的拒绝回执")
            return
        rec["status"] = "expired"
        rec["status_reason"] = reason
        self._save()
        self.log.info(f"[RapidUpload] Relay 拒绝认领分享 {share_id}（{reason}），已标记失效")
        if self.hub.closed:
            return
        task = asyncio.get_running_loop().create_task(self.hub.reconcile())
        self._background.add(task)
        task.add_done_callback(self._background.discard)

    def public_view(self, rec: Dict[str, Any]) -> Dict[str, Any]:
        share_id = rec["share_id"]
        if rec.get("status") != "active":
            state = "expired"
        elif rec.get("paused"):
            state = "paused"
        elif not self.is_active(rec):
            state = "expired"
        else:
            state = "active"
        return {
            "share_id": share_id,
            "title": rec.get("title", ""),
            "relay_url": rec["relay_url"],
            "link": web_link(rec["relay_url"], share_id, rec["key_b64u"]),
            "compact_code": compact_code(rec["relay_url"], share_id, rec["key_b64u"]),
            "password": rec.get("password", ""),
            "has_pwd": bool(rec.get("password")),
            "drive_id": rec.get("drive_id"),
            "drive_name": rec.get("drive_name", ""),
            "file_count": rec.get("file_count", 0),
            "total_size": rec.get("total_size", 0),
            "skipped_count": rec.get("skipped_count", 0),
            "created_at": rec.get("created_at"),
            "expire_at": rec.get("expire_at"),
            "state": state,
            "online": state == "active" and self.hub.is_online(rec["relay_url"], share_id),
            "max_challenges": rec.get("max_challenges", 0),
            "used_challenges": rec.get("used_challenges", 0),
            "last_challenge_at": rec.get("last_challenge_at"),
        }

    def list_shares(self) -> List[Dict[str, Any]]:
        recs = sorted(self.shares.values(), key=lambda r: r.get("created_at", 0), reverse=True)
        return [self.public_view(r) for r in recs]

    def _get(self, share_id: str) -> Dict[str, Any]:
        rec = self.shares.get(share_id)
        if rec is None:
            raise UserError("分享不存在", 404)
        return rec

    def _load_items(self, share_id: str) -> Dict[str, Dict[str, Any]]:
        items = self._items.get(share_id)
        if items is None:
            data = self.store.read(f"shares/{safe_name(share_id)}.json", {}, expect=dict)
            items = data.get("items")
            if not isinstance(items, dict):
                items = {}
            self._items[share_id] = items
        return items

    # ── 创建 ──

    async def create_share(self, *, drive_id: int, parent_id: str, items: List[Dict[str, Any]],
                           title: str = "", password: str = "", ttl_seconds: int = 604800,
                           max_challenges: int = 0) -> Dict[str, Any]:
        relay_url = self.get_settings().get("relay_url", "")
        if not relay_url:
            raise UserError("还没有配置 Relay 地址：Relay 需要自己部署，部署后到插件主页的「设置」里填写 Relay 地址")
        if not items:
            raise UserError("请至少选择一个文件或目录")
        if not is_int(ttl_seconds) or not (ttl_seconds == 0 or TTL_MIN <= ttl_seconds <= TTL_MAX):
            raise UserError("有效期必须是长期，或 1 小时 ~ 30 天")
        if not is_int(max_challenges) or not 0 <= max_challenges <= 10 ** 9:
            raise UserError("校验次数上限必须是非负整数（0 表示不限）")
        pwd = normalize_password(password)
        if len(pwd) > MAX_PASSWORD_CHARS:
            raise UserError(f"提取码不能超过 {MAX_PASSWORD_CHARS} 个字符")
        drive_info = require_115_drive(self.ctx, drive_id)
        drive = await self.ctx.get_drive(drive_id)
        try:
            host_method(drive, "hash_range")
            host_method(drive, "list_files")
        except HostTooOld as exc:
            raise UserError(exc.message) from None

        try:
            files, empty_dirs, skipped = await scan_selection(
                drive, parent_id, items, require_pickcode=True,
            )
        except HostTooOld as exc:
            raise UserError(exc.message) from None
        except UserError:
            raise
        except Exception as exc:
            if is_auth_error(exc):
                raise UserError("115 登录已失效，请重新登录后再试") from None
            if is_rate_limit_error(exc):
                raise UserError(str(exc) or "115 接口触发频率限制，请稍等几分钟再试", 429) from None
            raise UserError(f"读取网盘目录失败：{exc}", 502) from None
        if not files:
            raise UserError("没有可分享的文件（目录为空，或文件缺少 SHA1 / pickcode）",
                            extra={"skipped": skipped})

        title = (title or "").strip()[:MAX_TITLE_CHARS]
        if not title:
            top_level: List[str] = []
            seen_top = set()
            for path in [f["path"] for f in files] + empty_dirs:
                head = path.split("/", 1)[0]
                if head not in seen_top:
                    seen_top.add(head)
                    top_level.append(head)
            title = default_title(top_level)
        now = int(self.clock())
        manifest = {
            "v": 1,
            "title": title,
            "created_at": now,
            "items": [
                {"id": str(i + 1), "path": f["path"], "size": f["size"], "sha1": f["sha1"], "preid": ""}
                for i, f in enumerate(files)
            ],
            "empty_dirs": empty_dirs,
        }

        raw_k = os.urandom(16)
        keys = derive_keys(raw_k, pwd)
        try:
            # 校验 + JSON 序列化 + gzip + 加密：5000 项清单要几十毫秒，放到线程里不阻塞事件循环
            encrypted, sealed_size = await asyncio.to_thread(_seal_manifest, keys["enc_key"], manifest)
        except ManifestError as exc:
            # scan_selection 已经按 §3.1 上限给出带路径的错误；这里是最后一道防线，
            # 绝不把接收方会拒绝的清单发到 Relay
            raise UserError(f"无法创建分享：{exc}") from None
        if sealed_size > MAX_PAYLOAD_BYTES:
            raise UserError("文件清单加密后超过 2 MiB，请减少文件数量或缩短路径")

        client = RelayClient(self.sessions.get(True), relay_url)
        try:
            resp = await client.create_share(encrypted, keys["auth_token"], ttl_seconds, bool(pwd))
        except RelayError as err:
            raise UserError(f"在 Relay 上创建分享失败：{describe_relay_error(err)}", 502) from None
        share_id, owner_secret = resp["share_id"], resp["owner_secret"]
        expire_at = resp.get("expire_at")
        if not is_int(expire_at):
            expire_at = None

        mapping = {
            str(i + 1): {"drive_id": drive_id, "pickcode": f["pickcode"], "size": f["size"],
                         "sha1": f["sha1"], "path": f["path"],
                         # 2.14 ①：仅存本机映射供复用发布到群时保种自愈（绝不进公开分享响应或加密清单）
                         "file_id": f.get("file_id", ""), "parent_id": f.get("parent_id", "")}
            for i, f in enumerate(files)
        }
        rec = {
            "share_id": share_id,
            "title": title,
            "relay_url": relay_url,
            "drive_id": drive_id,
            "drive_name": drive_info.get("name", ""),
            "key_b64u": b64u_encode(raw_k),
            "password": pwd,
            "mac_key": keys["mac_key"].hex(),
            "owner_secret": owner_secret,
            "created_at": now,
            "expire_at": expire_at,
            "ttl_seconds": ttl_seconds,
            "paused": False,
            "status": "active",
            "max_challenges": max_challenges,
            "used_challenges": 0,
            "last_challenge_at": None,
            "file_count": len(files),
            "total_size": sum(f["size"] for f in files),
            "skipped_count": len(skipped),
        }
        try:
            self._store_new_share(share_id, rec, mapping)
        except Exception as exc:  # noqa: BLE001 - 任何本地失败都要撤销 Relay 上的分享
            # Relay 上已经建好，但本地没有 owner_secret 就再也撤销不了：尽力删掉，避免孤儿分享
            discarded = await self._discard_remote(client, share_id, owner_secret)
            note = "" if discarded else "；撤销 Relay 上刚创建的分享也失败了，它会保留到有效期结束"
            if isinstance(exc, UserError):
                raise UserError(exc.message + note, exc.status, exc.extra) from None
            self.log.warning(f"[RapidUpload] 保存新分享失败: {type(exc).__name__}: {exc}")
            raise UserError(f"分享保存到本地失败（{exc}），分享未创建{note}", 500) from None
        self.log.info(f"[RapidUpload] 已创建分享 {share_id}（{len(files)} 个文件）")
        await self.hub.reconcile()
        await self.hub.register(relay_url, [(share_id, rec["owner_secret"])])
        view = self.public_view(rec)
        view["skipped"] = skipped
        view["empty_dirs"] = len(empty_dirs)
        return view

    def _store_new_share(self, share_id: Any, rec: Dict[str, Any], mapping: Dict[str, Any]) -> None:
        """写私密映射 + 索引；任何一步失败都把内存与磁盘恢复原状后抛出。"""
        if not isinstance(share_id, str) or not _SHARE_ID_RE.fullmatch(share_id):
            raise UserError("Relay 返回的分享 ID 格式不对，分享未创建", 502)
        if share_id in self.shares:
            raise UserError("Relay 返回了已存在的分享 ID，分享未创建", 502)
        items_file = f"shares/{safe_name(share_id)}.json"
        self.store.write(items_file, {"items": mapping})
        try:
            self._items[share_id] = mapping
            self.shares[share_id] = rec
            self._save()
        except BaseException:
            self.shares.pop(share_id, None)
            self._items.pop(share_id, None)
            try:
                self.store.delete(items_file)
            except OSError:
                pass
            raise

    async def _discard_remote(self, client: RelayClient, share_id: Any, owner_secret: str) -> bool:
        """尽力撤销 Relay 上刚建好的分享；返回是否成功（404 也算：已经不存在）。"""
        if not isinstance(share_id, str) or not share_id or len(share_id) > 64:
            return False
        try:
            await client.delete_share(share_id, owner_secret)
        except RelayError as err:
            if err.status == 404:
                return True
            self.log.warning(f"[RapidUpload] 新分享未能保存到本地，撤销 Relay 上的分享也失败"
                             f"（{describe_relay_error(err)}），该分享会保留到有效期结束")
            return False
        except Exception as exc:  # noqa: BLE001
            self.log.warning(f"[RapidUpload] 新分享未能保存到本地，撤销 Relay 上的分享也失败"
                             f"（{type(exc).__name__}），该分享会保留到有效期结束")
            return False
        self.log.warning("[RapidUpload] 新分享未能保存到本地，已撤销 Relay 上刚创建的分享")
        return True

    # ── 暂停 / 恢复 / 撤销 ──

    async def pause(self, share_id: str) -> Dict[str, Any]:
        rec = self._get(share_id)
        if not rec.get("paused"):
            rec["paused"] = True
            self._save()
            await self.hub.unregister(rec["relay_url"], [share_id])
            await self.hub.reconcile()
        return self.public_view(rec)

    async def resume(self, share_id: str) -> Dict[str, Any]:
        rec = self._get(share_id)
        if rec.get("status") != "active" or (rec.get("expire_at") is not None
                                             and rec["expire_at"] <= self.clock()):
            raise UserError("分享已过期或已失效，无法恢复")
        if rec.get("paused"):
            rec["paused"] = False
            self._save()
            await self.hub.reconcile()
            await self.hub.register(rec["relay_url"], [(share_id, rec["owner_secret"])])
        return self.public_view(rec)

    async def revoke(self, share_id: str, force: bool = False) -> None:
        rec = self._get(share_id)
        from rapid_netguard import RelayAddressError  # noqa: PLC0415 - 只在撤销路径用到
        # P0-05 C：按当前设置实时选择会话——与设置中的 Relay 同源才用可信会话，否则先 check_relay_url 再走受限会话；
        # 旧 Relay 已不可信时不发送 owner_secret，只允许用户确认后强制删除本地记录。
        try:
            session = await self._provider_session(rec["relay_url"])
        except RelayAddressError as exc:
            session = None
            if not force:
                raise UserError(f"撤销失败：{exc}（可选择强制删除本地记录）", 400,
                                extra={"can_force": True}) from None
        if session is not None:
            client = RelayClient(session, rec["relay_url"])
            try:
                await client.delete_share(share_id, rec["owner_secret"])
            except RelayError as err:
                # 404 = 已不存在（过期 / 已撤销），照常删除本地记录
                if err.status != 404 and not force:
                    raise UserError(f"撤销失败：{describe_relay_error(err)}（可选择强制删除本地记录）", 502,
                                    extra={"can_force": True}) from None
        await self.hub.unregister(rec["relay_url"], [share_id])
        self.shares.pop(share_id, None)
        self._items.pop(share_id, None)
        for key in [k for k in self._ranges if k[0] == share_id]:
            self._ranges.pop(key, None)
        self._save()
        self.store.delete(f"shares/{safe_name(share_id)}.json")
        await self.hub.reconcile()

    # ── challenge 应答（§5.6，顺序与返回码都不能变） ──

    async def handle_challenge(self, msg: Dict[str, Any]) -> Dict[str, Any]:
        settings = self.get_settings()
        # 1. 待处理上限
        if self.pending >= settings["provider_max_pending"]:
            return _fail("busy", "provider busy")
        self.pending += 1
        try:
            return await self._handle_challenge(msg, settings)
        finally:
            self.pending -= 1

    async def _handle_challenge(self, msg: Dict[str, Any], settings: Dict[str, Any]) -> Dict[str, Any]:
        now = self.clock()
        share_id = msg.get("share_id")
        item_id = msg.get("item_id")
        start, end, ts, mac = msg.get("start"), msg.get("end"), msg.get("ts"), msg.get("mac")

        # 2. 分享存在、未暂停、未过期
        rec = self.shares.get(share_id) if isinstance(share_id, str) else None
        if rec is None or not self.is_active(rec, now):
            return _fail("not_found", "share not found")
        # 3. item 在分享内
        item = self._load_items(share_id).get(item_id) if isinstance(item_id, str) else None
        if item is None:
            return _fail("not_found", "item not found")
        # 4. 签名 + 时间窗
        if not is_int(ts) or abs(now - ts) > TS_WINDOW_SECONDS:
            return _fail("rejected", "timestamp out of window")
        try:
            mac_key = bytes.fromhex(rec["mac_key"])
        except (KeyError, ValueError):
            return _fail("error", "share key missing")
        if not verify_challenge_mac(mac_key, share_id, item_id, start, end, ts, mac):
            return _fail("rejected", "bad signature")
        # 5. 区间形态
        size = item["size"]
        if not (is_int(start) and is_int(end)) or not 0 <= start <= end:
            return _fail("bad_request", "invalid range")
        if end >= size or end - start + 1 > MAX_RANGE_BYTES:
            return _fail("bad_request", "range out of file")
        if end - start + 1 < settings["min_range_bytes"] and end != size - 1:
            return _fail("bad_request", "range too short")
        # 6. 配额
        max_challenges = rec.get("max_challenges") or 0
        inflight = self._inflight.get(share_id, 0)
        if max_challenges and rec.get("used_challenges", 0) + inflight >= max_challenges:
            return _fail("limit_exceeded", "share challenge quota exceeded")
        window = self._ranges.setdefault((share_id, item_id), {})
        for key in [k for k, seen in window.items() if now - seen >= RANGE_WINDOW_SECONDS]:
            window.pop(key, None)
        if (start, end) not in window:
            if len(window) >= settings["item_ranges_per_hour"]:
                return _fail("limit_exceeded", "too many distinct ranges for this item")
            window[(start, end)] = now
        # 7. 计算区间 SHA1
        self._inflight[share_id] = inflight + 1
        try:
            result = await self._hash(item, start, end)
        finally:
            left = self._inflight.get(share_id, 1) - 1
            if left > 0:
                self._inflight[share_id] = left
            else:
                self._inflight.pop(share_id, None)
        # 第 2 步的状态以应答时为准：算哈希（最长 25 秒）期间分享被暂停 / 撤销 / 到期，
        # 结果不能再交出去
        if self.shares.get(share_id) is not rec or not self.is_active(rec):
            return _fail("not_found", "share not found")
        if result.get("ok"):
            rec["used_challenges"] = rec.get("used_challenges", 0) + 1
            rec["last_challenge_at"] = int(now)
            self._dirty = True
        return result

    async def _hash(self, item: Dict[str, Any], start: int, end: int) -> Dict[str, Any]:
        # HASH_TIMEOUT 在调用时读取：测试会临时调小它
        return await hash_item_range(self.ctx, item, start, end, self.log, HASH_TIMEOUT)
