"""Text helpers ported from PrettyServer: pinyin initials, Chinese checks and OpenCC 1.1.1 t2s.

pypinyin and the OpenCC dictionaries are loaded lazily: the host sandbox worker executes
main.py of every plugin, and importing several MB of dictionaries there would be wasted.
"""

import sys
import threading
from pathlib import Path

_VENDOR = Path(__file__).resolve().parent / "_vendor"
_lock = threading.Lock()
_pinyin = None
_opencc = None

MAX_PHRASES = 500


def _cjk(ch):
    return "一" <= ch <= "鿿"


def check_chs(name):
    """Whole name is CJK (plus space / middle dot). Same as the original, but empty is not Chinese."""
    return bool(name) and all(_cjk(ch) or ch in (" ", "·") for ch in name)


def has_chinese_no_japanese(text):
    has_chinese = False
    for ch in text or "":
        if "぀" <= ch <= "ゟ" or "゠" <= ch <= "ヿ" or "･" <= ch <= "ﾟ":
            return False
        if _cjk(ch):
            has_chinese = True
    return has_chinese


def has_chinese(text):
    return any(_cjk(ch) for ch in text or "")


def checkchs(name):
    """Original Util.checkchs: Chinese runs inside a mixed title (kept quirks, e.g. last char rules)."""
    chs_list = []
    chs = ""
    length = len(name)
    for n, ch in enumerate(name):
        if n + 1 != length:
            if _cjk(ch):
                chs += ch
                if not _cjk(name[n + 1]):
                    chs_list.append(chs)
                    chs = ""
        elif _cjk(ch) and chs != "":
            chs += ch
            chs_list.append(chs)
    if len(chs_list) == 1 and len(name) == len(chs_list[0]):
        return []
    return chs_list


def formatchs(name):
    """Original Util.formatchs: keep CJK/alnum, other chars become '-', then append Chinese runs."""
    chs = ""
    for ch in name:
        if _cjk(ch) or ch.isalnum():
            chs += ch
        elif ch != "-":
            chs += "-"
    for run in checkchs(name):
        chs += "-" + run
    return chs


# ── pinyin ──

def _load_pinyin():
    global _pinyin
    if _pinyin is None:
        with _lock:
            if _pinyin is None:
                vendor = str(_VENDOR)
                if vendor not in sys.path:
                    sys.path.append(vendor)
                from pypinyin import Style, pinyin
                _pinyin = (pinyin, Style)
    return _pinyin


def normalize_phrases(phrases):
    """Validate the user phrase table {"九重天": "jct"}; raises ValueError with a readable reason."""
    if not isinstance(phrases, dict):
        raise ValueError("多音词典格式错误")  # noqa: TRY004 - pydantic validators need ValueError
    if len(phrases) > MAX_PHRASES:
        raise ValueError(f"多音词典最多 {MAX_PHRASES} 条")
    result = {}
    for key, value in phrases.items():
        word = str(key).strip()
        initials = str(value).strip()
        if not word or len(word) > 32 or any(ch.isspace() for ch in word):
            raise ValueError(f"词条「{key}」无效：不能为空、含空白或超过 32 字")
        if not initials or len(initials) > 32 or not initials.isascii() or not initials.isalnum():
            raise ValueError(f"词条「{word}」的首字母只能是 1-32 位字母或数字")
        result[word] = initials.lower()
    return result


def _first_letters(text, phrases):
    """Initial letters of text; user phrases win by longest match and never touch pypinyin globals."""
    pinyin, style = _load_pinyin()
    out = []
    plain = ""
    longest = max((len(k) for k in phrases), default=0)
    i = 0
    while i < len(text):
        hit = None
        for size in range(min(longest, len(text) - i), 0, -1):
            if text[i:i + size] in phrases:
                hit = text[i:i + size]
                break
        if hit is None:
            plain += text[i]
            i += 1
            continue
        if plain:
            out.extend(x[0] for x in pinyin(plain, style=style.FIRST_LETTER, heteronym=False))
            plain = ""
        out.append(phrases[hit])
        i += len(hit)
    if plain:
        out.extend(x[0] for x in pinyin(plain, style=style.FIRST_LETTER, heteronym=False))
    return "".join(out)


def sort_values(title, phrases=None, tmdbid=None):
    """Port of SortTask: returns (initials, sort_name, search_title) or None for empty titles.

    initials     – Plex titleSort value
    sort_name    – Emby/Jellyfin SortName/ForcedSortName (only the first char when it starts with a digit)
    search_title – Emby/Jellyfin OriginalTitle: comma-joined segments, whole string, tmdbid
    """
    value = _first_letters(formatchs(title or "").strip("-"), phrases or {})
    if not value:
        return None
    parts = value.split("-")
    search = ",".join(p for p in parts if p)
    if len(parts) != 1:
        search += "," + "".join(parts)
    if tmdbid:
        search += f",tmdbid={tmdbid},{tmdbid}"
    sort_name = value[0] if value[0].isdigit() else value
    return value, sort_name, search


# ── OpenCC 1.1.1 t2s (TSPhrases mmseg segmentation + group(TSPhrases, TSCharacters) conversion) ──

def _read_dict(path):
    table = {}
    for line in path.read_text(encoding="utf-8").splitlines():
        if not line or line.startswith("#") or "\t" not in line:
            continue
        key, values = line.split("\t", 1)
        values = values.split()
        if key and values:
            table[key] = values[0]
    return table


def _load_opencc():
    global _opencc
    if _opencc is None:
        with _lock:
            if _opencc is None:
                base = _VENDOR / "opencc_t2s"
                phrases = _read_dict(base / "TSPhrases.txt")
                chars = _read_dict(base / "TSCharacters.txt")
                _opencc = (phrases, max(map(len, phrases)), chars, max(map(len, chars)))
    return _opencc


def _prefix(text, i, table, longest):
    for size in range(min(longest, len(text) - i), 0, -1):
        if text[i:i + size] in table:
            return text[i:i + size]
    return None


def to_simplified(text):
    phrases, p_len, chars, c_len = _load_opencc()
    # MaxMatchSegmentation: phrase matches are segments, unmatched chars are merged into one segment.
    segments, buffer, i = [], "", 0
    while i < len(text):
        hit = _prefix(text, i, phrases, p_len)
        if hit is None:
            buffer += text[i]
            i += 1
            continue
        if buffer:
            segments.append(buffer)
            buffer = ""
        segments.append(hit)
        i += len(hit)
    if buffer:
        segments.append(buffer)
    out = []
    for segment in segments:
        j = 0
        while j < len(segment):
            # DictGroup.MatchPrefix: the first dictionary with any prefix match wins.
            hit = _prefix(segment, j, phrases, p_len)
            table = phrases
            if hit is None:
                hit, table = _prefix(segment, j, chars, c_len), chars
            if hit is None:
                out.append(segment[j])
                j += 1
            else:
                out.append(table[hit])
                j += len(hit)
    return "".join(out)


def is_simplified(text):
    return to_simplified(text) == text


def pick_simplified_alias(aliases):
    """Original get_chs_name: first all-Chinese alias that is already simplified."""
    for alias in aliases or []:
        if isinstance(alias, str) and check_chs(alias) and is_simplified(alias):
            return alias
    return None


# Public warm-up hooks: tasks load the dictionaries in a worker thread, off the host event loop.
load_pinyin = _load_pinyin
load_opencc = _load_opencc
