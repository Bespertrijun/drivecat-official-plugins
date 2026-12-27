"""API 密钥（存 SHA-256 摘要 + 前缀）与错误密钥的延迟退避。

密钥格式 dcb_<43 位 base64url>（32 字节随机数）：熵足够高，SHA-256 即可，不需要慢哈希。
明文只在生成时返回一次；校验时把摘要逐个用 hmac.compare_digest 比较。
错误密钥只做延迟响应（按来源 IP 与全局失败次数递增），不封禁：反代 / Docker 下 IP 不可信，
封禁可能误伤合法客户端；有效密钥永远不受影响。
"""

import asyncio
import hashlib
import hmac
import json
import secrets
import time
from collections import deque
from datetime import datetime, timezone
from typing import Any, Deque, Dict, List, Optional, Tuple

KEYS_FILE = "keys.json"
KEY_PREFIX = "dcb_"
TIERS = ("read", "organize", "control", "delete", "plugin_read", "plugin_control")
# 旧密钥没有的档按这里的默认值补
DEFAULT_TIERS = {"read": True, "organize": False, "control": False, "delete": False,
                 "plugin_read": False, "plugin_control": False}
MAX_KEYS = 20
MAX_NAME = 40
TOUCH_PERSIST_SECONDS = 60


def _now_iso() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def _digest(secret: str) -> str:
    return hashlib.sha256(secret.encode("utf-8")).hexdigest()


def normalize_tiers(tiers: Any, base: Optional[Dict[str, bool]] = None) -> Dict[str, bool]:
    result = dict(base or DEFAULT_TIERS)
    if isinstance(tiers, dict):
        for name in TIERS:
            if name in tiers:
                result[name] = bool(tiers[name])
    return result


class KeyStore:
    """keys.json：[{id, name, prefix, digest, tiers, events, enabled, created_at, last_used_at}]。"""

    def __init__(self, fs: Any, logger: Any = None):
        self._fs = fs
        self._logger = logger
        self._keys: List[Dict[str, Any]] = []
        self._dirty_touch = False
        self._last_persist = 0.0
        self._load()

    # ── 持久化 ──

    def _load(self) -> None:
        try:
            if self._fs.exists(KEYS_FILE):
                data = json.loads(self._fs.read_text(KEYS_FILE))
                if isinstance(data, list):
                    self._keys = [k for k in data if isinstance(k, dict) and k.get("digest") and k.get("id")]
        except Exception as exc:
            if self._logger:
                self._logger.warning(f"[MCP桥接] 读取密钥文件失败，按空处理：{exc}")
            self._keys = []
        for key in self._keys:
            key["tiers"] = normalize_tiers(key.get("tiers"))
            key["events"] = bool(key.get("events", True))
            key["enabled"] = bool(key.get("enabled", True))

    def _save(self) -> None:
        self._fs.write_text(KEYS_FILE, json.dumps(self._keys, ensure_ascii=False, indent=1))
        self._last_persist = time.monotonic()
        self._dirty_touch = False

    def flush(self) -> None:
        if self._dirty_touch:
            try:
                self._save()
            except Exception:
                pass

    # ── 查询 ──

    @staticmethod
    def public_view(key: Dict[str, Any]) -> Dict[str, Any]:
        return {
            "id": key["id"],
            "name": key.get("name", ""),
            "prefix": key.get("prefix", ""),
            "tiers": dict(key.get("tiers") or DEFAULT_TIERS),
            "events": bool(key.get("events", True)),
            "enabled": bool(key.get("enabled", True)),
            "created_at": key.get("created_at"),
            "last_used_at": key.get("last_used_at"),
        }

    def list(self) -> List[Dict[str, Any]]:
        return [self.public_view(k) for k in self._keys]

    def get(self, key_id: str) -> Optional[Dict[str, Any]]:
        return next((k for k in self._keys if k["id"] == key_id), None)

    # ── 增删改 ──

    def create(self, name: str, tiers: Any = None, events: bool = True) -> Tuple[Dict[str, Any], str]:
        name = (name or "").strip()[:MAX_NAME] or "未命名"
        if len(self._keys) >= MAX_KEYS:
            raise ValueError(f"最多只能有 {MAX_KEYS} 把密钥")
        secret = KEY_PREFIX + secrets.token_urlsafe(32)
        record = {
            "id": secrets.token_hex(6),
            "name": name,
            "prefix": secret[: len(KEY_PREFIX) + 6],
            "digest": _digest(secret),
            "tiers": normalize_tiers(tiers),
            "events": bool(events),
            "enabled": True,
            "created_at": _now_iso(),
            "last_used_at": None,
        }
        self._keys.append(record)
        self._save()
        return self.public_view(record), secret

    def update(self, key_id: str, *, name: Optional[str] = None, tiers: Any = None,
               events: Optional[bool] = None, enabled: Optional[bool] = None) -> Dict[str, Any]:
        key = self.get(key_id)
        if key is None:
            raise LookupError(key_id)
        if name is not None:
            key["name"] = name.strip()[:MAX_NAME] or key["name"]
        if tiers is not None:
            key["tiers"] = normalize_tiers(tiers, key.get("tiers"))
        if events is not None:
            key["events"] = bool(events)
        if enabled is not None:
            key["enabled"] = bool(enabled)
        self._save()
        return self.public_view(key)

    def delete(self, key_id: str) -> None:
        before = len(self._keys)
        self._keys = [k for k in self._keys if k["id"] != key_id]
        if len(self._keys) == before:
            raise LookupError(key_id)
        self._save()

    # ── 校验 ──

    def verify(self, secret: str) -> Optional[Dict[str, Any]]:
        """返回启用中的密钥记录；无效返回 None。逐个常量时间比较，不提前退出。"""
        if not isinstance(secret, str) or not secret.startswith(KEY_PREFIX) or len(secret) > 200:
            return None
        digest = _digest(secret)
        found = None
        for key in self._keys:
            if hmac.compare_digest(digest, key["digest"]) and found is None:
                found = key
        if found is None or not found.get("enabled", True):
            return None
        return found

    def touch(self, key: Dict[str, Any]) -> None:
        """记录最近使用时间；最多每分钟落盘一次。"""
        key["last_used_at"] = _now_iso()
        self._dirty_touch = True
        if time.monotonic() - self._last_persist >= TOUCH_PERSIST_SECONDS:
            try:
                self._save()
            except Exception:
                pass


class AuthThrottle:
    """错误密钥的延迟退避：同一 IP 10 分钟内第 n 次失败延迟 min(0.25·2^(n-1), 4) 秒；
    全局 1 分钟内失败超过 100 次时至少延迟 2 秒。只延迟，不拒绝。"""

    WINDOW = 600.0
    GLOBAL_WINDOW = 60.0
    MAX_IPS = 5000

    def __init__(self, sleep=asyncio.sleep, clock=time.monotonic):
        self._sleep = sleep
        self._clock = clock
        self._by_ip: Dict[str, Deque[float]] = {}
        self._global: Deque[float] = deque()

    def _prune(self, now: float) -> None:
        while self._global and now - self._global[0] > self.GLOBAL_WINDOW:
            self._global.popleft()
        if len(self._by_ip) > self.MAX_IPS:
            for ip in list(self._by_ip):
                q = self._by_ip[ip]
                while q and now - q[0] > self.WINDOW:
                    q.popleft()
                if not q:
                    del self._by_ip[ip]
            if len(self._by_ip) > self.MAX_IPS:  # 仍然太多：整体清空，防内存膨胀
                self._by_ip.clear()

    def delay_for(self, ip: str) -> float:
        now = self._clock()
        self._prune(now)
        q = self._by_ip.setdefault(ip or "?", deque())
        while q and now - q[0] > self.WINDOW:
            q.popleft()
        q.append(now)
        self._global.append(now)
        delay = min(0.25 * (2 ** (len(q) - 1)), 4.0)
        if len(self._global) > 100:
            delay = max(delay, 2.0)
        return delay

    async def failed(self, ip: str) -> float:
        delay = self.delay_for(ip)
        await self._sleep(delay)
        return delay
