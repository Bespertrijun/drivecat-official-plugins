"""dc115-group-v1 群组协议的纯函数部分：分层密钥派生、AAD 封包、群链接 / 交接载荷解析、
群 challenge MAC、保种区间编码、绑定码与各类明文结构校验。

与 drivecat-115-relay/GROUPS_PROTOCOL.md（唯一真相源）及其 testdata/group_vectors.json 字节级一致。
不依赖宿主，不做网络请求。group_key、派生密钥、member_secret、invite_code、handoff_token、mac、
绑定码与密文体都不得写日志（GroupKeys 的 repr 不含密钥）。
"""

import base64
import binascii
import gzip
import hashlib
import hmac
import json
import os
import re
import secrets
import string
import zlib
from dataclasses import dataclass, field
from typing import Any, Dict, Iterable, List, Optional, Tuple
from urllib.parse import quote, unquote

from cryptography.exceptions import InvalidTag
from cryptography.hazmat.primitives import hashes
from cryptography.hazmat.primitives.ciphers.aead import AESGCM
from cryptography.hazmat.primitives.kdf.hkdf import HKDF

import rapid_crypto as rc

GROUP_SALT = b"dc115-group-salt-v1"
PAYLOAD_VERSION = 1
KIB = 1024
# §4：密文类型 → (解码后封包上限, 解压后上限)
SEAL_LIMITS: Dict[str, Tuple[int, int]] = {
    "profile": (64 * KIB, 256 * KIB),
    "member": (16 * KIB, 64 * KIB),
    "card": (32 * KIB, 128 * KIB),
    "manifest": (rc.MAX_PAYLOAD_BYTES, rc.MAX_PLAIN_BYTES),
    "cmd": (16 * KIB, 64 * KIB),
    "reply": (16 * KIB, 64 * KIB),
    "bind": (8 * KIB, 32 * KIB),
}
MAX_ITEM_ID = 2 ** 31 - 1                    # §5.4 规范十进制 item_id 上限
MAX_RANGE_SEGMENTS = 5000                    # §7
MAX_RANGES_CHARS = 128 * KIB                 # 5000 段 × 最长 22 字符仍在此内；更长直接拒绝
CHALLENGE_TS_WINDOW = 300                    # §6 第 5 步
CMD_TS_WINDOW = 120                          # §5.5
CMD_DEDUP_SECONDS = 600                      # §5.5 同一 cmd_id 10 分钟内只执行一次
BIND_CODE_TTL = 600                          # §5.7
BIND_ALPHABET = "ABCDEFGHJKMNPQRSTUVWXYZ23456789"
MAX_HANDOFF_CHARS = 4096                     # 合法载荷远小于此（t ≤ 512）
REPLY_CODES = frozenset({"queued", "already_saved", "disabled", "no_target", "post_not_found",
                         "expired", "duplicate", "unsupported", "error"})

_ID_ALPHABET = string.ascii_letters + string.digits
_B64U_ALPHABET = frozenset(string.ascii_letters + string.digits + "-_")
_CANON_INT_RE = re.compile(r"[1-9][0-9]{0,9}")
_CMD_ID_RE = re.compile(r"[0-9a-f]{16}")
_TOKEN_RE = re.compile(r"[A-Za-z0-9_.-]{1,512}")
_ASCII_WS = rc.ASCII_WS


class GroupCryptoError(rc.ManifestError):
    """群组协议对象解码 / 解密 / 校验失败（整体拒绝）。code 为协议里的错误码。"""

    def __init__(self, code: str, message: str = ""):
        super().__init__(message or code)
        self.code = code


# ── §0 / §1 编码与标识符 ──


def b64u_strict_decode(text: Any, length: Optional[int] = None) -> bytes:
    """§0 严格 b64u：只允许 URL 安全字母表、不带 = 填充、必须是规范编码；可要求解码后恰好 length 字节。"""
    if not isinstance(text, str) or not text or len(text) % 4 == 1 or any(c not in _B64U_ALPHABET for c in text):
        raise GroupCryptoError("bad_base64", "不是合法的 Base64URL")
    try:
        raw = rc.b64u_decode(text)
    except (binascii.Error, ValueError):
        raise GroupCryptoError("bad_base64", "不是合法的 Base64URL") from None
    if rc.b64u_encode(raw) != text:
        raise GroupCryptoError("bad_base64", "Base64URL 不是规范编码")
    if length is not None and len(raw) != length:
        raise GroupCryptoError("bad_base64", "解码后长度不对")
    return raw


def is_ident(value: Any) -> bool:
    """group_id / member_id / post_id / invite_id：12 位 [A-Za-z0-9]。"""
    return isinstance(value, str) and len(value) == 12 and value.isascii() and value.isalnum()


def is_invite_code(value: Any) -> bool:
    return isinstance(value, str) and len(value) == 16 and value.isascii() and value.isalnum()


def is_cmd_id(value: Any) -> bool:
    return isinstance(value, str) and bool(_CMD_ID_RE.fullmatch(value))


def is_group_key_b64u(value: Any) -> bool:
    try:
        b64u_strict_decode(value, 16)
    except GroupCryptoError:
        return False
    return True


def new_ident() -> str:
    return "".join(secrets.choice(_ID_ALPHABET) for _ in range(12))


def new_cmd_id() -> str:
    return secrets.token_hex(8)


def new_group_key() -> bytes:
    return os.urandom(16)


def secret_hash(secret: str) -> str:
    """Relay 保存 invite_code / member_secret 的方式：hex(SHA-256(utf8))。"""
    return hashlib.sha256(secret.encode("utf-8")).hexdigest()


def parse_item_id(value: Any) -> Optional[int]:
    """§5.4 规范十进制 item_id（1~2147483647，无前导零 / 符号 / 空白）；不合法返回 None。"""
    if not isinstance(value, str) or not _CANON_INT_RE.fullmatch(value):
        return None
    number = int(value)
    return number if number <= MAX_ITEM_ID else None


def is_item_id(value: Any) -> bool:
    return parse_item_id(value) is not None


# ── §3 密钥派生 ──


def _hkdf(ikm: bytes, info: bytes) -> bytes:
    return HKDF(algorithm=hashes.SHA256(), length=32, salt=GROUP_SALT, info=info).derive(ikm)


def post_enc_key(group_post_key: bytes, group_id: str, post_id: str) -> bytes:
    return _hkdf(group_post_key, f"dc115-g-post-enc-v1|{group_id}|{post_id}".encode("utf-8"))


def post_mac_key(group_mac_key: bytes, group_id: str, post_id: str) -> bytes:
    return _hkdf(group_mac_key, f"dc115-g-post-mac-v1|{group_id}|{post_id}".encode("utf-8"))


@dataclass(frozen=True)
class GroupKeys:
    """§3 第一层群级子密钥。repr 不含密钥，避免误写日志。"""

    meta: bytes = field(repr=False)
    post: bytes = field(repr=False)
    mac: bytes = field(repr=False)
    cmd: bytes = field(repr=False)

    def post_keys(self, group_id: str, post_id: str) -> Tuple[bytes, bytes]:
        """第二层：(post_enc_key, post_mac_key)，油猴交接只传这两个。"""
        return post_enc_key(self.post, group_id, post_id), post_mac_key(self.mac, group_id, post_id)


def derive_group_keys(group_key: bytes) -> GroupKeys:
    if not isinstance(group_key, (bytes, bytearray)) or len(group_key) != 16:
        raise ValueError("group_key 必须是 16 字节")
    ikm = bytes(group_key)
    return GroupKeys(
        meta=_hkdf(ikm, b"dc115-group-meta-v1"),
        post=_hkdf(ikm, b"dc115-group-post-v1"),
        mac=_hkdf(ikm, b"dc115-group-mac-v1"),
        cmd=_hkdf(ikm, b"dc115-group-cmd-v1"),
    )


def derive_group_keys_b64u(key_b64u: str) -> GroupKeys:
    return derive_group_keys(b64u_strict_decode(key_b64u, 16))


# ── §4 AAD 与加密封包 ──


def _dec(value: Any) -> str:
    if not rc.is_int(value) or value < 0:
        raise ValueError("版本号必须是非负整数")
    return str(value)


def aad_profile(group_id: str, profile_version: int) -> str:
    return f"dc115-g-profile-v1|{group_id}|{_dec(profile_version)}"


def aad_member(group_id: str, member_id: str) -> str:
    return f"dc115-g-member-v1|{group_id}|{member_id}"


def aad_card(group_id: str, post_id: str, author_mid: str, revision: int) -> str:
    return f"dc115-g-card-v1|{group_id}|{post_id}|{author_mid}|{_dec(revision)}"


def aad_manifest(group_id: str, post_id: str, author_mid: str, revision: int) -> str:
    return f"dc115-g-manifest-v1|{group_id}|{post_id}|{author_mid}|{_dec(revision)}"


def aad_cmd(group_id: str, target_mid: str, cmd_id: str) -> str:
    return f"dc115-g-cmd-v1|{group_id}|{target_mid}|{cmd_id}"


def aad_reply(group_id: str, target_mid: str, cmd_id: str) -> str:
    return f"dc115-g-cmd-reply-v1|{group_id}|{target_mid}|{cmd_id}"


def aad_bind(group_id: str, member_id: str) -> str:
    return f"dc115-g-bind-v1|{group_id}|{member_id}"


def _limits(kind: str) -> Tuple[int, int]:
    try:
        return SEAL_LIMITS[kind]
    except KeyError:
        raise ValueError(f"未知的密文类型: {kind}") from None


def seal(kind: str, key: bytes, aad: str, obj: Any, nonce: Optional[bytes] = None) -> str:
    """紧凑 JSON → gzip → AES-256-GCM(aad) → b64std(0x01||nonce||ct)；超出 §4 上限时抛 GroupCryptoError。"""
    payload_limit, plain_limit = _limits(kind)
    plain = json.dumps(obj, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
    if len(plain) > plain_limit:
        raise GroupCryptoError("too_large", f"内容超过 {plain_limit // KIB} KiB 上限")
    nonce = nonce if nonce is not None else os.urandom(12)
    if len(nonce) != 12:
        raise ValueError("nonce 必须是 12 字节")
    ct = AESGCM(key).encrypt(nonce, gzip.compress(plain, mtime=0), aad.encode("utf-8"))
    payload = bytes([PAYLOAD_VERSION]) + nonce + ct
    if len(payload) > payload_limit:
        raise GroupCryptoError("too_large", f"密文超过 {payload_limit // KIB} KiB 上限")
    return base64.b64encode(payload).decode("ascii")


def open_sealed(kind: str, key: bytes, aad: str, sealed: Any) -> Dict[str, Any]:
    """解封并解析为 JSON 对象（字段校验见 validate_*）。任何失败都抛 GroupCryptoError，不回退尝试别的 AAD。"""
    payload_limit, plain_limit = _limits(kind)
    if not isinstance(sealed, str):
        raise GroupCryptoError("bad_base64", "密文格式不对")
    if len(sealed) > 4 * ((payload_limit + 2) // 3):
        raise GroupCryptoError("too_large", "密文超过上限")
    try:
        payload = base64.b64decode(sealed, validate=True)
    except (binascii.Error, ValueError):
        raise GroupCryptoError("bad_base64", "密文不是合法的 Base64") from None
    if len(payload) > payload_limit:
        raise GroupCryptoError("too_large", "密文超过上限")
    if len(payload) < rc.MIN_PAYLOAD_BYTES:
        raise GroupCryptoError("too_short", "密文过短")
    if payload[0] != PAYLOAD_VERSION:
        raise GroupCryptoError("bad_version", f"不支持的封包版本: {payload[0]}")
    try:
        gz = AESGCM(key).decrypt(payload[1:13], payload[13:], aad.encode("utf-8"))
    except InvalidTag:
        raise GroupCryptoError("decrypt_failed", "解密失败：数据被篡改或密钥不对") from None
    try:
        plain = rc._gunzip_limited(gz, plain_limit)
    except rc.ManifestError:
        raise GroupCryptoError("bad_plaintext", "解压后过大或 gzip 数据不完整") from None
    except (zlib.error, EOFError, OSError):
        raise GroupCryptoError("bad_plaintext", "gzip 数据损坏") from None
    try:
        data = json.loads(plain.decode("utf-8"))
    except (UnicodeDecodeError, ValueError):
        raise GroupCryptoError("bad_plaintext", "明文不是合法的 UTF-8 JSON") from None
    if not isinstance(data, dict):
        raise GroupCryptoError("bad_plaintext", "明文必须是 JSON 对象")
    return data


# ── §6 群 challenge ──


def group_challenge_message(group_id: str, post_id: str, item_id: str, start: int, end: int, ts: int) -> bytes:
    return f"dc115-g-challenge-v1|{group_id}|{post_id}|{item_id}|{start}|{end}|{ts}".encode("utf-8")


def group_challenge_mac(mac_key: bytes, group_id: str, post_id: str, item_id: str,
                        start: int, end: int, ts: int) -> str:
    msg = group_challenge_message(group_id, post_id, item_id, start, end, ts)
    return hmac.new(mac_key, msg, hashlib.sha256).hexdigest()


def verify_group_challenge_mac(mac_key: bytes, group_id: str, post_id: str, item_id: str,
                               start: int, end: int, ts: int, mac: Any) -> bool:
    """常数时间比较；mac 必须是 64 位小写十六进制。"""
    if not rc.is_hex64_lower(mac):
        return False
    expected = group_challenge_mac(mac_key, group_id, post_id, item_id, start, end, ts)
    return hmac.compare_digest(expected.encode("ascii"), mac.encode("ascii"))


# ── §7 保种区间编码 ──

RANGES_ALL = "all"


@dataclass(frozen=True)
class ItemRanges:
    """§7 解码结果：all=True 表示持有当前清单全部文件；否则 spans 为升序、不相邻的闭区间。"""

    all: bool
    spans: Tuple[Tuple[int, int], ...] = ()

    def contains(self, item_id: Any) -> bool:
        if self.all:
            return True
        number = item_id if rc.is_int(item_id) else parse_item_id(item_id)
        if number is None:
            return False
        lo, hi = 0, len(self.spans)
        while lo < hi:
            mid = (lo + hi) // 2
            a, b = self.spans[mid]
            if number < a:
                hi = mid
            elif number > b:
                lo = mid + 1
            else:
                return True
        return False


def _segment(a: int, b: int) -> str:
    return str(a) if a == b else f"{a}-{b}"


def _collapse_spans(item_ids: Iterable[Any]) -> List[Tuple[int, int]]:
    numbers = set()
    for value in item_ids:
        number = value if rc.is_int(value) and 1 <= value <= MAX_ITEM_ID else parse_item_id(value)
        if number is None:
            raise GroupCryptoError("bad_ranges", "item_id 不是规范十进制整数")
        numbers.add(number)
    if not numbers:
        raise GroupCryptoError("bad_ranges", "保种声明不能为空（什么都不持有时应取消注册）")
    spans: List[Tuple[int, int]] = []
    start = prev = None
    for number in sorted(numbers):
        if start is None:
            start = prev = number
        elif number == prev + 1:
            prev = number
        else:
            spans.append((start, prev))
            start = prev = number
    spans.append((start, prev))
    return spans


def encode_ranges(item_ids: Iterable[Any]) -> str:
    """把 item_id 集合编码为规范区间串（如 {1,2,3,5,7,8} → "1-3,5,7-8"）。空集合或超过 5000 段时抛错。"""
    spans = _collapse_spans(item_ids)
    if len(spans) > MAX_RANGE_SEGMENTS:
        raise GroupCryptoError("bad_ranges", f"保种区间超过 {MAX_RANGE_SEGMENTS} 段")
    return ",".join(_segment(a, b) for a, b in spans)


def encode_ranges_bounded(
    item_ids: Iterable[Any],
    *,
    max_segments: int = MAX_RANGE_SEGMENTS,
    max_chars: int = MAX_RANGES_CHARS,
) -> Tuple[str, bool]:
    """把 item_id 集合编码为满足段数与字节预算的规范区间串，返回 (ranges, truncated)。

    超出 max_segments 或 max_chars 时，按区间覆盖文件数降序优先保留最大连续段，
    再按起始 ID 升序拼成合法规范串——绝不误报未持有的文件（也不会报 "all"）。"""
    spans = _collapse_spans(item_ids)
    if len(spans) <= max_segments:
        encoded = ",".join(_segment(a, b) for a, b in spans)
        if len(encoded) <= max_chars:
            return encoded, False
    # 优先保留包含文件最多的连续段（相同长度优先靠前段），满足段数与字符预算
    ranked = sorted(spans, key=lambda s: (-(s[1] - s[0] + 1), s[0]))
    chosen: List[Tuple[int, int]] = []
    used_chars = 0
    for span in ranked:
        if len(chosen) >= max_segments:
            break
        seg = _segment(span[0], span[1])
        need = len(seg) + (1 if chosen else 0)
        if used_chars + need > max_chars:
            continue
        chosen.append(span)
        used_chars += need
    if not chosen:
        raise GroupCryptoError("bad_ranges", "保种区间无法在帧字节上限内编码")
    chosen.sort(key=lambda s: s[0])
    return ",".join(_segment(a, b) for a, b in chosen), True


def decode_ranges(text: Any) -> ItemRanges:
    """严格解码：拒绝任何不规范形式（"1-1"、"3,1"、"1-2,3"、"01"、" 1"、"1-"、空段等）。"""
    if text == RANGES_ALL:
        return ItemRanges(all=True)
    if not isinstance(text, str) or not text or len(text) > MAX_RANGES_CHARS:
        raise GroupCryptoError("bad_ranges", "保种区间不合法")
    parts = text.split(",")
    if len(parts) > MAX_RANGE_SEGMENTS:
        raise GroupCryptoError("bad_ranges", f"保种区间超过 {MAX_RANGE_SEGMENTS} 段")
    spans: List[Tuple[int, int]] = []
    for part in parts:
        a_text, dash, b_text = part.partition("-")
        a = parse_item_id(a_text)
        b = parse_item_id(b_text) if dash else a
        if a is None or b is None or (dash and a >= b) or (spans and a <= spans[-1][1] + 1):
            raise GroupCryptoError("bad_ranges", "保种区间不合法")
        spans.append((a, b))
    return ItemRanges(all=False, spans=tuple(spans))


# ── §1 绑定码 ──


def normalize_bind_code(text: Any) -> str:
    """去掉两端 ASCII 空白 → 必须全为 ASCII（防 "ſ".upper() == "S"）→ 转大写 → 恰好 8 位且全在字母表内。"""
    if not isinstance(text, str):
        raise GroupCryptoError("invalid_bind_code", "绑定码不合法")
    code = text.strip(_ASCII_WS)
    if not code.isascii():
        raise GroupCryptoError("invalid_bind_code", "绑定码不合法")
    code = code.upper()
    if len(code) != 8 or any(c not in BIND_ALPHABET for c in code):
        raise GroupCryptoError("invalid_bind_code", "绑定码不合法")
    return code


def new_bind_code() -> str:
    return "".join(secrets.choice(BIND_ALPHABET) for _ in range(8))


def bind_code_equal(expected: str, given: Any) -> bool:
    """§5.7 群主核销：先规范化用户输入，再常数时间比较。"""
    try:
        normalized = normalize_bind_code(given)
    except GroupCryptoError:
        return False
    return hmac.compare_digest(expected.upper().encode("ascii", "replace"), normalized.encode("ascii"))


# ── §2 链接 ──

LINK_ERRORS = {
    "invalid_group_id": "链接里的群 ID 不合法",
    "invalid_post_id": "链接里的帖子 ID 不合法",
    "invalid_invite": "链接缺少或损坏邀请码（#i=）",
    "invalid_key": "链接缺少或损坏群密钥（#k=）",
    "invalid_relay": "链接里的 Relay 地址不合法",
    "not_a_group_link": "不是群组链接（应为 https://<relay>/g/<群ID>#i=<邀请码>&k=<密钥>）",
    "unrecognized": "无法识别的群组链接",
}


def _kv(text: str) -> Dict[str, str]:
    """按 & 拆分、按第一个 = 切成键值；同名键以最后一个为准。"""
    return dict(part.partition("=")[::2] for part in text.split("&") if part)


def _link_result(group_id: str, post_id: Optional[str], frag: Dict[str, str],
                 raw_relay: Optional[str], compact: bool) -> Dict[str, Any]:
    # 校验顺序固定：group_id → p → i → k → Relay，报第一个错误
    if not is_ident(group_id):
        return {"error": "invalid_group_id"}
    if post_id is not None and not is_ident(post_id):
        return {"error": "invalid_post_id"}
    public = not compact and "i" not in frag and "k" not in frag
    invite, key = frag.get("i", ""), frag.get("k", "")
    if not public:
        if not is_invite_code(invite):
            return {"error": "invalid_invite"}
        if not is_group_key_b64u(key):
            return {"error": "invalid_key"}
    relay = None
    if raw_relay is not None:
        if not rc._valid_relay_url(raw_relay):
            return {"error": "invalid_relay"}
        relay = rc._canonical_relay(raw_relay)
    if public:
        return {"kind": "group_public", "group_id": group_id, "relay": relay, "post_id": post_id}
    return {"kind": "group_invite", "group_id": group_id, "relay": relay, "post_id": post_id,
            "invite_code": invite, "key_b64u": key}


def parse_group_link(text: Any) -> Dict[str, Any]:
    """§2.1：解析网页邀请 / 公屏链接与 dc115g:// 紧凑码。

    成功返回 {kind, group_id, relay, post_id[, invite_code, key_b64u]}（relay 为 None 表示紧凑码省略了 r=，
    用插件设置中的默认 Relay）；失败返回 {error: ...}，错误码见 LINK_ERRORS。
    """
    text = text.strip(_ASCII_WS) if isinstance(text, str) else ""
    lowered = text.lower()
    if lowered.startswith("dc115g://"):
        body, _, fragment = text[len("dc115g://"):].partition("#")
        group_id, _, query = body.partition("?")
        params = _kv(query)
        raw_relay = unquote(params["r"]) if "r" in params else None
        return _link_result(group_id, params.get("p"), _kv(fragment), raw_relay, compact=True)
    if lowered.startswith(("http://", "https://")):
        # 按 PROTOCOL.md §1 字面切分（与 rapid_crypto.parse_link 相同），不用 urlsplit
        scheme, _, rest = text.partition("://")
        rest, _, fragment = rest.partition("#")
        rest, _, query = rest.partition("?")
        netloc, slash, path = rest.partition("/")
        segs = (slash + path).rstrip("/").split("/")
        if len(segs) != 3 or segs[1] != "g":
            return {"error": "not_a_group_link"}
        return _link_result(segs[2], _kv(query).get("p"), _kv(fragment),
                            f"{scheme.lower()}://{netloc}", compact=False)
    return {"error": "unrecognized"}


def group_invite_link(relay: str, group_id: str, invite_code: str, key_b64u: str) -> str:
    return f"{relay.rstrip('/')}/g/{group_id}#i={invite_code}&k={key_b64u}"


def group_compact_code(relay: Optional[str], group_id: str, invite_code: str, key_b64u: str,
                       post_id: Optional[str] = None) -> str:
    query = []
    if relay:
        query.append("r=" + quote(relay.rstrip("/"), safe=""))
    if post_id:
        query.append("p=" + post_id)
    q = ("?" + "&".join(query)) if query else ""
    return f"dc115g://{group_id}{q}#i={invite_code}&k={key_b64u}"


def group_public_link(relay: str, group_id: str, post_id: Optional[str] = None) -> str:
    """公屏入口（TG / QQ 播报用），绝不含 #i= / #k=。"""
    base = f"{relay.rstrip('/')}/g/{group_id}"
    return f"{base}?p={post_id}" if post_id else base


# ── §8 网页 → 油猴交接 ──


def _is_canonical_relay(relay: Any) -> bool:
    return isinstance(relay, str) and rc._valid_relay_url(relay) and relay == rc._canonical_relay(relay)


def encode_handoff(relay: str, group_id: str, post_id: str, handoff_token: str,
                   enc_key: bytes, mac_key: bytes) -> str:
    if (not _is_canonical_relay(relay) or not is_ident(group_id) or not is_ident(post_id)
            or not isinstance(handoff_token, str) or not _TOKEN_RE.fullmatch(handoff_token)
            or len(enc_key) != 32 or len(mac_key) != 32):
        raise ValueError("交接参数不合法")
    payload = {"v": 1, "r": relay, "g": group_id, "p": post_id, "t": handoff_token,
               "ek": rc.b64u_encode(enc_key), "mk": rc.b64u_encode(mac_key)}
    return rc.b64u_encode(json.dumps(payload, ensure_ascii=False, separators=(",", ":")).encode("utf-8"))


def _handoff_fields(data: Any) -> Optional[Dict[str, Any]]:
    if not isinstance(data, dict) or not rc.is_int(data.get("v")) or data.get("v") != 1:
        return None
    relay, group_id, post_id, token = data.get("r"), data.get("g"), data.get("p"), data.get("t")
    if not _is_canonical_relay(relay) or not is_ident(group_id) or not is_ident(post_id):
        return None
    if not isinstance(token, str) or not _TOKEN_RE.fullmatch(token):
        return None
    try:
        enc_key = b64u_strict_decode(data.get("ek"), 32)
        mac_key = b64u_strict_decode(data.get("mk"), 32)
    except GroupCryptoError:
        return None
    return {"relay": relay, "group_id": group_id, "post_id": post_id, "handoff_token": token,
            "post_enc_key": enc_key, "post_mac_key": mac_key}


def decode_handoff(text: Any) -> Dict[str, Any]:
    """解析 #dc115g= 载荷；任何不合法都抛 GroupCryptoError("invalid_handoff")，不区分原因。"""
    fields = None
    if isinstance(text, str) and len(text) <= MAX_HANDOFF_CHARS:
        try:
            fields = _handoff_fields(json.loads(b64u_strict_decode(text).decode("utf-8")))
        except (UnicodeDecodeError, ValueError):
            fields = None
    if fields is None:
        raise GroupCryptoError("invalid_handoff", "交接数据不合法")
    return fields


# ── §5 明文结构校验 ──


def _check_v(data: Any, code: str) -> None:
    if not isinstance(data, dict):
        raise GroupCryptoError(code, "必须是 JSON 对象")
    if not rc.is_int(data.get("v")) or data.get("v") != 1:
        raise GroupCryptoError(code, "版本 v 必须是 1")


def _text(data: Dict[str, Any], key: str, lo: int, hi: int, code: str) -> str:
    value = data.get(key)
    if not isinstance(value, str) or "\x00" in value or not lo <= len(value) <= hi:
        raise GroupCryptoError(code, f"{key} 必须是 {lo}~{hi} 个字符的字符串")
    return value


def _uint(data: Dict[str, Any], key: str, lo: int, hi: int, code: str) -> int:
    value = data.get(key)
    if not rc.is_int(value) or not lo <= value <= hi:
        raise GroupCryptoError(code, f"{key} 必须是 {lo}~{hi} 的整数")
    return value


def validate_profile(data: Any) -> Dict[str, Any]:
    """§5.1 群资料 / 公告。"""
    code = "invalid_profile"
    _check_v(data, code)
    return {"v": 1, "name": _text(data, "name", 1, 64, code),
            "description": _text(data, "description", 0, 2000, code),
            "announcement": _text(data, "announcement", 0, 4000, code)}


def validate_member_profile(data: Any) -> Dict[str, Any]:
    """§5.2 成员资料。"""
    code = "invalid_member_profile"
    _check_v(data, code)
    return {"v": 1, "nickname": _text(data, "nickname", 1, 32, code),
            "join_note": _text(data, "join_note", 0, 200, code)}


def validate_card(data: Any) -> Dict[str, Any]:
    """§5.3 帖子卡片（file_count / total_size 与清单的一致性见 check_card_matches_manifest）。"""
    code = "invalid_card"
    _check_v(data, code)
    title = _text(data, "title", 1, 200, code)
    description = _text(data, "description", 0, 4000, code)
    tags = data.get("tags")
    if not isinstance(tags, list) or len(tags) > 16:
        raise GroupCryptoError(code, "tags 必须是不超过 16 项的数组")
    seen = set()
    for tag in tags:
        if (not isinstance(tag, str) or "\x00" in tag or not 1 <= len(tag) <= 32 or "," in tag
                or tag != tag.strip(_ASCII_WS) or tag in seen):
            raise GroupCryptoError(code, "标签不合法（1~32 个字符、不含逗号、两端无空白、不重复）")
        seen.add(tag)
    file_count = _uint(data, "file_count", 1, rc.MAX_ITEMS, code)
    total_size = _uint(data, "total_size", 0, rc.MAX_SAFE_INT, code)
    is_series = data.get("is_series")
    if not isinstance(is_series, bool):
        raise GroupCryptoError(code, "is_series 必须是布尔值")
    change_summary = _text(data, "change_summary", 0, 500, code)
    created_at = _uint(data, "created_at", 0, rc.MAX_SAFE_INT, code)
    updated_at = _uint(data, "updated_at", 0, rc.MAX_SAFE_INT, code)
    if created_at > updated_at:
        raise GroupCryptoError(code, "created_at 不能晚于 updated_at")
    return {"v": 1, "title": title, "description": description, "tags": list(tags),
            "file_count": file_count, "total_size": total_size, "is_series": is_series,
            "change_summary": change_summary, "created_at": created_at, "updated_at": updated_at}


def validate_group_manifest(data: Any) -> Dict[str, Any]:
    """§5.4：PROTOCOL.md §3.1 全部规则 + items[].id 必须是规范十进制整数。返回归一化副本。"""
    try:
        out = rc.validate_manifest(data)
    except GroupCryptoError:
        raise
    except rc.ManifestError as e:
        raise GroupCryptoError("invalid_manifest", str(e)) from None
    for index, item in enumerate(out["items"]):
        if not is_item_id(item["id"]):
            raise GroupCryptoError("invalid_manifest", f"items[{index}].id 必须是 1~2147483647 的规范十进制整数")
    return out


def check_card_matches_manifest(card: Dict[str, Any], manifest: Dict[str, Any]) -> None:
    items = manifest["items"]
    if card["file_count"] != len(items) or card["total_size"] != sum(item["size"] for item in items):
        raise GroupCryptoError("card_mismatch", "帖子卡片的文件数 / 总大小与清单不一致")


def build_save_cmd(cmd_id: str, post_id: str, seq: int, ts: int) -> Dict[str, Any]:
    return {"v": 1, "cmd": "save_post", "cmd_id": cmd_id, "post_id": post_id, "seq": seq, "ts": ts}


def validate_cmd(data: Any, cmd_id: str) -> Dict[str, Any]:
    """§5.5 远程指令（只校验形状；时间窗 / 防重放 / 未知 cmd 由执行方按回执码处理）。"""
    code = "invalid_cmd"
    _check_v(data, code)
    cmd = _text(data, "cmd", 1, 32, code)
    if data.get("cmd_id") != cmd_id:
        raise GroupCryptoError(code, "cmd_id 与 AAD 不一致")
    out: Dict[str, Any] = {"v": 1, "cmd": cmd, "cmd_id": cmd_id, "ts": _uint(data, "ts", 0, rc.MAX_SAFE_INT, code)}
    if cmd == "save_post":
        if not is_ident(data.get("post_id")):
            raise GroupCryptoError(code, "post_id 不合法")
        out["post_id"] = data["post_id"]
        out["seq"] = _uint(data, "seq", 1, rc.MAX_SAFE_INT, code)
    return out


def cmd_ts_ok(ts: int, now: int) -> bool:
    return abs(now - ts) <= CMD_TS_WINDOW


def build_reply(cmd_id: str, ok: bool, code: str, message: str = "") -> Dict[str, Any]:
    if code not in REPLY_CODES:
        raise ValueError(f"未知的回执码: {code}")
    text = (message or "").replace("\x00", "")[:200]
    return {"v": 1, "cmd_id": cmd_id, "ok": bool(ok), "code": code, "message": text}


def validate_reply(data: Any, cmd_id: str) -> Dict[str, Any]:
    """§5.6 远程指令回执。"""
    code = "invalid_reply"
    _check_v(data, code)
    if data.get("cmd_id") != cmd_id:
        raise GroupCryptoError(code, "cmd_id 与 AAD 不一致")
    reply_code = data.get("code")
    if not isinstance(data.get("ok"), bool) or not isinstance(reply_code, str) or reply_code not in REPLY_CODES:
        raise GroupCryptoError(code, "回执格式不对")
    return {"v": 1, "cmd_id": cmd_id, "ok": data["ok"], "code": reply_code,
            "message": _text(data, "message", 0, 200, code)}


def build_bind(bind_code: str, created_at: int) -> Dict[str, Any]:
    return {"v": 1, "code": normalize_bind_code(bind_code), "created_at": created_at}


def validate_bind(data: Any) -> Dict[str, Any]:
    """§5.7 绑定码登记（有效期判断见 bind_code_expired）。"""
    code = "invalid_bind"
    _check_v(data, code)
    try:
        bind_code = normalize_bind_code(data.get("code"))
    except GroupCryptoError:
        raise GroupCryptoError(code, "绑定码不合法") from None
    return {"v": 1, "code": bind_code, "created_at": _uint(data, "created_at", 0, rc.MAX_SAFE_INT, code)}


def bind_code_expired(bind: Dict[str, Any], now: int) -> bool:
    return bind["created_at"] + BIND_CODE_TTL <= now
