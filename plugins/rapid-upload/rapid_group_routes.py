"""群组 REST API（挂在 /rapid/groups 下，由 rapid_routes.build_router 调用 build_group_routes 注册）。

- 业务都在 rapid_groups.GroupService（plugin.groups）与其 manage（rapid_group_manage.GroupManager）里，
  这里只做请求体校验与错误转换（guard 由 rapid_routes 传入，避免循环导入）。
- 响应里不出现 member_secret / 群密钥；唯一含群密钥的是「创建邀请」返回的邀请链接（只返回这一次）。
"""

import json
from typing import Any, Callable, Dict, List, Optional

from fastapi import APIRouter, Query
from fastapi.responses import Response
from pydantic import BaseModel, Field, field_validator

from rapid_common import UserError
from rapid_crypto import MAX_EMPTY_DIRS, MAX_ITEM_ID_CHARS, MAX_ITEMS, MAX_PATH_CHARS
from rapid_group_store import MAX_BACKUP_CHARS

MAX_LINK_CHARS = 8192
MAX_SELECTED = MAX_ITEMS       # P2-02：秒存时选择的文件最多条数（与单个分享上限一致）
MAX_QUERY_CHARS = 200          # 2.19：资源列表搜索词最大长度


# ── 请求体 ──


class CreateGroupBody(BaseModel):
    name: str = Field(min_length=1, max_length=200)
    nickname: str = Field(min_length=1, max_length=100)
    description: str = Field(default="", max_length=4000)
    announcement: str = Field(default="", max_length=8000)
    require_approval: bool = False
    allow_member_invite: bool = False
    relay: Optional[str] = Field(default=None, max_length=1000)
    create_token: str = Field(default="", max_length=1000)


class JoinGroupBody(BaseModel):
    text: str = Field(min_length=1, max_length=MAX_LINK_CHARS)
    nickname: str = Field(min_length=1, max_length=100)
    join_note: str = Field(default="", max_length=400)


class UpdateGroupBody(BaseModel):
    name: Optional[str] = Field(default=None, max_length=200)
    description: Optional[str] = Field(default=None, max_length=4000)
    announcement: Optional[str] = Field(default=None, max_length=8000)
    require_approval: Optional[bool] = None
    allow_member_invite: Optional[bool] = None
    max_posts: Optional[int] = None


class NicknameBody(BaseModel):
    nickname: str = Field(min_length=1, max_length=100)


class LeaveBody(BaseModel):
    delete_posts: bool = False


class LocalSettingsBody(BaseModel):
    remote_save_enabled: Optional[bool] = None
    remote_save_auto_follow: Optional[bool] = None
    auto_seed: Optional[bool] = None
    default_drive_id: Optional[int] = None
    default_parent_id: Optional[str] = Field(default=None, max_length=200)
    default_target_label: Optional[str] = Field(default=None, max_length=1000)


class InviteBody(BaseModel):
    max_uses: int = 0
    ttl_seconds: int = 7 * 86400


class KickBody(BaseModel):
    delete_posts: bool = False
    revoke_invite: bool = True          # 设计 §4.2 第 5 条：默认同时作废其邀请码


class GroupSelectedItem(BaseModel):
    id: str = Field(min_length=1, max_length=200)
    name: str = Field(default="", max_length=1000)
    is_dir: Optional[bool] = None
    parent_id: Optional[str] = Field(default=None, max_length=200)


class PublishBody(BaseModel):
    drive_id: int
    parent_id: str = Field(default="0", max_length=200)
    items: List[GroupSelectedItem] = Field(min_length=1, max_length=MAX_ITEMS)
    title: str = Field(default="", max_length=200)
    description: str = Field(default="", max_length=4000)
    tags: List[str] = Field(default_factory=list, max_length=16)
    is_series: bool = False
    auto_sync: Optional[bool] = None
    poll_interval: Optional[int] = None


class SyncConfigBody(BaseModel):
    auto_sync: Optional[bool] = None
    poll_interval: Optional[int] = None


class FromShareBody(BaseModel):
    # 2.19：复用本机已有普通分享的网盘源与文件记录直接发布到群（不暴露分享密码 / token）
    share_id: str = Field(min_length=1, max_length=64)
    title: str = Field(default="", max_length=200)
    description: str = Field(default="", max_length=4000)
    tags: List[str] = Field(default_factory=list, max_length=16)
    is_series: bool = False


class RepublishBody(BaseModel):
    drive_id: Optional[int] = None
    parent_id: Optional[str] = Field(default=None, max_length=200)
    items: Optional[List[GroupSelectedItem]] = Field(default=None, min_length=1, max_length=MAX_ITEMS)
    change_summary: str = Field(default="", max_length=500)


class EditCardBody(BaseModel):
    title: Optional[str] = Field(default=None, min_length=1, max_length=200)
    description: Optional[str] = Field(default=None, max_length=4000)
    tags: Optional[List[str]] = Field(default=None, max_length=16)
    change_summary: Optional[str] = Field(default=None, max_length=500)


class ClaimSeedBody(BaseModel):
    # 认领保种：在这个网盘目录（递归）里按 (size, sha1) 找同款文件
    drive_id: int
    folder_id: str = Field(default="0", max_length=200)


class SavePostBody(BaseModel):
    drive_id: Optional[int] = None      # 为空时用本群的默认目录
    parent_id: Optional[str] = Field(default=None, max_length=200)
    target_label: Optional[str] = Field(default=None, max_length=1000)
    # P2-02：选择数组受协议上限约束，单项长度分别按 ID / 路径上限校验
    selected_item_ids: Optional[List[str]] = Field(default=None, max_length=MAX_SELECTED)
    selected_empty_dirs: Optional[List[str]] = Field(default=None, max_length=MAX_EMPTY_DIRS)
    enable_auto_follow: Optional[bool] = None
    expected_revision: Optional[int] = Field(default=None, ge=1)

    @field_validator("selected_item_ids")
    @classmethod
    def _bounded_item_ids(cls, value: Optional[List[str]]) -> Optional[List[str]]:
        if value is not None and any(len(v) > MAX_ITEM_ID_CHARS for v in value):
            raise ValueError("选择项过长")
        return value

    @field_validator("selected_empty_dirs")
    @classmethod
    def _bounded_empty_dirs(cls, value: Optional[List[str]]) -> Optional[List[str]]:
        if value is not None and any(len(v) > MAX_PATH_CHARS for v in value):
            raise ValueError("选择项过长")
        return value


class BackupExportBody(BaseModel):
    passphrase: str = Field(min_length=1, max_length=256)


class BackupImportBody(BaseModel):
    backup: Any
    passphrase: str = Field(min_length=1, max_length=256)
    overwrite: bool = False

    @field_validator("backup")
    @classmethod
    def _bounded_backup(cls, value: Any) -> Any:
        """P2-02：字符串与 JSON 对象一律按 UTF-8 编码后的字节数限制（≤ MAX_BACKUP_CHARS = 2 MiB），其他类型拒绝。"""
        if isinstance(value, str):
            size = len(value.encode("utf-8"))
        elif isinstance(value, dict):
            try:
                size = len(json.dumps(value, ensure_ascii=False, separators=(",", ":")).encode("utf-8"))
            except (TypeError, ValueError):
                raise ValueError("备份文件不是合法的 JSON") from None
        else:
            raise ValueError("备份文件格式不对")
        if size > MAX_BACKUP_CHARS:
            raise ValueError("备份文件过大")
        return value


# ── 视图 ──


def _post_view(pid: str, entry: Dict[str, Any], online: Dict[str, Any]) -> Dict[str, Any]:
    return {
        "post_id": pid,
        "seq": entry.get("seq"),
        "revision": entry.get("revision"),
        "author_member_id": entry.get("author_member_id"),
        "card": entry.get("card"),
        "invalid_reports": entry.get("invalid_reports") or 0,
        "my_report": bool(entry.get("my_report")),
        "online_seeders": online.get(pid, 0),
        "created_at": entry.get("created_at"),
        "updated_at": entry.get("updated_at"),
    }


def build_group_routes(router: APIRouter, plugin: Any, guard: Callable[[Callable[[], Any]], Any]) -> None:
    def svc():
        groups = plugin.groups
        if groups is None:
            raise UserError("群组功能未启用", 503)
        return groups

    def known(gid: str) -> Any:
        groups = svc()
        if gid not in groups.groups:
            raise UserError("群不存在", 404)
        return groups

    # ── 群 ──

    @router.get("/groups")
    async def list_groups():
        async def run():
            groups = svc()
            sync = getattr(groups, "sync", None)
            # 右键「发布到群组」据此决定实时同步与定时平铺同步开关是否可用
            return {"groups": groups.list_groups(),
                    "series_sync_supported": bool(sync is not None and getattr(sync, "supported", False)),
                    "series_poll_supported": bool(sync is not None and getattr(sync, "poll_supported", False))}
        return await guard(run)

    @router.post("/groups")
    async def create_group(body: CreateGroupBody):
        return await guard(lambda: svc().manage.create_group(**body.model_dump()))

    @router.post("/groups/join")
    async def join_group(body: JoinGroupBody):
        return await guard(lambda: svc().manage.join_group(**body.model_dump()))

    @router.post("/groups/backup/export")
    async def export_groups_backup(body: BackupExportBody):
        return await guard(lambda: svc().manage.export_backup(body.passphrase))

    @router.post("/groups/backup/import")
    async def import_groups_backup(body: BackupImportBody):
        return await guard(lambda: svc().manage.import_backup(
            body.backup, body.passphrase, overwrite=body.overwrite))

    @router.get("/groups/{gid}")
    async def get_group(gid: str):
        async def run():
            groups = known(gid)
            return {**groups.public_group(gid), "info": groups.cache(gid).get("info") or {}}
        return await guard(run)

    @router.post("/groups/{gid}/refresh")
    async def refresh_group(gid: str):
        async def run():
            groups = known(gid)
            out = await groups.manage.refresh(gid)
            return {**groups.public_group(gid), **out}
        return await guard(run)

    @router.patch("/groups/{gid}")
    async def update_group(gid: str, body: UpdateGroupBody):
        return await guard(lambda: known(gid).manage.update_group(gid, **body.model_dump()))

    @router.delete("/groups/{gid}")
    async def dissolve_group(gid: str):
        return await guard(lambda: known(gid).manage.dissolve(gid))

    @router.post("/groups/{gid}/leave")
    async def leave_group(gid: str, body: LeaveBody):
        return await guard(lambda: known(gid).manage.leave(gid, body.delete_posts))

    @router.delete("/groups/{gid}/local")
    async def forget_group(gid: str):
        async def run():
            known(gid).manage.forget(gid)
            return Response(status_code=204)
        return await guard(run)

    @router.put("/groups/{gid}/me")
    async def set_nickname(gid: str, body: NicknameBody):
        return await guard(lambda: known(gid).manage.set_nickname(gid, body.nickname))

    @router.put("/groups/{gid}/local-settings")
    async def set_local(gid: str, body: LocalSettingsBody):
        async def run():
            opts = {k: v for k, v in body.model_dump().items() if k in body.model_fields_set}
            return known(gid).manage.set_local(gid, **opts)
        return await guard(run)

    # ── 邀请 ──

    @router.get("/groups/{gid}/invites")
    async def list_invites(gid: str):
        async def run():
            return {"invites": await known(gid).manage.list_invites(gid)}
        return await guard(run)

    @router.post("/groups/{gid}/invites")
    async def create_invite(gid: str, body: InviteBody):
        return await guard(lambda: known(gid).manage.create_invite(gid, body.max_uses, body.ttl_seconds))

    @router.delete("/groups/{gid}/invites/{invite_id}")
    async def revoke_invite(gid: str, invite_id: str):
        async def run():
            await known(gid).manage.revoke_invite(gid, invite_id)
            return Response(status_code=204)
        return await guard(run)

    # ── 成员 ──

    @router.get("/groups/{gid}/members")
    async def list_members(gid: str):
        async def run():
            return {"members": await known(gid).manage.list_members(gid)}
        return await guard(run)

    @router.post("/groups/{gid}/members/{member_id}/approve")
    async def approve(gid: str, member_id: str):
        async def run():
            await known(gid).manage.approve(gid, member_id)
            return Response(status_code=204)
        return await guard(run)

    @router.post("/groups/{gid}/members/{member_id}/reject")
    async def reject(gid: str, member_id: str):
        async def run():
            await known(gid).manage.reject(gid, member_id)
            return Response(status_code=204)
        return await guard(run)

    @router.post("/groups/{gid}/members/{member_id}/kick")
    async def kick(gid: str, member_id: str, body: KickBody):
        async def run():
            await known(gid).manage.kick(gid, member_id, delete_posts=body.delete_posts,
                                         revoke_invite=body.revoke_invite)
            return Response(status_code=204)
        return await guard(run)

    @router.post("/groups/{gid}/members/{member_id}/transfer-owner")
    async def transfer_owner(gid: str, member_id: str):
        return await guard(lambda: known(gid).manage.transfer_owner(gid, member_id))

    @router.post("/groups/{gid}/mark-read")
    async def mark_read(gid: str):
        # 2.19：把本群本地已读水位推进到当前已同步的最高 change_ver（只增不减）
        return await guard(lambda: known(gid).mark_read(gid))

    # ── 资源 ──

    @router.get("/groups/{gid}/posts")
    async def list_posts(gid: str, sync: bool = Query(default=True),
                         q: Optional[str] = Query(default=None, max_length=MAX_QUERY_CHARS),
                         author: Optional[str] = Query(default=None, max_length=64),
                         online_only: bool = Query(default=False)):
        """2.19：可选筛选 q（标题 / 简介 / 标签 / 本地缓存的清单文件名）、author（author_member_id）、
        online_only（仅在线保种 > 0）。不带筛选参数时响应与旧版完全一致。"""
        def card_text(card: Any) -> List[str]:
            if not isinstance(card, dict):
                return []
            out = [card.get("title"), card.get("description")]
            tags = card.get("tags")
            out.extend(tags if isinstance(tags, list) else [])
            return [t.lower() for t in out if isinstance(t, str) and t]

        async def run():
            groups = known(gid)
            warning = ""
            if sync:
                try:
                    await groups.sync_posts(gid)
                except UserError as exc:       # 同步失败时仍返回本地缓存，并提示原因
                    if exc.status in (403, 404, 410):
                        raise
                    warning = exc.message
            cache = groups.cache(gid)
            posts = [_post_view(pid, entry, cache["online"]) for pid, entry in cache["posts"].items()
                     if isinstance(entry, dict)]
            needle = (q or "").strip().lower()
            filtered = bool(needle) or author is not None or online_only
            if author is not None:
                posts = [p for p in posts if p.get("author_member_id") == author.strip()]
            if online_only:
                posts = [p for p in posts if isinstance(p.get("online_seeders"), int) and p["online_seeders"] > 0]
            if needle:
                index = cache.get("file_names") if isinstance(cache.get("file_names"), dict) else {}
                hits = []
                for p in posts:
                    entry = index.get(p["post_id"])
                    names = entry.get("names") if isinstance(entry, dict) \
                        and entry.get("revision") == p.get("revision") and isinstance(entry.get("names"), list) else []
                    matched = [n for n in names if isinstance(n, str) and needle in n.lower()][:3]
                    if matched or any(needle in t for t in card_text(p.get("card"))):
                        hits.append({**p, "matched_files": matched})
                posts = hits
            posts.sort(key=lambda p: (p.get("updated_at") or 0, p.get("seq") or 0), reverse=True)
            ledger = getattr(groups, "ledger", None)
            if ledger is not None:
                posts = ledger.annotate(gid, posts)   # 已存 / 已存 X/N / 有更新（纯本地台账）
            out = {"posts": posts, "posts_ver": cache["posts_ver"], "warning": warning}
            if filtered:
                out["filter"] = {"q": needle, "author": author.strip() if author else None,
                                 "online_only": bool(online_only)}
            return out
        return await guard(run)

    # ── 个人「追更完成」通知（插件级，rapid_group_notify.FollowNotifier） ──
    # 不放在 /groups/... 下：会被前面注册的 /groups/{gid} 抢先匹配

    def notifier() -> Any:
        manager = getattr(svc(), "notifier", None)
        if manager is None:
            raise UserError("通知功能未启用", 503)
        return manager

    @router.get("/group-notify")
    async def get_notify_config():
        async def run():
            return notifier().public_config()       # 不含 Token，只回 token_set
        return await guard(run)

    @router.put("/group-notify")
    async def set_notify_config(body: Dict[str, Any]):
        async def run():
            return notifier().configure(body)       # Token 传空串表示不修改
        return await guard(run)

    @router.post("/group-notify/test")
    async def test_notify():
        return await guard(lambda: notifier().test())

    # ── /bind 绑定码（成员侧）与 Bot 配置（群主侧，rapid_group_bots.BotManager） ──

    def bots(gid: str) -> Any:
        manager = getattr(known(gid), "bots", None)
        if manager is None:
            raise UserError("Bot 功能未启用", 503)
        return manager

    @router.post("/groups/{gid}/bind-code")
    async def create_bind_code(gid: str):
        # 明文绑定码只在这次响应里出现（不落盘、不写日志）
        return await guard(lambda: known(gid).manage.create_bind_code(gid))

    @router.get("/groups/{gid}/bot")
    async def get_bot_config(gid: str):
        async def run():
            return bots(gid).public_config(gid)       # 不含 Token / access_token，只回 *_set
        return await guard(run)

    @router.put("/groups/{gid}/bot")
    async def set_bot_config(gid: str, body: Dict[str, Any]):
        # Token / access_token 传空串表示不修改；OneBot 清除 access_token 需显式 clear_access_token
        return await guard(lambda: bots(gid).configure(gid, body))

    # ── 已存台账（接收侧，rapid_group_ledger.SavedLedger） ──

    @router.post("/groups/{gid}/posts/{pid}/saved")
    async def mark_saved(gid: str, pid: str):
        async def run():
            return known(gid).ledger.mark(gid, pid)
        return await guard(run)

    @router.delete("/groups/{gid}/posts/{pid}/saved")
    async def clear_saved(gid: str, pid: str):
        async def run():
            return known(gid).ledger.clear(gid, pid)
        return await guard(run)

    @router.post("/groups/{gid}/posts/{pid}/save-incremental")
    async def save_incremental(gid: str, pid: str, body: Optional[SavePostBody] = None):
        async def run():
            b = body or SavePostBody()
            return await known(gid).ledger.save_incremental(
                gid, pid, drive_id=b.drive_id, parent_id=b.parent_id, target_label=b.target_label)
        return await guard(run)

    @router.put("/groups/{gid}/posts/{pid}/auto-follow")
    async def set_auto_follow(gid: str, pid: str, enabled: bool = Query(...)):
        async def run():
            groups = known(gid)
            out = groups.sync.set_auto_follow(gid, pid, enabled)
            if enabled:                        # 开启时若已有新版本，立即追一次
                await groups.sync.on_posts_changed(gid, [pid])
            return {**out, "saved": groups.ledger.state(gid, pid)}
        return await guard(run)

    @router.get("/groups/{gid}/posts/{pid}")
    async def get_post(gid: str, pid: str):
        async def run():
            groups = known(gid)
            info, manifest = await groups.load_manifest(gid, pid)
            items = manifest["items"]
            return {
                **info,
                "saved": groups.ledger.state(gid, pid),
                "items": [{"id": i["id"], "path": i["path"], "size": i["size"], "has_preid": bool(i.get("preid"))}
                          for i in items],
                "empty_dirs": manifest["empty_dirs"],
                "file_count": len(items),
                "total_size": sum(i["size"] for i in items),
            }
        return await guard(run)

    @router.post("/groups/{gid}/posts/{pid}/save")
    async def save_post(gid: str, pid: str, body: SavePostBody):
        async def run():
            rec = known(gid).groups[gid]
            drive_id = body.drive_id if body.drive_id is not None else rec.get("default_drive_id")
            if drive_id is None:
                raise UserError("请选择目标网盘与目录（或先在群设置里设置默认目录）")
            from_default = body.drive_id is None
            parent_id = body.parent_id if body.parent_id is not None else (
                rec.get("default_parent_id", "0") if from_default else "0")
            label = body.target_label if body.target_label is not None else (
                rec.get("default_target_label", "") if from_default else "")
            return await plugin.receiver.create_group_task(
                group_id=gid, post_id=pid, drive_id=drive_id, parent_id=parent_id, target_label=label,
                selected_item_ids=body.selected_item_ids, selected_empty_dirs=body.selected_empty_dirs,
                enable_auto_follow=body.enable_auto_follow, expected_revision=body.expected_revision,
            )
        return await guard(run)

    # ── 保种（rapid_group_seed.SeedManager） ──
    # 「我的保种」汇总是插件级的：不放在 /groups/... 下，避免被 /groups/{gid} 抢先匹配

    @router.get("/group-seeds")
    async def list_seeds():
        async def run():
            return {"seeds": svc().seed.summary()}
        return await guard(run)

    @router.post("/groups/{gid}/posts/{pid}/seed/claim")
    async def claim_seed(gid: str, pid: str, body: ClaimSeedBody):
        # 在自己网盘里按 (size, sha1) 认领同款文件，成为这个资源的保种者
        async def run():
            groups = known(gid)
            res = await groups.seed.claim(gid, pid, body.drive_id, body.folder_id)
            if isinstance(res, dict) and res.get("matched"):
                groups.sync.set_seed_stopped(gid, pid, False)
            return res
        return await guard(run)

    @router.put("/groups/{gid}/posts/{pid}/seed/paused")
    async def pause_seed(gid: str, pid: str, paused: bool = Query(...)):
        async def run():
            groups = known(gid)
            if groups.seed.get(gid, pid) is None:
                raise UserError("本机没有保种这个资源", 404)
            return groups.seed.set_paused(gid, pid, paused)
        return await guard(run)

    @router.delete("/groups/{gid}/posts/{pid}/seed")
    async def remove_seed(gid: str, pid: str):
        async def run():
            groups = known(gid)
            groups.seed.remove(gid, pid)
            groups.sync.set_seed_stopped(gid, pid, True)
            return Response(status_code=204)
        return await guard(run)

    # ── 连载同步（作者侧，rapid_group_sync.SyncManager） ──

    @router.get("/groups/{gid}/posts/{pid}/sync")
    async def get_sync_status(gid: str, pid: str):
        async def run():
            return known(gid).sync.status(gid, pid)
        return await guard(run)

    @router.post("/groups/{gid}/posts/{pid}/sync")
    async def sync_now(gid: str, pid: str):
        # 手动「同步更新」：旧宿主没有事件总线时只能走这里
        return await guard(lambda: known(gid).sync.sync_now(gid, pid))

    @router.put("/groups/{gid}/posts/{pid}/auto-sync")
    async def set_auto_sync(gid: str, pid: str, enabled: bool = Query(...)):
        return await guard(lambda: known(gid).sync.set_auto_sync(gid, pid, enabled))

    @router.put("/groups/{gid}/posts/{pid}/sync-config")
    async def set_sync_config(gid: str, pid: str, body: SyncConfigBody):
        return await guard(lambda: known(gid).sync.set_sync_config(
            gid, pid, auto_sync=body.auto_sync, poll_interval=body.poll_interval))

    # ── 群告警（连载同步失败等，存在 cache.json 的 alerts 里） ──

    @router.get("/groups/{gid}/alerts")
    async def list_alerts(gid: str):
        async def run():
            alerts = [a for a in known(gid).cache(gid)["alerts"] if isinstance(a, dict)]
            return {"alerts": list(reversed(alerts))}      # 新的在前
        return await guard(run)

    @router.delete("/groups/{gid}/alerts")
    async def clear_alerts(gid: str):
        async def run():
            groups = known(gid)
            cache = groups.cache(gid)
            if cache["alerts"]:
                cache["alerts"] = []
                groups._save_cache(gid)
            return Response(status_code=204)
        return await guard(run)

    # ── 发帖（作者侧，rapid_group_posts.PostManager） ──

    @router.post("/groups/{gid}/posts")
    async def publish_post(gid: str, body: PublishBody):
        return await guard(lambda: known(gid).publisher.publish(
            gid, drive_id=body.drive_id, parent_id=body.parent_id,
            items=[i.model_dump() for i in body.items], title=body.title,
            description=body.description, tags=body.tags, is_series=body.is_series,
            auto_sync=body.auto_sync, poll_interval=body.poll_interval))

    @router.post("/groups/{gid}/posts/from-share")
    async def publish_from_share(gid: str, body: FromShareBody):
        """2.19：复用本机已有普通分享的网盘源与文件记录发布到群。只读取文件的 path / size / sha1 / pickcode，
        分享密码 / mac_key / owner_secret / 链接密钥绝不进入发布流程或响应。"""
        async def run():
            groups = known(gid)
            shares = getattr(plugin, "shares", None)
            if shares is None:
                raise UserError("普通分享功能未启用", 503)
            rec = shares.shares.get(body.share_id) if isinstance(body.share_id, str) else None
            if not isinstance(rec, dict):
                raise UserError("分享不存在", 404)
            drive_id = rec.get("drive_id")
            if not isinstance(drive_id, int) or isinstance(drive_id, bool):
                raise UserError("这个分享缺少网盘信息，无法复用", 409)
            mapping = shares._load_items(body.share_id)
            files = [{k: e.get(k) for k in ("path", "size", "sha1", "pickcode", "file_id", "parent_id")}
                     for e in mapping.values()
                     if isinstance(e, dict) and e.get("drive_id", drive_id) == drive_id]
            if not files:
                raise UserError("本机没有这个分享的文件记录（可能已被清理），请改用文件浏览器发布", 409)
            return await groups.publisher.publish_files(
                gid, drive_id=drive_id, files=files, title=body.title, description=body.description,
                tags=body.tags, is_series=body.is_series, source_label=str(rec.get("title") or ""))
        return await guard(run)

    @router.put("/groups/{gid}/posts/{pid}/files")
    async def republish_post(gid: str, pid: str, body: RepublishBody):
        return await guard(lambda: known(gid).publisher.republish(
            gid, pid, drive_id=body.drive_id, parent_id=body.parent_id,
            items=[i.model_dump() for i in body.items] if body.items is not None else None,
            change_summary=body.change_summary))

    @router.patch("/groups/{gid}/posts/{pid}")
    async def edit_post(gid: str, pid: str, body: EditCardBody):
        return await guard(lambda: known(gid).publisher.edit_card(gid, pid, **body.model_dump()))

    @router.delete("/groups/{gid}/posts/{pid}")
    async def delete_post(gid: str, pid: str):
        async def run():
            await known(gid).publisher.delete(gid, pid)
            return Response(status_code=204)
        return await guard(run)

    @router.post("/groups/{gid}/posts/{pid}/report-invalid")
    async def report_invalid(gid: str, pid: str):
        return await guard(lambda: known(gid).publisher.report_invalid(gid, pid, True))

    @router.delete("/groups/{gid}/posts/{pid}/report-invalid")
    async def unreport_invalid(gid: str, pid: str):
        return await guard(lambda: known(gid).publisher.report_invalid(gid, pid, False))
