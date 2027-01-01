"""群组的本地持久化（全部在 FileProxy 沙箱 plugin_data/{plugin_id}/ 内，复用 JsonStore 的原子写与损坏隔离）。

- groups_index.json                    我创建 / 加入的群：成员凭证、群密钥（私密！）与本地配置
- groups/{gid}/cache.json              解密后的群资料 / 公告、帖子卡片、成员昵称、posts_ver 等（可由全量同步重建）
- groups/{gid}/manifests/{pid}.json    按需缓存的已解密清单 {revision, author_member_id, manifest}
- groups/{gid}/seeding/{pid}.json      本机保种映射 {revision, item_count, paused, items: {item_id: {...}}}
- groups/{gid}/series/{pid}.json       发布者本地的连载源坐标（next_item_id 只增不减）
- groups/{gid}/bot_bindings.json       （仅群主）已核验的外部账号 {"tg:<uid>": member_id, "qq:<uin>": member_id}
- group_saved.json                     接收侧已存台账 {"<gid>:<pid>": {...}}

凭证备份：用户口令经 scrypt 派生密钥，AES-256-GCM 加密导出 / 导入 groups_index 的核心凭证。
"""

import base64
import binascii
import hashlib
import json
import os
import re
import time
from typing import Any, Dict, List, Optional, Tuple

from cryptography.exceptions import InvalidTag
from cryptography.hazmat.primitives.ciphers.aead import AESGCM

import rapid_crypto as rc
import rapid_group_crypto as gc
from rapid_store import JsonStore, safe_name

INDEX_FILE = "groups_index.json"
SAVED_FILE = "group_saved.json"
SAVED_META_FILE = "group_saved_meta.json"  # 单帖已存台账元数据（独立于可删除条目：clear_gen / intent_gen）
SAVED_KIND = "saved"                       # groups/{gid}/saved/{pid}.<digest>.json：内容寻址的单帖 SHA1 旁路文件
_SIDECAR_NAME_RE = re.compile(r"[A-Za-z0-9_-]{1,64}(?:\.[0-9a-f]{16})?\.json")
_VERSIONED_SIDECAR_RE = re.compile(r"[A-Za-z0-9_-]{1,64}\.[0-9a-f]{16}\.json")
_HEX64_RE = re.compile(r"[0-9a-f]{64}")
CONFIG_FILE = "group_config.json"          # 建群口令（按 Relay）、个人通知渠道等群组相关的插件级配置
GROUP_DIR = "groups"
# 2.6：verifying = 恢复 / 覆盖导入的凭证尚未与 Relay 核验（群资料可解密后才转为 active）
GROUP_STATES = ("active", "pending", "verifying", "kicked", "left", "rejected", "dissolved", "not_found")

BACKUP_FORMAT = "dc115g-backup-v1"
BACKUP_AAD = b"dc115g-backup-v1"
SCRYPT_N, SCRYPT_R, SCRYPT_P = 2 ** 15, 8, 1
MAX_BACKUP_CHARS = 2 * 1024 * 1024
MIN_PASSPHRASE_CHARS = 8
_BACKUP_FIELDS = ("group_id", "relay", "member_id", "member_secret", "key_b64u", "role", "nickname", "joined_at")


def group_problem(group_id: Any, rec: Any) -> Optional[str]:
    """groups_index.json 里的一条记录缺了运行必需的字段时返回原因（跳过它，不让插件加载失败）。"""
    if not gc.is_ident(group_id):
        return "群 ID 不合法"
    if not isinstance(rec, dict) or rec.get("group_id") != group_id:
        return "记录不完整"
    if not gc.is_ident(rec.get("member_id")):
        return "member_id 不合法"
    if not isinstance(rec.get("member_secret"), str) or not rec["member_secret"]:
        return "缺少 member_secret"
    if not gc.is_group_key_b64u(rec.get("key_b64u")):
        return "群密钥损坏"
    relay = rec.get("relay")
    if not isinstance(relay, str) or not rc._valid_relay_url(relay):
        return "Relay 地址不合法"
    if rec.get("status") not in GROUP_STATES:
        return "状态不合法"
    return None


class GroupStore:
    def __init__(self, store: JsonStore, logger: Any):
        self.store = store
        self.log = logger
        self._saved_summary_cache: Optional[Tuple[Optional[Tuple[int, int]], Dict[str, Dict[str, Any]]]] = None
        self._saved_meta_cache: Optional[Tuple[Optional[Tuple[int, int]], Dict[str, Dict[str, int]]]] = None
        self._sidecar_digest: Dict[str, str] = {}
        self._sidecar_written_stat: Dict[str, Tuple[str, str, Optional[Tuple[int, int]]]] = {}

    # ── 索引 ──

    def load_index(self) -> Dict[str, Dict[str, Any]]:
        raw = self.store.read(INDEX_FILE, {}, expect=dict)
        groups = raw.get("groups") if isinstance(raw.get("groups"), dict) else {}
        out: Dict[str, Dict[str, Any]] = {}
        bad: List[str] = []
        for gid, rec in groups.items():
            problem = group_problem(gid, rec)
            if problem:
                bad.append(f"{str(gid)[:20]}（{problem}）")
                continue
            out[gid] = rec
        if bad:
            self.store.quarantine(INDEX_FILE, f"有 {len(bad)} 条群记录不完整", keep_original=True)
            self.log.warning(f"[RapidUpload] 已跳过不完整的群记录：{'、'.join(bad[:20])}")
        return out

    def save_index(self, groups: Dict[str, Dict[str, Any]]) -> None:
        self.store.write(INDEX_FILE, {"version": 1, "groups": groups})

    # ── 每群文件 ──

    @staticmethod
    def _gdir(group_id: str) -> str:
        return f"{GROUP_DIR}/{safe_name(group_id)}"

    def load_cache(self, group_id: str) -> Dict[str, Any]:
        cache = self.store.read(f"{self._gdir(group_id)}/cache.json", {}, expect=dict)
        for key, default in (("posts", {}), ("members", {}), ("online", {}), ("alerts", []),
                             ("max_rev", {}), ("info", {})):
            if not isinstance(cache.get(key), type(default)):
                cache[key] = default
        if not isinstance(cache.get("profile"), dict):
            cache["profile"] = None
        for key in ("posts_ver", "profile_version"):
            if not rc.is_int(cache.get(key)):
                cache[key] = 0
        return cache

    def save_cache(self, group_id: str, cache: Dict[str, Any]) -> None:
        self.store.write(f"{self._gdir(group_id)}/cache.json", cache)

    def _post_file(self, group_id: str, kind: str, post_id: str) -> str:
        return f"{self._gdir(group_id)}/{kind}/{safe_name(post_id)}.json"

    def load_post_file(self, group_id: str, kind: str, post_id: str) -> Optional[Dict[str, Any]]:
        return self.store.read(self._post_file(group_id, kind, post_id), None, expect=dict)

    def save_post_file(self, group_id: str, kind: str, post_id: str, data: Dict[str, Any]) -> None:
        self.store.write(self._post_file(group_id, kind, post_id), data)

    def delete_post_file(self, group_id: str, kind: str, post_id: str) -> None:
        self.store.delete(self._post_file(group_id, kind, post_id))

    def stat_post_file(self, group_id: str, kind: str, post_id: str) -> Optional[Tuple[int, int]]:
        """只做一次 os.stat 返回 (mtime_ns, size)，不读文件内容。不存在返回 None。"""
        try:
            st = self.store._path(self._post_file(group_id, kind, post_id)).stat()
        except OSError:
            return None
        return (st.st_mtime_ns, st.st_size)

    def touch_post_file(self, group_id: str, kind: str, post_id: str, *, now: Optional[float] = None) -> None:
        """刷新缓存文件访问/修改时间，供 manifests 2 小时 TTL 续期。"""
        try:
            path = self.store._path(self._post_file(group_id, kind, post_id))
            if path.is_file():
                os.utime(path, None if now is None else (now, now))
        except OSError:
            pass

    def prune_expired_manifests(
        self,
        ttl_seconds: float,
        *,
        now: Optional[float] = None,
        keep: Optional[set] = None,
    ) -> int:
        """按时间清理超过 ttl_seconds 未访问/未修改的 manifests 缓存文件（纯缓存，删后可重拉）。"""
        root = self.store._path(GROUP_DIR)
        if not root.is_dir():
            return 0
        ts_now = time.time() if now is None else float(now)
        keep_set = keep or set()
        removed = 0
        try:
            gdirs = list(root.iterdir())
        except OSError:
            return 0
        for gdir in gdirs:
            if not gdir.is_dir():
                continue
            gid = gdir.name
            mdir = gdir / "manifests"
            if not mdir.is_dir():
                continue
            try:
                files = list(mdir.iterdir())
            except OSError:
                continue
            for path in files:
                if not (path.is_file() and path.suffix == ".json" and gc.is_ident(path.stem)):
                    continue
                if (gid, path.stem) in keep_set:
                    continue
                try:
                    st = path.stat()
                except OSError:
                    continue
                if ts_now - st.st_mtime > ttl_seconds:
                    try:
                        path.unlink()
                        removed += 1
                    except OSError:
                        pass
        return removed

    def list_post_files(self, group_id: str, kind: str) -> List[str]:
        """某个群某类文件对应的 post_id 列表（损坏 / 非法文件名忽略）。"""
        folder = self.store._path(f"{self._gdir(group_id)}/{kind}")
        if not folder.is_dir():
            return []
        out = []
        for path in folder.iterdir():
            if path.is_file() and path.suffix == ".json" and gc.is_ident(path.stem):
                out.append(path.stem)
        return sorted(out)

    def load_bindings(self, group_id: str) -> Dict[str, str]:
        data = self.store.read(f"{self._gdir(group_id)}/bot_bindings.json", {}, expect=dict)
        return {k: v for k, v in data.items() if isinstance(k, str) and gc.is_ident(v)}

    def save_bindings(self, group_id: str, bindings: Dict[str, str]) -> None:
        self.store.write(f"{self._gdir(group_id)}/bot_bindings.json", bindings)

    def delete_group(self, group_id: str) -> None:
        """删掉该群的全部本地缓存文件（凭证在索引里，由调用方处理）。"""
        root = self.store._path(self._gdir(group_id))
        if not root.exists():
            return
        for path in sorted(root.rglob("*"), key=lambda p: len(p.parts), reverse=True):
            try:
                if path.is_dir():
                    path.rmdir()
                else:
                    path.unlink()
            except OSError as exc:
                self.log.warning(f"[RapidUpload] 删除群缓存 {path.name} 失败: {exc}")
        try:
            root.rmdir()
        except OSError:
            pass

    # ── 已存台账（总表 group_saved.json 只存轻量摘要，大块 SHA1 按内容摘要写到 groups/{gid}/saved/{pid}.<hash>.json） ──

    @staticmethod
    def _parse_saved_key(key: str) -> Optional[Tuple[str, str]]:
        if not isinstance(key, str) or ":" not in key:
            return None
        gid, sep, pid = key.partition(":")
        if not sep or not gc.is_ident(gid) or not gc.is_ident(pid):
            return None
        return gid, pid

    @staticmethod
    def _sidecar_digest_of(payload: Dict[str, Any]) -> str:
        encoded = json.dumps(payload, ensure_ascii=False, separators=(",", ":"), sort_keys=True)
        return hashlib.sha256(encoded.encode("utf-8")).hexdigest()

    def _sidecar_rel(self, gid: str, filename: str) -> str:
        if not isinstance(filename, str) or not _SIDECAR_NAME_RE.fullmatch(filename):
            raise ValueError(f"非法旁路文件名: {filename!r}")
        return f"{self._gdir(gid)}/{SAVED_KIND}/{filename}"

    def _saved_file_stat(self) -> Optional[Tuple[int, int]]:
        try:
            st = self.store._path(SAVED_FILE).stat()
        except OSError:
            return None
        return (st.st_mtime_ns, st.st_size)

    def _get_saved_cache(self) -> Dict[str, Dict[str, Any]]:
        """内部只读缓存视图：命中 stat 缓存时 O(1) 返回引用，避免单帖查询付出 O(P) 全表拷贝。"""
        st = self._saved_file_stat()
        if self._saved_summary_cache is not None and self._saved_summary_cache[0] == st:
            return self._saved_summary_cache[1]
        data = self.store.read(SAVED_FILE, {}, expect=dict)
        clean = {k: v for k, v in data.items() if isinstance(k, str) and isinstance(v, dict)}
        self._saved_summary_cache = (self._saved_file_stat(), clean)
        return clean

    def _read_saved_raw(self) -> Dict[str, Dict[str, Any]]:
        return {k: dict(v) for k, v in self._get_saved_cache().items()}

    def _write_saved_raw(self, summaries: Dict[str, Dict[str, Any]]) -> None:
        try:
            self.store.write(SAVED_FILE, summaries)
        except Exception:
            self._saved_summary_cache = None
            raise
        self._saved_summary_cache = (self._saved_file_stat(), {k: dict(v) for k, v in summaries.items()})

    def stat_saved_sidecar(self, gid: str, pid: str, entry: Dict[str, Any]) -> Optional[Tuple[int, int]]:
        """只做一次 os.stat 检查单帖旁路文件（兼容版本化文件名与旧 {pid}.json）。"""
        filename = entry.get("sidecar_file") if isinstance(entry.get("sidecar_file"), str) else f"{safe_name(pid)}.json"
        if not _SIDECAR_NAME_RE.fullmatch(filename):
            return None
        try:
            st = self.store._path(self._sidecar_rel(gid, filename)).stat()
        except OSError:
            return None
        return (st.st_mtime_ns, st.st_size)

    def _cleanup_post_sidecars(self, gid: str, pid: str, *, keep_file: Optional[str] = None) -> None:
        """总表切换成功后，清理同帖已被替代的旧旁路文件（含旧版 {pid}.json 与历史版本化文件）。"""
        sdir = self.store._path(f"{self._gdir(gid)}/{SAVED_KIND}")
        if not sdir.is_dir():
            return
        safe_pid = safe_name(pid)
        prefix = f"{safe_pid}."
        legacy = f"{safe_pid}.json"
        try:
            for p in list(sdir.iterdir()):
                if not p.is_file():
                    continue
                name = p.name
                if name == keep_file:
                    continue
                # P0-2：仅匹配精确旧名 {pid}.json 或内容寻址版本化文件名 {pid}.{16hex}.json，绝不误删 {pid}.backup.json 等其他文件
                if name == legacy or (name.startswith(prefix) and _VERSIONED_SIDECAR_RE.fullmatch(name)):
                    try:
                        p.unlink()
                    except OSError:
                        pass
        except OSError:
            pass

    def _prepare_sidecar(self, gid: str, pid: str, entry: Dict[str, Any]) -> Tuple[Dict[str, Any], Optional[str]]:
        """两阶段原子切换第一步：先写新内容寻址旁路文件（绝不覆盖旧旁路），返回轻量摘要与新文件名。"""
        summary = dict(entry)
        was_corrupt = bool(summary.pop("sidecar_corrupt", False))
        raw_saved = summary.pop("saved_sha1s", None)
        raw_skipped = summary.pop("skipped_sha1s", None)
        payload: Dict[str, Any] = {}
        if raw_saved is not None:
            payload["saved_sha1s"] = list(raw_saved) if isinstance(raw_saved, list) else raw_saved
            summary["saved_count"] = len(raw_saved) if isinstance(raw_saved, list) else 0
        else:
            summary.setdefault("saved_count", 0)
        if raw_skipped is not None:
            payload["skipped_sha1s"] = list(raw_skipped) if isinstance(raw_skipped, list) else raw_skipped
            summary["skipped_count"] = len(raw_skipped) if isinstance(raw_skipped, list) else 0
        else:
            summary.pop("skipped_count", None)
        key = f"{gid}:{pid}"
        if payload:
            digest = self._sidecar_digest_of(payload)
            filename = f"{safe_name(pid)}.{digest[:16]}.json"
            rel = self._sidecar_rel(gid, filename)
            path = self.store._path(rel)
            cur_stat: Optional[Tuple[int, int]] = None
            try:
                st = path.stat()
                cur_stat = (st.st_mtime_ns, st.st_size)
            except OSError:
                cur_stat = None
            cached_meta = self._sidecar_written_stat.get(key)
            # 仅当目标文件存在、未标记损坏、且磁盘 stat 与本进程写入记录完全一致时才跳过重写；
            # 若同进程内磁盘旁路曾被篡改或修复写入，必须重新原子落盘
            can_skip = (
                not was_corrupt
                and cur_stat is not None
                and cached_meta is not None
                and cached_meta == (filename, digest, cur_stat)
            )
            if not can_skip:
                self.store.write(rel, payload)
                try:
                    st2 = path.stat()
                    new_stat: Optional[Tuple[int, int]] = (st2.st_mtime_ns, st2.st_size)
                except OSError:
                    new_stat = None
                self._sidecar_digest[key] = digest
                self._sidecar_written_stat[key] = (filename, digest, new_stat)
            summary["sha1s_external"] = True
            summary["sidecar_file"] = filename
            summary["sidecar_digest"] = digest
            return summary, filename
        summary.pop("sha1s_external", None)
        summary.pop("sidecar_file", None)
        summary.pop("sidecar_digest", None)
        self._sidecar_digest.pop(key, None)
        self._sidecar_written_stat.pop(key, None)
        return summary, None

    def _hydrate_entry(self, key: str, entry: Dict[str, Any]) -> Dict[str, Any]:
        out = dict(entry)
        if not out.get("sha1s_external"):
            return out
        parsed = self._parse_saved_key(key)
        if parsed is None:
            return out
        gid, pid = parsed
        raw_filename = out.get("sidecar_file")
        filename = raw_filename if isinstance(raw_filename, str) else f"{safe_name(pid)}.json"
        if not _SIDECAR_NAME_RE.fullmatch(filename):
            out["sidecar_corrupt"] = True
            self._sidecar_digest.pop(key, None)
            self._sidecar_written_stat.pop(key, None)
            self.log.warning(f"[RapidUpload] 群组已存台账 {key} 旁路文件名非法: {filename!r}")
            return out
        sidecar = self.store.read(self._sidecar_rel(gid, filename), None, expect=dict)
        if not isinstance(sidecar, dict):
            out["sidecar_corrupt"] = True
            self._sidecar_digest.pop(key, None)
            self._sidecar_written_stat.pop(key, None)
            self.log.warning(f"[RapidUpload] 群组已存台账 {key} 旁路文件 {filename} 缺失或损坏")
            return out
        expected_digest = out.get("sidecar_digest")
        if isinstance(expected_digest, str) and expected_digest:
            actual_digest = self._sidecar_digest_of(sidecar)
            if actual_digest != expected_digest:
                out["sidecar_corrupt"] = True
                self._sidecar_digest.pop(key, None)
                self._sidecar_written_stat.pop(key, None)
                self.log.warning(f"[RapidUpload] 群组已存台账 {key} 旁路文件 {filename} 摘要不匹配，已阻断消费")
                return out
        if (rc.is_int(out.get("saved_count")) and out["saved_count"] > 0 and "saved_sha1s" not in sidecar) or (
                rc.is_int(out.get("skipped_count")) and out["skipped_count"] > 0 and "skipped_sha1s" not in sidecar):
            out["sidecar_corrupt"] = True
            self._sidecar_digest.pop(key, None)
            self._sidecar_written_stat.pop(key, None)
            self.log.warning(f"[RapidUpload] 群组已存台账 {key} 旁路文件 {filename} 缺少预期 SHA1 列表")
            return out
        if "saved_sha1s" in sidecar and "saved_sha1s" not in out:
            v = sidecar["saved_sha1s"]
            out["saved_sha1s"] = list(v) if isinstance(v, list) else v
        if "skipped_sha1s" in sidecar and "skipped_sha1s" not in out:
            v = sidecar["skipped_sha1s"]
            out["skipped_sha1s"] = list(v) if isinstance(v, list) else v
        return out

    def _read_saved_trusted(self) -> Tuple[bool, Dict[str, Dict[str, Any]]]:
        """P0-R1 / P0-2 / R4-P0-1：仅当 group_saved.json 真实存在、解析成功且全部键、值结构及旁路指针
        与摘要完全一致合法时返回 trusted=True；明确区分合法旧格式（无 sidecar_file 且无 sidecar_digest）
        与新格式（sidecar_file 与 sidecar_digest 成对出现且 sidecar_file == "{pid}.{digest[:16]}.json"），
        任何字段残缺或指针/摘要不一致均返回 trusted=False，绝不触发孤立旁路回收。"""
        path = self.store._path(SAVED_FILE)
        if not path.is_file():
            return False, {}
        try:
            raw = json.loads(path.read_bytes().decode("utf-8"))
        except (OSError, UnicodeDecodeError, ValueError):
            return False, {}
        if not isinstance(raw, dict):
            return False, {}
        valid_markers = ("saved_revision", "revision", "saved_sha1s", "skipped_sha1s",
                         "sha1s_external", "manual_marked", "last_saved_at", "saved_at")
        for k, v in raw.items():
            if not isinstance(k, str) or not isinstance(v, dict):
                return False, {}
            parsed = self._parse_saved_key(k)
            if parsed is None:
                return False, {}
            if not any(m in v for m in valid_markers):
                return False, {}
            ext_flag = v.get("sha1s_external")
            has_sf_key = "sidecar_file" in v
            has_sd_key = "sidecar_digest" in v
            if "sha1s_external" in v and not isinstance(ext_flag, bool):
                return False, {}
            if (has_sf_key or has_sd_key) and ext_flag is not True:
                return False, {}  # 存在旁路指针/摘要字段但 sha1s_external 缺失或非严格 True：结构异常，停止全局回收
            if (rc.is_int(v.get("saved_count")) and v["saved_count"] > 0 and "saved_sha1s" not in v and ext_flag is not True) or (
                    rc.is_int(v.get("skipped_count")) and v["skipped_count"] > 0 and "skipped_sha1s" not in v and ext_flag is not True):
                return False, {}  # 有外置计数却无内嵌列表且非外置标记：疑似标记丢失，停止全局回收
            if ext_flag is True:
                _, pid = parsed
                safe_pid = safe_name(pid)
                if not has_sf_key and not has_sd_key:
                    continue  # 合法旧格式外置条目（无 sidecar_file 且无 sidecar_digest，指向 {pid}.json）
                if not (has_sf_key and has_sd_key):
                    return False, {}  # 新格式单字段缺失（残缺指针）
                sf, sd = v["sidecar_file"], v["sidecar_digest"]
                if not isinstance(sf, str) or not isinstance(sd, str):
                    return False, {}
                if not _HEX64_RE.fullmatch(sd):
                    return False, {}
                if sf != f"{safe_pid}.{sd[:16]}.json":
                    return False, {}  # 文件名中的 16 位前缀与完整摘要不一致
        return True, raw

    def migrate_saved_if_needed(self) -> int:
        """P1-6 / P0-5B / P0-R1 / P0-2 / R4-P0-1：启动自动迁移旧格式 group_saved.json（内嵌 SHA1 或无摘要旧旁路）；
        仅当主表完整可信、不存在未清理的 .corrupt-* 隔离备份、且全部外置条目的引用旁路均实际存在于磁盘时，
        才回收未被引用的版本化孤立旁路。"""
        trusted, _raw_trusted = self._read_saved_trusted()
        if not trusted:
            return 0
        cached = self._get_saved_cache()
        migrated = 0
        has_untrusted_ext = False
        summaries = dict(cached)
        cleanup_targets: List[Tuple[str, str, Optional[str]]] = []
        for key, raw in list(cached.items()):
            parsed = self._parse_saved_key(key)
            if parsed is None or not isinstance(raw, dict):
                continue
            gid, pid = parsed
            has_inline = "saved_sha1s" in raw or "skipped_sha1s" in raw
            is_legacy_ext = bool(raw.get("sha1s_external")) and not (
                isinstance(raw.get("sidecar_file"), str) and isinstance(raw.get("sidecar_digest"), str)
            )
            if not has_inline and not is_legacy_ext:
                continue
            full = self._hydrate_entry(key, raw) if is_legacy_ext else dict(raw)
            if full.get("sidecar_corrupt"):
                has_untrusted_ext = True
                continue  # 损坏旧旁路保持原样供上层告警阻断，绝不静默清空或触发全局回收
            summary, keep_file = self._prepare_sidecar(gid, pid, full)
            summaries[key] = summary
            cleanup_targets.append((gid, pid, keep_file))
            migrated += 1
        if migrated > 0:
            self._write_saved_raw(summaries)
            for gid, pid, keep_file in cleanup_targets:
                self._cleanup_post_sidecars(gid, pid, keep_file=keep_file)
        # P0-2 / R4-P0-1：存在 .corrupt-* 隔离备份或损坏外置记录时停止全局孤立旁路回收
        if has_untrusted_ext or any(self.store.root.glob(f"{SAVED_FILE}.corrupt-*")):
            return migrated
        referenced: Dict[str, set] = {}
        for key, entry in summaries.items():
            parsed = self._parse_saved_key(key)
            if parsed is None or not isinstance(entry, dict):
                continue
            gid, pid = parsed
            if ("sidecar_file" in entry or "sidecar_digest" in entry) and entry.get("sha1s_external") is not True:
                return migrated  # 旁路指针存在但外置标记异常：立刻停止全局回收
            if entry.get("sha1s_external") is not True:
                continue
            sf = entry.get("sidecar_file")
            sd = entry.get("sidecar_digest")
            if isinstance(sf, str) and isinstance(sd, str) and _HEX64_RE.fullmatch(sd) and sf == f"{safe_name(pid)}.{sd[:16]}.json":
                fname = sf
            elif sf is None and sd is None:
                fname = f"{safe_name(pid)}.json"
            else:
                return migrated  # 任一外置记录字段残缺或不一致：立刻停止全局回收
            if not self.store._path(self._sidecar_rel(gid, fname)).is_file():
                return migrated  # 任一外置记录引用悬空：保留磁盘上所有历史旁路供恢复
            referenced.setdefault(gid, set()).add(fname)
        root = self.store._path(GROUP_DIR)
        if root.is_dir():
            try:
                for gdir in root.iterdir():
                    sdir = gdir / SAVED_KIND
                    if not sdir.is_dir():
                        continue
                    keep = referenced.get(gdir.name, set())
                    for p in list(sdir.iterdir()):
                        # 严格只清理我们写入的内容寻址版本化旁路文件（{pid}.{16hex}.json），绝不误删其他文件
                        if p.is_file() and _VERSIONED_SIDECAR_RE.fullmatch(p.name) and p.name not in keep:
                            try:
                                p.unlink()
                            except OSError:
                                pass
            except OSError:
                pass
        return migrated

    def load_saved_summaries(self) -> Dict[str, Dict[str, Any]]:
        """只读轻量总表 group_saved.json（绝不读单帖大 SHA1 旁路文件），供群列表刷新与追更扫描使用。"""
        return self._read_saved_raw()

    def load_saved_entry(self, gid: str, pid: str, *, include_sha1s: bool = True) -> Optional[Dict[str, Any]]:
        """O(1) 单帖台账读取：直接从内部摘要缓存复制目标记录，不再全表拷贝。"""
        key = f"{gid}:{pid}"
        raw = self._get_saved_cache().get(key)
        if not isinstance(raw, dict):
            return None
        return self._hydrate_entry(key, raw) if include_sha1s else dict(raw)

    def save_saved_entry(self, gid: str, pid: str, entry: Dict[str, Any], *, update_sha1s: bool = True) -> None:
        """原子两阶段更新单帖台账：先写新内容寻址旁路 → 原子替换总表 → 最后才删旧旁路。"""
        key = f"{gid}:{pid}"
        cached = self._get_saved_cache()
        summaries = dict(cached)
        keep_file: Optional[str] = None
        cleanup = False
        if update_sha1s:
            summaries[key], keep_file = self._prepare_sidecar(gid, pid, entry)
            cleanup = True
        else:
            # 仅改轻量字段（如 auto_follow / pending_revision / follow_task_id），保留已有旁路指针与摘要
            old = cached.get(key)
            summary = dict(entry)
            summary.pop("sidecar_corrupt", None)
            if isinstance(old, dict) and old.get("sha1s_external") and "saved_sha1s" not in summary and "skipped_sha1s" not in summary:
                summary["sha1s_external"] = True
                for meta_k in ("sidecar_file", "sidecar_digest", "saved_count", "skipped_count"):
                    if meta_k not in summary and meta_k in old:
                        summary[meta_k] = old[meta_k]
            elif "saved_sha1s" in summary or "skipped_sha1s" in summary:
                summary, keep_file = self._prepare_sidecar(gid, pid, summary)
                cleanup = True
            summaries[key] = summary
        self._write_saved_raw(summaries)
        if cleanup:
            self._cleanup_post_sidecars(gid, pid, keep_file=keep_file)

    def delete_saved_entry(self, gid: str, pid: str) -> bool:
        key = f"{gid}:{pid}"
        cached = self._get_saved_cache()
        existed = key in cached
        if existed:
            summaries = dict(cached)
            summaries.pop(key, None)
            self._write_saved_raw(summaries)
        self._cleanup_post_sidecars(gid, pid, keep_file=None)
        self._sidecar_digest.pop(key, None)
        self._sidecar_written_stat.pop(key, None)
        return existed

    def delete_saved_group(self, gid: str) -> int:
        """批量清除整群已存台账：单次原子重写 group_saved.json 并单趟遍历清理旁路（O(文件数)），避免大群退群 O(P²)。"""
        prefix = f"{gid}:"
        cached = self._get_saved_cache()
        keys = [k for k in cached if k.startswith(prefix)]
        if not keys:
            return 0
        summaries = {k: v for k, v in cached.items() if not k.startswith(prefix)}
        self._write_saved_raw(summaries)
        safe_pids = set()
        for k in keys:
            _, _, pid = k.partition(":")
            if gc.is_ident(pid):
                safe_pids.add(safe_name(pid))
            self._sidecar_digest.pop(k, None)
            self._sidecar_written_stat.pop(k, None)
        sdir = self.store._path(f"{self._gdir(gid)}/{SAVED_KIND}")
        if safe_pids and sdir.is_dir():
            try:
                for p in list(sdir.iterdir()):
                    if not p.is_file():
                        continue
                    name = p.name
                    base = name.split(".", 1)[0]
                    if base in safe_pids and (name == f"{base}.json" or _VERSIONED_SIDECAR_RE.fullmatch(name)):
                        try:
                            p.unlink()
                        except OSError:
                            pass
            except OSError:
                pass
        return len(keys)

    def load_saved(self) -> Dict[str, Dict[str, Any]]:
        """完整视图（向后兼容调用方与测试）：合并各帖外置 SHA1 旁路文件。"""
        cached = self._get_saved_cache()
        return {k: self._hydrate_entry(k, v) for k, v in cached.items()}

    def save_saved(self, saved: Dict[str, Dict[str, Any]]) -> None:
        """完整保存（向后兼容调用方与测试）：先写全部新旁路 → 原子替换总表 → 最后清理旧旁路。"""
        prev = self._get_saved_cache()
        summaries: Dict[str, Dict[str, Any]] = {}
        cleanup_targets: List[Tuple[str, str, Optional[str]]] = []
        for key, entry in saved.items():
            if not isinstance(key, str) or not isinstance(entry, dict):
                continue
            parsed = self._parse_saved_key(key)
            if parsed is None:
                summaries[key] = dict(entry)
                continue
            gid, pid = parsed
            # 如果调用方传入的是已脱水的摘要（未带 sha1s 但原记录已外置），保留旁路文件不误删
            if entry.get("sha1s_external") and "saved_sha1s" not in entry and "skipped_sha1s" not in entry:
                summary = dict(entry)
                old = prev.get(key)
                if isinstance(old, dict):
                    for meta_k in ("sidecar_file", "sidecar_digest", "saved_count", "skipped_count"):
                        if meta_k not in summary and meta_k in old:
                            summary[meta_k] = old[meta_k]
                summaries[key] = summary
            else:
                summary, keep_file = self._prepare_sidecar(gid, pid, entry)
                summaries[key] = summary
                cleanup_targets.append((gid, pid, keep_file))
        removed_keys = [k for k in prev if k not in summaries]
        self._write_saved_raw(summaries)
        for gid, pid, keep_file in cleanup_targets:
            self._cleanup_post_sidecars(gid, pid, keep_file=keep_file)
        for old_key in removed_keys:
            parsed = self._parse_saved_key(old_key)
            if parsed is not None:
                self._cleanup_post_sidecars(parsed[0], parsed[1], keep_file=None)
                self._sidecar_digest.pop(old_key, None)

    def _saved_meta_stat(self) -> Optional[Tuple[int, int]]:
        try:
            st = self.store._path(SAVED_META_FILE).stat()
        except OSError:
            return None
        return (st.st_mtime_ns, st.st_size)

    def _get_saved_meta_cache(self) -> Dict[str, Dict[str, int]]:
        st = self._saved_meta_stat()
        if self._saved_meta_cache is not None and self._saved_meta_cache[0] == st:
            return self._saved_meta_cache[1]
        data = self.store.read(SAVED_META_FILE, {}, expect=dict)
        out: Dict[str, Dict[str, int]] = {}
        for k, v in data.items():
            if not isinstance(k, str) or not isinstance(v, dict):
                continue
            cg = v.get("clear_gen")
            ig = v.get("intent_gen")
            out[k] = {
                "clear_gen": cg if rc.is_int(cg) and cg >= 0 else 0,
                "intent_gen": ig if rc.is_int(ig) and ig >= 0 else 0,
            }
        self._saved_meta_cache = (self._saved_meta_stat(), out)
        return out

    def load_saved_meta(self) -> Dict[str, Dict[str, int]]:
        return {k: dict(v) for k, v in self._get_saved_meta_cache().items()}

    def load_saved_meta_entry(self, gid: str, pid: str) -> Optional[Dict[str, int]]:
        rec = self._get_saved_meta_cache().get(f"{gid}:{pid}")
        return dict(rec) if isinstance(rec, dict) else None

    def save_saved_meta(self, meta: Dict[str, Dict[str, int]]) -> None:
        try:
            self.store.write(SAVED_META_FILE, meta)
        except Exception:
            self._saved_meta_cache = None
            raise
        self._saved_meta_cache = (
            self._saved_meta_stat(),
            {k: dict(v) for k, v in meta.items() if isinstance(k, str) and isinstance(v, dict)},
        )

    # ── 群组插件级配置（不放进 settings.json：设置接口的字段集合保持不变） ──

    def load_config(self) -> Dict[str, Any]:
        data = self.store.read(CONFIG_FILE, {}, expect=dict)
        tokens = data.get("create_tokens")
        data["create_tokens"] = {k: v for k, v in tokens.items() if isinstance(k, str) and isinstance(v, str)} \
            if isinstance(tokens, dict) else {}
        if not isinstance(data.get("notify"), dict):
            data["notify"] = {}
        return data

    def save_config(self, config: Dict[str, Any]) -> None:
        self.store.write(CONFIG_FILE, config)

    # ── 2.16：远程指令短期防重放记录（落盘，插件重启后仍然有效） ──

    SEEN_CMDS_FILE = "group_cmd_seen.json"     # {"<gid>:<target_mid>:<cmd_id>": 首次见到的时间戳}
    MAX_SEEN_CMDS = 10000

    def load_seen_cmds(self) -> Dict[str, float]:
        data = self.store.read(self.SEEN_CMDS_FILE, {}, expect=dict)
        return {k: float(v) for k, v in data.items()
                if isinstance(k, str) and k.count(":") == 2 and len(k) <= 200
                and isinstance(v, (int, float)) and not isinstance(v, bool)}

    def save_seen_cmds(self, seen: Dict[str, float]) -> None:
        if len(seen) > self.MAX_SEEN_CMDS:           # 容量上限：只保留最新的记录
            keep = sorted(seen.items(), key=lambda kv: kv[1])[-self.MAX_SEEN_CMDS:]
            seen = dict(keep)
        self.store.write(self.SEEN_CMDS_FILE, seen)


# ── 凭证备份 ──


def _scrypt(passphrase: str, salt: bytes, n: int, r: int, p: int) -> bytes:
    return hashlib.scrypt(passphrase.encode("utf-8"), salt=salt, n=n, r=r, p=p, maxmem=128 * 1024 * 1024, dklen=32)


def export_backup(groups: List[Dict[str, Any]], passphrase: str) -> Dict[str, Any]:
    """用口令加密导出群凭证（CPU 密集：调用方放到线程里执行）。"""
    if not isinstance(passphrase, str) or len(passphrase) < MIN_PASSPHRASE_CHARS:
        raise ValueError(f"备份口令至少 {MIN_PASSPHRASE_CHARS} 个字符")
    plain = {"v": 1, "exported_at": int(time.time()),
             "groups": [{k: g.get(k) for k in _BACKUP_FIELDS} for g in groups]}
    salt, nonce = os.urandom(16), os.urandom(12)
    key = _scrypt(passphrase, salt, SCRYPT_N, SCRYPT_R, SCRYPT_P)
    ct = AESGCM(key).encrypt(nonce, json.dumps(plain, ensure_ascii=False).encode("utf-8"), BACKUP_AAD)
    return {"format": BACKUP_FORMAT, "kdf": "scrypt", "n": SCRYPT_N, "r": SCRYPT_R, "p": SCRYPT_P,
            "salt": rc.b64u_encode(salt), "nonce": rc.b64u_encode(nonce),
            "ciphertext": base64.b64encode(ct).decode("ascii"), "count": len(groups)}


def import_backup(data: Any, passphrase: str) -> List[Dict[str, Any]]:
    """解密备份，返回合法的群凭证列表；口令错误 / 文件损坏抛 ValueError（中文说明）。"""
    if isinstance(data, str):
        if len(data.encode("utf-8")) > MAX_BACKUP_CHARS:
            raise ValueError("备份文件过大")
        try:
            data = json.loads(data)
        except ValueError:
            raise ValueError("备份文件不是合法的 JSON") from None
    elif isinstance(data, dict):
        # P2-02：直接传 JSON 对象时同样按 UTF-8 序列化后的字节数限制（不能绕过字符串长度检查）
        try:
            size = len(json.dumps(data, ensure_ascii=False, separators=(",", ":")).encode("utf-8"))
        except (TypeError, ValueError):
            raise ValueError("备份文件不是合法的 JSON") from None
        if size > MAX_BACKUP_CHARS:
            raise ValueError("备份文件过大")
    if isinstance(data, dict) and isinstance(data.get("ciphertext"), str) \
            and len(data["ciphertext"].encode("utf-8")) > MAX_BACKUP_CHARS:
        raise ValueError("备份文件过大")
    if not isinstance(data, dict) or data.get("format") != BACKUP_FORMAT or data.get("kdf") != "scrypt":
        raise ValueError("不是 DriveCat 群组凭证备份文件")
    n, r, p = data.get("n"), data.get("r"), data.get("p")
    # 参数上限防止恶意备份文件耗尽内存 / CPU
    if not all(rc.is_int(x) for x in (n, r, p)) or not (2 ** 14 <= n <= 2 ** 17 and n & (n - 1) == 0
                                                       and 1 <= r <= 16 and 1 <= p <= 4):
        raise ValueError("备份文件参数不合法")
    try:
        salt = rc.b64u_decode(data["salt"])
        nonce = rc.b64u_decode(data["nonce"])
        ct = base64.b64decode(data["ciphertext"], validate=True)
    except (KeyError, TypeError, binascii.Error, ValueError):
        raise ValueError("备份文件已损坏") from None
    if len(nonce) != 12 or len(salt) < 8:
        raise ValueError("备份文件已损坏")
    key = _scrypt(passphrase or "", salt, n, r, p)
    try:
        plain = json.loads(AESGCM(key).decrypt(nonce, ct, BACKUP_AAD).decode("utf-8"))
    except InvalidTag:
        raise ValueError("备份口令错误，或备份文件已损坏") from None
    except (UnicodeDecodeError, ValueError):
        raise ValueError("备份文件已损坏") from None
    groups = plain.get("groups") if isinstance(plain, dict) else None
    if not isinstance(groups, list):
        raise ValueError("备份文件已损坏")
    out = []
    for g in groups:
        rec = {k: g.get(k) for k in _BACKUP_FIELDS} if isinstance(g, dict) else {}
        # 2.6：恢复的凭证一律先标 verifying，经 Relay 核验（me / get_group 且群资料可解密）后才激活
        rec["status"] = "verifying"
        if group_problem(rec.get("group_id"), rec) is None:
            out.append(rec)
    return out
