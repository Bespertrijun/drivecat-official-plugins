"""MCP 桥接公共工具：错误类型、宿主异常映射、脱敏、结果裁剪。"""

import json
import re
from typing import Any, Tuple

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

    def __init__(self, message: str, code: str = "host_error"):
        super().__init__(message)
        self.code = code
        self.message = message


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

_REDACTIONS = [
    # 本插件自己的密钥
    (re.compile(r"dcb_[A-Za-z0-9_-]{16,}"), "dcb_<redacted>"),
    # URL query string
    (re.compile(r"(\bhttps?://[^\s?#\"'<>]+)\?[^\s#\"'<>]*"), r"\1?<redacted>"),
    # Telegram bot token（在路径里）
    (re.compile(r"\bbot\d{5,}:[A-Za-z0-9_-]{20,}"), "bot<redacted>"),
    # 115 Cookie
    (re.compile(r"\b(UID|CID|SEID|KID)=[^;\s&\"']+"), r"\1=<redacted>"),
    # Authorization: Bearer xxx
    (re.compile(r"(?i)\bbearer\s+[A-Za-z0-9._~+/=-]{8,}"), "Bearer <redacted>"),
    # JWT
    (re.compile(r"\beyJ[A-Za-z0-9_-]{6,}\.[A-Za-z0-9_-]{6,}\.[A-Za-z0-9_-]{6,}"), "<jwt-redacted>"),
    # access_token=xxx / "refresh_token": "xxx" / cookie: xxx 等
    (
        re.compile(
            r"(?i)([\"']?\b(?:access_token|refresh_token|client_secret|api_key|apikey|password|passwd|cookie|cookies|token)\b[\"']?\s*[:=]\s*[\"']?)"
            r"[^\"'\s,;&}]+"
        ),
        r"\1<redacted>",
    ),
]


def redact_text(text: str) -> str:
    if not isinstance(text, str) or not text:
        return text
    for pattern, repl in _REDACTIONS:
        text = pattern.sub(repl, text)
    return text


# 键名本身表明是密钥 / 口令的字段整体打码（翻页用的 page_token 不算）
_SECRET_KEY = re.compile(r"(?i)(^|[_-])(password|passwd|pwd|secret|token|cookies?|authorization|api_?key|credentials?)$")


def _secret_key(key: Any) -> bool:
    return isinstance(key, str) and "page" not in key.lower() and bool(_SECRET_KEY.search(key))


def redact(value: Any) -> Any:
    """递归脱敏 dict / list 里的字符串；键名像密钥的字段整体打码。"""
    if isinstance(value, str):
        return redact_text(value)
    if isinstance(value, dict):
        return {k: "<redacted>" if _secret_key(k) and v not in (None, "") else redact(v) for k, v in value.items()}
    if isinstance(value, (list, tuple)):
        return [redact(v) for v in value]
    return value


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


def _largest_list(value: Any, best: Tuple[int, Any] = (0, None)) -> Tuple[int, Any]:
    if isinstance(value, list):
        size = len(dumps(value))
        if len(value) > 1 and size > best[0]:
            best = (size, value)
        for item in value:
            best = _largest_list(item, best)
    elif isinstance(value, dict):
        for item in value.values():
            best = _largest_list(item, best)
    return best


def fit_payload(value: Any, max_chars: int) -> Any:
    """序列化后超过 max_chars 时：先截长字符串，再反复把最大的列表砍半，最后整段截断。

    结果是 dict 时加 truncated=True、omitted_items=<砍掉的条数>。
    """
    if len(dumps(value)) <= max_chars:
        return value
    value = _shorten_strings(value, 400)
    omitted = 0
    for _ in range(40):
        if len(dumps(value)) <= max_chars:
            break
        _, lst = _largest_list(value)
        if lst is None:
            break
        keep = max(1, len(lst) // 2)
        omitted += len(lst) - keep
        del lst[keep:]
    if len(dumps(value)) > max_chars:
        return {"truncated": True, "preview": dumps(value)[: max(0, max_chars - 200)]}
    if isinstance(value, dict):
        value = dict(value)
        value["truncated"] = True
        value["omitted_items"] = value.get("omitted_items", 0) + omitted
    return value


def clip(value: Any, limit: int = 500) -> Any:
    """单个字段的字符串截断（用于错误信息、文件名之外的长文本）。"""
    return _shorten_strings(value, limit)
