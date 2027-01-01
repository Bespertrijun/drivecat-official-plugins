"""dc115-v1 协议的纯函数部分：密钥派生、清单加解密、challenge 签名、链接解析、清单校验。

与 drivecat-115-relay/PROTOCOL.md（唯一真相源）及其 testdata/vectors.json 字节级一致。
不依赖宿主，不做任何网络请求。密钥材料（raw_k / enc_key / mac_key / 提取码）不得写日志。
"""

import base64
import binascii
import gzip
import hashlib
import hmac
import json
import os
import re
import zlib
from typing import Any, Dict, List, Optional
from urllib.parse import quote, unquote

from cryptography.exceptions import InvalidTag
from cryptography.hazmat.primitives import hashes
from cryptography.hazmat.primitives.ciphers.aead import AESGCM
from cryptography.hazmat.primitives.kdf.hkdf import HKDF

SALT = b"dc115-salt-v1"
AAD = b"dc115-manifest-v1"
PAYLOAD_VERSION = 1
MAX_PAYLOAD_BYTES = 2 * 1024 * 1024          # 解码后的封包上限（§3.2）
MIN_PAYLOAD_BYTES = 1 + 12 + 16 + 1          # 封包必须 > 29 字节（版本 + nonce + tag 之外至少 1 字节密文）
MAX_PLAIN_BYTES = 16 * 1024 * 1024           # 解压后 JSON 上限（§3.2，边解压边限长，防 gzip 炸弹）
MAX_ITEMS = 100_000                          # 清单条目硬顶（实际受 2 MiB 密文 / 16 MiB 明文约束）
MAX_EMPTY_DIRS = 5000
MAX_PATH_SEGMENTS = 32                       # §3.1 路径最多 32 段
MAX_SEGMENT_CHARS = 255                      # 每段 ≤ 255 个码点
MAX_PATH_CHARS = 1024                        # 整串 ≤ 1024 个码点
MAX_TITLE_CHARS = 200
MAX_ITEM_ID_CHARS = 32
MAX_SAFE_INT = 2 ** 53 - 1                   # items[].size 上限（JS 安全整数）
ASCII_WS = "\t\n\v\f\r "                    # 协议里的「空白」只指这 6 个 ASCII 字符（§1）
PREID_RANGE = (0, 128 * 1024 - 1)            # preid = 前 128 KiB 的 SHA1，对应区间 0-131071
TS_WINDOW_SECONDS = 300                      # §5.6 第 4 步

_B64U_ALPHABET = set("ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789-_")
_SHA1_LOWER_RE = re.compile(r"[0-9a-f]{40}")
_HEX64_LOWER_RE = re.compile(r"[0-9a-f]{64}")


class ManifestError(ValueError):
    """清单解密或校验失败（整体拒绝）。"""


# ── 编码 ──


def b64u_encode(raw: bytes) -> str:
    return base64.urlsafe_b64encode(raw).rstrip(b"=").decode("ascii")


def b64u_decode(text: str) -> bytes:
    return base64.urlsafe_b64decode(text + "=" * (-len(text) % 4))


def is_sha1_lower(value: Any) -> bool:
    return isinstance(value, str) and bool(_SHA1_LOWER_RE.fullmatch(value))


def is_hex64_lower(value: Any) -> bool:
    return isinstance(value, str) and bool(_HEX64_LOWER_RE.fullmatch(value))


def is_int(value: Any) -> bool:
    """严格整数（排除 bool）。"""
    return isinstance(value, int) and not isinstance(value, bool)


# ── §2 密钥派生 ──


def normalize_password(pwd: Optional[str]) -> str:
    """§2：只去掉首尾 6 个 ASCII 空白；全角空格、NBSP、BOM 等原样保留，不做 Unicode 规范化。

    不能用裸 str.strip()——它会去掉 Unicode 空白，与其他实现派生出不同的密钥。
    """
    return (pwd or "").strip(ASCII_WS)


def _hkdf(raw_k: bytes, info: bytes) -> bytes:
    return HKDF(algorithm=hashes.SHA256(), length=32, salt=SALT, info=info).derive(raw_k)


def derive_keys(raw_k: bytes, pwd: Optional[str]) -> Dict[str, Any]:
    """返回 {enc_key, mac_key, auth_token}；pwd 去首尾 ASCII 空白后参与派生（大小写敏感）。"""
    if not isinstance(raw_k, (bytes, bytearray)) or len(raw_k) != 16:
        raise ValueError("raw_k 必须是 16 字节")
    pwd_bytes = normalize_password(pwd).encode("utf-8")
    enc_key = _hkdf(bytes(raw_k), b"dc115-enc-v1:" + pwd_bytes)
    mac_key = _hkdf(bytes(raw_k), b"dc115-mac-v1:" + pwd_bytes)
    auth_token = hashlib.sha256(b"dc115-auth-v1:" + enc_key).hexdigest()
    return {"enc_key": enc_key, "mac_key": mac_key, "auth_token": auth_token}


# ── §3.2 清单加解密 ──


def encrypt_manifest(enc_key: bytes, manifest: Dict[str, Any], nonce: Optional[bytes] = None) -> str:
    """紧凑 JSON → gzip → AES-256-GCM（AAD 固定）→ 0x01||nonce||ct → 标准 Base64。"""
    plain = json.dumps(manifest, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
    if len(plain) > MAX_PLAIN_BYTES:
        # 接收方会拒绝解压后超过 16 MiB 的清单（§3.2），分享方必须明确报错而不是照发
        raise ManifestError("文件清单 JSON 超过 16 MiB 上限，请减少文件数量或缩短路径")
    gz = gzip.compress(plain, mtime=0)
    nonce = nonce if nonce is not None else os.urandom(12)
    if len(nonce) != 12:
        raise ValueError("nonce 必须是 12 字节")
    ct = AESGCM(enc_key).encrypt(nonce, gz, AAD)
    return base64.b64encode(bytes([PAYLOAD_VERSION]) + nonce + ct).decode("ascii")


def payload_size(encrypted_manifest: str) -> int:
    """封包解码后的字节数（用于创建分享前检查 2 MiB 上限）。"""
    return len(base64.b64decode(encrypted_manifest, validate=True))


def _gunzip_limited(data: bytes, limit: int) -> bytes:
    d = zlib.decompressobj(16 + zlib.MAX_WBITS)
    out = d.decompress(data, limit + 1)
    if len(out) > limit or d.unconsumed_tail:
        raise ManifestError("清单解压后过大")
    out += d.flush()
    if len(out) > limit:
        raise ManifestError("清单解压后过大")
    if not d.eof or d.unused_data:
        # 与参考实现一致：只接受恰好一个 gzip 成员，尾部多余数据也拒绝
        raise ManifestError("清单 gzip 数据不完整")
    return out


def decrypt_manifest(enc_key: bytes, encrypted_manifest: str) -> Dict[str, Any]:
    """解密 + 解压 + 解析 JSON（不做字段校验，见 validate_manifest）。失败抛 ManifestError。"""
    if not isinstance(encrypted_manifest, str):
        raise ManifestError("密文格式不对")
    try:
        payload = base64.b64decode(encrypted_manifest, validate=True)
    except (binascii.Error, ValueError):
        raise ManifestError("密文不是合法的 Base64") from None
    if len(payload) > MAX_PAYLOAD_BYTES:
        raise ManifestError("密文超过 2 MiB 上限")
    if len(payload) < MIN_PAYLOAD_BYTES:
        raise ManifestError("密文过短")
    if payload[0] != PAYLOAD_VERSION:
        raise ManifestError(f"不支持的封包版本: {payload[0]}")
    try:
        gz = AESGCM(enc_key).decrypt(payload[1:13], payload[13:], AAD)
    except InvalidTag:
        raise ManifestError("解密失败：链接不完整或提取码错误") from None
    try:
        plain = _gunzip_limited(gz, MAX_PLAIN_BYTES)
    except ManifestError:
        raise
    except (zlib.error, EOFError, OSError):
        raise ManifestError("清单 gzip 数据损坏") from None
    try:
        data = json.loads(plain.decode("utf-8"))
    except (UnicodeDecodeError, ValueError):
        raise ManifestError("清单不是合法的 UTF-8 JSON") from None
    if not isinstance(data, dict):
        raise ManifestError("清单必须是 JSON 对象")
    return data


# ── §4.5 challenge 签名 ──


def challenge_message(share_id: str, item_id: str, start: int, end: int, ts: int) -> bytes:
    return f"dc115-challenge-v1|{share_id}|{item_id}|{start}|{end}|{ts}".encode("utf-8")


def challenge_mac(mac_key: bytes, share_id: str, item_id: str, start: int, end: int, ts: int) -> str:
    return hmac.new(mac_key, challenge_message(share_id, item_id, start, end, ts), hashlib.sha256).hexdigest()


def verify_challenge_mac(mac_key: bytes, share_id: str, item_id: str, start: int, end: int,
                         ts: int, mac: Any) -> bool:
    """常数时间比较；mac 必须是 64 位小写十六进制。"""
    if not is_hex64_lower(mac):
        return False
    expected = challenge_mac(mac_key, share_id, item_id, start, end, ts)
    return hmac.compare_digest(expected.encode("ascii"), mac.encode("ascii"))


# ── §1 链接 ──


def _valid_share_id(text: str) -> bool:
    return len(text) == 12 and text.isascii() and text.isalnum()


# §1 Relay 地址语法：http(s)://host[:port]，最多一个结尾 /；host 只能是 ASCII 字母数字 "-" "."
# 或 [IPv6]；端口 1~65535；scheme 不分大小写。与 gen_vectors._RELAY_URL_RE 相同；用 fullmatch，
# 避免 "$" 放过结尾换行。
_RELAY_URL_RE = re.compile(r"https?://(?:[A-Za-z0-9.-]+|\[[0-9A-Fa-f:.]+\])(?::([0-9]{1,5}))?/?",
                           re.IGNORECASE)


def _valid_relay_url(url: str) -> bool:
    m = _RELAY_URL_RE.fullmatch(url)
    return bool(m) and (m.group(1) is None or 1 <= int(m.group(1)) <= 65535)


def _canonical_relay(url: str) -> str:
    """"HTTPS://Host:443/" → "https://Host:443"（scheme 转小写、去掉结尾 /，主机名保持原样）。"""
    scheme, sep, rest = url.partition("://")
    return scheme.lower() + sep + rest.rstrip("/")


def _valid_key(text: str) -> bool:
    if len(text) != 22 or any(c not in _B64U_ALPHABET for c in text):
        return False
    try:
        return len(b64u_decode(text)) == 16
    except (binascii.Error, ValueError):
        return False


def parse_link(text: str) -> Dict[str, Any]:
    """解析网页短链 / dc115:// 紧凑码（旧 115:// 行见 rapid_codec）。

    成功返回 {kind, share_id, key_b64u, relay}（relay 为 None 表示用接收方默认 Relay），
    失败返回 {error: invalid_relay|invalid_share_id|invalid_key|not_a_share_link|unrecognized}。
    """
    text = (text or "").strip(ASCII_WS)
    if text.lower().startswith("dc115://"):
        body = text[len("dc115://"):]
        body, _, key = body.partition("#")
        share_id, _, query = body.partition("?")
        relay = None
        if query:
            params = dict(p.partition("=")[::2] for p in query.split("&") if p)
            if "r" in params:
                raw = unquote(params["r"])
                if not _valid_relay_url(raw):
                    return {"error": "invalid_relay"}
                relay = _canonical_relay(raw)
        if not _valid_share_id(share_id):
            return {"error": "invalid_share_id"}
        if not _valid_key(key):
            return {"error": "invalid_key"}
        return {"kind": "dc115", "share_id": share_id, "key_b64u": key, "relay": relay}
    if text.lower().startswith(("http://", "https://")):
        # §1 按字面切分，不用 urlsplit（它会删掉 \t\r\n、遇到方括号会抛异常）：
        # 第一个 # 之后是 fragment，其前第一个 ? 起是 query（忽略），剩余部分第一个 / 之前是 host[:port]。
        scheme, _, rest = text.partition("://")
        rest, _, fragment = rest.partition("#")
        rest = rest.partition("?")[0]
        netloc, slash, path = rest.partition("/")
        segs = (slash + path).rstrip("/").split("/")
        if len(segs) != 3 or segs[1] != "s":
            return {"error": "not_a_share_link"}
        share_id = segs[2]
        frag = dict(p.partition("=")[::2] for p in fragment.split("&") if p)
        key = frag.get("k", "")
        if not _valid_share_id(share_id):
            return {"error": "invalid_share_id"}
        if not _valid_key(key):
            return {"error": "invalid_key"}
        relay = f"{scheme.lower()}://{netloc}"
        if not _valid_relay_url(relay):
            return {"error": "invalid_relay"}
        return {"kind": "web", "share_id": share_id, "key_b64u": key, "relay": relay}
    return {"error": "unrecognized"}


LINK_ERRORS = {
    "invalid_relay": "链接里的 Relay 地址不合法",
    "invalid_share_id": "链接里的分享 ID 不合法",
    "invalid_key": "链接不完整（缺少或损坏 #k= 密钥）",
    "not_a_share_link": "不是秒传分享链接（应为 https://<relay>/s/<分享ID>#k=<密钥>）",
    "unrecognized": "无法识别的链接",
}


def web_link(relay: str, share_id: str, key_b64u: str) -> str:
    return f"{relay.rstrip('/')}/s/{share_id}#k={key_b64u}"


def compact_code(relay: Optional[str], share_id: str, key_b64u: str) -> str:
    if relay:
        return f"dc115://{share_id}?r={quote(relay.rstrip('/'), safe='')}#{key_b64u}"
    return f"dc115://{share_id}#{key_b64u}"


# ── §3.1 清单校验 ──


def _path_shape_error(path: Any) -> Optional[str]:
    """路径的形态 / 字符是否合法（不含 §3.1 的深度与长度上限）；合法返回 None。"""
    if not isinstance(path, str) or not path:
        return "路径为空"
    if path.startswith("/") or path.endswith("/"):
        return "路径不能以 / 开头或结尾"
    for seg in path.split("/"):
        if seg == "":
            return "路径中有空段"
        if seg in (".", ".."):
            return "路径不能包含 . 或 .."
        if "\x00" in seg or "\\" in seg:
            return "路径不能包含 \\ 或空字符"
    return None


def path_limit_error(path: str) -> Optional[str]:
    """§3.1 的深度 / 长度上限（按 Unicode 码点计）；不超限返回 None。"""
    if len(path) > MAX_PATH_CHARS:
        return f"路径超过 {MAX_PATH_CHARS} 个字符"
    segs = path.split("/")
    if len(segs) > MAX_PATH_SEGMENTS:
        return f"目录层级超过 {MAX_PATH_SEGMENTS} 层"
    if any(len(seg) > MAX_SEGMENT_CHARS for seg in segs):
        return f"名称超过 {MAX_SEGMENT_CHARS} 个字符"
    return None


def path_error(path: Any) -> Optional[str]:
    """校验 `/` 分隔的相对路径（形态 + 深度 / 长度上限）；合法返回 None。"""
    return _path_shape_error(path) or path_limit_error(path)


def segment_error(name: Any) -> Optional[str]:
    """单级名称能否作为路径段（只看字符；长度上限由调用方按完整路径用 path_limit_error 检查）。"""
    if not isinstance(name, str) or not name:
        return "名称为空"
    if "/" in name:
        return "名称包含 /"
    return _path_shape_error(name)


def short_path(path: Any, limit: int = 120) -> str:
    """错误信息里引用路径时截断（不可信清单里的路径可能极长）。"""
    text = str(path)
    return text if len(text) <= limit else text[:limit] + "…"


def validate_manifest(data: Any) -> Dict[str, Any]:
    """按 §3.1 严格校验，任何一项不合法都抛 ManifestError（防路径遍历；深度 / 长度 / 数量上限防资源耗尽）。

    接受 / 拒绝的判定与参考实现 gen_vectors.validate_manifest 一致（vectors.json 的
    manifest_validation[] 覆盖每条规则）；字符数按 Unicode 码点计，未知字段忽略。
    返回归一化副本：items 每项 {id, path, size, sha1, preid}（preid 省略时为 ""），empty_dirs 缺省为 []。
    """
    if not isinstance(data, dict):
        raise ManifestError("清单必须是 JSON 对象")
    if not is_int(data.get("v")) or data.get("v") != 1:
        raise ManifestError("清单版本 v 必须是 1")
    title = data.get("title")
    if not isinstance(title, str) or len(title) > MAX_TITLE_CHARS:
        raise ManifestError("title 必须是不超过 200 字符的字符串")
    created_at = data.get("created_at")
    if not is_int(created_at) or not 0 <= created_at <= MAX_SAFE_INT:
        raise ManifestError("created_at 必须是 Unix 秒")
    items = data.get("items")
    if not isinstance(items, list) or not 1 <= len(items) <= MAX_ITEMS:
        raise ManifestError(f"items 必须是 1 ~ {MAX_ITEMS} 项")

    ids = set()
    paths = set()
    out_items: List[Dict[str, Any]] = []
    for index, item in enumerate(items):
        where = f"items[{index}]"
        if not isinstance(item, dict):
            raise ManifestError(f"{where} 必须是对象")
        item_id = item.get("id")
        if not isinstance(item_id, str) or not 1 <= len(item_id) <= MAX_ITEM_ID_CHARS:
            raise ManifestError(f"{where}.id 必须是 1 ~ 32 字符的字符串")
        if item_id in ids:
            raise ManifestError(f"{where}.id 重复")
        ids.add(item_id)
        path = item.get("path")
        err = path_error(path)
        if err:
            raise ManifestError(f"{where}.path 不合法（{short_path(path)}）：{err}")
        if path in paths:
            raise ManifestError(f"{where}.path 重复：{short_path(path)}")
        paths.add(path)
        size = item.get("size")
        if not is_int(size) or not 0 <= size <= MAX_SAFE_INT:
            raise ManifestError(f"{where}.size 必须是 0 ~ 2^53-1 的整数")
        sha1 = item.get("sha1")
        if not is_sha1_lower(sha1):
            raise ManifestError(f"{where}.sha1 必须是 40 位小写十六进制")
        preid = item.get("preid", "")      # 省略或 "" 表示没有；null 不合法
        if preid != "" and not is_sha1_lower(preid):
            raise ManifestError(f"{where}.preid 必须为空或 40 位小写十六进制")
        out_items.append({"id": item_id, "path": path, "size": size, "sha1": sha1, "preid": preid})

    empty_dirs_raw = data.get("empty_dirs", [])
    if not isinstance(empty_dirs_raw, list):
        raise ManifestError("empty_dirs 必须是数组")
    if len(empty_dirs_raw) > MAX_EMPTY_DIRS:
        raise ManifestError(f"empty_dirs 最多 {MAX_EMPTY_DIRS} 项")
    empty_dirs: List[str] = []
    seen_dirs = set()
    for index, path in enumerate(empty_dirs_raw):
        err = path_error(path)
        if err:
            raise ManifestError(f"empty_dirs[{index}] 不合法（{short_path(path)}）：{err}")
        if path in paths:
            raise ManifestError(f"empty_dirs[{index}] 与文件路径冲突：{short_path(path)}")
        if path in seen_dirs:
            raise ManifestError(f"empty_dirs[{index}] 重复：{short_path(path)}")
        seen_dirs.add(path)
        empty_dirs.append(path)

    # 文件路径不能是另一个文件 / 空目录的上级（空目录是文件的上级则允许）
    dir_prefixes = set()
    for path in list(paths) + empty_dirs:
        segs = path.split("/")
        for i in range(1, len(segs)):
            dir_prefixes.add("/".join(segs[:i]))
    conflict = paths & dir_prefixes
    if conflict:
        raise ManifestError(f"文件路径与目录冲突：{short_path(sorted(conflict)[0])}")

    return {
        "v": 1,
        "title": title,
        "created_at": created_at,
        "items": out_items,
        "empty_dirs": empty_dirs,
    }
