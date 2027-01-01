"""个人运行通知：只有「单资源自动追更完成」一种（设计 §4.2：115 登录失效由宿主 drive_health + notify 负责，不重复）。

宿主不给插件提供推送接口（事件总线对插件只开放订阅），所以由插件自己发：
- 配置存在 group_config.json 的 notify 字段：{"telegram": {enabled, token, chat_id, api_base}, "webhook": {enabled, url}}；
  对外视图不含 Token（只回 token_set），PUT 时 Token 传空串表示不修改。
- 判定追更任务：任务结束时已存台账里该帖子的 follow_task_id == task.id（手动秒存 / 远程 /save 不通知）。
- 发送复用 rapid_group_bot_net：独立 BotNet、只 sendMessage 不轮询，和群 Bot 共用同一 Token 也不会 409。
- task_listeners 是同步回调：这里只判定 + 起后台任务发送，发送失败只记日志。
"""

import asyncio
from typing import Any, Awaitable, Dict, List, Optional, Set

from rapid_common import UserError
from rapid_group_bot_net import BotApiError, BotNet, TelegramPoller
from rapid_group_bots import TG_CHAT_RE, TG_TOKEN_RE, BotManager

# 2.17：与群 Bot 共用同一套端点校验 / origin 比较 / 脱敏实现
_endpoint, _origin, _mask_url, _norm_chat = (BotManager._endpoint, BotManager._origin,
                                             BotManager._mask_url, BotManager._norm_chat)

# rapid_receive 的任务终态：done / cancelled / interrupted / auth_expired / failed。
# 取消与插件停用中断（interrupted）不通知；auth_expired / failed 照常通知并附原因。
SKIP_STATUSES = frozenset({"cancelled", "interrupted", "queued", "running"})


class FollowNotifier:
    def __init__(self, svc: Any, net: Optional[BotNet] = None):
        self.svc = svc
        self.log = svc.log
        self.net = net or BotNet(svc.log, svc.clock)
        self._tasks: Set[asyncio.Task] = set()
        self._closing = False

    # ── 生命周期 ──

    def start(self) -> None:
        self.svc.task_listeners.append(self.on_task_finished)

    async def close(self) -> None:
        self._closing = True
        tasks = list(self._tasks)
        for t in tasks:
            t.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
        self._tasks.clear()
        await self.net.close()

    # ── 配置 ──

    def _cfg(self) -> Dict[str, Any]:
        cfg = self.svc.gstore.load_config().get("notify")
        return cfg if isinstance(cfg, dict) else {}

    def public_config(self) -> Dict[str, Any]:
        cfg = self._cfg()
        tg, wh = dict(cfg.get("telegram") or {}), dict(cfg.get("webhook") or {})
        tg["token_set"] = bool(tg.pop("token", ""))
        # 2.17：地址里的 query token / userinfo 凭证不回显；Webhook 连路径一起脱敏（路径型密钥）
        if "api_base" in tg:
            tg["api_base"] = _mask_url(tg.get("api_base"))
        if "url" in wh:
            wh["url"] = _mask_url(wh.get("url"), mask_path=True)
        return {"telegram": tg, "webhook": wh}

    def configure(self, body: Dict[str, Any]) -> Dict[str, Any]:
        old = self._cfg()
        tg_in = dict(body.get("telegram")) if isinstance(body.get("telegram"), dict) else {}
        wh_in = dict(body.get("webhook")) if isinstance(body.get("webhook"), dict) else {}
        tg_old, wh_old = old.get("telegram") or {}, old.get("webhook") or {}
        # 2.17：前端把脱敏后的地址原样提交回来 = 没改：还原为已保存的真实地址；
        # Webhook 的 "/***" 占位与已保存地址不匹配（换了 host / origin）时报错，绝不沿用旧地址
        BotManager._restore_masked(((tg_in, tg_old, "api_base", False), (wh_in, wh_old, "url", True)))
        api_base = _endpoint(tg_in.get("api_base", tg_old.get("api_base", "")), "https", "http", "TG API 反代")
        new_token = str(tg_in.get("token") or "").strip()
        token = new_token or tg_old.get("token", "")                     # 空串 = 不修改
        enabled = bool(tg_in.get("enabled", tg_old.get("enabled")))
        if not new_token and token and _origin(api_base) != _origin(tg_old.get("api_base", "")):
            # 2.17：API 地址换了 origin：旧 Token 绝不发往新地址
            token = ""
            if enabled:
                raise UserError("修改了 TG API 地址，请重新填写 Bot Token（旧 Token 不会发往新地址）")
        tg = {"enabled": enabled, "token": token,
              "chat_id": _norm_chat(tg_in.get("chat_id", tg_old.get("chat_id", ""))),
              "api_base": api_base}
        if tg["enabled"]:
            if not TG_TOKEN_RE.match(token):
                raise UserError("TG Bot Token 格式不对（形如 123456:ABC…）")
            if not TG_CHAT_RE.match(tg["chat_id"]):
                raise UserError("接收通知的 TG chat_id 不合法（私聊填你自己的数字 ID）")
        wh = {"enabled": bool(wh_in.get("enabled", wh_old.get("enabled"))),
              "url": _endpoint(wh_in.get("url", wh_old.get("url", "")), "https", "http", "Webhook ",
                               lan_plain=True)}
        if wh["enabled"] and not wh["url"]:
            raise UserError("请填写 Webhook 地址")
        config = self.svc.gstore.load_config()
        config["notify"] = {"telegram": tg, "webhook": wh}
        self.svc.gstore.save_config(config)
        return self.public_config()

    # ── 判定 ──

    def _is_follow_task(self, task: Dict[str, Any]) -> bool:
        source = task.get("source") or {}
        gid, pid = source.get("group_id"), source.get("post_id")
        if not isinstance(gid, str) or not isinstance(pid, str):
            return False
        loader = getattr(self.svc.gstore, "load_saved_entry", None)
        entry = (
            loader(gid, pid, include_sha1s=False)
            if callable(loader)
            else self.svc.gstore.load_saved().get(f"{gid}:{pid}")
        )
        return isinstance(entry, dict) and entry.get("follow_task_id") == task.get("id")

    def build_message(self, task: Dict[str, Any], items: List[Dict[str, Any]]) -> Optional[str]:
        """→ 通知文本；不该通知时返回 None。"""
        status = task.get("status")
        if status in SKIP_STATUSES or "插件已停用" in str(task.get("message") or ""):
            return None
        ok = sum(1 for i in items if i.get("status") == "success")
        failed = sum(1 for i in items if i.get("status") not in ("success", "skipped", "pending"))
        if ok == 0 and failed == 0:
            return None                            # 全是已存在：没有新内容，不打扰
        source = task.get("source") or {}
        gid = source.get("group_id")
        profile = (self.svc.cache(gid).get("profile") or {}) if gid in self.svc.groups else {}
        group = profile.get("name") or gid
        title = task.get("title") or source.get("post_id")
        target = task.get("target") or {}
        where = target.get("label") or target.get("drive_name") or "上次的目录"
        head = "📺 自动追更完成" if failed == 0 else "📺 自动追更部分完成"
        lines = [f"{head}：群「{group}」的「{title}」(r{source.get('revision')})",
                 f"新增 {ok} 个文件已秒存到 {where}"]
        if failed:
            lines.append(f"{failed} 个文件未成功，可在秒传插件的接收任务里点「继续」重试")
        if status not in ("done", "completed", "success") and task.get("message"):
            lines.append(str(task["message"]))
        return "\n".join(lines)

    # ── 发送 ──

    def on_task_finished(self, task: Dict[str, Any], items: List[Dict[str, Any]]) -> None:
        if self._closing or not self._is_follow_task(task):
            return
        text = self.build_message(task, items)
        if text:
            self._spawn(self.send(text, {"event_type": "follow_done", "task_id": task.get("id"),
                                         "group_id": (task.get("source") or {}).get("group_id"),
                                         "post_id": (task.get("source") or {}).get("post_id")}))

    def _spawn(self, coro: Awaitable[Any]) -> None:
        task = asyncio.get_running_loop().create_task(coro)
        self._tasks.add(task)
        task.add_done_callback(self._tasks.discard)

    async def send(self, text: str, payload: Optional[Dict[str, Any]] = None) -> int:
        """发到全部已启用渠道；返回成功条数（「发送测试」也走这里）。"""
        cfg = self._cfg()
        tg, wh = cfg.get("telegram") or {}, cfg.get("webhook") or {}
        jobs: List[Awaitable[Any]] = []
        if tg.get("enabled") and tg.get("token") and tg.get("chat_id"):
            poller = TelegramPoller(self.net, tg["token"], tg.get("api_base", ""),
                                    handler=lambda *_: asyncio.sleep(0), offset_load=lambda: 0,
                                    offset_save=lambda _o: None, on_alert=lambda _m: None)
            jobs.append(poller.send_message(tg["chat_id"], text))
        if wh.get("enabled") and wh.get("url"):
            jobs.append(self.net.post_webhook(wh["url"], {"text": text, **(payload or {})}))
        sent = 0
        for res in await asyncio.gather(*jobs, return_exceptions=True):
            if isinstance(res, BaseException):
                self.log.warning(f"[RapidUpload] 追更通知发送失败: {getattr(res, 'message', type(res).__name__)}")
            else:
                sent += 1
        return sent

    async def test(self) -> Dict[str, Any]:
        cfg = self._cfg()
        if not any((cfg.get(k) or {}).get("enabled") for k in ("telegram", "webhook")):
            raise UserError("请先启用至少一个通知渠道")
        sent = await self.send("✅ DriveCat 秒传插件：追更通知测试", {"event_type": "test"})
        if not sent:
            raise UserError("发送失败，请检查 Token / chat_id / Webhook 地址（详情见插件日志）", 502)
        return {"sent": sent}
