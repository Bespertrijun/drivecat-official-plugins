"""Configuration schema, credential merging/masking and atomic config.json persistence."""

import hashlib
import json
import os
import re
import secrets
import tempfile
import time
from pathlib import Path
from typing import Literal
from urllib.parse import urlsplit, urlunsplit

import ps_cron
import ps_paths
from ps_text import normalize_phrases
from pydantic import (
    BaseModel,
    ConfigDict,
    Field,
    ValidationError,
    field_validator,
    model_validator,
)

SCHEMA_VERSION = 1
SERVER_TYPES = ("plex", "emby", "jellyfin")
TASK_TYPES = ("roletask", "sorttask", "scantask", "mergetask", "titletask")
TASK_SUPPORT = {
    "roletask": ("plex", "emby"),
    "sorttask": ("plex", "emby", "jellyfin"),
    "scantask": ("plex", "emby", "jellyfin"),
    "mergetask": ("emby", "jellyfin"),
    "titletask": ("emby", "jellyfin"),
}
TASK_LABELS = {
    "roletask": "演员中文化",
    "sorttask": "拼音排序与搜索",
    "scantask": "定时扫库",
    "mergetask": "合并多版本",
    "titletask": "中文标题修正",
}
SYNC_SERVER_TYPES = ("plex", "emby")
TYPE_LABELS = {"plex": "Plex", "emby": "Emby", "jellyfin": "Jellyfin"}
DEFAULT_PHRASES = {"九重天": "jct", "神藏": "sz"}
DEFAULT_TMDB_BASE = "https://api.tmdb.org"
MASK = "******"
MAX_SERVERS = 50
MAX_SYNC_TASKS = 50
MAX_LIBRARIES = 200
MAX_REFRESH_RULES = 100
LIBRARY_ID = re.compile(r"^[A-Za-z0-9_-]{1,64}\Z")  # goes into request paths


def new_id():
    return secrets.token_hex(6)


def normalize_url(value, *, allow_userinfo=False, allow_empty=False):
    value = str(value or "").strip().rstrip("/")
    if not value:
        if allow_empty:
            return ""
        raise ValueError("请填写地址")
    parsed = urlsplit(value)
    if parsed.scheme.lower() not in ("http", "https") or not parsed.hostname:
        raise ValueError("地址需以 http:// 或 https:// 开头")
    if not allow_userinfo and (parsed.username is not None or parsed.password is not None):
        raise ValueError("地址中不能包含账号密码，请单独填写")
    if parsed.query or parsed.fragment:
        raise ValueError("地址不能包含 ? 或 # 参数")
    if allow_userinfo and "@" in parsed.path:
        # an unencoded "/" in the password moves it into the path, where masking cannot see it
        raise ValueError("账号密码中的特殊字符（如 / @ :）请使用 URL 编码")
    try:
        _ = parsed.port
    except ValueError:
        raise ValueError("端口无效") from None
    return value


def origin(url):
    """scheme://host:port — credentials are only reused while this stays the same (R1)."""
    try:
        parsed = urlsplit(url or "")
        port = parsed.port or {"http": 80, "https": 443}.get(parsed.scheme.lower())
        return parsed.scheme.lower(), (parsed.hostname or "").lower(), port
    except ValueError:
        return None


class _Model(BaseModel):
    model_config = ConfigDict(extra="ignore")


class CronTask(_Model):
    enabled: bool = False
    crontab: str = "0 6 * * *"

    @field_validator("crontab")
    @classmethod
    def valid_cron(cls, value):
        return ps_cron.normalize(value)


class TitleTask(CronTask):
    movie_title: bool = False
    show_title: bool = False
    season_title: bool = False


class ScanLibrary(_Model):
    name: str = Field(default="", max_length=200)
    crontab: str = "0 6 * * *"

    @field_validator("crontab")
    @classmethod
    def valid_cron(cls, value):
        return ps_cron.normalize(value)


class ScanTask(_Model):
    enabled: bool = False
    libraries: dict[str, ScanLibrary] = Field(default_factory=dict)

    @field_validator("libraries")
    @classmethod
    def valid_libraries(cls, value):
        if len(value) > MAX_LIBRARIES:
            raise ValueError(f"最多 {MAX_LIBRARIES} 个媒体库")
        if any(not LIBRARY_ID.match(key) for key in value):
            raise ValueError("媒体库 ID 无效")
        return value


class Tasks(_Model):
    roletask: CronTask = Field(default_factory=CronTask)
    sorttask: CronTask = Field(default_factory=CronTask)
    scantask: ScanTask = Field(default_factory=ScanTask)
    mergetask: CronTask = Field(default_factory=CronTask)
    titletask: TitleTask = Field(default_factory=TitleTask)


class Server(_Model):
    id: str = Field(pattern=r"^[0-9a-f]{12}$")
    name: str = Field(min_length=1, max_length=50)
    type: Literal["plex", "emby", "jellyfin"]
    url: str
    token: str = Field(default="", max_length=512)
    username: str = Field(default="", max_length=128)
    password: str = Field(default="", max_length=512)
    timeout_seconds: int = Field(default=10, ge=1, le=60)
    tasks: Tasks = Field(default_factory=Tasks)

    @field_validator("name", "username")
    @classmethod
    def strip(cls, value):
        return value.strip()

    @field_validator("token")
    @classmethod
    def strip_token(cls, value):
        value = value.strip()
        if any(ord(ch) < 32 or ord(ch) == 127 for ch in value):
            raise ValueError("Token 含有不可见字符")
        return value

    @field_validator("url")
    @classmethod
    def valid_url(cls, value):
        return normalize_url(value)

    @model_validator(mode="after")
    def valid_server(self):
        if self.type == "plex":
            if self.username or self.password:
                raise ValueError("Plex 只支持 Token，不支持账号密码")
            if not self.token:
                raise ValueError("Plex 需要填写 Token")
        else:
            if self.password and not self.username:
                raise ValueError("填写密码时请同时填写用户名")
            if not self.token and not self.username:
                raise ValueError("请填写 API Key，或填写用户名和密码")
        for task in TASK_TYPES:
            if self.type not in TASK_SUPPORT[task] and getattr(self.tasks, task).enabled:
                raise ValueError(f"{TYPE_LABELS[self.type]} 不支持「{TASK_LABELS[task]}」")
        return self

    @property
    def has_login(self):
        # Emby/Jellyfin users may legitimately have an empty password.
        return self.type != "plex" and bool(self.username)


class SyncTask(_Model):
    id: str = Field(pattern=r"^[0-9a-f]{12}$")
    name: str = Field(min_length=1, max_length=50)
    enabled: bool = False
    is_first: bool = False
    interval_minutes: int = Field(default=1, ge=1, le=60)
    server_ids: list[str] = Field(min_length=2, max_length=2)

    @field_validator("name")
    @classmethod
    def strip(cls, value):
        return value.strip()

    @field_validator("server_ids")
    @classmethod
    def distinct(cls, value):
        if len(set(value)) != 2:
            raise ValueError("请选择两台不同的服务器")
        return value


class RefreshRule(_Model):
    """实时刷新: files landing under drive_path on a drive → refresh the matching folder under server_path."""
    id: str = Field(pattern=r"^[0-9a-f]{12}$")
    enabled: bool = True
    drive_id: int = Field(ge=1)
    drive_path: str = Field(max_length=1024)
    server_id: str = Field(pattern=r"^[0-9a-f]{12}$")
    server_path: str = Field(max_length=1024)
    delay_minutes: int = Field(default=5, ge=1, le=60)

    @field_validator("drive_path")
    @classmethod
    def valid_drive_path(cls, value):
        return ps_paths.normalize_drive_path(value)

    @field_validator("server_path")
    @classmethod
    def valid_server_path(cls, value):
        return ps_paths.normalize_server_path(value)


class Proxy(_Model):
    enabled: bool = False
    http: str = ""

    @field_validator("http")
    @classmethod
    def valid_http(cls, value):
        return normalize_url(value, allow_userinfo=True, allow_empty=True)

    @model_validator(mode="after")
    def need_url(self):
        if self.enabled and not self.http:
            raise ValueError("启用代理时请填写代理地址")
        return self


class Env(_Model):
    tmdb_api: str = Field(default="", max_length=256)
    tmdb_api_base: str = DEFAULT_TMDB_BASE
    concurrent_num: int = Field(default=10, ge=1, le=100)
    proxy: Proxy = Field(default_factory=Proxy)
    custom_phrases: dict[str, str] = Field(default_factory=lambda: dict(DEFAULT_PHRASES))
    log_level: Literal["DEBUG", "INFO", "WARNING", "ERROR"] = "WARNING"

    @field_validator("tmdb_api")
    @classmethod
    def strip(cls, value):
        return value.strip()

    @field_validator("tmdb_api_base")
    @classmethod
    def valid_base(cls, value):
        return normalize_url(value or DEFAULT_TMDB_BASE)

    @field_validator("custom_phrases")
    @classmethod
    def valid_phrases(cls, value):
        return normalize_phrases(value)


class Config(_Model):
    schema_version: int = SCHEMA_VERSION
    servers: list[Server] = Field(default_factory=list, max_length=MAX_SERVERS)
    sync_tasks: list[SyncTask] = Field(default_factory=list, max_length=MAX_SYNC_TASKS)
    refresh_rules: list[RefreshRule] = Field(default_factory=list, max_length=MAX_REFRESH_RULES)
    env: Env = Field(default_factory=Env)

    @model_validator(mode="after")
    def valid_config(self):
        for label, items in (("服务器", self.servers), ("同步任务", self.sync_tasks)):
            if len({i.id for i in items}) != len(items):
                raise ValueError(f"{label} ID 重复")
            names = [i.name for i in items]
            duplicate = next((n for n in names if names.count(n) > 1), None)
            if duplicate:
                raise ValueError(f"{label}名称「{duplicate}」重复")
        servers = {s.id: s for s in self.servers}
        for task in self.sync_tasks:
            for server_id in task.server_ids:
                server = servers.get(server_id)
                if server is None:
                    raise ValueError(f"同步任务「{task.name}」引用的服务器不存在")
                if server.type not in SYNC_SERVER_TYPES:
                    raise ValueError(f"同步任务「{task.name}」：暂不支持 {TYPE_LABELS[server.type]} 观看同步")
                if task.enabled and server.type == "emby" and not server.has_login:
                    raise ValueError(f"同步任务「{task.name}」：Emby 服务器「{server.name}」需填写用户名（账号登录）")
        if len({r.id for r in self.refresh_rules}) != len(self.refresh_rules):
            raise ValueError("实时刷新规则 ID 重复")
        seen = set()
        for rule in self.refresh_rules:
            if rule.server_id not in servers:
                raise ValueError("实时刷新规则引用的服务器不存在")
            key = (rule.drive_id, rule.drive_path, rule.server_id)
            if key in seen:
                raise ValueError(f"网盘目录 {rule.drive_path} 到服务器「{servers[rule.server_id].name}」的规则重复")
            seen.add(key)
        return self

    def server(self, server_id):
        return next((s for s in self.servers if s.id == server_id), None)

    def sync_task(self, task_id):
        return next((t for t in self.sync_tasks if t.id == task_id), None)

    def refresh_rule(self, rule_id):
        return next((r for r in self.refresh_rules if r.id == rule_id), None)


# ── validation messages without echoing input (R12) ──

_FIELD_LABELS = {
    "name": "名称", "type": "类型", "url": "地址", "token": "Token", "username": "用户名", "password": "密码",
    "timeout_seconds": "超时", "crontab": "Cron", "interval_minutes": "同步间隔", "server_ids": "服务器",
    "tmdb_api": "TMDB API Key", "tmdb_api_base": "TMDB 地址", "concurrent_num": "并发数", "http": "代理地址",
    "custom_phrases": "多音词典", "log_level": "日志级别", "libraries": "媒体库",
    "drive_id": "网盘", "drive_path": "网盘目录", "server_id": "服务器", "server_path": "服务器路径",
    "delay_minutes": "延迟",
}
_TYPE_MESSAGES = {
    "missing": "必填", "greater_than_equal": "不能小于 {ge}", "less_than_equal": "不能大于 {le}",
    "string_too_short": "不能为空", "string_too_long": "过长（最多 {max_length} 字）",
    "too_short": "数量不足", "too_long": "数量过多", "int_parsing": "需为整数", "int_from_float": "需为整数",
    "bool_parsing": "需为是/否", "bool_type": "需为是/否", "literal_error": "取值无效", "string_type": "需为文本",
    "string_pattern_mismatch": "格式无效", "dict_type": "格式无效", "list_type": "格式无效", "model_type": "格式无效",
    "greater_than": "需大于 {gt}",
}


def validation_message(exc):
    parts = []
    for error in exc.errors(include_input=False, include_url=False, include_context=True):
        loc = [str(x) for x in error.get("loc", ())]
        field = next((_FIELD_LABELS[x] for x in reversed(loc) if x in _FIELD_LABELS), "")
        task = next((TASK_LABELS[x] for x in loc if x in TASK_LABELS), "")
        if task:
            field = f"{task} {field}".strip()
        if error.get("type") == "value_error":
            message = str(error.get("ctx", {}).get("error", "")) or "取值无效"
        else:
            template = _TYPE_MESSAGES.get(error.get("type"), "取值无效")
            try:
                message = template.format(**error.get("ctx", {}))
            except (KeyError, IndexError):
                message = template
        parts.append(f"{field}：{message}" if field else message)
    return "；".join(dict.fromkeys(parts[:5])) or "设置无效"


class ConfigError(ValueError):
    """User-facing configuration error (safe to show, never contains secrets)."""


def validate(model, data):
    try:
        return model.model_validate(data)
    except ValidationError as exc:
        raise ConfigError(validation_message(exc)) from None


# ── credential merging (R1 / R12) ──

def _text(value):
    return value.strip() if isinstance(value, str) else ""


def merge_server(existing, body, server_id=None):
    """Build a Server from a form body; blank secrets keep saved ones only for the same endpoint/user."""
    if not isinstance(body, dict):
        raise ConfigError("请求格式错误")
    server_type = body.get("type", existing.type if existing else None)
    if server_type not in SERVER_TYPES:
        raise ConfigError("请选择服务器类型")
    username = "" if server_type == "plex" else _text(body.get("username", existing.username if existing else ""))
    try:
        url = normalize_url(body.get("url", existing.url if existing else ""))
    except ValueError as exc:
        raise ConfigError(f"地址：{exc}") from None
    # R1: saved secrets follow only the same type + scheme/host/port + username.
    reusable = (bool(existing) and existing.type == server_type and origin(existing.url) == origin(url)
                and existing.username == username)
    token = _text(body.get("token"))
    if body.get("clear_token"):
        token = ""
    elif not token and reusable:
        token = existing.token
    password = body.get("password") if isinstance(body.get("password"), str) else ""
    if server_type == "plex" or body.get("clear_password"):
        password = ""
    elif not password and reusable:
        password = existing.password
    # Saved secrets that were deliberately not carried over to a different endpoint/type/user, and that
    # the resulting auth mode actually needs: ask for them instead of silently saving an empty credential.
    lost = []
    if existing and existing.token and not token and not username and not body.get("clear_token"):
        lost.append("Token")
    if existing and existing.password and not password and username and not body.get("clear_password"):
        lost.append("密码")
    if lost:
        raise ConfigError(f"服务器地址、类型或用户名已变化，为安全起见请重新填写{'、'.join(lost)}")
    tasks = existing.tasks.model_dump() if existing and existing.type == server_type else Tasks().model_dump()
    data = {
        "id": server_id or (existing.id if existing else new_id()),
        "name": body.get("name", existing.name if existing else ""),
        "type": server_type,
        "url": url,
        "token": token,
        "username": username,
        "password": password,
        "timeout_seconds": body.get("timeout_seconds", existing.timeout_seconds if existing else 10),
        "tasks": tasks,
    }
    return validate(Server, data)


def mask_proxy(url):
    """Hide the password, or the whole userinfo when it is a bare token (http://token@host)."""
    try:
        parsed = urlsplit(url or "")
        if parsed.password:
            userinfo = f"{parsed.username or ''}:{MASK}"
        elif parsed.password is None and parsed.username:
            userinfo = MASK
        else:
            return url or ""
        host = parsed.hostname or ""
        if ":" in host:
            host = f"[{host}]"
        netloc = f"{userinfo}@{host}" + (f":{parsed.port}" if parsed.port else "")
        return urlunsplit((parsed.scheme, netloc, parsed.path, parsed.query, parsed.fragment))
    except ValueError:
        return ""


def _restore_proxy(existing_url, url):
    """A masked secret keeps the saved one only for the same scheme/host/port (and user)."""
    try:
        new, old = urlsplit(url), urlsplit(existing_url or "")
        masked_password = new.password == MASK
        masked_userinfo = new.password is None and new.username == MASK
        if not (masked_password or masked_userinfo):
            return url
        if origin(url) == origin(existing_url):
            if masked_password and old.password and new.username == old.username:
                return existing_url
            if masked_userinfo and old.username and old.password is None:
                return existing_url
    except ValueError:
        pass
    raise ConfigError("代理地址已变化，请重新填写代理账号密码")


def merge_env(existing, body):
    if not isinstance(body, dict):
        raise ConfigError("请求格式错误")
    data = existing.model_dump()
    for key in ("tmdb_api_base", "concurrent_num", "custom_phrases", "log_level"):
        if key in body:
            data[key] = body[key]
    try:
        base = normalize_url(data["tmdb_api_base"] or DEFAULT_TMDB_BASE)
    except ValueError as exc:
        raise ConfigError(f"TMDB 地址：{exc}") from None
    key = _text(body.get("tmdb_api"))
    if body.get("clear_tmdb_api"):
        key = ""
    elif not key:
        if existing.tmdb_api and origin(base) != origin(existing.tmdb_api_base):
            raise ConfigError("TMDB 地址已变化，为安全起见请重新填写 API Key")
        key = existing.tmdb_api
    data["tmdb_api"] = key
    proxy = body.get("proxy")
    if isinstance(proxy, dict):
        http = str(proxy.get("http") or "").strip()
        if http:
            http = _restore_proxy(existing.proxy.http, http)
        data["proxy"] = {"enabled": bool(proxy.get("enabled")), "http": http}
    return validate(Env, data)


# ── public (masked) views ──

def public_server(server):
    data = server.model_dump(exclude={"token", "password"})
    data.update(token_set=bool(server.token), password_set=bool(server.password))
    return data


def public_env(env):
    data = env.model_dump(exclude={"tmdb_api"})
    data["tmdb_api_set"] = bool(env.tmdb_api)
    data["proxy"]["http"] = mask_proxy(env.proxy.http)
    return data


# ── persistence ──

def config_path(directory):
    return Path(directory) / "config.json"


def load_config(directory):
    """Returns (config, warning). A broken file is moved aside instead of being overwritten."""
    path = config_path(directory)
    if not path.exists():
        return Config(), None
    try:
        return Config.model_validate(json.loads(path.read_text(encoding="utf-8"))), None
    except (OSError, ValueError, ValidationError):
        broken = path.with_name(f"config.broken-{int(time.time())}.json")
        try:
            os.replace(path, broken)
        except OSError:
            pass
        return Config(), f"配置文件损坏，已另存为 {broken.name} 并使用默认配置"


def save_config(directory, config):
    directory = Path(directory)
    directory.mkdir(parents=True, exist_ok=True)
    os.chmod(directory, 0o700)
    data = json.dumps(config.model_dump(), ensure_ascii=False, indent=2).encode("utf-8")
    fd, temp = tempfile.mkstemp(prefix=".config.", suffix=".tmp", dir=directory)
    try:
        os.fchmod(fd, 0o600)
        with os.fdopen(fd, "wb") as handle:
            handle.write(data)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(temp, config_path(directory))
    except BaseException:
        try:
            os.unlink(temp)
        except OSError:
            pass
        raise
    try:
        dir_fd = os.open(directory, os.O_RDONLY)
        try:
            os.fsync(dir_fd)
        finally:
            os.close(dir_fd)
    except OSError:
        pass


def server_identity(server):
    """What a server *is*: health, task state and sync watermarks reset when this changes (R2). Unlike
    credential reuse (origin only) the path counts too: one reverse proxy can front several servers."""
    try:
        path = urlsplit(server.url or "").path.rstrip("/")
    except ValueError:
        path = ""
    return server.type, origin(server.url), path, server.username


def sync_pair_key(task, config):
    """Watermark key: the ordered pair of server identities, so re-pointing a server resets it."""
    parts = []
    for server_id in task.server_ids:
        server = config.server(server_id)
        parts.append(repr((server_id, server_identity(server) if server else None)))
    return hashlib.sha256("|".join(parts).encode("utf-8")).hexdigest()[:32]

