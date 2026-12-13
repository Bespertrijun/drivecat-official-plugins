"""
Plugin Dev Runtime — 宿主阶段 1 能力的内存模拟数据（PluginContext 新方法背后的"宿主"）。

只为本地开发 / 单测：行为与真实宿主的返回结构、异常约定一致（LookupError / ValueError /
PermissionError / RuntimeError），数据是写死的示例，可在测试里直接改 MockHost 的属性。
不 import 任何 DriveCat 内部模块。
"""

import asyncio
import copy
import itertools
from datetime import datetime, timedelta, timezone
from typing import Any, Callable, Dict, List, Optional


def _iso(dt: datetime) -> str:
    return dt.isoformat()


def _now() -> datetime:
    return datetime.now(timezone.utc)


RETRY_MESSAGE = "手动重试，等待排队"  # 同宿主 task_retry.RETRY_MESSAGE


class MockHost:
    """DevRT 的"宿主数据库 + 服务"。drives 与 DevRT 的网盘列表同源。"""

    ACTIVE_STATUSES = ("pending", "running", "quota_pending", "deferred")

    def __init__(self, drives: List[Dict[str, Any]], drive_fs: Any = None):
        """drive_fs：按网盘 ID 取内存文件系统的函数（PluginContext.drive_fs）；也可直接给一个 MockDrive（所有网盘共用）。"""
        now = _now()
        self.drives = drives
        self.drive_fs = drive_fs if callable(drive_fs) else (lambda _drive_id, fs=drive_fs: fs)
        self.health = {
            d["id"]: {"status": "ok", "message": None, "since": _iso(now - timedelta(hours=3))} for d in drives
        }
        if len(drives) >= 3:
            third = drives[2]["id"]
            self.health[third] = {"status": "auth_expired", "message": "refresh_token 已失效，请重新授权",
                                  "since": _iso(now - timedelta(minutes=20))}
        self.quota = {
            d["id"]: {
                "date": now.date().isoformat(),
                "used_bytes": 123 * 1024**3 if d.get("drive_type") == "google" else 0,
                "limit_bytes": 750 * 1024**3 if d.get("drive_type") == "google" else None,
                "exhausted": False,
            }
            for d in drives
        }
        self.balance_rules = [{
            "id": 1, "name": "GDrive 均衡组", "strategy": "round_robin", "is_enabled": True,
            "members": [{"drive_id": d["id"], "drive_name": d["name"], "weight": 1, "is_enabled": True}
                        for d in drives if d.get("drive_type") == "google"][:2],
        }]
        t0 = now - timedelta(minutes=90)
        self.logs = []
        samples = [
            ("INFO", "SyncManager", "开始同步规则 #1「电影库」"),
            ("INFO", "UploadWorker", "上传完成 /downloads/a.mkv → 我的 GDrive A"),
            ("WARNING", "DriveHealth", "网盘#3(GDrive 团队盘) 凭证失效: refresh_token 已失效"),
            ("ERROR", "TransferManager", "转存失败 transfer-12: 目标网盘配额已满 https://example.com/api?token=<redacted>"),
            ("ERROR", "UploadWorker", "上传失败 upload-7: 网络超时"),
            ("INFO", "Scheduler", "执行定时任务 quota_reset"),
        ]
        for i in range(60):
            level, module, message = samples[i % len(samples)]
            ts = (t0 + timedelta(minutes=i * 1.5)).astimezone()
            self.logs.append({"timestamp": ts.strftime("%Y-%m-%d %H:%M:%S"), "level": level, "module": module,
                              "source": f"app.{module.lower()}", "message": f"{message}（#{i}）"})
        self.activity: List[Dict[str, Any]] = [
            self._item("upload-7", "upload", "b.mkv", "/downloads/b.mkv", "我的 GDrive A:/电影", "failed",
                       now - timedelta(minutes=30), error="网络超时", retry_count=3, origin_type="watcher"),
            self._item("upload-8", "upload", "c.mkv", "/downloads/c.mkv", "我的 GDrive A:/电影", "running",
                       now - timedelta(minutes=2)),
            self._item("transfer-12", "transfer", "d.mkv", "我的 115:/d.mkv", "我的 GDrive B:/", "failed",
                       now - timedelta(minutes=40), error="目标网盘配额已满", origin_type="manual"),
            self._item("batch-3", "batch", "动漫", "我的 115:/动漫", "我的 GDrive A:/动漫", "failed",
                       now - timedelta(hours=1), origin_type="sync",
                       batch={"kind": "sync_run", "phase": "ready", "name": "动漫同步", "files_total": 3,
                              "counts": {"success": 2, "failed": 1}}),
        ]
        self.batch_items = {
            3: [
                self._item("transfer-20", "transfer", "E01.mkv", "我的 115:/动漫/E01.mkv", "我的 GDrive A:/动漫",
                           "success", now - timedelta(hours=1), rel_path="E01.mkv"),
                self._item("transfer-21", "transfer", "E02.mkv", "我的 115:/动漫/E02.mkv", "我的 GDrive A:/动漫",
                           "success", now - timedelta(hours=1), rel_path="E02.mkv"),
                self._item("transfer-22", "transfer", "E03.mkv", "我的 115:/动漫/E03.mkv", "我的 GDrive A:/动漫",
                           "failed", now - timedelta(hours=1), error="源文件读取失败", rel_path="E03.mkv"),
            ],
        }
        self.sync_rules = [
            self._sync_rule(1, "电影库", True, "one_way"),
            self._sync_rule(2, "镜像备份", True, "mirror"),
            self._sync_rule(3, "旧规则（已停用）", False, "one_way"),
        ]
        self.watch_rules = [
            {"id": 1, "name": "下载目录", "is_enabled": True, "local_path": "/downloads", "exclude_patterns": "*.part",
             "delete_excluded": False, "existing_files_policy": "keep", "post_action": "keep", "archive_path": None},
            {"id": 2, "name": "上传后删除", "is_enabled": False, "local_path": "/tmp/up", "exclude_patterns": "",
             "delete_excluded": False, "existing_files_policy": "upload", "post_action": "delete",
             "archive_path": None},
        ]
        self.jobs = [
            {"id": "quota_reset", "name": "每日配额重置", "kind": "builtin", "trigger": "cron[hour='0']",
             "paused": False, "last_run_at": None, "last_error": None},
            {"id": "custom_cleanup", "name": "自定义清理脚本", "kind": "custom", "trigger": "cron[hour='3']",
             "paused": True, "last_run_at": None, "last_error": None},
            {"id": "sync_1", "name": "同步：电影库", "kind": "sync", "trigger": "cron[minute='*/30']",
             "paused": False, "last_run_at": None, "last_error": None},
        ]
        self._batch_seq = itertools.count(100)
        self._transfer_seq = itertools.count(500)
        self.event_publisher: Optional[Callable[[str, Dict[str, Any]], Any]] = None
        self.simulate_events = False

    # ── 构造示例数据 ──

    @staticmethod
    def _item(id_, task_type, filename, source, target, status, created, error=None, retry_count=0,
              origin_type="manual", rel_path=None, batch=None) -> Dict[str, Any]:
        return {
            "id": id_, "task_type": task_type, "filename": filename, "source": source, "target": target,
            "file_size": 1_000_000_000, "status": status, "error_message": error, "retry_count": retry_count,
            "origin_type": origin_type, "origin_label": "", "created_at": _iso(created),
            "completed_at": _iso(created + timedelta(minutes=1)) if status in ("success", "failed") else None,
            "rel_path": rel_path, "drive_name": None, "batch": batch,
        }

    def _sync_rule(self, id_, name, enabled, direction) -> Dict[str, Any]:
        src = self.drives[-1] if self.drives else {"id": 0, "name": "?"}
        dst = self.drives[0] if self.drives else {"id": 0, "name": "?"}
        return {"id": id_, "name": name, "is_enabled": enabled, "source_drive_id": src["id"],
                "source_drive_name": src["name"], "source_path": "/电影", "target_type": "drive",
                "target_drive_id": dst["id"], "balance_rule_id": None, "target_name": dst["name"],
                "target_path": "/电影", "sync_direction": direction, "sync_scope": "incremental",
                "cron_expr": "*/30 * * * *", "last_synced_at": None, "running": False}

    @staticmethod
    def _matches(item: Dict[str, Any], keyword: str) -> bool:
        """同宿主的活动搜索：文件名、来源 / 目标路径、子路径、网盘名都算。"""
        needle = keyword.lower()
        return any(needle in str(item.get(field) or "").lower()
                   for field in ("filename", "source", "target", "rel_path", "drive_name"))

    def _find_item(self, item_id: str) -> Dict[str, Any]:
        for item in self.activity:
            if item["id"] == item_id:
                return item
        for items in self.batch_items.values():
            for item in items:
                if item["id"] == item_id:
                    return item
        raise LookupError(item_id)

    @staticmethod
    def _finish_sync_later(rule: Dict[str, Any], delay: float = 1.0) -> None:
        """模拟的一轮同步约 1 秒后结束（期间再触发会得到 already_running）。"""
        def finish() -> None:
            rule.update(running=False, running_batch=None)

        try:
            asyncio.get_running_loop().call_later(delay, finish)
        except RuntimeError:
            finish()

    def _publish_later(self, name: str, data: Dict[str, Any], delay: float = 1.0) -> None:
        if not self.simulate_events or self.event_publisher is None:
            return
        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            return
        loop.call_later(delay, self.event_publisher, name, data)

    # ── drive.status.read ──

    def drives_health(self) -> Dict[str, Any]:
        result = {}
        for d in self.drives:
            state = self.health.get(d["id"]) or {"status": "unknown", "message": None, "since": None}
            if not d.get("is_active", True):
                state = {"status": "disabled", "message": None, "since": None}
            result[str(d["id"])] = {"id": d["id"], "name": d["name"], "drive_type": d["drive_type"],
                                    "is_active": d.get("is_active", True), **state}
        return result

    def daily_quota(self) -> Dict[str, Any]:
        result = {}
        for d in self.drives:
            q = dict(self.quota.get(d["id"]) or {})
            limit = q.get("limit_bytes")
            q["remaining_bytes"] = None if limit is None else max(0, limit - q.get("used_bytes", 0))
            result[str(d["id"])] = {"id": d["id"], "name": d["name"], "drive_type": d["drive_type"],
                                    "is_active": d.get("is_active", True), **q}
        return result

    # ── log.read ──

    def query_logs(self, level=None, module=None, keyword=None, start_time=None, end_time=None, limit=100,
                   cursor=None) -> Dict[str, Any]:
        limit = int(limit)
        if limit < 1:
            raise ValueError("limit 必须 >= 1")
        limit = min(limit, 500)
        levels = None
        if level:  # 同宿主：字符串可用逗号分隔多个级别
            items = level.split(",") if isinstance(level, str) else list(level)
            levels = {str(x).strip().upper() for x in items if str(x).strip()} or None
        for value, name in ((start_time, "start_time"), (end_time, "end_time")):
            if value:
                try:
                    datetime.strptime(value, "%Y-%m-%d %H:%M:%S")
                except ValueError:
                    raise ValueError(f"{name} 格式应为 YYYY-MM-DD HH:MM:SS") from None
        if start_time and end_time and start_time > end_time:
            raise ValueError("start_time 不能晚于 end_time")
        rows = [
            r for r in self.logs
            if (levels is None or r["level"] in levels)
            and (not module or r["module"] == module)
            and (not keyword or keyword.lower() in r["message"].lower())
            and (not start_time or r["timestamp"] >= start_time)
            and (not end_time or r["timestamp"] <= end_time)
        ]
        end = len(rows)
        if cursor:
            if not str(cursor).startswith("c:") or not str(cursor)[2:].isdigit():
                raise ValueError("cursor 无效")
            end = min(end, int(str(cursor)[2:]))
        start = max(0, end - limit)
        return {"items": copy.deepcopy(rows[start:end]), "has_more": start > 0,
                "next_cursor": f"c:{start}" if start > 0 else None, "truncated": False, "error": None}

    def log_modules(self) -> List[str]:
        return sorted({r["module"] for r in self.logs})

    # ── task.read ──

    def active_progress(self) -> List[Dict[str, Any]]:
        return [{"task_id": i["id"], "task_type": i["task_type"], "filename": i["filename"], "status": "running",
                 "progress": 0.42, "speed": 12_000_000, "bytes_done": 420_000_000, "bytes_total": 1_000_000_000}
                for i in self.activity if i["status"] == "running"]

    def list_activity(self, type=None, status=None, keyword="", limit=50, cursor=None) -> Dict[str, Any]:
        if type not in (None, "upload", "transfer"):
            raise ValueError("type 只能是 upload 或 transfer")
        limit = max(1, min(int(limit), 200))
        # 同宿主：upload 只要上传；transfer 是单个转存 + 批次
        kinds = {None: ("upload", "transfer", "batch"), "upload": ("upload",), "transfer": ("transfer", "batch")}[type]
        rows = sorted(self.activity, key=lambda i: i["created_at"], reverse=True)
        rows = [i for i in rows
                if i["task_type"] in kinds
                and (not status or i["status"] == status)
                and (not keyword or self._matches(i, keyword))]
        offset = int(cursor) if cursor and str(cursor).isdigit() else 0
        page = rows[offset:offset + limit]
        # 状态计数同宿主：按类型和关键词（不按状态），数的是任务（批次里的子任务也算），不数批次本身
        pool = [i for i in self.activity if i["task_type"] in kinds and i["task_type"] != "batch"]
        if "transfer" in kinds:
            pool += [child for children in self.batch_items.values() for child in children]
        counts: Dict[str, int] = {}
        for i in pool:
            if not keyword or self._matches(i, keyword):
                counts[i["status"]] = counts.get(i["status"], 0) + 1
        return {"items": copy.deepcopy(page),
                "next_cursor": str(offset + limit) if offset + limit < len(rows) else None,
                "status_counts": counts}

    def list_batch_items(self, batch_id: int, status=None, keyword="", offset=0, limit=50) -> Dict[str, Any]:
        if batch_id not in self.batch_items:
            raise LookupError(f"batch-{batch_id}")
        rows = [i for i in self.batch_items[batch_id]
                if (not status or i["status"] == status) and (not keyword or keyword in i["filename"])]
        rows.sort(key=lambda i: 0 if i["status"] in ("failed", "running") else 1)
        limit = max(1, min(int(limit), 200))
        return {"items": copy.deepcopy(rows[offset:offset + limit]), "total": len(rows)}

    # ── task.cancel / task.retry ──

    def cancel(self, item_id: str) -> str:
        item = self._find_item(item_id)
        if item["status"] not in self.ACTIVE_STATUSES:
            raise ValueError(f"{item_id} 当前状态 {item['status']}，不能取消")
        item["status"] = "cancelled"
        return "cancelled"

    def retry(self, item_id: str) -> None:
        if not item_id.startswith(("upload-", "transfer-")):
            raise ValueError("只能重试 upload-N / transfer-N")
        item = self._find_item(item_id)
        reason = self._retry_refusal(item)
        if reason:
            raise ValueError(reason)
        self._requeue(item)

    def _all_tasks(self):
        yield from (i for i in self.activity if i["task_type"] != "batch")
        for children in self.batch_items.values():
            yield from children

    def _retry_refusal(self, item: Dict[str, Any]) -> Optional[str]:
        """同宿主 task_retry 的拒绝条件（能模拟的部分）：只重试 failed；同一文件（同来源 + 同目标目录，
        末尾斜杠不计）已有进行中的任务时拒绝。上传的本地文件核对（大小 / 修改时间）DevRT 没有真实文件，不模拟。"""
        if item["status"] != "failed":
            return f"只能重试失败的任务（当前状态 {item['status']}）"

        def folder(path: Any) -> str:
            return str(path or "").rstrip("/") or "/"

        for other in self._all_tasks():
            if (other is not item and other["task_type"] == item["task_type"]
                    and other["status"] in self.ACTIVE_STATUSES
                    and other["source"] == item["source"] and folder(other["target"]) == folder(item["target"])):
                return f"同一文件已有进行中的任务 {other['id']}"
        return None

    @staticmethod
    def _requeue(item: Dict[str, Any]) -> None:
        """同宿主 task_retry._requeue：重新排队，清掉上一轮的失败信息与重试次数。"""
        item.update(status="quota_pending", error_message=RETRY_MESSAGE, retry_count=0, completed_at=None)

    def retry_batch(self, batch_id: int) -> Dict[str, Any]:
        if batch_id not in self.batch_items:
            raise LookupError(f"batch-{batch_id}")
        retried, skipped = [], []
        for item in self.batch_items[batch_id]:
            if item["status"] != "failed":  # 同宿主：只看失败的子任务，其他状态不算 skipped
                continue
            reason = self._retry_refusal(item)
            if reason:
                skipped.append({"id": item["id"], "reason": reason})
            else:
                self._requeue(item)
                retried.append(item["id"])
        return {"batch_id": f"batch-{batch_id}", "retried_count": len(retried), "retried": retried[:50],
                "skipped_count": len(skipped), "skipped": skipped[:50]}

    # ── transfer.create ──

    async def create_transfer(self, source_drive_id, target_drive_id, source_path, target_path, label) -> Dict:
        ids = {d["id"] for d in self.drives}
        for value, name in ((source_drive_id, "源"), (target_drive_id, "目标")):
            if int(value) not in ids:
                raise LookupError(f"{name}网盘#{value} 不存在")
        if int(source_drive_id) == int(target_drive_id):
            raise ValueError("源网盘与目标网盘不能相同")
        for value, name in ((source_path, "source_path"), (target_path, "target_path")):
            if not isinstance(value, str) or not value.startswith("/"):
                raise ValueError(f"{name} 必须是以 / 开头的绝对路径: {value!r}")
        fs = self.drive_fs(int(source_drive_id))
        info = await fs.find_by_path(source_path) if fs is not None else None
        if info is None:
            raise LookupError(f"源文件不存在: {source_path}")
        if info.is_dir:
            raise ValueError(f"源路径是目录，暂不支持文件夹转存: {source_path}")
        task_id = next(self._transfer_seq)
        self.activity.append(self._item(f"transfer-{task_id}", "transfer", info.name, source_path, target_path,
                                        "pending", _now(), origin_type="plugin"))
        self._publish_later("after_transfer", {"task_id": task_id, "filename": info.name, "source_path": source_path,
                                               "target_path": target_path, "origin_type": "plugin",
                                               "origin_label": label})
        return {"id": f"transfer-{task_id}", "task_id": task_id, "status": "pending", "filename": info.name,
                "file_size": info.size, "source_path": source_path, "target_path": target_path.rstrip("/") or "/",
                "origin_label": label}

    # ── sync.run ──

    def trigger_sync(self, rule_id: int, allow_disabled: bool) -> Dict[str, Any]:
        rule = next((r for r in self.sync_rules if r["id"] == rule_id), None)
        if rule is None:
            raise LookupError(f"Sync rule#{rule_id} not found")
        if not rule["is_enabled"] and not allow_disabled:
            raise ValueError(f"同步规则#{rule_id}（{rule['name']}）已停用；确需运行请传 allow_disabled=True")
        if rule["running"]:  # 同宿主：同一规则同一时间只跑一轮，返回正在跑的那一轮
            running = rule.get("running_batch")
            return {"rule_id": rule_id, "status": "already_running",
                    "batch_id": f"batch-{running}" if running else None}
        batch_id = next(self._batch_seq)
        self.batch_items[batch_id] = []
        rule.update(running=True, running_batch=batch_id)
        self._finish_sync_later(rule)
        self._publish_later("after_sync", {"batch_id": batch_id, "kind": "sync_run", "name": rule["name"],
                                           "sync_rule_id": rule_id, "success_count": 2, "failed_count": 0,
                                           "total_files": 2, "deferred_count": 0})
        return {"rule_id": rule_id, "status": "started", "batch_id": f"batch-{batch_id}"}

    # ── watcher.toggle ──

    def watcher_status(self) -> Dict[str, Any]:
        active = [r["id"] for r in self.watch_rules if r["is_enabled"]]
        return {"active_watchers": len(active), "active_rule_ids": active, "queue_size": 0, "worker_running": True}

    def watch_rules_view(self) -> List[Dict[str, Any]]:
        drive = self.drives[0] if self.drives else {"id": 0, "name": "?"}
        return [{**copy.deepcopy(r), "active": r["is_enabled"],
                 "targets": [{"id": r["id"], "target_type": "drive", "drive_id": drive["id"], "balance_rule_id": None,
                              "target_name": drive["name"], "remote_path": "/上传", "is_enabled": True}]}
                for r in self.watch_rules]

    def set_watch(self, rule_id: int, enabled: bool) -> Dict[str, Any]:
        rule = next((r for r in self.watch_rules if r["id"] == rule_id), None)
        if rule is None:
            raise LookupError(f"Watch rule#{rule_id} not found")
        changed = rule["is_enabled"] != enabled
        rule["is_enabled"] = enabled
        return {"rule_id": rule_id, "is_enabled": enabled, "changed": changed, "active": enabled}

    # ── scheduler.control ──

    def jobs_view(self) -> List[Dict[str, Any]]:
        return [{**copy.deepcopy(j), "next_run_time": None if j["paused"] else _iso(_now() + timedelta(hours=1)),
                 "controllable": j["kind"] in ("builtin", "custom")} for j in self.jobs]

    def control_job(self, job_id: str, action: str) -> Dict[str, Any]:
        job = next((j for j in self.jobs if j["id"] == job_id), None)
        if job is None:
            raise LookupError(f"Job '{job_id}' not found")
        if job["kind"] not in ("builtin", "custom"):
            hint = "，同步请用 trigger_sync" if job["kind"] == "sync" else ""
            raise PermissionError(f"定时任务 '{job_id}'（{job['kind']}）只读{hint}")
        if action == "trigger" and job["paused"]:
            raise ValueError(f"Job '{job_id}' is paused; resume it first")
        if action == "pause":
            job["paused"] = True
        elif action == "resume":
            job["paused"] = False
        else:
            job["last_run_at"] = _iso(_now())
        return {"id": job_id, "kind": job["kind"], "action": action, "ok": True, "requested_at": _iso(_now())}
