"""MCP 桥接公共工具：错误类型、宿主异常映射、脱敏、结果裁剪。"""

import json
import re
from typing import Any, Optional, Tuple

# 工具错误码 → REST 状态码
HTTP_STATUS = {
    "invalid_params": 400,
    "forbidden": 403,
    "not_found": 404,
    "rejected": 409,
    "unsupported": 501,
    "host_too_old": 501,
    "busy": 503,
    "auth_expired": 502,
    "host_error": 502,
}


class ToolError(Exception):
    """工具执行失败。message 直接给模型 / 用户看，code 见 HTTP_STATUS。"""

    def __init__(self, message: str, code: str = "host_error", *, before_execution: bool = False):
        super().__init__(message)
        self.code = code
        self.message = message
        self.before_execution = before_execution


def map_exception(exc: BaseException) -> ToolError:
    """宿主 / 网盘异常 → ToolError（按宿主阶段 1 的异常约定）。"""
    if isinstance(exc, ToolError):
        return exc
    text = redact_text(str(exc)) or type(exc).__name__
    if type(exc).__name__ == "DriveAuthError":
        return ToolError(f"网盘凭证失效：{text}", "auth_expired")
    if isinstance(exc, PermissionError):
        return ToolError(f"没有权限：{text}", "forbidden")
    if isinstance(exc, LookupError):
        return ToolError(f"对象不存在：{text}", "not_found")
    if isinstance(exc, NotImplementedError):
        return ToolError("该网盘不支持这个操作", "unsupported")
    if isinstance(exc, TimeoutError):
        return ToolError(f"网盘繁忙或超时，请稍后再试：{text}", "busy")
    if isinstance(exc, ValueError):
        return ToolError(text, "rejected")
    if isinstance(exc, RuntimeError):
        return ToolError(f"DriveCat 内部错误：{text}", "host_error")
    return ToolError(f"{type(exc).__name__}: {text}", "host_error")


# ── 脱敏（宿主 query_logs 已脱敏，这里兜底；事件数据、错误信息也走这里） ──

# 名字以这些词结尾的是密钥 / 口令（bot_token、botToken、QB_PASSWORD……），翻页用的 page_token 除外。
# 文本里的 名字=值 和 JSON 字段（_secret_key）共用
_SECRET_NAME = (r"(?i:password|passwd|pwd|passphrase|secret|(?<!page)(?<!page[_-])token|cookies?|authorization"
                r"|credentials?|(?:api|access|secret|private)[_-]?key)")
_STAR_QUERY = re.compile(r"\?(?:[^=&]*=)?\*+(?:&(?:[^=&]*=)?\*+)*")
_STARS_OR_REDACTED = re.compile(r"^(?:\*+|<redacted>)$")
_FRAGMENT_SECRET_KEYS = frozenset({
    "k", "i", "key", "token", "access_token", "id_token", "secret", "password", "passwd", "passphrase", "invite",
})

# 单遍线性扫描用（无嵌套量词 / 无反向引用回溯，输入再长都与长度成正比）
_FIELD_ASSIGN = re.compile(
    rf"(?<![A-Za-z0-9_-])([A-Za-z0-9_-]*{_SECRET_NAME})(\\{{0,8}}[\"'])?\s*[:=](\s*)"
)
_FIELD_END = re.compile(rf"{_SECRET_NAME}(?:\\{{0,8}}[\"'])?[:=]$")
_AUTH_SCHEME = re.compile(r"(?i)(?:basic|bearer|digest|token|apikey|qqbot)[ \t]+")
_COOKIE_VAL = re.compile(r"[^\s\"',;&}]+(?:;[ \t]*[^\s\"',;&}]+)*")
_UNQUOTED_STOP = frozenset("\"' \t\r\n,;&}")
_UNQUOTED_SKIP = frozenset({"true", "false", "null", "none"})
_MAX_ESCAPE_BS = 8
# URL 字符类里直接排除空白、引号、尖括号、反引号以及常见中日韩/全角标点与弯引号，避免误吃紧邻正文
_URL_STOP = r"\s\"'<>`\u3000-\u303f\uff01-\uff0f\uff1a-\uff20\uff3b-\uff40\uff5b-\uff65\u2018-\u201f\u2026"
_URL_TRAIL_PUNCT = frozenset(",;.:")
_URL_CLOSE_TO_OPEN = {")": "(", "]": "[", "}": "{"}


def _peel_url_tail(base: str, query: Optional[str], frag: Optional[str]) -> Tuple[Optional[str], Optional[str], str]:
    """剥离 URL 尾部的 ASCII 句尾标点与未配对闭合括号，严格 O(N) 线性复杂度（反向移下标、末尾一次切片）。"""
    tail = frag if frag is not None else query
    if tail is None or len(tail) <= 1:
        return query, frag, ""
    end = len(tail)
    balance = None
    while end > 1:
        last = tail[end - 1]
        if last in _URL_TRAIL_PUNCT:
            end -= 1
            continue
        opener = _URL_CLOSE_TO_OPEN.get(last)
        if opener is not None:
            if balance is None:
                full = base + (query or "") + (frag or "")
                balance = {c: full.count(c) - full.count(o) for c, o in _URL_CLOSE_TO_OPEN.items()}
            if balance[last] > 0:
                balance[last] -= 1
                end -= 1
                continue
        break
    if end == len(tail):
        return query, frag, ""
    kept, rest = tail[:end], tail[end:]
    if frag is not None:
        return query, kept, rest
    return kept, None, rest


def _hide_url_parts(match: "re.Match[str]") -> str:
    """单遍处理 URL 的 query 与 fragment（没有 query/fragment 的地址也一次吃掉，防止连串 URL 触发平方扫描）。"""
    base, query, frag = match.group(1), match.group(2), match.group(3)
    query, frag, suffix = _peel_url_tail(base, query, frag)
    lower = base.lower()
    is_dc115 = lower.startswith(("dc115://", "dc115g://"))
    if query is None:
        out_query = ""
    elif query == "?" or is_dc115 or _STAR_QUERY.fullmatch(query):
        out_query = query
    else:
        out_query = "?<redacted>"

    if frag is None:
        out_frag = ""
    else:
        body = frag[1:]
        if is_dc115:
            if not body or _STARS_OR_REDACTED.fullmatch(body):
                out_frag = frag
            elif "=" in body:
                parts = []
                for seg in body.split("&"):
                    if "=" in seg:
                        k, v = seg.split("=", 1)
                        parts.append(f"{k}=<redacted>" if v and not _STARS_OR_REDACTED.fullmatch(v) else seg)
                    else:
                        parts.append("<redacted>" if seg and not _STARS_OR_REDACTED.fullmatch(seg) else seg)
                out_frag = "#" + "&".join(parts)
            else:
                out_frag = "#<redacted>"
        else:
            changed = False
            parts = []
            for seg in body.split("&"):
                if "=" in seg:
                    k, v = seg.split("=", 1)
                    if k.lower() in _FRAGMENT_SECRET_KEYS and v and not _STARS_OR_REDACTED.fullmatch(v):
                        parts.append(f"{k}=<redacted>")
                        changed = True
                        continue
                parts.append(seg)
            out_frag = "#" + "&".join(parts) if changed else frag

    return f"{base}{out_query}{out_frag}{suffix}"


# 只由星号组成的值是插件自己打的码（http://user:******@host、?key=***），原样保留：插件认得它，写回去等于没改。
# 插件返回的文本可以有 1 MiB，正则执行期间占着整个进程：每条规则的耗时都要与文本长度成正比。
# 边界不用 \b：中文紧挨英文字母（如“连接https://...”）时 \b 失效，改用 ASCII 负向边界。
_REDACTIONS = [
    # 本插件自己的密钥
    (re.compile(r"dcb_[A-Za-z0-9_-]{16,}"), "dcb_<redacted>"),
    # URL query string + fragment 密钥（#k=、#i=、dc115://...#KEY）：合在一条线性正则里，无 query/fragment 也一次吃掉
    (
        re.compile(
            rf"(?i)(?<![A-Za-z0-9_])((?:https?|dc115g?)://[^{_URL_STOP}?#]+)(\?[^{_URL_STOP}#]+)?(#[^{_URL_STOP}]+)?"
        ),
        _hide_url_parts,
    ),
    # 地址里的用户名和密码：http://user:pass@host，到最后一个 @ 为止（排在上一条后面，那一条不认 < >）
    (
        re.compile(
            r"(?i)(?<![A-Za-z0-9_+.-])([a-z][a-z0-9+.-]{0,15}://)[^\s/?#:\"'<>]*:"
            r"(?!\*+@(?![^\s/?#\"'<>]*@))[^\s/?#\"'<>]*@"
        ),
        r"\1<redacted>@",
    ),
    # Telegram bot token（在路径里）
    (re.compile(r"(?<![A-Za-z0-9_])bot\d{5,}:[A-Za-z0-9_-]{20,}"), "bot<redacted>"),
    # 115 Cookie
    (re.compile(r"(?<![A-Za-z0-9_])(UID|CID|SEID|KID)=(?!\*+(?![^;\s&\"']))[^;\s&\"']+"), r"\1=<redacted>"),
    # Bearer xxx
    (re.compile(r"(?i)(?<![A-Za-z0-9_])bearer\s+[A-Za-z0-9._~+/=-]{8,}"), "Bearer <redacted>"),
    # JWT
    (re.compile(r"(?<![A-Za-z0-9_])eyJ[A-Za-z0-9_-]{6,1000}\.[A-Za-z0-9_-]{6,8000}\.[A-Za-z0-9_-]{6,}"),
     "<jwt-redacted>"),
]


def _is_nested_secret_field(text: str, pos: int) -> bool:
    """值的位置上直接又是一个秘密字段名（如 credentials:\\n  password: xxx），交给里层去打码。"""
    n = len(text)
    i = pos
    while i < n and text[i] in "[{(":
        i += 1
    bs = 0
    while i + bs < n and text[i + bs] == "\\" and bs < _MAX_ESCAPE_BS:
        bs += 1
    opened_quote = ""
    if i + bs < n and text[i + bs] in ("\"", "'"):
        opened_quote = text[i: i + bs + 1]
        i += bs + 1
    m = _FIELD_ASSIGN.match(text, i)
    if m is None:
        return False
    # 如果前面开了引号（如 credentials: "password": "x"），必须看到对应的闭合引号才算嵌套字段名，
    # 避免把 secret: "password=123" 里的字符串值当成嵌套字段名跳过
    if opened_quote:
        return m.group(2) == opened_quote
    # 嵌套字段的冒号 / 等号后面应跟空白或引号（如 credentials: password: x）；像 password=my-secret:123
    # 这样直接粘着非空白值的是密码本身，不算嵌套字段
    return bool(m.group(3)) or (m.end() < n and text[m.end()] in ("\"", "'"))


def _scan_quoted_end(text: str, val_start: int, bs_count: int, quote_char: str) -> Tuple[int, int]:
    """从引号内开头单遍线性向前找闭合引号，返回 (内容结束下标, 闭合引号后下标)。永不回溯。"""
    n = len(text)
    i = val_start
    # JSON 逐层转义的引号前缀反斜杠数为 2^k - 1（0, 1, 3, 7）：
    # 在第 k 层内，闭合引号前的连续反斜杠数满足 run % 2^(k+1) == 2^k - 1，从而正确识别以 \\ 结尾的合法字符串。
    json_level = (bs_count & (bs_count + 1)) == 0
    mask = 2 * (bs_count + 1) - 1 if json_level else 0
    while i < n:
        ch = text[i]
        if ch in ("\r", "\n"):
            return i, i
        if ch == "\\":
            j = i
            while j < n and text[j] == "\\":
                j += 1
            run = j - i
            if j < n and text[j] == quote_char:
                if json_level:
                    if (run & mask) == bs_count:
                        return j - bs_count, j + 1
                    if (run & bs_count) != bs_count:
                        outer_bs = (run ^ (run + 1)) >> 1
                        return j - outer_bs, j - outer_bs
                elif run == bs_count:
                    return i, j + 1
                i = j + 1
                continue
            i = j
            continue
        if ch == quote_char:
            if bs_count == 0:
                return i, i + 1
            if json_level:
                return i, i
        i += 1
    return i, i


def _redact_secret_fields(text: str) -> str:
    """单遍线性打码 名字=值 / "名字": "值" / 多段 Cookie，避免长转义引号触发正则回溯。"""
    n = len(text)
    out = []
    emitted = 0
    pos = 0
    while pos < n:
        m = _FIELD_ASSIGN.search(text, pos)
        if m is None:
            break
        val_pos = m.end()
        if val_pos >= n:
            break
        if _is_nested_secret_field(text, val_pos):
            pos = val_pos
            continue
        field_name = m.group(1)

        # 1. 带引号的值（支持最多 8 个反斜杠的嵌套转义，如 \"...\"）
        bs = 0
        while val_pos + bs < n and text[val_pos + bs] == "\\" and bs <= _MAX_ESCAPE_BS:
            bs += 1
        if bs <= _MAX_ESCAPE_BS and val_pos + bs < n and text[val_pos + bs] in ("\"", "'"):
            qc = text[val_pos + bs]
            val_start = val_pos + bs + 1
            close_start, close_end = _scan_quoted_end(text, val_start, bs, qc)
            inner = text[val_start:close_start]
            if inner and not _STARS_OR_REDACTED.fullmatch(inner):
                out.append(text[emitted:val_start])
                out.append("<redacted>")
                emitted = close_start
            pos = close_end
            continue

        # 2. 不带引号的空结构 / 括号开头不打码
        if text[val_pos] in "[]{}":
            pos = val_pos + 1
            continue

        # 3. 多段 Cookie（如 Cookie: a=1; session=SECRET; auth=SECRET2）
        if field_name.lower().endswith(("cookie", "cookies")):
            cm = _COOKIE_VAL.match(text, val_pos)
            if cm is not None:
                val = cm.group(0)
                if val.lower() not in _UNQUOTED_SKIP and not _STARS_OR_REDACTED.fullmatch(val):
                    out.append(text[emitted:val_pos])
                    out.append("<redacted>")
                    emitted = cm.end()
                pos = cm.end()
                continue

        # 4. 普通不带引号的值（含 Basic / Bearer 等前缀，以及无空格连写的下一字段如 secret: a\npassword: x）
        scan = val_pos
        am = _AUTH_SCHEME.match(text, scan)
        if am is not None:
            scan = am.end()
        end = scan
        while True:
            seg_start = end
            while end < n and text[end] not in _UNQUOTED_STOP:
                end += 1
            seg = text[seg_start:end]
            if seg and _FIELD_END.search(seg):
                # 值和下一个秘密字段名粘在一起（如 secret=a，bot_token: "hunter2"）：连同后面的值一起吃掉
                j = end
                while j < n and text[j] in " \t":
                    j += 1
                j_bs = 0
                while j + j_bs < n and text[j + j_bs] == "\\" and j_bs < _MAX_ESCAPE_BS:
                    j_bs += 1
                if j + j_bs < n and text[j + j_bs] in ("\"", "'"):
                    j += j_bs + 1
                if j > end and j < n and text[j] not in _UNQUOTED_STOP:
                    end = j
                    continue
            break
        val = text[val_pos:end]
        if (val and val[0] not in "[]{}" and val.lower() not in _UNQUOTED_SKIP
                and not _STARS_OR_REDACTED.fullmatch(val)):
            out.append(text[emitted:val_pos])
            out.append("<redacted>")
            emitted = end
        pos = max(end, val_pos + 1)

    if not out:
        return text
    out.append(text[emitted:])
    return "".join(out)


def redact_text(text: str) -> str:
    if not isinstance(text, str) or not text:
        return text
    for pattern, repl in _REDACTIONS:
        text = pattern.sub(repl, text)
    return _redact_secret_fields(text)


_SECRET_KEY = re.compile(_SECRET_NAME + "$")


def _secret_key(key: Any) -> bool:
    return isinstance(key, str) and bool(_SECRET_KEY.search(key))


def redact(value: Any) -> Any:
    """递归脱敏 dict / list 里的字符串；键名像密钥的字段整体打码（空值和 need_password 这类布尔值不打）。"""
    if isinstance(value, str):
        return redact_text(value)
    if isinstance(value, dict):
        return {k: "<redacted>" if v and v is not True and _secret_key(k) else redact(v) for k, v in value.items()}
    if isinstance(value, (list, tuple)):
        return [redact(v) for v in value]
    return value


# redact / _shorten_strings 和宿主日志脱敏留下的占位文字：不是真实内容，写回去会盖掉原值
_PLACEHOLDER = re.compile(r"<(?:jwt-)?redacted(?:-jwt)?>|…（截断，原长 \d+）")


def find_placeholder(value: Any, where: str) -> Optional[str]:
    """惰性查找打码 / 截断留下的占位文字，仅在命中时构造路径，避免长键名下大数组触发内存放大。"""
    trail: list = []  # [(is_index, key_or_index), ...]

    def format_path() -> str:
        parts = [where]
        for is_index, seg in trail:
            parts.append(f"[{seg}]" if is_index else f".{seg}")
        return "".join(parts)

    def scan(node: Any) -> Optional[str]:
        if isinstance(node, str):
            return format_path() if _PLACEHOLDER.search(node) else None
        if isinstance(node, dict):
            for k, v in node.items():
                trail.append((False, k))
                if isinstance(k, str) and _PLACEHOLDER.search(k):
                    return format_path()
                found = scan(v)
                if found:
                    return found
                trail.pop()
        elif isinstance(node, (list, tuple)):
            for i, item in enumerate(node):
                trail.append((True, i))
                found = scan(item)
                if found:
                    return found
                trail.pop()
        return None

    return scan(value)


# ── 结果裁剪：防止一次工具结果撑爆常驻 Agent 的上下文 ──


def dumps(value: Any) -> str:
    return json.dumps(value, ensure_ascii=False, separators=(",", ":"), default=str)


def _shorten_strings(value: Any, limit: int) -> Any:
    if isinstance(value, str):
        return value if len(value) <= limit else value[:limit] + f"…（截断，原长 {len(value)}）"
    if isinstance(value, dict):
        return {k: _shorten_strings(v, limit) for k, v in value.items()}
    if isinstance(value, list):
        return [_shorten_strings(v, limit) for v in value]
    return value


def _largest_list(value: Any) -> Tuple[int, Any]:
    """序列化后最长的列表（至少 2 项）：(大致长度, 列表)，没有返回 (0, None)。只遍历一遍。"""
    best: Tuple[int, Any] = (0, None)

    def size(node: Any) -> int:
        nonlocal best
        if isinstance(node, dict):
            return 2 + sum(len(str(k)) + 4 + size(v) for k, v in node.items())
        if isinstance(node, list):
            total = 2 + sum(1 + size(item) for item in node)
            if len(node) > 1 and total > best[0]:
                best = (total, node)
            return total
        return len(str(node)) + 2

    size(value)
    return best


def fit_payload(value: Any, max_chars: int) -> Any:
    """序列化后超过 max_chars 时：先截长字符串，再反复把最大的列表截短，最后整段截断。

    结果是 dict 时加 truncated=True、omitted_items=<砍掉的条数>；整段截断时只有 truncated 和 preview。
    """
    size = len(dumps(value))
    if size <= max_chars:
        return value
    for limit in (max_chars // 5, 400):  # 先试着每段文字多留一点
        shortened = _shorten_strings(value, limit)
        size = len(dumps(shortened))
        if size <= max_chars:
            break
    value, omitted = shortened, 0
    for rounds_left in range(40, 0, -1):
        if size <= max_chars:
            break
        largest, lst = _largest_list(value)
        if lst is None or largest * rounds_left < size - max_chars:  # 都是小列表，砍完也不够
            break
        # 远超上限时一次多砍一些：每一轮都要重新序列化整个结果
        keep = max(1, min(len(lst) // 2, 2 * len(lst) * max_chars // size))
        omitted += len(lst) - keep
        del lst[keep:]
        size = len(dumps(value))
    if size > max_chars:  # preview 会再转义一次，引号变长，最多两倍
        return {"truncated": True, "preview": dumps(value)[: max(0, max_chars // 2 - 100)]}
    if isinstance(value, dict):
        value = dict(value)
        value["truncated"] = True
        value["omitted_items"] = value.get("omitted_items", 0) + omitted
    return value


def clip(value: Any, limit: int = 500) -> Any:
    """单个字段的字符串截断（用于错误信息、文件名之外的长文本）。"""
    return _shorten_strings(value, limit)
