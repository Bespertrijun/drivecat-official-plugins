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
import time
from typing import Any, Dict, List, Optional

from cryptography.exceptions import InvalidTag
from cryptography.hazmat.primitives.ciphers.aead import AESGCM

import rapid_crypto as rc
import rapid_group_crypto as gc
from rapid_store import JsonStore, safe_name

INDEX_FILE = "groups_index.json"
SAVED_FILE = "group_saved.json"
SAVED_META_FILE = "group_saved_meta.json"  # 单帖已存台账元数据（独立于可删除条目：clear_gen / intent_gen）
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

    # ── 已存台账 ──

    def load_saved(self) -> Dict[str, Dict[str, Any]]:
        data = self.store.read(SAVED_FILE, {}, expect=dict)
        return {k: v for k, v in data.items() if isinstance(k, str) and isinstance(v, dict)}

    def save_saved(self, saved: Dict[str, Dict[str, Any]]) -> None:
        self.store.write(SAVED_FILE, saved)

    def load_saved_meta(self) -> Dict[str, Dict[str, int]]:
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
        return out

    def save_saved_meta(self, meta: Dict[str, Dict[str, int]]) -> None:
        self.store.write(SAVED_META_FILE, meta)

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
