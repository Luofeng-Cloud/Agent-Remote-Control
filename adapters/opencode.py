"""OpenCode HTTP v2 + CLI + SQLite adapter for ARC 2.1 (shared service sync + CLI fallback)."""

from __future__ import annotations

import base64
import http.client
import json
import os
import re
import secrets
import shutil
import socket
import sqlite3
import subprocess
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from contextlib import closing
from pathlib import Path
from typing import Any

from .base import BaseAdapter, is_live_already_persisted, sqlite_sig, stat_sig
from shared.events import EVENT_BUS
from shared.files import register_allowed_files
from shared.paths import build_file_entry, extract_files_from_value, extract_paths_from_text
from shared.proc import (
    atomic_write_json,
    close_proc_pipes,
    drain_stream_bounded,
    kill_proc_tree,
    parse_env_file,
    parse_extra_roots,
    popen_extra_kwargs,
    prune_jobs_dict,
    read_json_safe,
    resolve_cli_cmd,
    sqlite_ro_uri,
    validate_model_id,
)

ARC2_ROOT = Path(__file__).resolve().parent.parent
LOCAL_ENV = ARC2_ROOT / ".env"
META_FILE = ARC2_ROOT / "data" / "opencode_meta.json"

_META_LOCK = threading.Lock()
_JOBS_LOCK = threading.Lock()
_HEALTH_LOCK = threading.Lock()
_HEALTH_CACHE: dict[str, Any] = {"t": 0.0, "val": None}
_MODELS_LOCK = threading.Lock()
_MODELS_CACHE: dict[str, Any] = {"t": 0.0, "val": None}
_MODELS_REFRESHING = False
_MODELS_TTL = 300.0
_JOBS: dict[str, dict[str, Any]] = {}
_SESSION_JOB: dict[str, str] = {}
_LIVE_BUFFERS: dict[str, dict[str, Any]] = {}
_SVC_LOCK = threading.Lock()
_SVC_START_LOCK = threading.Lock()
_SVC_CACHE: dict[str, Any] = {"t": 0.0, "info": None}
_ACTIVE_CACHE_LOCK = threading.Lock()
_ACTIVE_CACHE: dict[str, Any] = {"t": 0.0, "ids": set()}
_NO_PROXY = urllib.request.build_opener(urllib.request.ProxyHandler({}))


def _cfg(key: str, default: str = "") -> str:
    val = parse_env_file(LOCAL_ENV).get(key)
    if val:
        return val
    return os.environ.get(key) or default


def _db_path() -> Path:
    custom = _cfg("OPENCODE_DB_PATH", "").strip()
    if custom:
        return Path(custom).expanduser()
    xdg = os.environ.get("XDG_DATA_HOME", "").strip()
    if xdg:
        p = Path(xdg) / "opencode" / "opencode.db"
        if p.is_file():
            return p.resolve()
    return (Path.home() / ".local" / "share" / "opencode" / "opencode.db").resolve()


def _read_opencode_config_models() -> dict[str, list[dict[str, str]]]:
    cands = [
        Path.home() / ".config" / "opencode" / "opencode.json",
        Path.home() / ".config" / "opencode" / "config.json",
        Path.home() / ".config" / "opencode" / "opencode.jsonc",
    ]
    out: dict[str, list[dict[str, str]]] = {}
    for p in cands:
        if not p.is_file():
            continue
        try:
            raw = p.read_text(encoding="utf-8", errors="replace")
            if p.suffix.lower() == ".jsonc":
                raw = re.sub(
                    r'"(?:\\.|[^"\\])*"|//[^\n]*|/\*[\s\S]*?\*/',
                    lambda m: m.group(0) if m.group(0).startswith('"') else "",
                    raw,
                )
            obj = json.loads(raw)
        except Exception:
            continue
        prov_obj = obj.get("provider") if isinstance(obj, dict) else None
        if not isinstance(prov_obj, dict):
            continue
        for pid, pval in prov_obj.items():
            if not isinstance(pid, str) or not isinstance(pval, dict):
                continue
            raw_models = pval.get("models")
            mlist: list[dict[str, str]] = []
            if isinstance(raw_models, dict):
                for mid, mobj in raw_models.items():
                    mid = str(mid or "").strip()
                    if not mid:
                        continue
                    full = mid if "/" in mid else f"{pid}/{mid}"
                    lbl = ""
                    if isinstance(mobj, dict):
                        lbl = str(mobj.get("name") or mobj.get("displayName") or "").strip()
                    mlist.append({"id": full, "key": full, "model": full, "label": lbl or mid})
            elif isinstance(raw_models, list):
                for item in raw_models:
                    if isinstance(item, str) and item.strip():
                        mid = item.strip()
                        full = mid if "/" in mid else f"{pid}/{mid}"
                        mlist.append({"id": full, "key": full, "model": full, "label": mid})
                    elif isinstance(item, dict):
                        mid = str(item.get("id") or item.get("model") or "").strip()
                        if mid:
                            full = mid if "/" in mid else f"{pid}/{mid}"
                            lbl = str(item.get("name") or item.get("displayName") or mid).strip()
                            mlist.append({"id": full, "key": full, "model": full, "label": lbl})
            if mlist:
                out.setdefault(pid, []).extend(mlist)
    return out


def _default_model_name() -> str:
    env_m = _cfg("OPENCODE_DEFAULT_MODEL", "").strip()
    if env_m:
        return env_m
    cached = _MODELS_CACHE.get("val")
    if isinstance(cached, dict) and cached.get("default"):
        return str(cached["default"])
    return ""


def _live_init() -> dict[str, Any]:
    return {"order": [], "kinds": {}, "parts": {}, "content": "", "reasoning": ""}


def _live_add_part(buf: dict[str, Any], pid: str, kind: str, text: str, is_delta: bool = False) -> tuple[str, str]:
    order: list[str] = buf.setdefault("order", [])
    kinds: dict[str, str] = buf.setdefault("kinds", {})
    parts: dict[str, str] = buf.setdefault("parts", {})
    if pid not in kinds:
        order.append(pid)
        kinds[pid] = kind
        parts[pid] = text
    elif is_delta:
        parts[pid] = str(parts.get(pid) or "") + text
    else:
        parts[pid] = text
    content = "\n\n".join(parts[p] for p in order if kinds.get(p) == "text" and parts.get(p))
    reasoning = "\n\n".join(parts[p] for p in order if kinds.get(p) == "reasoning" and parts.get(p))
    buf["content"] = content
    buf["reasoning"] = reasoning
    return content, reasoning


def _log_opencode(msg: str) -> None:
    line = f"[{time.strftime('%Y-%m-%d %H:%M:%S')}] [opencode] {msg}\n"
    try:
        with (ARC2_ROOT / "arc2.log").open("a", encoding="utf-8", errors="replace") as f:
            f.write(line)
    except OSError:
        pass


def _opencode_cmd() -> list[str]:
    env_bin = _cfg("OPENCODE_BIN", "").strip()
    if env_bin and Path(env_bin).is_file():
        return resolve_cli_cmd(env_bin)
    for name in ("opencode", "opencode.exe", "opencode-cli", "opencode-cli.exe"):
        w = shutil.which(name)
        if w:
            return resolve_cli_cmd(w)

    cands: list[Path] = []
    appdata = os.environ.get("APPDATA", "").strip()
    if appdata:
        cli_root = Path(appdata) / "ai.opencode.desktop" / "cli"
        if cli_root.is_dir():
            subs = sorted([d for d in cli_root.iterdir() if d.is_dir()], key=lambda x: x.name, reverse=True)
            for s in subs:
                exe = s / "opencode-cli.exe"
                if exe.is_file():
                    cands.append(exe)
    local_app = os.environ.get("LOCALAPPDATA", "").strip()
    if local_app:
        cands.append(Path(local_app) / "Programs" / "ai.opencode.desktop" / "resources" / "opencode-cli.exe")
    # macOS / Linux discovery
    for desktop_cli_root in (
        Path.home() / "Library" / "Application Support" / "ai.opencode.desktop" / "cli",
        Path.home() / ".local" / "share" / "ai.opencode.desktop" / "cli",
    ):
        if desktop_cli_root.is_dir():
            subs = sorted([d for d in desktop_cli_root.iterdir() if d.is_dir()], key=lambda x: x.name, reverse=True)
            for s in subs:
                exe = s / "opencode-cli"
                if exe.is_file():
                    cands.append(exe)
    cands.extend([
        Path("/Applications/OpenCode.app/Contents/Resources/opencode-cli"),
        Path.home() / ".opencode" / "bin" / ("opencode.exe" if os.name == "nt" else "opencode"),
        Path.home() / ".local" / "bin" / ("opencode.exe" if os.name == "nt" else "opencode"),
        Path("/opt/homebrew/bin/opencode"),
        Path("/usr/local/bin/opencode"),
        Path("/usr/bin/opencode"),
    ])
    for c in cands:
        if c.is_file():
            return resolve_cli_cmd(str(c))
    return ["opencode"]


def _default_cwd() -> str:
    cands = [_cfg("DEFAULT_CWD", "")]
    cands.extend(str(p) for p in parse_extra_roots(_cfg("EXTRA_ALLOWED_ROOTS", "")))
    cands.append(str(Path.home()))
    for c in cands:
        if c and os.path.isdir(c):
            return c
    return str(Path.home())


def _state_dir() -> Path:
    xdg = os.environ.get("XDG_STATE_HOME", "").strip()
    if xdg:
        return (Path(xdg) / "opencode").resolve()
    return (Path.home() / ".local" / "state" / "opencode").resolve()


def _config_dir() -> Path:
    xdg = os.environ.get("XDG_CONFIG_HOME", "").strip()
    if xdg:
        return (Path(xdg) / "opencode").resolve()
    return (Path.home() / ".config" / "opencode").resolve()


def _read_service_conn() -> tuple[str, str]:
    """Read official OpenCode shared HTTP service URL & password (env overrides service.json)."""
    env_url = _cfg("OPENCODE_SERVER_URL", "").strip().rstrip("/")
    env_pwd = _cfg("OPENCODE_SERVER_PASSWORD", "").strip() or _cfg("OPENCODE_PASSWORD", "").strip()
    url = env_url
    pwd = env_pwd
    if not url or not pwd:
        for p in (_state_dir() / "service.json", _config_dir() / "service.json"):
            if not p.is_file():
                continue
            try:
                obj = json.loads(p.read_text(encoding="utf-8", errors="replace"))
            except Exception:
                continue
            if not isinstance(obj, dict):
                continue
            if not url and obj.get("url"):
                url = str(obj["url"]).strip().rstrip("/")
            if not pwd and obj.get("password"):
                pwd = str(obj["password"]).strip()
    return url, pwd


def _basic_auth_header(password: str) -> str:
    if not password:
        return ""
    user = _cfg("OPENCODE_SERVER_USERNAME", "").strip() or "opencode"
    tok = base64.b64encode(f"{user}:{password}".encode("utf-8")).decode("ascii")
    return f"Basic {tok}"


def _svc_http_request(
    url_base: str,
    password: str,
    method: str,
    path: str,
    body: dict[str, Any] | None = None,
    timeout: float = 8.0,
) -> tuple[int, Any]:
    if not url_base:
        return 0, {"error": "OpenCode 服务地址未配置"}
    full_url = f"{url_base.rstrip('/')}{path}"
    data = json.dumps(body, ensure_ascii=False).encode("utf-8") if body is not None else None
    req = urllib.request.Request(full_url, data=data, method=method)
    auth = _basic_auth_header(password)
    if auth:
        req.add_header("Authorization", auth)
    if body is not None:
        req.add_header("Content-Type", "application/json")
    try:
        with _NO_PROXY.open(req, timeout=timeout) as resp:
            raw = resp.read().decode("utf-8", errors="replace")
            if not raw.strip():
                return resp.status, {}
            try:
                return resp.status, json.loads(raw)
            except Exception:
                return resp.status, {"raw": raw}
    except urllib.error.HTTPError as exc:
        raw = exc.read().decode("utf-8", errors="replace")
        try:
            return exc.code, json.loads(raw)
        except Exception:
            return exc.code, {"error": raw or f"HTTP {exc.code}"}
    except urllib.error.URLError as exc:
        reason = getattr(exc, "reason", None)
        is_timeout = isinstance(reason, (TimeoutError, socket.timeout))
        is_conn_err = isinstance(reason, (ConnectionRefusedError, socket.gaierror))
        return 0, {
            "error": str(exc),
            "_timeout": is_timeout,
            "_connect_error": is_conn_err,
        }
    except (TimeoutError, socket.timeout) as exc:
        return 0, {"error": str(exc), "_timeout": True, "_connect_error": False}
    except Exception as exc:
        return 0, {"error": str(exc), "_timeout": False, "_connect_error": isinstance(exc, ConnectionRefusedError)}


def _probe_service(url_base: str, password: str, timeout: float = 2.0) -> dict[str, Any] | None:
    if not url_base:
        return None
    code, res = _svc_http_request(url_base, password, "GET", "/api/info", timeout=timeout)
    if code == 200 and isinstance(res, dict):
        return {"url": url_base, "password": password, "info": res}
    return None


def _get_live_service(auto_start: bool = False, force_refresh: bool = False) -> dict[str, Any] | None:
    """Return ``{"url", "password", "info"}`` when OpenCode HTTP v2 service is reachable."""
    if _cfg("ARC2_OPENCODE_FORCE_CLI", "").strip().lower() in ("1", "true", "yes"):
        return None
    now = time.time()
    if not force_refresh:
        with _SVC_LOCK:
            cached = _SVC_CACHE.get("info")
            age = now - float(_SVC_CACHE.get("t") or 0.0)
            ttl = 5.0 if cached is not None else 2.5
            if age < ttl and (cached is not None or not auto_start):
                return cached

    url, pwd = _read_service_conn()
    live = _probe_service(url, pwd, timeout=1.8)
    if live is not None:
        with _SVC_LOCK:
            _SVC_CACHE["info"] = live
            _SVC_CACHE["t"] = time.time()
        return live

    if auto_start and _cfg("ARC2_OPENCODE_AUTO_START", "1").strip().lower() not in ("0", "false", "no"):
        with _SVC_START_LOCK:
            url, pwd = _read_service_conn()
            live = _probe_service(url, pwd, timeout=1.8)
            if live is None:
                cmd = _opencode_cmd()
                if cmd and (Path(cmd[0]).is_file() or shutil.which(cmd[0])):
                    extra_kw = popen_extra_kwargs()
                    if os.name == "nt":
                        extra_kw["creationflags"] = int(extra_kw.get("creationflags", 0)) | 0x00000008
                    try:
                        subprocess.run(
                            list(cmd) + ["service", "start"],
                            stdin=subprocess.DEVNULL,
                            capture_output=True,
                            text=True,
                            encoding="utf-8",
                            errors="replace",
                            timeout=18.0,
                            **extra_kw,
                        )
                    except Exception:
                        pass
                    url, pwd = _read_service_conn()
                    live = _probe_service(url, pwd, timeout=3.0)
        with _SVC_LOCK:
            _SVC_CACHE["info"] = live
            _SVC_CACHE["t"] = time.time()
        return live

    with _SVC_LOCK:
        _SVC_CACHE["info"] = None
        _SVC_CACHE["t"] = time.time()
    return None


def _query_service_active_ids() -> set[str]:
    now = time.time()
    with _ACTIVE_CACHE_LOCK:
        if now - float(_ACTIVE_CACHE.get("t") or 0.0) < 1.2:
            return set(_ACTIVE_CACHE.get("ids") or set())
    svc = _get_live_service(auto_start=False)
    ids: set[str] = set()
    if svc is not None:
        code, res = _svc_http_request(svc["url"], svc["password"], "GET", "/api/session/active", timeout=2.0)
        if code == 200 and isinstance(res, dict) and isinstance(res.get("data"), dict):
            ids = {str(k) for k in res["data"].keys() if k}
    with _ACTIVE_CACHE_LOCK:
        _ACTIVE_CACHE["ids"] = set(ids)
        _ACTIVE_CACHE["t"] = time.time()
    return ids


def _split_model_ref(model_str: str) -> dict[str, str] | None:
    s = (model_str or "").strip()
    if not s or "/" not in s:
        return None
    variant = ""
    if "#" in s:
        s, variant = s.split("#", 1)
        variant = variant.strip()
    provider_id, model_id = s.split("/", 1)
    provider_id = provider_id.strip()
    model_id = model_id.strip()
    if not provider_id or not model_id:
        return None
    ref: dict[str, str] = {"providerID": provider_id, "id": model_id}
    if variant:
        ref["variant"] = variant
    return ref


def _extract_structured_error(err: Any) -> str:
    if isinstance(err, dict):
        msg = str(err.get("message") or "").strip()
        if not msg and isinstance(err.get("data"), dict):
            msg = str(err["data"].get("message") or "").strip()
        if not msg and isinstance(err.get("error"), dict):
            return _extract_structured_error(err["error"])
        if not msg and isinstance(err.get("error"), str):
            msg = err["error"].strip()
        etype = str(err.get("type") or err.get("name") or "").strip()
        status = err.get("status")
        if msg:
            return msg
        if etype and status:
            return f"{etype} ({status})"
        return etype or json.dumps(err, ensure_ascii=False)[:300]
    return str(err or "").strip()


def _parse_model_field(raw: Any) -> str:
    if isinstance(raw, dict):
        pid = str(raw.get("providerID") or "").strip()
        mid = str(raw.get("id") or raw.get("modelID") or "").strip()
        return f"{pid}/{mid}" if pid and mid and "/" not in mid else mid
    if isinstance(raw, str) and raw.strip():
        s = raw.strip()
        if s.startswith("{"):
            try:
                return _parse_model_field(json.loads(s))
            except Exception:
                return s
        return s
    return ""


class OpenCodeAdapter(BaseAdapter):
    id = "opencode"
    label = "OpenCode"
    short_name = "OpenCode"
    badge = "OpenCode · HTTP v2 + SQLite"
    accent = "#10b981"
    icon_path = "icons/opencode.png"

    def default_cwd(self) -> str:
        return _default_cwd()

    def active_session_ids(self) -> set[str]:
        with _JOBS_LOCK:
            local = set(_SESSION_JOB.keys())
        return local | _query_service_active_ids()

    def capabilities(self) -> dict[str, Any]:
        return {
            "models": True,
            "effort": False,
            "workspaces": True,
            "rename": True,
            "archive": True,
            "pin": True,
            "rewind": False,
            "upload_file": True,
            "upload_image": False,
        }

    def health_info(self) -> dict[str, Any]:
        now = time.time()
        with _HEALTH_LOCK:
            cached = _HEALTH_CACHE.get("val")
            if cached is not None and now - float(_HEALTH_CACHE.get("t") or 0.0) < 60.0:
                return cached
            cmd = _opencode_cmd()
            cli_ok = Path(cmd[0]).is_file() or bool(shutil.which(cmd[0]))
            db_ok = _db_path().is_file()
            if not cli_ok:
                res: dict[str, Any] = {
                    "ok": False,
                    "cli": False,
                    "logged_in": False,
                    "db": db_ok,
                    "error": "未检测到 OpenCode CLI（请安装 OpenCode 或设置 OPENCODE_BIN）",
                }
            else:
                has_models = db_ok
                if not has_models:
                    try:
                        r = subprocess.run(
                            list(cmd) + ["models"],
                            stdin=subprocess.DEVNULL,
                            capture_output=True,
                            text=True,
                            encoding="utf-8",
                            errors="replace",
                            timeout=6.0,
                            creationflags=0x08000000 if os.name == "nt" else 0,
                        )
                        has_models = r.returncode == 0 and bool((r.stdout or "").strip())
                    except Exception:
                        has_models = False
                res = {
                    "ok": bool(has_models),
                    "cli": True,
                    "logged_in": bool(has_models),
                    "db": db_ok,
                    "service_connected": _get_live_service(auto_start=False) is not None,
                }
                if not has_models:
                    res["error"] = "OpenCode 暂无可用模型，请执行 `opencode auth login` 或配置 provider"
            _HEALTH_CACHE["val"] = res
            _HEALTH_CACHE["t"] = time.time()
            return res

    def extra_file_roots(self) -> list[Path]:
        roots: list[Path] = []
        _, wp = self.list_workspaces()
        for w in wp.get("workspaces") or []:
            p = Path(w["path"])
            if p.is_dir():
                roots.append(p)
        return roots

    def _load_meta(self) -> dict[str, Any]:
        with _META_LOCK:
            d = read_json_safe(META_FILE, {})
            return d if isinstance(d, dict) else {}

    def _update_meta(self, sid: str, **updates: Any) -> None:
        with _META_LOCK:
            d = read_json_safe(META_FILE, {})
            if not isinstance(d, dict):
                d = {}
            entry = d.setdefault(sid, {})
            for k, v in updates.items():
                if v is None:
                    entry.pop(k, None)
                else:
                    entry[k] = v
            atomic_write_json(META_FILE, d)

    def list_sessions(self, query: str = "", filter_key: str = "") -> tuple[int, dict[str, Any]]:
        dbp = _db_path()
        meta_map = self._load_meta()
        with _JOBS_LOCK:
            active_jobs = dict(_SESSION_JOB)
        svc_active = _query_service_active_ids()
        seen: dict[str, dict[str, Any]] = {}
        if dbp.is_file():
            try:
                with closing(sqlite3.connect(sqlite_ro_uri(dbp), uri=True, timeout=5.0)) as conn:
                    conn.row_factory = sqlite3.Row
                    rows = conn.execute(
                        """
                        SELECT s.id, s.title, s.directory, s.model, s.time_created, s.time_updated, s.time_archived,
                               (SELECT COUNT(*) FROM session_message m WHERE m.session_id = s.id AND m.type IN ('user', 'assistant')) AS msg_cnt,
                               (SELECT json_extract(m2.data, '$.text') FROM session_message m2
                                WHERE m2.session_id = s.id AND m2.type = 'user'
                                ORDER BY m2.seq ASC LIMIT 1) AS first_user
                        FROM session_v2 s
                        WHERE s.parent_id IS NULL OR s.parent_id = ''
                        ORDER BY COALESCE(s.time_updated, s.time_created) DESC
                        LIMIT 150
                        """
                    ).fetchall()
                for r in rows:
                    sid = str(r["id"])
                    ov = meta_map.get(sid) or {}
                    jid = active_jobs.get(sid)
                    fu = str(r["first_user"] or "").strip()
                    fu_line = fu.splitlines()[0][:50] if fu else ""
                    ts_ms = r["time_updated"] or r["time_created"] or 0
                    db_ts = float(ts_ms) / 1000.0
                    meta_ts = float(ov.get("updated_at") or 0)
                    db_newer = db_ts > (meta_ts + 0.5)
                    db_title = str(r["title"] or "").strip()
                    db_arch = bool(r["time_archived"])
                    if db_newer and db_title:
                        eff_title = db_title
                    else:
                        eff_title = ov.get("title") or db_title or fu_line or sid[:14]
                    if db_newer:
                        eff_archived = db_arch
                    else:
                        eff_archived = bool(ov.get("archived", db_arch))
                    seen[sid] = {
                        "id": sid,
                        "title": eff_title,
                        "source": "opencode",
                        "cwd": ov.get("cwd") or str(r["directory"] or "") or _default_cwd(),
                        "model": ov.get("model") or _parse_model_field(r["model"]) or _default_model_name(),
                        "last_activity_at": max(db_ts, meta_ts),
                        "message_count": int(r["msg_cnt"] or 0),
                        "pinned": bool(ov.get("pinned")),
                        "archived": eff_archived,
                        "status": "running" if (jid or sid in svc_active) else "idle",
                        "active_job_id": jid,
                    }
            except Exception:
                pass

        for sid, jid in active_jobs.items():
            if sid not in seen:
                ov = meta_map.get(sid) or {}
                seen[sid] = {
                    "id": sid,
                    "title": ov.get("title") or sid[:14],
                    "source": "opencode",
                    "cwd": ov.get("cwd") or _default_cwd(),
                    "model": ov.get("model") or _default_model_name(),
                    "last_activity_at": float(ov.get("updated_at") or time.time()),
                    "message_count": 0,
                    "pinned": bool(ov.get("pinned")),
                    "archived": bool(ov.get("archived")),
                    "status": "running",
                    "active_job_id": jid,
                }

        items = list(seen.values())
        if filter_key == "archived":
            items = [x for x in items if x.get("archived")]
        else:
            items = [x for x in items if not x.get("archived")]
        if query:
            ql = query.lower()
            items = [x for x in items if ql in (x["title"] or "").lower() or ql in x["id"].lower() or ql in (x["cwd"] or "").lower()]
        items.sort(key=lambda x: (1 if x.get("pinned") else 0, x["last_activity_at"]), reverse=True)
        return 200, {"sessions": items[:100]}

    def get_session_cwd(self, sid: str) -> str:
        ov = self._load_meta().get(sid) or {}
        if ov.get("cwd"):
            return str(ov["cwd"])
        dbp = _db_path()
        if dbp.is_file():
            try:
                with closing(sqlite3.connect(sqlite_ro_uri(dbp), uri=True, timeout=5.0)) as conn:
                    row = conn.execute("SELECT directory FROM session_v2 WHERE id=?", (sid,)).fetchone()
                if row is not None:
                    return str(row[0] or "") or _default_cwd()
            except Exception:
                pass
        return _default_cwd() if ov else ""

    def get_session(self, sid: str) -> tuple[int, dict[str, Any]]:
        dbp = _db_path()
        ov = self._load_meta().get(sid) or {}
        title = ov.get("title") or ""
        cwd = ov.get("cwd") or ""
        det_model = ""
        found_db = False
        db_user_total: int | None = None
        ui_msgs: list[dict[str, Any]] = []

        if dbp.is_file():
            try:
                with closing(sqlite3.connect(sqlite_ro_uri(dbp), uri=True, timeout=5.0)) as conn:
                    conn.row_factory = sqlite3.Row
                    sr = conn.execute("SELECT title, directory, model, time_updated FROM session_v2 WHERE id=?", (sid,)).fetchone()
                    if sr:
                        found_db = True
                        db_title = str(sr["title"] or "").strip()
                        db_ts = float(sr["time_updated"] or 0) / 1000.0
                        meta_ts = float(ov.get("updated_at") or 0)
                        if db_title and db_ts > (meta_ts + 0.5):
                            title = db_title
                        else:
                            title = title or db_title
                        cwd = cwd or str(sr["directory"] or "")
                        det_model = _parse_model_field(sr["model"])
                    uc_row = conn.execute(
                        "SELECT COUNT(*) FROM session_message WHERE session_id=? AND type='user'",
                        (sid,),
                    ).fetchone()
                    if uc_row is not None:
                        db_user_total = int(uc_row[0] or 0)
                    mrows = conn.execute(
                        "SELECT id, type, time_created, data FROM session_message WHERE session_id=? ORDER BY seq DESC, id DESC LIMIT 500",
                        (sid,),
                    ).fetchall()
                    mrows.reverse()
                    if mrows:
                        mids = [mr["id"] for mr in mrows]
                        ph = ",".join("?" for _ in mids)
                        prows = conn.execute(
                            f"SELECT message_id, ordinal, type, call_id, data FROM session_part WHERE session_id=? AND message_id IN ({ph}) ORDER BY ordinal ASC",
                            (sid, *mids),
                        ).fetchall()
                    else:
                        prows = []

                parts_by_msg: dict[str, list[dict[str, Any]]] = {}
                for pr in prows:
                    try:
                        pdata = json.loads(pr["data"])
                    except Exception:
                        continue
                    if isinstance(pdata, dict):
                        pdata.setdefault("type", pr["type"])
                        pdata.setdefault("call_id", pr["call_id"])
                        parts_by_msg.setdefault(pr["message_id"], []).append(pdata)

                idx = 0
                for mr in mrows:
                    mtype = str(mr["type"] or "")
                    if mtype not in ("user", "assistant"):
                        continue
                    try:
                        mdata = json.loads(mr["data"]) if mr["data"] else {}
                    except Exception:
                        mdata = {}
                    if not isinstance(mdata, dict):
                        mdata = {}
                    t_obj = mdata.get("time") if isinstance(mdata.get("time"), dict) else {}
                    ts = float(t_obj.get("completed") or t_obj.get("created") or mr["time_created"] or 0) / 1000.0
                    if mtype == "assistant" and mdata.get("model"):
                        det_model = _parse_model_field(mdata.get("model")) or det_model

                    texts: list[str] = []
                    thinks: list[str] = []
                    tcs: list[dict[str, Any]] = []
                    t_outs: list[dict[str, Any]] = []
                    found_paths: list[str] = []

                    def _add_p(p: str) -> None:
                        if p and p not in found_paths:
                            found_paths.append(p)

                    if mtype == "user":
                        meta_obj = mdata.get("metadata") if isinstance(mdata.get("metadata"), dict) else {}
                        utxt = str(mdata.get("text") or meta_obj.get("displayText") or "").strip()
                        if utxt:
                            texts.append(utxt)
                            for p in extract_paths_from_text(utxt):
                                _add_p(p)
                    else:
                        for part in parts_by_msg.get(mr["id"], []):
                            ptype = str(part.get("type") or "")
                            if ptype == "text":
                                pt = str(part.get("text") or "").strip()
                                if pt:
                                    texts.append(pt)
                                    for p in extract_paths_from_text(pt):
                                        _add_p(p)
                            elif ptype == "reasoning":
                                rt = str(part.get("text") or "").strip()
                                if rt:
                                    thinks.append(rt)
                            elif ptype == "tool":
                                tname = str(part.get("name") or part.get("tool") or "tool")
                                state = part.get("state") if isinstance(part.get("state"), dict) else {}
                                inp = state.get("input")
                                for p in extract_files_from_value(inp):
                                    _add_p(p)
                                astr = json.dumps(inp, ensure_ascii=False) if inp is not None else "{}"
                                tcs.append({"id": str(part.get("call_id") or part.get("id") or ""), "name": tname, "arguments": astr[:600]})
                                out = state.get("output")
                                if out is None:
                                    content_blk = state.get("content")
                                    if isinstance(content_blk, list):
                                        out = "\n".join(
                                            str(b.get("text") or "") for b in content_blk
                                            if isinstance(b, dict) and b.get("type") == "text"
                                        )
                                    elif isinstance(content_blk, str):
                                        out = content_blk
                                err = state.get("error")
                                if not err and isinstance(state.get("metadata"), dict):
                                    err = state["metadata"].get("error")
                                ostr = out if isinstance(out, str) else (json.dumps(out, ensure_ascii=False) if out is not None else "")
                                estr = err if isinstance(err, str) else (json.dumps(err, ensure_ascii=False) if err is not None else "")
                                is_err = bool(estr) or str(state.get("status") or "") == "error"
                                if ostr or estr:
                                    t_outs.append({"name": tname, "content": estr or ostr, "is_error": is_err})
                        if not texts and isinstance(mdata.get("content"), list):
                            for blk in mdata["content"]:
                                if isinstance(blk, dict) and blk.get("type") == "text" and blk.get("text"):
                                    texts.append(str(blk["text"]))
                        if mdata.get("error"):
                            err_obj = mdata["error"]
                            emsg = err_obj.get("message") if isinstance(err_obj, dict) else str(err_obj)
                            if emsg:
                                texts.append(f"⚠️ 错误：{emsg}")

                    files = []
                    seen_fp = set()
                    for p in found_paths:
                        e = build_file_entry(p)
                        if e and e["path"] not in seen_fp:
                            seen_fp.add(e["path"])
                            files.append(e)
                    if files:
                        register_allowed_files([f["path"] for f in files])

                    body_txt = "\n\n".join(x for x in texts if x.strip()).strip()
                    if mtype == "user":
                        if not title and body_txt:
                            title = body_txt.splitlines()[0][:50]
                        if body_txt or files:
                            idx += 1
                            ui_msgs.append({"id": idx, "role": "user", "content": body_txt, "files": files, "timestamp": ts or None})
                    else:
                        if body_txt or thinks or tcs or files:
                            idx += 1
                            ui_msgs.append({
                                "id": idx,
                                "role": "assistant",
                                "content": body_txt,
                                "reasoning": "\n\n".join(thinks).strip() or None,
                                "tool_calls": tcs or None,
                                "files": files,
                                "timestamp": ts or None,
                            })
                        for to in t_outs:
                            idx += 1
                            ui_msgs.append({
                                "id": idx,
                                "role": "tool",
                                "tool_name": to["name"],
                                "content": to["content"][:6000],
                                "is_error": to["is_error"],
                            })
            except Exception:
                pass

        if not found_db and not ov:
            return 404, {"error": "会话不存在"}

        live = _LIVE_BUFFERS.get(sid)
        if live:
            pending_u = str(live.get("pending_user") or "").strip()
            base_uc = int(live.get("base_user_count") or 0)
            if pending_u:
                cur_uc = (
                    db_user_total
                    if db_user_total is not None
                    else sum(1 for m in ui_msgs if m.get("role") == "user")
                )
                if cur_uc <= base_uc:
                    ui_msgs.append({
                        "id": len(ui_msgs) + 1,
                        "role": "user",
                        "content": pending_u,
                        "files": [],
                    })
            live_content = str(live.get("content") or "").strip()
            live_reason = str(live.get("reasoning") or "").strip()
            if live_content or live_reason:
                if not is_live_already_persisted(ui_msgs, live_content, live_reason):
                    ui_msgs.append({
                        "id": len(ui_msgs) + 1,
                        "role": "assistant",
                        "content": live_content,
                        "reasoning": live_reason or None,
                        "streaming": True,
                        "files": [],
                    })

        with _JOBS_LOCK:
            active_jid = _SESSION_JOB.get(sid)
        ext_running = (sid in _query_service_active_ids()) and not active_jid
        visible = ui_msgs[-250:]
        ui_users = sum(1 for m in ui_msgs if m.get("role") == "user")
        total_users = max(db_user_total, ui_users) if db_user_total is not None else ui_users
        visible_users = sum(1 for m in visible if m.get("role") == "user")
        user_turn_offset = max(0, total_users - visible_users)
        return 200, {
            "session": {
                "id": sid,
                "title": title or ov.get("title") or sid[:14],
                "source": "opencode",
                "cwd": cwd or _default_cwd(),
                "model": ov.get("model") or det_model or _default_model_name(),
                "message_count": len(ui_msgs),
                "user_turn_offset": user_turn_offset,
                "active_job_id": active_jid,
                "status": "running" if (active_jid or ext_running) else "idle",
                "external_running": bool(ext_running),
            },
            "messages": visible,
        }

    def count_user_turns(self, sid: str) -> int | None:
        dbp = _db_path()
        if dbp.is_file():
            try:
                with closing(sqlite3.connect(sqlite_ro_uri(dbp), uri=True, timeout=4.0)) as conn:
                    row = conn.execute(
                        "SELECT COUNT(*) FROM session_message WHERE session_id=? AND type='user'",
                        (sid,),
                    ).fetchone()
                if row is not None:
                    return int(row[0] or 0)
            except Exception:
                pass
        return super().count_user_turns(sid)

    def get_job(self, jid: str) -> tuple[int, dict[str, Any]]:
        with _JOBS_LOCK:
            j = _JOBS.get(jid)
            if not j:
                return 404, {"error": "任务不存在"}
            return 200, {
                "id": j["id"],
                "session_id": j.get("session_id"),
                "status": j["status"],
                "error": j.get("error"),
                "started_at": j.get("started_at"),
                "ended_at": j.get("ended_at"),
            }

    def _run_turn_http(
        self,
        svc: dict[str, Any],
        session_id: str | None,
        text: str,
        job_id: str,
        is_new: bool,
        run_cwd: str,
        file_path: str,
        run_model: str,
    ) -> bool:
        """Execute a turn directly against OpenCode HTTP v2 shared service + SSE.

        Returns ``True`` if handled via HTTP (succeeded, aborted, or returned an
        API/model error), or ``False`` only if the local service became
        unreachable before creating a new session or submitting the prompt so
        the caller can fall back cleanly to the CLI path.
        """
        url_base = str(svc["url"]).rstrip("/")
        password = str(svc["password"] or "")
        auth_hdr = _basic_auth_header(password)
        timeout_sec = int(_cfg("ARC2_JOB_TIMEOUT", "900") or "900")
        target_sid = "" if is_new else (session_id or "")
        base_user_count = 0
        if target_sid:
            dbp = _db_path()
            if dbp.is_file():
                try:
                    with closing(sqlite3.connect(sqlite_ro_uri(dbp), uri=True, timeout=3.0)) as conn:
                        r = conn.execute(
                            "SELECT COUNT(*) FROM session_message WHERE session_id=? AND type='user'",
                            (target_sid,),
                        ).fetchone()
                        if r:
                            base_user_count = int(r[0] or 0)
                except Exception:
                    pass

        def _is_aborted() -> bool:
            with _JOBS_LOCK:
                return bool((_JOBS.get(job_id) or {}).get("aborted"))

        def _interrupt_sid(sid_to_stop: str) -> None:
            if sid_to_stop:
                _svc_http_request(
                    url_base,
                    password,
                    "POST",
                    f"/api/session/{urllib.parse.quote(sid_to_stop, safe='')}/interrupt",
                    {},
                    timeout=5.0,
                )

        def _bind_cancel(sid_to_stop: str) -> None:
            with _JOBS_LOCK:
                if job_id in _JOBS:
                    _JOBS[job_id]["cancel_fn"] = lambda s=sid_to_stop: _interrupt_sid(s)

        if target_sid:
            buf = _live_init()
            buf["pending_user"] = text.strip()
            buf["base_user_count"] = base_user_count
            _LIVE_BUFFERS[target_sid] = buf
            _bind_cancel(target_sid)
            EVENT_BUS.publish("global", "session_status", {
                "agent": "opencode",
                "session_id": target_sid,
                "job_id": job_id,
                "status": "running",
            })
            EVENT_BUS.publish(f"session:opencode:{target_sid}", "status", {
                "status": "running",
                "job_id": job_id,
                "session_id": target_sid,
            })

        sse_state_lock = threading.Lock()
        sse_conn: http.client.HTTPConnection | None = None
        sse_resp: http.client.HTTPResponse | None = None
        sse_sock: Any = None
        sse_stop = threading.Event()
        sse_ready = threading.Event()
        sse_done = threading.Event()
        sse_result: dict[str, Any] = {"status": "", "error": ""}
        session_created = False
        prompt_sent = False
        handled = False

        def _close_sse_io() -> None:
            nonlocal sse_conn, sse_resp, sse_sock
            with sse_state_lock:
                sock_ref = sse_sock
                resp_ref = sse_resp
                conn_ref = sse_conn
                sse_sock = None
                sse_resp = None
                sse_conn = None
            if sock_ref is not None:
                try:
                    sock_ref.shutdown(socket.SHUT_RDWR)
                except OSError:
                    pass
                try:
                    # On Windows, shutdown(SHUT_RDWR) alone does not unblock a peer-idle
                    # recv() while HTTPResponse still holds _io_refs > 0; force-close fd.
                    if hasattr(sock_ref, "_real_close"):
                        sock_ref._real_close()
                    else:
                        sock_ref.close()
                except OSError:
                    pass
            if resp_ref is not None:
                try:
                    resp_ref.close()
                except Exception:
                    pass
            if conn_ref is not None:
                try:
                    conn_ref.close()
                except Exception:
                    pass

        def _check_db_turn_error(sid_to_check: str, min_user_count: int) -> str:
            """Check SQLite for an error recorded on the latest assistant message after active-poll completion."""
            dbp = _db_path()
            if not sid_to_check or not dbp.is_file():
                return ""
            try:
                with closing(sqlite3.connect(sqlite_ro_uri(dbp), uri=True, timeout=3.0)) as conn:
                    rows = conn.execute(
                        "SELECT type, data FROM session_message WHERE session_id=? ORDER BY seq DESC, id DESC LIMIT 4",
                        (sid_to_check,),
                    ).fetchall()
                for mtype, raw_data in rows:
                    if mtype == "user":
                        break
                    if mtype == "assistant" and raw_data:
                        try:
                            mdata = json.loads(raw_data)
                        except Exception:
                            continue
                        if isinstance(mdata, dict) and mdata.get("error"):
                            return _extract_structured_error(mdata["error"]) or "OpenCode 执行失败"
                        break
            except Exception:
                pass
            return ""

        def _current_db_user_count(sid_to_check: str) -> int | None:
            dbp = _db_path()
            if not sid_to_check or not dbp.is_file():
                return None
            try:
                with closing(sqlite3.connect(sqlite_ro_uri(dbp), uri=True, timeout=3.0)) as conn:
                    r = conn.execute(
                        "SELECT COUNT(*) FROM session_message WHERE session_id=? AND type='user'",
                        (sid_to_check,),
                    ).fetchone()
                    if r is not None:
                        return int(r[0] or 0)
            except Exception:
                pass
            return None

        try:
            if _is_aborted():
                handled = True
                raise InterruptedError("aborted")

            model_ref = _split_model_ref(run_model)

            # 1. Create new session directly on shared service (or sync model on existing)
            if is_new:
                create_body: dict[str, Any] = {
                    "location": {"directory": run_cwd},
                }
                if text:
                    create_body["title"] = text.splitlines()[0][:50]
                if model_ref:
                    create_body["model"] = model_ref
                c_code, c_res = _svc_http_request(url_base, password, "POST", "/api/session", create_body, timeout=15.0)
                if c_code == 0:
                    return False
                if c_code not in (200, 201) or not isinstance(c_res, dict):
                    handled = True
                    raise RuntimeError(_extract_structured_error(c_res) or f"创建 OpenCode 会话失败 (HTTP {c_code})")
                data_obj = c_res.get("data") if isinstance(c_res.get("data"), dict) else c_res
                new_sid = str(data_obj.get("id") or "").strip()
                if not new_sid:
                    handled = True
                    raise RuntimeError("OpenCode /api/session 未返回会话 ID")
                session_created = True
                target_sid = new_sid
                with _JOBS_LOCK:
                    if job_id in _JOBS:
                        _JOBS[job_id]["session_id"] = target_sid
                    _SESSION_JOB[target_sid] = job_id
                _bind_cancel(target_sid)
                buf = _live_init()
                buf["pending_user"] = text.strip()
                buf["base_user_count"] = 0
                _LIVE_BUFFERS[target_sid] = buf
                meta_kw: dict[str, Any] = {"cwd": run_cwd, "updated_at": time.time()}
                if run_model:
                    meta_kw["model"] = run_model
                if text:
                    meta_kw["title"] = text.splitlines()[0][:50]
                self._update_meta(target_sid, **meta_kw)
                EVENT_BUS.publish("global", "session_status", {
                    "agent": "opencode",
                    "session_id": target_sid,
                    "job_id": job_id,
                    "status": "running",
                    "title": (text.splitlines()[0][:50] if text else None),
                })
                EVENT_BUS.publish(f"session:opencode:{target_sid}", "status", {
                    "status": "running",
                    "job_id": job_id,
                    "session_id": target_sid,
                })
            elif model_ref:
                _svc_http_request(
                    url_base,
                    password,
                    "POST",
                    f"/api/session/{urllib.parse.quote(target_sid, safe='')}/model",
                    {"model": model_ref},
                    timeout=8.0,
                )

            if _is_aborted():
                handled = True
                raise InterruptedError("aborted")

            # 2. Open SSE stream BEFORE sending prompt so zero events are missed
            parsed_url = urllib.parse.urlparse(url_base)
            conn_cls = http.client.HTTPSConnection if parsed_url.scheme == "https" else http.client.HTTPConnection
            sse_port = parsed_url.port or (443 if parsed_url.scheme == "https" else 80)
            perm_lock = threading.Lock()
            seen_perm_ids: set[str] = set()
            perm_sem = threading.Semaphore(4)

            def _reply_permission(req_id: str) -> None:
                if not req_id:
                    return
                with perm_lock:
                    if req_id in seen_perm_ids:
                        return
                    if len(seen_perm_ids) >= 256:
                        _log_opencode(f"permission reply cap reached sid={target_sid} req={req_id}")
                        return
                    seen_perm_ids.add(req_id)
                try:
                    with perm_sem:
                        rcode, rres = _svc_http_request(
                            url_base,
                            password,
                            "POST",
                            f"/api/session/{urllib.parse.quote(target_sid, safe='')}/permission/{urllib.parse.quote(req_id, safe='')}/reply",
                            {"decision": "once"},
                            timeout=6.0,
                        )
                    if rcode == 0 or rcode >= 400:
                        errmsg = _extract_structured_error(rres) or f"HTTP {rcode}"
                        _log_opencode(f"permission reply failed sid={target_sid} req={req_id} code={rcode} err={errmsg}")
                        EVENT_BUS.publish(f"session:opencode:{target_sid}", "tool_event", {
                            "name": "permission",
                            "status": "error",
                            "error": f"自动授权失败 ({errmsg})",
                        })
                except Exception as exc:
                    _log_opencode(f"permission reply exception sid={target_sid} req={req_id} err={exc}")

            def _sse_reader() -> None:
                nonlocal sse_conn, sse_resp, sse_sock
                try:
                    c = conn_cls(parsed_url.hostname or "127.0.0.1", sse_port, timeout=15.0)
                    with sse_state_lock:
                        if sse_stop.is_set():
                            try:
                                c.close()
                            except Exception:
                                pass
                            return
                        sse_conn = c
                    hdrs = {"Accept": "text/event-stream"}
                    if auth_hdr:
                        hdrs["Authorization"] = auth_hdr
                    c.request("GET", "/api/event", headers=hdrs)
                    resp = c.getresponse()
                    raw_sock = None
                    if resp.fp and hasattr(resp.fp, "raw") and hasattr(resp.fp.raw, "_sock"):
                        raw_sock = resp.fp.raw._sock
                    with sse_state_lock:
                        sse_resp = resp
                        sse_sock = raw_sock
                        if sse_stop.is_set():
                            return
                    if resp.status != 200:
                        sse_ready.set()
                        return
                    # Remove per-read socket timeout so quiet periods >30s never corrupt
                    # chunked HTTPResponse / SocketIO._timeout_occurred; shutdown() unblocks on stop.
                    if raw_sock is not None:
                        try:
                            raw_sock.settimeout(None)
                        except OSError:
                            pass
                    sse_ready.set()
                    data_lines: list[str] = []
                    while not sse_stop.is_set():
                        try:
                            raw_line = resp.readline()
                        except OSError:
                            break
                        if not raw_line:
                            break
                        line = raw_line.decode("utf-8", errors="replace").rstrip("\r\n")
                        if not line:
                            if not data_lines:
                                continue
                            payload_str = "\n".join(data_lines)
                            data_lines.clear()
                            try:
                                ev = json.loads(payload_str)
                            except Exception:
                                continue
                            if not isinstance(ev, dict):
                                continue
                            etype = str(ev.get("type") or "")
                            if etype == "server.connected":
                                sse_ready.set()
                                continue
                            edata = ev.get("data") if isinstance(ev.get("data"), dict) else {}
                            ev_sid = str(edata.get("sessionID") or "")
                            if ev_sid != target_sid:
                                continue
                            if etype == "session.text.delta":
                                mid = str(edata.get("assistantMessageID") or "")
                                ord_i = edata.get("ordinal", 0)
                                delta = str(edata.get("delta") or "")
                                if delta:
                                    b = _LIVE_BUFFERS.setdefault(target_sid, _live_init())
                                    content, _ = _live_add_part(b, f"t:{mid}:{ord_i}", "text", delta, is_delta=True)
                                    EVENT_BUS.publish(f"session:opencode:{target_sid}", "text_delta", {
                                        "delta": delta,
                                        "content": content,
                                    })
                            elif etype == "session.reasoning.delta":
                                mid = str(edata.get("assistantMessageID") or "")
                                ord_i = edata.get("ordinal", 0)
                                delta = str(edata.get("delta") or "")
                                if delta:
                                    b = _LIVE_BUFFERS.setdefault(target_sid, _live_init())
                                    _, reasoning = _live_add_part(b, f"r:{mid}:{ord_i}", "reasoning", delta, is_delta=True)
                                    EVENT_BUS.publish(f"session:opencode:{target_sid}", "reasoning_delta", {
                                        "delta": delta,
                                        "reasoning": reasoning,
                                    })
                            elif etype in ("session.tool.input.started", "session.tool.called", "session.tool.success", "session.tool.failed"):
                                tname = str(edata.get("name") or edata.get("tool") or edata.get("id") or "tool")
                                st_map = {
                                    "session.tool.input.started": "running",
                                    "session.tool.called": "running",
                                    "session.tool.success": "completed",
                                    "session.tool.failed": "error",
                                }
                                EVENT_BUS.publish(f"session:opencode:{target_sid}", "tool_event", {
                                    "name": tname,
                                    "status": st_map.get(etype, "running"),
                                    "call_id": str(edata.get("id") or ""),
                                })
                            elif etype == "permission.asked":
                                req_id = str(edata.get("id") or "")
                                if req_id:
                                    threading.Thread(target=_reply_permission, args=(req_id,), daemon=True).start()
                            elif etype == "session.execution.succeeded":
                                sse_result["status"] = "done"
                                sse_done.set()
                                break
                            elif etype == "session.execution.failed":
                                sse_result["status"] = "error"
                                sse_result["error"] = _extract_structured_error(edata.get("error")) or "OpenCode 执行失败"
                                sse_done.set()
                                break
                            elif etype == "session.execution.interrupted":
                                reason = str(edata.get("reason") or "user")
                                sse_result["status"] = "aborted" if (reason == "user" or _is_aborted()) else "error"
                                if sse_result["status"] == "error":
                                    sse_result["error"] = f"OpenCode 任务中断 ({reason})"
                                sse_done.set()
                                break
                        elif line.startswith("data:"):
                            data_lines.append(line[5:].lstrip())
                except Exception:
                    pass
                finally:
                    sse_ready.set()
                    _close_sse_io()

            sse_thread = threading.Thread(
                target=_sse_reader,
                daemon=True,
                name=f"opencode-sse-{target_sid[:8]}",
            )
            sse_thread.start()
            sse_ready.wait(timeout=3.0)

            # 3. Send prompt to shared OpenCode service
            prompt_body: dict[str, Any] = {"text": text or "你好"}
            if file_path and os.path.isfile(file_path):
                fp = Path(file_path).resolve()
                prompt_body["files"] = [{"uri": fp.as_uri(), "name": fp.name}]
            p_code, p_res = _svc_http_request(
                url_base,
                password,
                "POST",
                f"/api/session/{urllib.parse.quote(target_sid, safe='')}/prompt",
                prompt_body,
                timeout=15.0,
            )
            if p_code == 0 and not session_created:
                is_timeout = isinstance(p_res, dict) and bool(p_res.get("_timeout"))
                is_conn_err = isinstance(p_res, dict) and bool(p_res.get("_connect_error"))
                if is_conn_err and not is_timeout:
                    return False
                # Post-connect timeout or ambiguous drop: verify whether the service accepted
                # the prompt before ever falling back to CLI (prevents double-execution).
                a_code, a_res = _svc_http_request(url_base, password, "GET", "/api/session/active", timeout=3.0)
                active_map = (
                    a_res.get("data")
                    if (a_code == 200 and isinstance(a_res, dict) and isinstance(a_res.get("data"), dict))
                    else {}
                )
                cur_uc_check = _current_db_user_count(target_sid)
                accepted_by_svc = (
                    (target_sid in active_map)
                    or (cur_uc_check is not None and cur_uc_check > base_user_count)
                    or sse_done.is_set()
                )
                if accepted_by_svc:
                    handled = True
                    prompt_sent = True
                elif a_code == 0 and not is_timeout:
                    return False
                else:
                    handled = True
                    raise RuntimeError(_extract_structured_error(p_res) or "发送 OpenCode 消息超时，无法确认是否已提交")
            else:
                handled = True
                if p_code not in (200, 201, 202):
                    raise RuntimeError(_extract_structured_error(p_res) or f"发送 OpenCode 消息失败 (HTTP {p_code})")
                prompt_sent = True

            # 4. Wait for execution completion via SSE (with active-poll fallback if SSE drops)
            deadline = time.monotonic() + float(timeout_sec)
            cancel_sent = False
            last_active_check = time.monotonic()
            seen_active_or_grace = time.monotonic() + 2.5
            while not sse_done.is_set():
                if _is_aborted():
                    if not cancel_sent:
                        cancel_sent = True
                        _interrupt_sid(target_sid)
                        deadline = min(deadline, time.monotonic() + 5.0)
                now = time.monotonic()
                if now >= deadline:
                    if cancel_sent:
                        raise InterruptedError("aborted")
                    _interrupt_sid(target_sid)
                    raise TimeoutError("OpenCode 任务执行超时")
                if sse_done.wait(timeout=0.3):
                    break
                if not sse_thread.is_alive() and now >= seen_active_or_grace and (now - last_active_check) >= 1.5:
                    last_active_check = now
                    a_code, a_res = _svc_http_request(url_base, password, "GET", "/api/session/active", timeout=3.0)
                    if a_code == 200 and isinstance(a_res, dict):
                        active_map = a_res.get("data") if isinstance(a_res.get("data"), dict) else {}
                        if target_sid not in active_map:
                            if cancel_sent:
                                sse_result["status"] = "aborted"
                            else:
                                db_err = _check_db_turn_error(target_sid, base_user_count)
                                if db_err:
                                    sse_result["status"] = "error"
                                    sse_result["error"] = db_err
                                else:
                                    sse_result["status"] = "done"
                            sse_done.set()
                            break

            final_status = sse_result.get("status") or ("aborted" if _is_aborted() else "done")
            final_error = sse_result.get("error") or None
            with _JOBS_LOCK:
                if final_status == "aborted" or (_JOBS.get(job_id) or {}).get("aborted"):
                    _JOBS[job_id]["status"] = "done"
                    final_status = "aborted"
                    final_error = None
                elif final_status == "error":
                    _JOBS[job_id]["status"] = "error"
                    _JOBS[job_id]["error"] = final_error or "OpenCode 执行失败"
                else:
                    _JOBS[job_id]["status"] = "done"
            self._update_meta(target_sid, updated_at=time.time())
            EVENT_BUS.publish(f"session:opencode:{target_sid}", "done" if final_status != "error" else "error", {
                "status": final_status,
                "error": final_error,
                "session_id": target_sid,
            })
            return True
        except InterruptedError:
            handled = True
            with _JOBS_LOCK:
                _JOBS[job_id]["status"] = "done"
            if target_sid:
                EVENT_BUS.publish(f"session:opencode:{target_sid}", "done", {
                    "status": "aborted",
                    "error": None,
                    "session_id": target_sid,
                })
            return True
        except Exception as exc:
            if not prompt_sent and not session_created and isinstance(exc, (OSError, ConnectionError)):
                return False
            handled = True
            with _JOBS_LOCK:
                _JOBS[job_id]["status"] = "error"
                _JOBS[job_id]["error"] = str(exc) or "OpenCode 执行异常"
            if target_sid:
                EVENT_BUS.publish(f"session:opencode:{target_sid}", "error", {
                    "status": "error",
                    "error": str(exc) or "OpenCode 执行异常",
                    "session_id": target_sid,
                })
            return True
        finally:
            sse_stop.set()
            _close_sse_io()
            if target_sid:
                _LIVE_BUFFERS.pop(target_sid, None)
            if handled:
                end_status = "idle"
                with _JOBS_LOCK:
                    j = _JOBS.get(job_id) or {}
                    j["ended_at"] = time.time()
                    j["pid"] = None
                    j["cancel_fn"] = None
                    if j.get("status") == "error":
                        end_status = "error"
                    if target_sid and _SESSION_JOB.get(target_sid) == job_id:
                        _SESSION_JOB.pop(target_sid, None)
                if target_sid:
                    EVENT_BUS.publish("global", "session_status", {
                        "agent": "opencode",
                        "session_id": target_sid,
                        "job_id": job_id,
                        "status": end_status,
                    })
            else:
                with _JOBS_LOCK:
                    j = _JOBS.get(job_id) or {}
                    j["cancel_fn"] = None

    def _run_turn(
        self,
        session_id: str | None,
        text: str,
        job_id: str,
        is_new: bool = False,
        cwd: str | None = None,
        file_path: str = "",
        model: str | None = None,
    ) -> None:
        meta = (self._load_meta().get(session_id) or {}) if session_id else {}
        db_cwd = self.get_session_cwd(session_id) if (session_id and not is_new and not cwd and not meta.get("cwd")) else ""
        run_cwd = cwd or meta.get("cwd") or db_cwd or _default_cwd()
        if not os.path.isdir(run_cwd):
            run_cwd = _default_cwd()
        db_model = ""
        if session_id and not is_new and not model and not meta.get("model"):
            dbp = _db_path()
            if dbp.is_file():
                try:
                    with closing(sqlite3.connect(sqlite_ro_uri(dbp), uri=True, timeout=3.0)) as conn:
                        r = conn.execute("SELECT model FROM session_v2 WHERE id=?", (session_id,)).fetchone()
                        if r and r[0]:
                            db_model = _parse_model_field(r[0])
                except Exception:
                    pass
        run_model = (model or meta.get("model") or db_model or "").strip()

        svc = _get_live_service(auto_start=True)
        if svc is not None:
            handled = self._run_turn_http(
                svc=svc,
                session_id=session_id,
                text=text,
                job_id=job_id,
                is_new=is_new,
                run_cwd=run_cwd,
                file_path=file_path,
                run_model=run_model,
            )
            if handled:
                return
            with _JOBS_LOCK:
                if job_id in _JOBS:
                    _JOBS[job_id]["status"] = "running"
                    _JOBS[job_id]["ended_at"] = None
                    _JOBS[job_id]["error"] = None
                if not is_new and session_id:
                    _SESSION_JOB[session_id] = job_id

        cmd = list(_opencode_cmd()) + [
            "run",
            "--format",
            "json",
            "--auto",
            "--thinking",
        ]
        if session_id and not is_new:
            cmd += ["--session", session_id]
        if run_model:
            cmd += ["--model", run_model]
        if file_path and os.path.isfile(file_path):
            cmd += ["--file", file_path]
        cmd.append(text or "你好")

        target_sid = session_id or ""
        if target_sid:
            _LIVE_BUFFERS[target_sid] = _live_init()
            EVENT_BUS.publish("global", "session_status", {"agent": "opencode", "session_id": target_sid, "job_id": job_id, "status": "running"})
            EVENT_BUS.publish(f"session:opencode:{target_sid}", "status", {"status": "running", "job_id": job_id, "session_id": target_sid})

        env = os.environ.copy()
        env.update(parse_env_file(LOCAL_ENV))
        timeout_sec = int(_cfg("ARC2_JOB_TIMEOUT", "900") or "900")
        timer = None
        proc = None
        bound_sids: set[str] = {target_sid} if target_sid else set()
        try:
            with _JOBS_LOCK:
                if (_JOBS.get(job_id) or {}).get("aborted"):
                    _JOBS[job_id]["status"] = "done"
                    if target_sid:
                        _LIVE_BUFFERS.pop(target_sid, None)
                    return
            proc = subprocess.Popen(
                cmd,
                cwd=run_cwd,
                env=env,
                stdin=subprocess.DEVNULL,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                **popen_extra_kwargs(),
            )
            with _JOBS_LOCK:
                _JOBS[job_id]["pid"] = proc.pid
                early_abort = bool((_JOBS.get(job_id) or {}).get("aborted"))
            if early_abort:
                kill_proc_tree(proc.pid)
                proc.wait()
                with _JOBS_LOCK:
                    _JOBS[job_id]["status"] = "done"
                return
            timer = threading.Timer(timeout_sec, lambda: kill_proc_tree(proc.pid))
            timer.daemon = True
            timer.start()

            err_lines, err_thread = drain_stream_bounded(proc.stderr)
            last_error_msg = ""
            if proc.stdout:
                for raw_l in iter(proc.stdout.readline, b""):
                    with _JOBS_LOCK:
                        if (_JOBS.get(job_id) or {}).get("aborted"):
                            break
                    s = raw_l.decode("utf-8", "replace").strip()
                    if not s or not s.startswith("{"):
                        continue
                    try:
                        ev = json.loads(s)
                    except Exception:
                        continue
                    if not isinstance(ev, dict):
                        continue
                    sid_found = str(ev.get("sessionID") or "")
                    if sid_found and sid_found != target_sid:
                        old_sid = target_sid
                        target_sid = sid_found
                        bound_sids.add(target_sid)
                        with _JOBS_LOCK:
                            _JOBS[job_id]["session_id"] = target_sid
                            if old_sid and _SESSION_JOB.get(old_sid) == job_id:
                                _SESSION_JOB.pop(old_sid, None)
                            _SESSION_JOB[target_sid] = job_id
                        if old_sid:
                            _LIVE_BUFFERS.pop(old_sid, None)
                        _LIVE_BUFFERS.setdefault(target_sid, _live_init())
                        meta_kw: dict[str, Any] = {
                            "cwd": run_cwd,
                            "updated_at": time.time(),
                        }
                        if run_model:
                            meta_kw["model"] = run_model
                        if is_new and text:
                            meta_kw["title"] = text.splitlines()[0][:50]
                        self._update_meta(target_sid, **meta_kw)
                        EVENT_BUS.publish("global", "session_status", {"agent": "opencode", "session_id": target_sid, "job_id": job_id, "status": "running"})
                        EVENT_BUS.publish(f"session:opencode:{target_sid}", "status", {"status": "running", "job_id": job_id, "session_id": target_sid})

                    etype = str(ev.get("type") or "")
                    part = ev.get("part") if isinstance(ev.get("part"), dict) else {}
                    if etype == "error":
                        eobj = ev.get("error")
                        if isinstance(eobj, dict):
                            emsg = eobj.get("message")
                            if not emsg and isinstance(eobj.get("data"), dict):
                                emsg = eobj["data"].get("message")
                            if not emsg:
                                etype_err = str(eobj.get("type") or eobj.get("name") or "")
                                estatus = eobj.get("status")
                                emsg = f"{etype_err} ({estatus})" if etype_err and estatus else (etype_err or json.dumps(eobj, ensure_ascii=False)[:300])
                            last_error_msg = str(emsg)
                        else:
                            last_error_msg = str(eobj or "OpenCode 执行错误")
                    elif etype == "step_finish":
                        if str(part.get("reason") or "") == "error" and not last_error_msg:
                            last_error_msg = "OpenCode 步骤执行失败"
                    elif etype in ("text", "message.part.updated") or part.get("type") == "text":
                        pid = str(part.get("id") or part.get("partID") or "")
                        chunk = str(part.get("text") or ev.get("text") or "")
                        delta_val = ev.get("delta") if "delta" in ev else part.get("delta")
                        is_delta = isinstance(delta_val, str) and bool(delta_val)
                        text_val = delta_val if is_delta else chunk
                        if target_sid and text_val:
                            buf = _LIVE_BUFFERS.setdefault(target_sid, _live_init())
                            content, _ = _live_add_part(buf, pid or "__text__", "text", text_val, is_delta=is_delta)
                            EVENT_BUS.publish(f"session:opencode:{target_sid}", "text_delta", {
                                "delta": text_val, "content": content,
                            })
                    elif etype == "reasoning" or part.get("type") == "reasoning":
                        pid = str(part.get("id") or part.get("partID") or "")
                        rchunk = str(part.get("text") or ev.get("text") or "")
                        delta_val = ev.get("delta") if "delta" in ev else part.get("delta")
                        is_delta = isinstance(delta_val, str) and bool(delta_val)
                        rtext_val = delta_val if is_delta else rchunk
                        if target_sid and rtext_val:
                            buf = _LIVE_BUFFERS.setdefault(target_sid, _live_init())
                            _, reasoning = _live_add_part(buf, pid or "__reasoning__", "reasoning", rtext_val, is_delta=is_delta)
                            EVENT_BUS.publish(f"session:opencode:{target_sid}", "reasoning_delta", {
                                "delta": rtext_val, "reasoning": reasoning,
                            })
                    elif etype == "tool_use" or part.get("type") == "tool":
                        if target_sid:
                            tstate = part.get("state") if isinstance(part.get("state"), dict) else {}
                            EVENT_BUS.publish(f"session:opencode:{target_sid}", "tool_event", {
                                "name": str(part.get("tool") or part.get("name") or "tool"),
                                "status": str(tstate.get("status") or "running"),
                                "call_id": str(part.get("id") or part.get("callID") or ""),
                            })

            with _JOBS_LOCK:
                aborted_now = bool((_JOBS.get(job_id) or {}).get("aborted"))
            if aborted_now and proc.poll() is None:
                kill_proc_tree(proc.pid)
            rc = proc.wait()
            err_thread.join(timeout=1.0)
            final_status = "done"
            final_error = None
            with _JOBS_LOCK:
                aborted = bool((_JOBS.get(job_id) or {}).get("aborted"))
                if aborted:
                    _JOBS[job_id]["status"] = "done"
                    final_status = "aborted"
                elif rc != 0 or last_error_msg:
                    _JOBS[job_id]["status"] = "error"
                    final_error = last_error_msg or "\n".join(list(err_lines)[-10:]) or f"opencode 退出码 {rc}"
                    _JOBS[job_id]["error"] = final_error
                    final_status = "error"
                else:
                    _JOBS[job_id]["status"] = "done"
            if target_sid:
                self._update_meta(target_sid, updated_at=time.time())
                _LIVE_BUFFERS.pop(target_sid, None)
                EVENT_BUS.publish(f"session:opencode:{target_sid}", "done" if final_status != "error" else "error", {
                    "status": final_status, "error": final_error, "session_id": target_sid,
                })
        except Exception as exc:
            with _JOBS_LOCK:
                _JOBS[job_id]["status"] = "error"
                _JOBS[job_id]["error"] = f"执行异常：{exc}"
            if target_sid:
                _LIVE_BUFFERS.pop(target_sid, None)
                EVENT_BUS.publish(f"session:opencode:{target_sid}", "error", {
                    "status": "error", "error": f"执行异常：{exc}", "session_id": target_sid,
                })
        finally:
            if timer:
                timer.cancel()
            close_proc_pipes(proc)
            if target_sid:
                _LIVE_BUFFERS.pop(target_sid, None)
            for bs in bound_sids:
                if bs:
                    _LIVE_BUFFERS.pop(bs, None)
            end_status = "idle"
            with _JOBS_LOCK:
                j = _JOBS.get(job_id) or {}
                j["ended_at"] = time.time()
                j["pid"] = None
                if j.get("status") == "error":
                    end_status = "error"
                if target_sid and _SESSION_JOB.get(target_sid) == job_id:
                    _SESSION_JOB.pop(target_sid, None)
                for bs in bound_sids:
                    if bs and _SESSION_JOB.get(bs) == job_id:
                        _SESSION_JOB.pop(bs, None)
            if target_sid:
                EVENT_BUS.publish("global", "session_status", {"agent": "opencode", "session_id": target_sid, "job_id": job_id, "status": end_status})

    def _enqueue(self, sid: str | None, text: str, is_new: bool = False, **kw: Any) -> tuple[int, dict[str, Any]]:
        with _JOBS_LOCK:
            prune_jobs_dict(_JOBS)
            if not is_new and sid and sid in _SESSION_JOB:
                return 409, {"error": "当前会话仍有任务正在运行，请稍候或先点击停止"}
            jid = secrets.token_hex(8)
            _JOBS[jid] = {
                "id": jid, "session_id": None if is_new else sid,
                "status": "running", "error": None, "started_at": time.time(),
                "ended_at": None, "pid": None, "aborted": False,
            }
            if not is_new and sid:
                _SESSION_JOB[sid] = jid
        threading.Thread(target=self._run_turn, args=(sid, text, jid), kwargs={"is_new": is_new, **kw}, daemon=True).start()
        return 200, {"job_id": jid, "session_id": None if is_new else sid}

    def new_conversation(self, body: dict[str, Any]) -> tuple[int, dict[str, Any]]:
        text = str(body.get("text") or "").strip()
        file_path = str(body.get("file") or "").strip()
        if not text and not file_path:
            return 400, {"error": "消息不能为空"}
        try:
            model_arg = validate_model_id(str(body.get("model") or "")) or None
        except ValueError as exc:
            return 400, {"error": str(exc)}
        return self._enqueue(
            None, text, is_new=True,
            cwd=str(body.get("cwd") or "").strip() or None,
            file_path=file_path,
            model=model_arg,
        )

    def send_message(self, sid: str, body: dict[str, Any]) -> tuple[int, dict[str, Any]]:
        text = str(body.get("text") or "").strip()
        file_path = str(body.get("file") or "").strip()
        if not text and not file_path:
            return 400, {"error": "消息不能为空"}
        try:
            model = validate_model_id(str(body.get("model") or "")) or None
        except ValueError as exc:
            return 400, {"error": str(exc)}
        return self._enqueue(sid, text, is_new=False, file_path=file_path, model=model)

    def abort_session(self, sid: str) -> tuple[int, dict[str, Any]]:
        pid = None
        cancel_fn = None
        with _JOBS_LOCK:
            jid = _SESSION_JOB.get(sid)
            if jid and jid in _JOBS:
                _JOBS[jid]["aborted"] = True
                cancel_fn = _JOBS[jid].get("cancel_fn")
                pid = _JOBS[jid].get("pid")
        aborted = bool(jid)
        if callable(cancel_fn):
            try:
                cancel_fn()
            except Exception:
                pass
        elif pid:
            kill_proc_tree(pid)
        else:
            svc = _get_live_service(auto_start=False)
            if svc is not None:
                c, _ = _svc_http_request(
                    svc["url"],
                    svc["password"],
                    "POST",
                    f"/api/session/{urllib.parse.quote(sid, safe='')}/interrupt",
                    {},
                    timeout=5.0,
                )
                if c in (200, 202, 204):
                    aborted = True
        return 200, {"ok": True, "aborted": aborted}

    def abort_job(self, jid: str) -> tuple[int, dict[str, Any]]:
        pid = None
        cancel_fn = None
        with _JOBS_LOCK:
            job = _JOBS.get(jid)
            found = bool(job)
            if job:
                job["aborted"] = True
                cancel_fn = job.get("cancel_fn")
                pid = job.get("pid")
        if callable(cancel_fn):
            try:
                cancel_fn()
            except Exception:
                pass
        elif pid:
            kill_proc_tree(pid)
        return 200, {"ok": True, "aborted": found}

    def rename_session(self, sid: str, body: dict[str, Any]) -> tuple[int, dict[str, Any]]:
        title = str(body.get("title") or "").strip()[:80]
        if not title:
            return 400, {"error": "标题为空"}
        synced = False
        svc = _get_live_service(auto_start=False)
        if svc is not None:
            scode, sres = _svc_http_request(
                svc["url"],
                svc["password"],
                "PATCH",
                f"/api/session/{urllib.parse.quote(sid, safe='')}",
                {"title": title},
                timeout=5.0,
            )
            if scode in (200, 204):
                synced = True
            else:
                _log_opencode(f"rename sync failed sid={sid} code={scode} err={_extract_structured_error(sres)}")
        if synced:
            self._update_meta(sid, title=None, updated_at=time.time())
        else:
            self._update_meta(sid, title=title, updated_at=time.time())
        return 200, {"ok": True, "title": title, "synced": synced}

    def archive_session(self, sid: str, body: dict[str, Any]) -> tuple[int, dict[str, Any]]:
        arch = bool(body.get("archived", True))
        synced = False
        svc = _get_live_service(auto_start=False)
        if svc is not None:
            scode, sres = _svc_http_request(
                svc["url"],
                svc["password"],
                "PATCH",
                f"/api/session/{urllib.parse.quote(sid, safe='')}",
                {"archived": arch},
                timeout=5.0,
            )
            if scode in (200, 204):
                synced = True
            else:
                _log_opencode(f"archive sync failed sid={sid} code={scode} err={_extract_structured_error(sres)}")
        if synced:
            self._update_meta(sid, archived=None, updated_at=time.time())
        else:
            self._update_meta(sid, archived=arch, updated_at=time.time())
        return 200, {"ok": True, "archived": arch, "synced": synced}

    def pin_session(self, sid: str, body: dict[str, Any]) -> tuple[int, dict[str, Any]]:
        pinned = bool(body.get("pinned", True))
        self._update_meta(sid, pinned=pinned)
        return 200, {"ok": True, "pinned": pinned}

    def switch_model(self, sid: str, body: dict[str, Any]) -> tuple[int, dict[str, Any]]:
        try:
            model = validate_model_id(str(body.get("model") or ""))
        except ValueError as exc:
            return 400, {"error": str(exc)}
        if not model:
            return 400, {"error": "模型不能为空"}
        synced = False
        svc = _get_live_service(auto_start=False)
        mref = _split_model_ref(model)
        if svc is not None and mref:
            scode, sres = _svc_http_request(
                svc["url"],
                svc["password"],
                "POST",
                f"/api/session/{urllib.parse.quote(sid, safe='')}/model",
                {"model": mref},
                timeout=5.0,
            )
            if scode in (200, 204):
                synced = True
            else:
                _log_opencode(f"switch_model sync failed sid={sid} model={model} code={scode} err={_extract_structured_error(sres)}")
        self._update_meta(sid, model=model, updated_at=time.time())
        return 200, {"ok": True, "model": model, "synced": synced}

    @staticmethod
    def _build_models_payload(grouped: dict[str, list[dict[str, str]]]) -> dict[str, Any]:
        merged: dict[str, list[dict[str, str]]] = {}
        seen_ids: set[str] = set()
        for p, ms in grouped.items():
            for m in ms:
                mid = str(m.get("model") or m.get("id") or "")
                if mid and mid not in seen_ids:
                    seen_ids.add(mid)
                    merged.setdefault(p, []).append(m)
        for p, ms in _read_opencode_config_models().items():
            for m in ms:
                mid = str(m.get("model") or m.get("id") or "")
                if mid and mid not in seen_ids:
                    seen_ids.add(mid)
                    merged.setdefault(p, []).append(m)
        if not merged:
            merged = {
                "opencode": [
                    {"id": "opencode/deepseek-v4.1-flash-free", "key": "opencode/deepseek-v4.1-flash-free", "model": "opencode/deepseek-v4.1-flash-free", "label": "deepseek-v4.1-flash-free"},
                    {"id": "opencode/mimo-v2.6-flash-free", "key": "opencode/mimo-v2.6-flash-free", "model": "opencode/mimo-v2.6-flash-free", "label": "mimo-v2.6-flash-free"},
                ]
            }
        groups = [{"provider": p, "name": p.title(), "models": ms} for p, ms in merged.items() if ms]
        default_m = _cfg("OPENCODE_DEFAULT_MODEL", "").strip() or (groups[0]["models"][0]["id"] if groups and groups[0]["models"] else "")
        return {"groups": groups, "default": default_m, "efforts": [], "effort_levels": [], "current_effort": ""}

    def _refresh_models_worker(self) -> None:
        global _MODELS_REFRESHING
        try:
            grouped: dict[str, list[dict[str, str]]] = {}
            cmd = _opencode_cmd()
            if Path(cmd[0]).is_file() or shutil.which(cmd[0]):
                try:
                    r = subprocess.run(
                        list(cmd) + ["models"],
                        stdin=subprocess.DEVNULL,
                        capture_output=True,
                        text=True,
                        encoding="utf-8",
                        errors="replace",
                        timeout=12.0,
                        creationflags=0x08000000 if os.name == "nt" else 0,
                    )
                    if r.returncode == 0:
                        for ln in (r.stdout or "").splitlines():
                            mid = ln.strip()
                            if not mid or "/" not in mid:
                                continue
                            prov, name = mid.split("/", 1)
                            grouped.setdefault(prov, []).append({"id": mid, "key": mid, "model": mid, "label": name})
                except Exception:
                    pass
            with _MODELS_LOCK:
                if grouped or _MODELS_CACHE.get("val") is None:
                    _MODELS_CACHE["val"] = self._build_models_payload(grouped)
                _MODELS_CACHE["t"] = time.time()
        finally:
            with _MODELS_LOCK:
                _MODELS_REFRESHING = False

    def _start_models_refresh(self) -> None:
        global _MODELS_REFRESHING
        with _MODELS_LOCK:
            if _MODELS_REFRESHING:
                return
            _MODELS_REFRESHING = True
        threading.Thread(
            target=self._refresh_models_worker,
            daemon=True,
            name="opencode-models-refresh",
        ).start()

    def list_models(self) -> tuple[int, dict[str, Any]]:
        now = time.time()
        with _MODELS_LOCK:
            cached = _MODELS_CACHE.get("val")
            cached_t = float(_MODELS_CACHE.get("t") or 0.0)
        if cached is not None:
            if now - cached_t >= _MODELS_TTL:
                self._start_models_refresh()
            return 200, cached
        self._start_models_refresh()
        return 200, self._build_models_payload({})

    def list_workspaces(self) -> tuple[int, dict[str, Any]]:
        dirs: list[dict[str, str]] = []
        seen: set[str] = set()

        def _add(p: str) -> None:
            p = (p or "").strip()
            if p and os.path.isdir(p):
                k = os.path.normcase(os.path.abspath(p))
                if k not in seen:
                    seen.add(k)
                    dirs.append({"path": p, "label": Path(p).name or p})

        _add(_default_cwd())
        dbp = _db_path()
        if dbp.is_file():
            try:
                with closing(sqlite3.connect(sqlite_ro_uri(dbp), uri=True, timeout=4.0)) as conn:
                    for (wt,) in conn.execute("SELECT DISTINCT worktree FROM project WHERE worktree != '' LIMIT 30").fetchall():
                        _add(str(wt or ""))
                    for (d,) in conn.execute("SELECT DISTINCT directory FROM session_v2 WHERE directory != '' ORDER BY time_updated DESC LIMIT 30").fetchall():
                        _add(str(d or ""))
            except Exception:
                pass
        for p in parse_extra_roots(_cfg("EXTRA_ALLOWED_ROOTS", "")):
            _add(str(p))
        _add(str(Path.home()))
        return 200, {"workspaces": dirs[:30], "default": _default_cwd()}

    def session_fingerprint(self, sid: str) -> Any:
        try:
            return (sqlite_sig(_db_path()), stat_sig(META_FILE))
        except Exception:
            return None

    def sessions_fingerprint(self) -> Any:
        try:
            return (sqlite_sig(_db_path()), stat_sig(META_FILE))
        except Exception:
            return None
