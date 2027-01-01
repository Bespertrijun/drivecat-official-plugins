"""旧格式 115 秒传分享码（无 Relay 降级模式）编解码。

纯函数，不依赖宿主。分享码每行一条：

    115://名称|大小|SHA1[|preid]

- `115://` 前缀可有可无
- 名称允许含 `/`，表示相对路径（导入时逐级建目录）；路径规则与 dc115 清单一致
- preid 是文件前 128KB 的 SHA1，可选；只在 115 二次校验区间恰好为 `0-131071` 时有用
- 旧分享码没有在线应答者：115 要求校验其他随机区间时只能失败（整文件区间用 SHA1 本身应答）
- 名称里有 `|` 或换行（含 str.splitlines 认的所有行分隔符）的文件无法写成一行分享码，导出时跳过
"""

import re
from typing import Any, Dict, List, Optional, Tuple

from rapid_crypto import MAX_ITEMS, path_error

CODE_PREFIX = "115://"

_SHA1_RE = re.compile(r"[0-9a-fA-F]{40}")


def _is_sha1(value: str) -> bool:
    return bool(_SHA1_RE.fullmatch(value))


def _split_path(raw_name: str) -> Tuple[Optional[List[str]], str]:
    """把名称拆成目录段 + 文件名。返回 (段列表, 错误信息)，合法时错误信息为空串。"""
    trimmed = raw_name.strip().strip("/")
    if not trimmed:
        return None, "名称为空"
    err = path_error(trimmed)
    if err:
        return None, err
    return trimmed.split("/"), ""


def _parse_line(text: str) -> Tuple[Optional[Dict[str, Any]], str]:
    """解析单行（已去首尾空白、非空、非注释）。返回 (字段, 错误信息)。"""
    body = text
    if body[:len(CODE_PREFIX)].lower() == CODE_PREFIX:
        body = body[len(CODE_PREFIX):]

    fields = body.split("|")
    if len(fields) not in (3, 4):
        return None, "格式错误：应为 名称|大小|SHA1[|preid]"

    parts, err = _split_path(fields[0])
    if parts is None:
        return None, err

    size_text = fields[1].strip()
    # 只认纯数字，拒绝 "+1" / "1e3" / "1.0" 这类 int() 能吞下的写法
    if not size_text.isascii() or not size_text.isdigit():
        return None, "大小必须是非负整数"

    sha1 = fields[2].strip()
    if not _is_sha1(sha1):
        return None, "SHA1 必须是 40 位十六进制"

    preid = ""
    if len(fields) == 4:
        preid_text = fields[3].strip()
        # 末尾多一个 | 视为没有 preid
        if preid_text:
            if not _is_sha1(preid_text):
                return None, "preid 必须是 40 位十六进制"
            preid = preid_text.lower()

    return {
        "path": parts[:-1],
        "name": parts[-1],
        "size": int(size_text),
        "sha1": sha1.lower(),
        "preid": preid,
    }, ""


MAX_PARSE_ERRORS = 200
MAX_ERROR_RAW_CHARS = 300


def parse_codes_detailed(text: str) -> Tuple[List[Dict[str, Any]], List[Dict[str, Any]], int]:
    """
    解析多行分享码并返回真实错误总数。

    空行和 `#` 开头的行跳过；同一路径重复出现时只保留第一条，后面的计为错误"重复条目"；
    文件路径与其他条目的目录冲突、超过 MAX_ITEMS 条也计为错误。错误样本最多保留 MAX_PARSE_ERRORS 条。

    Returns:
        (entries, errors, total_errors)
        entry: {line, raw, path(目录段列表), name, size, sha1(小写), preid(小写或 "")}
        error: {line, raw, message}
        total_errors: 实际错误总数（不受 MAX_PARSE_ERRORS 截断影响）
    """
    entries: List[Dict[str, Any]] = []
    errors: List[Dict[str, Any]] = []
    total_errors = 0
    seen: Dict[str, int] = {}
    dir_prefixes: Dict[str, int] = {}

    def add_error(lineno: int, raw: str, message: str) -> None:
        nonlocal total_errors
        total_errors += 1
        if len(errors) < MAX_PARSE_ERRORS:
            clipped = raw if len(raw) <= MAX_ERROR_RAW_CHARS else raw[:MAX_ERROR_RAW_CHARS] + "…"
            errors.append({"line": lineno, "raw": clipped, "message": message})

    for lineno, line in enumerate((text or "").splitlines(), start=1):
        raw = line.strip()
        if not raw or raw.startswith("#"):
            continue
        fields, err = _parse_line(raw)
        if fields is None:
            add_error(lineno, raw, err)
            continue
        full = "/".join(fields["path"] + [fields["name"]])
        if full in seen:
            add_error(lineno, raw, f"重复条目（与第 {seen[full]} 行相同）")
            continue
        if full in dir_prefixes:
            add_error(lineno, raw, f"与第 {dir_prefixes[full]} 行的目录同名")
            continue
        prefixes = ["/".join(fields["path"][:i]) for i in range(1, len(fields["path"]) + 1)]
        clash = next((p for p in prefixes if p in seen), None)
        if clash is not None:
            add_error(lineno, raw, f"目录与第 {seen[clash]} 行的文件同名")
            continue
        if len(entries) >= MAX_ITEMS:
            add_error(lineno, raw, f"超过单次 {MAX_ITEMS} 条上限")
            continue
        seen[full] = lineno
        for p in prefixes:
            dir_prefixes.setdefault(p, lineno)
        entries.append({"line": lineno, "raw": raw, **fields})

    omitted = total_errors - len(errors)
    if omitted > 0:
        errors.append({"line": 0, "raw": "", "message": f"另有 {omitted} 条错误已省略"})

    return entries, errors, total_errors


def parse_codes(text: str) -> Tuple[List[Dict[str, Any]], List[Dict[str, Any]]]:
    """解析多行分享码（兼容二元组返回：entries, errors）。"""
    entries, errors, _ = parse_codes_detailed(text)
    return entries, errors


def entries_to_items(entries: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
    """转成与 dc115 清单相同的条目结构，供同一个接收引擎使用。"""
    return [
        {
            "id": str(i + 1),
            "path": "/".join(e["path"] + [e["name"]]),
            "size": e["size"],
            "sha1": e["sha1"],
            "preid": e.get("preid") or "",
        }
        for i, e in enumerate(entries)
    ]


def looks_like_codes(text: str) -> bool:
    """输入是否是旧分享码（而不是 dc115 链接）。"""
    first = next((ln.strip() for ln in (text or "").splitlines() if ln.strip()), "")
    lower = first.lower()
    if lower.startswith(("http://", "https://", "dc115://")):
        return False
    return lower.startswith(CODE_PREFIX) or first.count("|") in (2, 3)


def code_path_error(rel_path: str) -> Optional[str]:
    """路径能否原样写进一行分享码并被 parse_codes 读回；不能时返回原因。"""
    if "|" in rel_path:
        return "名称包含 |，无法写成旧分享码，已跳过"
    # parse_codes 用 str.splitlines() 分行：\n \r 之外还有 \v \f \x1c-\x1e \x85 \u2028 \u2029
    if rel_path.splitlines() != [rel_path]:
        return "名称包含换行符，无法写成旧分享码，已跳过"
    return None


def format_code(rel_path: str, size: int, sha1: str, preid: str = "") -> str:
    """生成一行分享码（SHA1 按传统写法大写）。导出拿不到 preid 时不写第 4 段。
    路径无法写成一行时抛 ValueError（调用方应先用 code_path_error 过滤）。"""
    err = code_path_error(rel_path)
    if err:
        raise ValueError(err)
    line = f"{CODE_PREFIX}{rel_path}|{size}|{sha1.upper()}"
    if preid:
        line += f"|{preid.upper()}"
    return line
