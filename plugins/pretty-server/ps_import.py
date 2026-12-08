"""Preview and import an original PrettyServer config.yaml (main and docker branch formats, R11)."""

import asyncio
import base64
import binascii

import ps_cron
from ps_client import describe_error, make_client
from ps_config import (
    LIBRARY_ID,
    MAX_LIBRARIES,
    SYNC_SERVER_TYPES,
    TASK_LABELS,
    TASK_SUPPORT,
    TYPE_LABELS,
    Config,
    ConfigError,
    Server,
    SyncTask,
    Tasks,
    new_id,
    normalize_url,
    validate,
    validation_message,
)

MAX_YAML_BYTES = 1024 * 1024
IGNORED_ENV_KEYS = ("users", "use_2fa", "log_path", "log_expire", "log_level")
RESOLVE_TIMEOUT = 10
SERVER_KEYS = ("name", "type", "url", "token", "username", "password")


def is_ecc_ciphertext(value):
    """docker-branch password: base64(65-byte uncompressed P-256 point + AES-GCM ciphertext and 16-byte tag)."""
    if not isinstance(value, str) or len(value) < 112:
        return False
    try:
        data = base64.b64decode(value, validate=True)
    except (binascii.Error, ValueError):
        return False
    if len(data) < 82 or data[0] != 0x04:
        return False
    try:
        from cryptography.hazmat.primitives.asymmetric import ec
        ec.EllipticCurvePublicKey.from_encoded_point(ec.SECP256R1(), data[:65])
        return True
    except (ValueError, TypeError):
        return False


def _bool(value):
    if isinstance(value, str):
        return value.strip().lower() in ("true", "yes", "1", "on")
    return bool(value)


def _text(value):
    """Scalars only: str() of a nested alias structure ("billion laughs") would expand it in memory."""
    if isinstance(value, bool | int | float):
        return str(value)
    return value.strip() if isinstance(value, str) else ""


def _cron(value, notes, label):
    text = _text(value)
    try:
        return ps_cron.normalize(text), True
    except ValueError:
        notes.append(f"{label} 的 Cron「{text[:100]}」无效，已改为 0 6 * * * 并关闭")
        return "0 6 * * *", False


def _load_yaml(text):
    import yaml
    if not isinstance(text, str) or not text.strip():
        raise ConfigError("请粘贴或上传 config.yaml 内容")
    if len(text.encode("utf-8")) > MAX_YAML_BYTES:
        raise ConfigError("config.yaml 超过 1MB")
    try:
        data = yaml.safe_load(text)
    except yaml.YAMLError as exc:
        mark = getattr(exc, "problem_mark", None)
        where = f"（第 {mark.line + 1} 行）" if mark else ""
        raise ConfigError(f"YAML 解析失败{where}") from None
    except (ValueError, RecursionError, OverflowError):  # huge integers, very deep nesting
        raise ConfigError("YAML 解析失败：内容过大或嵌套过深") from None
    if not isinstance(data, dict):
        raise ConfigError("不是有效的 PrettyServer 配置文件")
    return data


def _parse_server(index, raw):
    notes, errors = [], []
    raw = raw if isinstance(raw, dict) else {}
    name = _text(raw.get("name")) or f"server{index + 1}"
    server_type = _text(raw.get("type")).lower()
    item = {"key": f"s{index}", "name": name, "type": server_type, "url": "", "notes": notes, "errors": errors,
            "password_state": "none", "auth": "none", "libraries": [], "tasks": []}
    if server_type not in TYPE_LABELS:
        errors.append(f"不支持的服务器类型「{server_type or '空'}」")
        return item, None
    try:
        url = normalize_url(_text(raw.get("url")))
    except ValueError as exc:
        errors.append(f"地址无效：{exc}")
        url = ""
    item["url"] = url
    token = _text(raw.get("token"))
    username = "" if server_type == "plex" else _text(raw.get("username"))
    password = "" if server_type == "plex" else _text(raw.get("password"))
    if server_type == "plex" and (raw.get("username") or raw.get("password")):
        notes.append("Plex 只支持 Token，已忽略账号密码")
    needs_password = False
    if password and is_ecc_ciphertext(password):
        item["password_state"] = "encrypted"
        password = ""
        if username and token:
            # the original logged in only with username AND password; otherwise it used the token
            username = ""
            notes.append("密码为原版加密格式无法导入，已改用 Token；观看同步需在导入后重新填写账号密码")
        elif username:
            needs_password = True
            notes.append("密码为原版加密格式无法导入，该服务器的任务已关闭，导入后请重新填写密码再开启")
        else:
            notes.append("密码为原版加密格式且没有用户名，已忽略")
    elif password:
        item["password_state"] = "plain"
        if not username:
            password = ""
            item["password_state"] = "none"
            notes.append("有密码但没有用户名，已忽略密码")
    item["auth"] = "login" if username else ("token" if token else "none")
    if not username and not token:
        errors.append("缺少 Token 或账号")

    tasks = Tasks().model_dump()
    for task in ("roletask", "sorttask", "mergetask", "titletask"):
        raw_task = raw.get(task)
        if not isinstance(raw_task, dict):
            continue
        crontab, cron_ok = _cron(raw_task.get("crontab", "0 6 * * *"), notes, TASK_LABELS[task])
        enabled = _bool(raw_task.get("run")) and cron_ok
        if enabled and server_type not in TASK_SUPPORT[task]:
            notes.append(f"{TYPE_LABELS[server_type]} 不支持「{TASK_LABELS[task]}」，已关闭")
            enabled = False
        tasks[task].update(enabled=enabled, crontab=crontab)
        if task == "titletask":
            switches = ("movie_title", "show_title", "season_title")
            if any(k in raw_task for k in switches):
                tasks[task].update({k: _bool(raw_task.get(k)) for k in switches})
            else:
                # main-branch titletask only fixed season titles.
                tasks[task]["season_title"] = True
                if enabled:
                    notes.append("旧版标题任务：仅开启季标题修正")
        if enabled:
            item["tasks"].append(TASK_LABELS[task])

    scan = raw.get("scantask") if isinstance(raw.get("scantask"), dict) else {}
    libraries = scan.get("library")
    entries = []
    if isinstance(libraries, dict):  # docker format: {id: {name, crontab}}
        for lib_id, value in libraries.items():
            value = value if isinstance(value, dict) else {}
            crontab, ok = _cron(value.get("crontab"), notes, f"扫库「{_text(value.get('name')) or _text(lib_id)}」")
            valid_id = bool(LIBRARY_ID.match(_text(lib_id)))
            entries.append({"id": _text(lib_id)[:64], "name": _text(value.get("name"))[:200], "crontab": crontab,
                            "status": "ok" if ok and valid_id else "invalid"})
    elif isinstance(libraries, list):  # main format: [{库名: crontab}]
        for entry in libraries:
            if isinstance(entry, dict):
                for lib_name, cron in entry.items():
                    crontab, ok = _cron(cron, notes, f"扫库「{_text(lib_name)}」")
                    entries.append({"id": "", "name": _text(lib_name)[:200], "crontab": crontab,
                                    "status": "pending" if ok else "invalid"})
    if len(entries) > MAX_LIBRARIES:
        notes.append(f"扫库媒体库超过 {MAX_LIBRARIES} 个，只导入前 {MAX_LIBRARIES} 个")
        entries = entries[:MAX_LIBRARIES]
    item["libraries"] = entries
    scan_enabled = _bool(scan.get("run"))
    if needs_password:
        for task in ("roletask", "sorttask", "mergetask", "titletask"):
            tasks[task]["enabled"] = False
        item["tasks"] = []
        scan_enabled = False
    candidate = {"name": name, "type": server_type, "url": url, "token": token, "username": username,
                 "password": password, "tasks": tasks, "scan_enabled": scan_enabled,
                 "needs_password": needs_password}
    if not errors:
        try:
            validate(Server, {**{k: candidate[k] for k in SERVER_KEYS}, "id": new_id(), "tasks": tasks})
        except ConfigError as exc:
            errors.append(str(exc))
    return item, (None if errors else candidate)


async def _resolve_libraries(item, candidate):
    """main-format scantask uses library names: map them to IDs with the yaml's own credentials."""
    pending = [e for e in item["libraries"] if e["status"] == "pending"]
    if not pending:
        return
    if candidate["needs_password"]:  # logging in with an empty password would only fail (and be logged)
        for entry in pending:
            entry.update(status="unmatched", reason="密码需导入后重新填写，之后再在页面中选择媒体库")
        return
    server = validate(Server, {**{k: candidate[k] for k in SERVER_KEYS}, "id": new_id(),
                               "timeout_seconds": RESOLVE_TIMEOUT})  # already validated in _parse_server
    client = make_client(server)
    try:
        libraries = await asyncio.wait_for(client.libraries(), RESOLVE_TIMEOUT * 2)
        by_name = {}
        for library in libraries:
            by_name.setdefault(library["name"], library["id"])
        for entry in pending:
            if entry["name"] in by_name:
                entry.update(id=by_name[entry["name"]], status="ok")
            else:
                entry["status"] = "unmatched"
                entry["reason"] = "服务器上没有同名媒体库"
    except Exception as exc:  # noqa: BLE001 - any failure leaves the libraries for manual selection
        reason = "连接超时" if isinstance(exc, asyncio.TimeoutError) else describe_error(exc)
        for entry in pending:
            entry["status"] = "unmatched"
            entry["reason"] = f"无法连接服务器（{reason}）"
    finally:
        await client.close()


def _parse_env(raw, current):
    """proxy is None when the yaml has no usable proxy: the current one is kept, never cleared."""
    raw = raw if isinstance(raw, dict) else {}
    notes = []
    key = _text(raw.get("tmdb_api"))
    if key and (len(key) > 256 or any(ch.isspace() for ch in key)):
        notes.append("TMDB API Key 格式无效，已忽略")
        key = ""
    env = {"tmdb_api": key, "concurrent_num": current.concurrent_num, "proxy": None}
    if "concurrent_num" in raw:
        try:
            value = int(raw.get("concurrent_num"))
        except (TypeError, ValueError, OverflowError):
            value = current.concurrent_num
            notes.append("并发数无效，保持当前值")
        clamped = min(100, max(1, value))
        if clamped != value:
            notes.append(f"并发数原值 {value}，已调整为 {clamped}")
        env["concurrent_num"] = clamped
    proxy = raw.get("proxy") if isinstance(raw.get("proxy"), dict) else {}
    http = _text(proxy.get("http"))
    try:
        http = normalize_url(http, allow_userinfo=True, allow_empty=True)
    except ValueError:
        if http:
            notes.append("代理地址无效，已忽略")
        http = ""
    if http:
        env["proxy"] = {"enabled": _bool(proxy.get("isproxy")), "http": http}
    ignored = [k for k in IGNORED_ENV_KEYS if k in raw]
    return env, notes, ignored


async def preview(text, config):
    data = await asyncio.to_thread(_load_yaml, text)
    servers_raw = data.get("Server") or []
    if not isinstance(servers_raw, list):
        raise ConfigError("Server 字段格式错误")
    items, candidates = [], {}
    for index, raw in enumerate(servers_raw[:100]):
        item, candidate = _parse_server(index, raw)
        item["conflict"] = any(s.name == item["name"] for s in config.servers)
        items.append(item)
        if candidate:
            candidates[item["key"]] = candidate
    seen = set()
    for item in items:
        if item["key"] not in candidates:
            continue
        if item["name"] in seen:
            item["errors"].append("与前面的服务器重名，不导入")
            candidates.pop(item["key"], None)
        seen.add(item["name"])
    await asyncio.gather(*(_resolve_libraries(i, candidates[i["key"]]) for i in items if i["key"] in candidates))

    by_name = {}
    for item in items:
        if item["key"] in candidates:
            by_name.setdefault(item["name"], item)
    sync_items, sync_seen = [], set()
    syncs_raw = data.get("Synctask") or []
    if not isinstance(syncs_raw, list):
        raise ConfigError("Synctask 字段格式错误")
    for index, raw in enumerate(syncs_raw[:100]):
        raw = raw if isinstance(raw, dict) else {}
        name = _text(raw.get("name")) or f"sync{index + 1}"
        which = [_text(n) for n in raw.get("which") or []] if isinstance(raw.get("which"), list) else []
        sync = {"key": f"y{index}", "name": name, "servers": which, "enabled": _bool(raw.get("run")),
                "is_first": _bool(raw.get("isfirst")), "status": "ok", "reason": "",
                "conflict": any(t.name == name for t in config.sync_tasks)}
        types = []
        for server_name in which:
            source = by_name.get(server_name)
            existing = next((s for s in config.servers if s.name == server_name), None)
            types.append(source["type"] if source else (existing.type if existing else None))
        if len(name) > 50:
            sync.update(status="skipped", reason="名称超过 50 字")
        elif len(which) != 2 or len(set(which)) != 2:
            sync.update(status="skipped", reason="需要两台不同的服务器")
        elif None in types:
            sync.update(status="skipped", reason="引用的服务器不在本次导入中，也不在现有配置中")
        elif "jellyfin" in types:
            sync.update(status="skipped", reason="包含 Jellyfin 服务器（原版此组合实际未生效，暂不支持）")
        elif name in sync_seen:
            sync.update(status="skipped", reason="与前面的同步任务重名")
        if sync["status"] == "ok":
            sync_seen.add(name)
        sync_items.append(sync)

    env, env_notes, ignored = _parse_env(data.get("Env"), config.env)
    if "CollectionSyncTask" in data:
        ignored.append("CollectionSyncTask")
    result = {
        "servers": items,
        "sync_tasks": sync_items,
        "env": {"tmdb_api_set": bool(env["tmdb_api"]), "concurrent_num": env["concurrent_num"],
                "proxy": "keep" if env["proxy"] is None else ("enable" if env["proxy"]["enabled"] else "disable"),
                "notes": env_notes},
        "ignored": ignored,
    }
    private = {"candidates": candidates, "env": env, "servers": items, "sync": sync_items}
    return result, private


def _breaks_sync(sync_tasks, server_id, candidate):
    """Names of existing sync tasks the overwrite would invalidate (wrong type, or Emby without a login)."""
    users = [t for t in sync_tasks if server_id in t["server_ids"]]
    if candidate["type"] not in SYNC_SERVER_TYPES:
        return [t["name"] for t in users]
    if candidate["type"] == "emby" and not candidate["username"]:
        return [t["name"] for t in users if t["enabled"]]
    return []


def apply(config, private, decisions):
    """Return a new Config. decisions: {"conflicts": {"server:<name>"|"sync:<name>": "skip"|"overwrite"},
    "import_env": bool}."""
    decisions = decisions if isinstance(decisions, dict) else {}
    conflicts = decisions.get("conflicts") if isinstance(decisions.get("conflicts"), dict) else {}
    data = config.model_dump()
    servers = data["servers"]
    imported, skipped = [], []
    needs_password = set()
    for item in private["servers"]:
        candidate = private["candidates"].get(item["key"])
        if candidate is None:
            continue
        existing_index = next((i for i, s in enumerate(servers) if s["name"] == item["name"]), None)
        if existing_index is not None and conflicts.get(f"server:{item['name']}") != "overwrite":
            skipped.append(item["name"])
            continue
        if existing_index is not None:
            breaks = _breaks_sync(data["sync_tasks"], servers[existing_index]["id"], candidate)
            if breaks:
                skipped.append(f"{item['name']}（被同步任务「{'、'.join(breaks)}」使用，覆盖后同步任务将无法运行）")
                continue
        tasks = candidate["tasks"]
        libraries = {e["id"]: {"name": e["name"], "crontab": e["crontab"]}
                     for e in item["libraries"] if e["status"] == "ok" and e["id"]}
        tasks["scantask"] = {"enabled": candidate["scan_enabled"] and bool(libraries), "libraries": libraries}
        server = {key: candidate[key] for key in SERVER_KEYS}
        server.update(id=servers[existing_index]["id"] if existing_index is not None else new_id(),
                      timeout_seconds=10, tasks=tasks)
        try:
            Server.model_validate(server)
        except Exception as exc:  # noqa: BLE001 - report per server, keep importing the rest
            message = validation_message(exc) if hasattr(exc, "errors") else "配置无效"
            skipped.append(f"{item['name']}（{message}）")
            continue
        if existing_index is None:
            servers.append(server)
        else:
            servers[existing_index] = server
        imported.append(item["name"])
        if candidate["needs_password"]:
            needs_password.add(item["name"])

    # an existing sync task on a server overwritten with a password still to re-enter would fail every round
    notes = []
    relogin = {s["id"] for s in servers if s["name"] in needs_password}
    for task in data["sync_tasks"]:
        if task["enabled"] and relogin & set(task["server_ids"]):
            task["enabled"] = False
            notes.append(f"同步任务「{task['name']}」已停用：服务器需要重新填写密码")

    sync_imported = []
    by_name = {s["name"]: s for s in servers}
    for sync in private["sync"]:
        if sync["status"] != "ok":
            continue
        refs = [by_name.get(n) for n in sync["servers"]]
        if None in refs:
            skipped.append(f"同步任务 {sync['name']}（服务器未导入）")
            continue
        # re-check against the servers actually referenced: a skipped conflict keeps the existing one
        if any(r["type"] == "jellyfin" for r in refs):
            skipped.append(f"同步任务 {sync['name']}（引用了 Jellyfin 服务器，暂不支持观看同步）")
            continue
        existing_index = next((i for i, t in enumerate(data["sync_tasks"]) if t["name"] == sync["name"]), None)
        if existing_index is not None and conflicts.get(f"sync:{sync['name']}") != "overwrite":
            skipped.append(f"同步任务 {sync['name']}")
            continue
        enabled = (sync["enabled"] and all(r["type"] != "emby" or r["username"] for r in refs)
                   and not any(r["name"] in needs_password for r in refs))
        task = {"id": data["sync_tasks"][existing_index]["id"] if existing_index is not None else new_id(),
                "name": sync["name"], "enabled": enabled, "is_first": sync["is_first"], "interval_minutes": 1,
                "server_ids": [r["id"] for r in refs]}
        try:
            validate(SyncTask, task)
        except ConfigError as exc:
            skipped.append(f"同步任务 {sync['name']}（{exc}）")
            continue
        if existing_index is None:
            data["sync_tasks"].append(task)
        else:
            data["sync_tasks"][existing_index] = task
        sync_imported.append(sync["name"])

    if decisions.get("import_env", True):
        env = private["env"]
        current = data["env"]
        current["concurrent_num"] = env["concurrent_num"]
        if env["proxy"] is not None:
            current["proxy"] = env["proxy"]
        if env["tmdb_api"]:
            current["tmdb_api"] = env["tmdb_api"]
    new_config = validate(Config, data)
    return new_config, {"servers": imported, "sync_tasks": sync_imported, "skipped": skipped, "notes": notes}

