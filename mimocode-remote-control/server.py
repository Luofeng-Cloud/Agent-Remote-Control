#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Xiaomi MiMo Desktop 远程控制网站 —— 对接桌面端本地 API (desktop-api.json) + 只读离线 SQLite 兜底。

设计要点：
- 默认只绑定 127.0.0.1:9221，由 tailscale serve --set-path /mimo 反向代理对外。
- 在线模式（Xiaomi MiMo 桌面端运行中）：实时读取 AppData\\Roaming\\Xiaomi MiMo\\desktop-api.json
  的动态端口与 Bearer Token，通过 /v1/sessions、/v1/sessions/:id/messages、/v1/sessions/:id/turns、
  /v2/models、/v2/projects、/v2/tasks 等官方本地接口同步历史对话、切换模型与续写/新建对话。
- 离线兜底（桌面端未运行）：以只读模式打开 ~/.local/share/mimocode/mimocode.db 展示全部历史会话。
- 支持工作区切换、模型切换、图片/文件上传以及站内 Office/PDF/媒体文件预览。
"""
import base64
import gzip
import hashlib
import hmac
import http.client
import http.cookies
import http.server
import json
import mimetypes
import os
import re
import secrets
import socket
import socketserver
import sqlite3
import subprocess
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
import uuid
from datetime import datetime
from pathlib import Path

APP_DIR = Path(__file__).resolve().parent
STATIC_DIR = APP_DIR / "static"
SHARED_STATIC_DIR = APP_DIR.parent / "shared" / "static"
LOG_FILE = APP_DIR / "server.log"
PID_FILE = APP_DIR / "server.pid"
META_FILE = APP_DIR / "sessions_meta.json"
UPLOADS_DIR = APP_DIR / "uploads"
UPLOADS_DIR.mkdir(parents=True, exist_ok=True)

_ENV_LOCK = threading.Lock()
_ENV_CACHE: dict = {"mtime_ns": None, "size": None, "data": {}}
_LOG_LOCK = threading.Lock()
_LOGIN_LOCK = threading.Lock()
_LOGIN_FAILS: dict[str, list[float]] = {}
_LAST_UPLOAD_PRUNE = 0.0
_UPLOAD_PRUNE_LOCK = threading.Lock()

_HARDCODED_FALLBACK_SECRET = "mimocode-web-remote-secret-key-2026"
_PROXY_FREE_OPENER = urllib.request.build_opener(urllib.request.ProxyHandler({}))


def _decode_env_bytes(raw_bytes: bytes) -> str:
    try:
        return raw_bytes.decode("utf-8-sig")
    except UnicodeDecodeError:
        try:
            return raw_bytes.decode("utf-8")
        except UnicodeDecodeError:
            return raw_bytes.decode("gbk", errors="replace")


def _parse_env_text(content: str) -> dict[str, str]:
    parsed: dict[str, str] = {}
    for line in content.splitlines():
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        k, v = line.split("=", 1)
        k = k.strip()
        v = v.strip().strip("'\"")
        if k:
            parsed[k] = v
    return parsed


def get_env_map() -> dict[str, str]:
    """线程安全地读取并按 mtime 缓存同目录 .env 文件。"""
    env_file = APP_DIR / ".env"
    with _ENV_LOCK:
        if not env_file.is_file():
            _ENV_CACHE["mtime_ns"] = None
            _ENV_CACHE["size"] = None
            _ENV_CACHE["data"] = {}
            return {}
        try:
            st = env_file.stat()
            if _ENV_CACHE["mtime_ns"] == st.st_mtime_ns and _ENV_CACHE["size"] == st.st_size:
                return dict(_ENV_CACHE["data"])
            content = _decode_env_bytes(env_file.read_bytes())
            data = _parse_env_text(content)
            _ENV_CACHE["mtime_ns"] = st.st_mtime_ns
            _ENV_CACHE["size"] = st.st_size
            _ENV_CACHE["data"] = data
            return dict(data)
        except Exception:
            return dict(_ENV_CACHE["data"])


def load_env_file(override: bool = False) -> None:
    """加载同目录 .env 环境变量（兼容 UTF-8 BOM/无 BOM 与 GBK）。"""
    for k, v in get_env_map().items():
        if override or k not in os.environ:
            os.environ[k] = v


def _ensure_env_secret(secret_key: str = "MIMOCODE_WEB_SECRET") -> str:
    """若 .env 中密钥缺失或仍为硬编码默认值，则自动生成 32 字节安全随机密钥并持久化。"""
    env_file = APP_DIR / ".env"
    with _ENV_LOCK:
        content = ""
        enc = "utf-8"
        if env_file.is_file():
            raw = env_file.read_bytes()
            try:
                content = raw.decode("utf-8-sig")
                enc = "utf-8-sig" if raw.startswith(b"\xef\xbb\xbf") else "utf-8"
            except UnicodeDecodeError:
                content = raw.decode("gbk", errors="replace")
                enc = "gbk"
        parsed = _parse_env_text(content)
        cur = (parsed.get(secret_key) or "").strip()
        if cur and cur != _HARDCODED_FALLBACK_SECRET:
            return cur

        new_secret = secrets.token_urlsafe(32)
        lines = content.splitlines()
        replaced = False
        out_lines = []
        for line in lines:
            stripped = line.strip()
            if stripped and not stripped.startswith("#") and "=" in stripped:
                k, _ = stripped.split("=", 1)
                if k.strip() == secret_key:
                    out_lines.append(f"{secret_key}={new_secret}")
                    replaced = True
                    continue
            out_lines.append(line)
        if not replaced:
            if out_lines and out_lines[-1].strip():
                out_lines.append("")
            out_lines.append(f"{secret_key}={new_secret}")
        new_text = "\n".join(out_lines) + "\n"
        try:
            tmp = env_file.with_suffix(".env.tmp")
            tmp.write_bytes(new_text.encode(enc, errors="replace"))
            tmp.replace(env_file)
            st = env_file.stat()
            parsed[secret_key] = new_secret
            _ENV_CACHE["mtime_ns"] = st.st_mtime_ns
            _ENV_CACHE["size"] = st.st_size
            _ENV_CACHE["data"] = parsed
        except Exception as exc:
            log(f"persist {secret_key} failed: {exc}")
        return new_secret


load_env_file()


def _resolve_desktop_data_dir() -> Path:
    custom = (os.environ.get("MIMO_DESKTOP_DATA_DIR") or "").strip()
    if custom:
        return Path(custom).expanduser().resolve()
    appdata = os.environ.get("APPDATA") or str(Path.home() / "AppData" / "Roaming")
    return (Path(appdata) / "Xiaomi MiMo").resolve()


def _resolve_desktop_exe() -> Path | None:
    custom = (os.environ.get("MIMO_DESKTOP_EXE") or "").strip()
    if custom and Path(custom).is_file():
        return Path(custom)
    candidates = [
        Path.home() / "AppData" / "Local" / "Programs" / "Xiaomi MiMo" / "Xiaomi MiMo.exe",
    ]
    for c in candidates:
        if c.is_file():
            return c
    return None


DESKTOP_DATA_DIR = _resolve_desktop_data_dir()
DESKTOP_API_JSON = DESKTOP_DATA_DIR / "desktop-api.json"
DESKTOP_SETTINGS_JSON = DESKTOP_DATA_DIR / "server-settings.json"
DESKTOP_EXE = _resolve_desktop_exe()
DESKTOP_PRINCIPAL = (os.environ.get("MIMO_DESKTOP_PRINCIPAL") or "mimocode-web-remote").strip() or "mimocode-web-remote"

MIMOCODE_DB = Path(
    (os.environ.get("MIMOCODE_DB_PATH") or "").strip()
    or str(Path.home() / ".local" / "share" / "mimocode" / "mimocode.db")
).expanduser()

PORT = int(os.environ.get("PORT", "9221") or "9221")
BIND = os.environ.get("BIND", "127.0.0.1") or "127.0.0.1"
BASE_PREFIX = "/mimo"
JOB_TIMEOUT = int(os.environ.get("JOB_TIMEOUT", "900") or "900")
MAX_JOBS = 3
COOKIE_NAME = "mimocode_web_session"
COOKIE_TTL = 365 * 24 * 3600

MAX_UPLOAD_BYTES = 25 * 1024 * 1024
MAX_JSON_BODY_BYTES = 38_000_000
UPLOAD_RETENTION_DAYS = 7

DEFAULT_CWD = os.environ.get("DEFAULT_CWD") or str(Path.home())
if not Path(DEFAULT_CWD).is_dir():
    DEFAULT_CWD = str(Path.home())

MEDIA_EXT = {
    ".png", ".jpg", ".jpeg", ".gif", ".webp", ".bmp", ".svg", ".ico", ".avif", ".heic", ".heif",
    ".mp4", ".webm", ".mov", ".m4v", ".mkv", ".avi",
    ".mp3", ".wav", ".m4a", ".flac", ".ogg", ".opus", ".aac",
    ".pdf", ".doc", ".docx", ".xls", ".xlsx", ".ppt", ".pptx", ".rtf", ".odt", ".ods", ".odp",
    ".txt", ".md", ".markdown", ".csv", ".tsv", ".log", ".json", ".jsonl",
    ".yaml", ".yml", ".toml", ".ini", ".conf", ".cfg", ".xml", ".html", ".htm",
    ".css", ".scss", ".less", ".js", ".mjs", ".cjs", ".jsx", ".ts", ".tsx", ".vue", ".svelte",
    ".py", ".pyw", ".java", ".c", ".cpp", ".cc", ".h", ".hpp", ".cs", ".go", ".rs", ".rb", ".php",
    ".sh", ".bash", ".zsh", ".bat", ".cmd", ".ps1", ".sql", ".r", ".kt", ".swift", ".dart", ".lua",
    ".ipynb", ".diff", ".patch",
    ".zip", ".rar", ".7z", ".tar", ".gz", ".tgz",
}
FORCE_DOWNLOAD_EXT = {".html", ".htm", ".svg", ".xml", ".xhtml"}
SENSITIVE_NAME = {
    "desktop-api.json", "agent-gateway.json", "auth.json", "mimo.config.json",
    ".env", ".claude.json", "credentials", "id_rsa", "id_ed25519", "sessions_meta.json",
    "state.db", "mimocode.db", "server.log", "watchdog.log", "server.pid", "watchdog.pid",
}

_SESSION_ALLOWED_FILES: dict[str, float] = {}
_SESSION_FILES_LOCK = threading.Lock()


def _normalize_local_path(raw_path: str, base_cwd: str = "") -> str:
    s = (raw_path or "").strip().strip('"').strip("'")
    if not s:
        return ""
    if s.lower().startswith("media:"):
        s = s[6:].strip()
    if s.lower().startswith("file:///"):
        s = urllib.parse.unquote(s[8:])
    elif s.lower().startswith("file://"):
        s = urllib.parse.unquote(s[7:])
    msys = re.fullmatch(r"/([A-Za-z])/(.*)", s.replace("\\", "/"))
    if msys:
        s = msys.group(1).upper() + ":/" + msys.group(2)
    if base_cwd and not Path(s).is_absolute() and not re.match(r"^[A-Za-z]:[\\/]", s):
        try:
            s = str((Path(base_cwd) / s).resolve())
        except Exception:
            pass
    return s


def _is_system_blocked_path(fp: Path) -> bool:
    parts = [p.lower() for p in fp.parts]
    if os.name == "nt":
        if len(parts) >= 2 and parts[1] in {"windows", "program files", "program files (x86)", "programdata", "$recycle.bin", "system volume information"}:
            return True
    else:
        if len(parts) >= 2 and parts[1] in {"etc", "proc", "sys", "dev", "boot"}:
            return True
    return False


def _user_common_dirs() -> list[str]:
    home = Path.home()
    out = []
    for base in (home, home / "OneDrive"):
        for sub in ("Desktop", "Documents", "Downloads", "Pictures", "Videos", "Music"):
            p = base / sub
            if p.is_dir():
                out.append(str(p))
    for extra in (DEFAULT_CWD, str(Path.home() / "Projects")):
        if Path(extra).is_dir():
            out.append(extra)
    return out


def _register_session_file(raw_path: str, base_cwd: str = "") -> str | None:
    norm = _normalize_local_path(raw_path, base_cwd=base_cwd)
    if not norm:
        return None
    try:
        fp = Path(norm).resolve()
    except Exception:
        return None
    if _is_sensitive_path(fp):
        return None
    if fp.suffix.lower() not in MEDIA_EXT:
        return None
    key = os.path.normcase(str(fp))
    with _SESSION_FILES_LOCK:
        if len(_SESSION_ALLOWED_FILES) > 4000:
            for old_k in list(_SESSION_ALLOWED_FILES.keys())[:2000]:
                _SESSION_ALLOWED_FILES.pop(old_k, None)
        _SESSION_ALLOWED_FILES[key] = time.time()
    return str(fp)


_DELIVER_TOOL_NAMES = {
    "present_files", "present", "send_file", "write_file", "write", "edit_file",
    "edit", "multi_edit", "create_file", "save_file", "notebook_edit", "patch", "apply_patch",
}
_READ_TOOL_NAMES = {"read_file", "read", "view_file", "open_file"}


def _extract_files_from_tool_args(tool_name: str, raw_args, base_cwd: str = "", attach_only_deliver: bool = True) -> list[str]:
    tlow = (tool_name or "").strip().lower()
    is_deliver = tlow in _DELIVER_TOOL_NAMES
    is_read = tlow in _READ_TOOL_NAMES
    if not is_deliver and not is_read:
        return []
    args_obj = raw_args
    if isinstance(raw_args, str):
        try:
            args_obj = json.loads(raw_args)
        except Exception:
            args_obj = None
    cands: list[str] = []
    if isinstance(args_obj, dict):
        eff_cwd = _s(args_obj.get("cwd") or args_obj.get("workdir")) or base_cwd
        for k in ("files", "paths"):
            v = args_obj.get(k)
            if isinstance(v, list):
                for item in v:
                    if isinstance(item, str):
                        cands.append(item)
                    elif isinstance(item, dict) and isinstance(item.get("path"), str):
                        cands.append(item["path"])
        for k in ("file_path", "path", "target_file", "output_path", "save_path", "destination", "notebook_path"):
            v = args_obj.get(k)
            if isinstance(v, str) and v.strip():
                cands.append(v)
        patch_txt = args_obj.get("patch") or args_obj.get("input")
        if isinstance(patch_txt, str):
            for pm in re.findall(r"^\*\*\*\s+(?:Update|Add)\s+File:\s*(.+)$", patch_txt, flags=re.M):
                cands.append(pm.strip())
    elif isinstance(raw_args, str) and tlow == "apply_patch":
        eff_cwd = base_cwd
        for pm in re.findall(r"^\*\*\*\s+(?:Update|Add)\s+File:\s*(.+)$", raw_args, flags=re.M):
            cands.append(pm.strip())
    else:
        eff_cwd = base_cwd

    out: list[str] = []
    for c in cands:
        reg = _register_session_file(c, base_cwd=eff_cwd)
        if reg and (is_deliver or not attach_only_deliver) and reg not in out:
            out.append(reg)
    return out


_TEXT_PATH_RE = re.compile(
    r"(?:MEDIA:|@file:`?|file:///|[A-Za-z]:[\\/]|/[A-Za-z]/)[^\r\n`\"'<>|*?]+?\.[A-Za-z0-9]{1,10}",
    re.IGNORECASE,
)


def _register_files_in_text(text: str, base_cwd: str = "") -> None:
    if not text:
        return
    cleaned = re.sub(r"```[\s\S]*?```", "", text)
    for m in _TEXT_PATH_RE.finditer(cleaned):
        raw = m.group(0)
        if raw.lower().startswith("@file:"):
            raw = raw[6:].lstrip("`")
        _register_session_file(raw, base_cwd=base_cwd)

OFFICIAL_MODELS_FALLBACK = [
    ("mimo-v2.6-pro", "MiMo V2.6 Pro"),
    ("mimo-v2.6-flash", "MiMo V2.6 Flash"),
    ("deepseek-v4-pro", "DeepSeek V4 Pro"),
    ("deepseek-v4.1-flash", "DeepSeek V4.1 Flash"),
    ("glm-5.4", "GLM 5.4"),
    ("glm-5.3", "GLM 5.3"),
    ("glm-5.3-flash", "GLM 5.3 Flash"),
    ("kimi-k3.1-pro", "Kimi K3.1 Pro"),
    ("kimi-k3", "Kimi K3"),
    ("qwen4-max", "Qwen4 Max"),
    ("qwen3.8-max", "Qwen3.8 Max"),
    ("qwen3.8-flash", "Qwen3.8 Flash"),
]

JOBS: dict[str, dict] = {}
JOBS_LOCK = threading.Lock()
SESSION_QUEUE: dict[str, list[str]] = {}
SESSION_JOB: dict[str, str] = {}
META_LOCK = threading.Lock()


class _PayloadTooLarge(Exception):
    pass


def _s(v) -> str:
    return v if isinstance(v, str) else ""


def log(msg: str) -> None:
    line = f"[{time.strftime('%Y-%m-%d %H:%M:%S')}] {msg}"
    with _LOG_LOCK:
        try:
            if LOG_FILE.exists() and LOG_FILE.stat().st_size > 5 * 1024 * 1024:
                LOG_FILE.replace(LOG_FILE.with_suffix(LOG_FILE.suffix + ".1"))
            with open(LOG_FILE, "a", encoding="utf-8") as fh:
                fh.write(line + "\n")
        except OSError:
            pass


def _prune_old_uploads() -> None:
    global _LAST_UPLOAD_PRUNE
    now = time.time()
    with _UPLOAD_PRUNE_LOCK:
        if now - _LAST_UPLOAD_PRUNE < 3600:
            return
        _LAST_UPLOAD_PRUNE = now
    cutoff = now - UPLOAD_RETENTION_DAYS * 86400
    try:
        for fp in UPLOADS_DIR.iterdir():
            if not fp.is_file() or fp.name == ".gitkeep":
                continue
            try:
                if fp.stat().st_mtime < cutoff:
                    fp.unlink(missing_ok=True)
            except OSError:
                pass
    except OSError:
        pass


# ---------------------------------------------------------------- 会话元数据 (重命名/归档/模型)

def _load_meta() -> dict:
    with META_LOCK:
        try:
            if META_FILE.is_file():
                data = json.loads(META_FILE.read_text(encoding="utf-8"))
                if isinstance(data, dict):
                    return data
        except Exception:
            pass
        return {}


def _update_session_meta(sid: str, **updates) -> None:
    if not sid:
        return
    with META_LOCK:
        try:
            data = {}
            if META_FILE.is_file():
                raw = json.loads(META_FILE.read_text(encoding="utf-8"))
                if isinstance(raw, dict):
                    data = raw
            entry = data.setdefault(sid, {})
            for k, v in updates.items():
                if v is None:
                    entry.pop(k, None)
                else:
                    entry[k] = v
            tmp = META_FILE.with_suffix(".tmp")
            tmp.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
            tmp.replace(META_FILE)
        except Exception as exc:
            log(f"update meta failed: {exc}")


# ---------------------------------------------------------------- 鉴权

def _persist_env_kv(key: str, value: str) -> None:
    env_file = APP_DIR / ".env"
    with _ENV_LOCK:
        content = ""
        enc = "utf-8"
        if env_file.is_file():
            raw = env_file.read_bytes()
            try:
                content = raw.decode("utf-8-sig")
                enc = "utf-8-sig" if raw.startswith(b"\xef\xbb\xbf") else "utf-8"
            except UnicodeDecodeError:
                content = raw.decode("gbk", errors="replace")
                enc = "gbk"
        lines = content.splitlines()
        replaced = False
        out_lines = []
        for line in lines:
            stripped = line.strip()
            if stripped and not stripped.startswith("#") and "=" in stripped:
                k, _ = stripped.split("=", 1)
                if k.strip() == key:
                    out_lines.append(f"{key}={value}")
                    replaced = True
                    continue
            out_lines.append(line)
        if not replaced:
            if out_lines and out_lines[-1].strip():
                out_lines.append("")
            out_lines.append(f"{key}={value}")
        tmp = env_file.with_suffix(".env.tmp")
        tmp.write_bytes(("\n".join(out_lines) + "\n").encode(enc, errors="replace"))
        tmp.replace(env_file)
        if "_ENV_CACHE" in globals():
            _ENV_CACHE["mtime_ns"] = None
            _ENV_CACHE["size"] = None


def _ensure_env_password(user_key: str, pass_key: str, default_user: str) -> str:
    env = get_env_map()
    cur = (env.get(pass_key) or os.environ.get(pass_key) or "").strip()
    if cur and cur != "changeme":
        return cur
    gen = secrets.token_urlsafe(9)
    try:
        if not (env.get(user_key) or "").strip():
            _persist_env_kv(user_key, default_user)
        _persist_env_kv(pass_key, gen)
        log(f"initialized random initial password in .env for {default_user}")
    except Exception:
        pass
    return gen


def load_auth_cfg() -> dict:
    env = get_env_map()
    username = (env.get("MIMOCODE_WEB_USER") or os.environ.get("MIMOCODE_WEB_USER") or "mimo").strip() or "mimo"
    password = env.get("MIMOCODE_WEB_PASSWORD")
    if password is None:
        password = os.environ.get("MIMOCODE_WEB_PASSWORD")
    if not password or password == "changeme":
        password = _ensure_env_password("MIMOCODE_WEB_USER", "MIMOCODE_WEB_PASSWORD", "mimo")
    secret = (env.get("MIMOCODE_WEB_SECRET") or os.environ.get("MIMOCODE_WEB_SECRET") or "").strip()
    if not secret or secret == _HARDCODED_FALLBACK_SECRET:
        secret = _ensure_env_secret("MIMOCODE_WEB_SECRET")
    return {
        "username": username,
        "password": password,
        "secret": secret,
    }


def verify_password(cfg: dict, username: str, password: str) -> bool:
    return hmac.compare_digest(username, cfg["username"]) and hmac.compare_digest(password, cfg["password"])


def make_cookie(cfg: dict, username: str) -> str:
    exp = int(time.time()) + COOKIE_TTL
    payload = f"{exp}.{username}"
    sig = hmac.new(cfg["secret"].encode("utf-8"), payload.encode("utf-8"), hashlib.sha256).hexdigest()
    return f"{payload}.{sig}"


def check_cookie(cfg: dict, value: str) -> bool:
    try:
        exp_s, username, sig = value.split(".", 2)
        payload = f"{exp_s}.{username}"
        want = hmac.new(cfg["secret"].encode("utf-8"), payload.encode("utf-8"), hashlib.sha256).hexdigest()
        if not hmac.compare_digest(sig, want):
            return False
        return int(exp_s) > time.time() and hmac.compare_digest(username, cfg["username"])
    except Exception:
        return False


def normalize_path(path: str) -> str:
    if path == BASE_PREFIX or path == BASE_PREFIX + "/":
        return "/"
    if path.startswith(BASE_PREFIX + "/"):
        path = path[len(BASE_PREFIX):]
    return path


# ---------------------------------------------------------------- Desktop API 客户端

def _read_desktop_api_creds() -> dict | None:
    try:
        if not DESKTOP_API_JSON.is_file():
            return None
        cfg = json.loads(DESKTOP_API_JSON.read_text(encoding="utf-8"))
        port = int(cfg.get("port") or 0)
        token = str(cfg.get("token") or "").strip()
        if port > 0 and token:
            return {"port": port, "token": token, "pid": cfg.get("pid")}
    except Exception:
        pass
    return None


def _desktop_request(method: str, path: str, body: dict | None = None, v2: bool = False,
                     timeout: float = 8.0, raw_bytes: bool = False):
    """向 Xiaomi MiMo 桌面端本地 API 发送鉴权请求（绕过系统代理）。"""
    creds = _read_desktop_api_creds()
    if not creds:
        return 0, {"code": "desktop-offline", "message": "未检测到 desktop-api.json，桌面端可能未运行"}
    url = f"http://127.0.0.1:{creds['port']}{path}"
    data = json.dumps(body, ensure_ascii=False).encode("utf-8") if body is not None else None
    req = urllib.request.Request(url, data=data, method=method)
    req.add_header("Host", f"127.0.0.1:{creds['port']}")
    req.add_header("Authorization", f"Bearer {creds['token']}")
    if body is not None:
        req.add_header("Content-Type", "application/json")
    if v2:
        req.add_header("x-mimo-host-principal", DESKTOP_PRINCIPAL)
    try:
        with _PROXY_FREE_OPENER.open(req, timeout=timeout) as resp:
            payload = resp.read()
            if raw_bytes:
                return resp.status, (payload, dict(resp.headers))
            try:
                return resp.status, json.loads(payload.decode("utf-8"))
            except Exception:
                return resp.status, {"raw": payload.decode("utf-8", "replace")}
    except urllib.error.HTTPError as exc:
        err_raw = exc.read().decode("utf-8", "replace")
        try:
            err_obj = json.loads(err_raw)
        except Exception:
            err_obj = {"code": f"http-{exc.code}", "message": err_raw}
        return exc.code, err_obj
    except Exception as exc:
        return 0, {"code": "connect-error", "message": str(exc)}


def get_desktop_status() -> dict:
    creds = _read_desktop_api_creds()
    if not creds:
        return {"connected": False, "engine": "offline", "app": "", "port": None}
    code, res = _desktop_request("GET", "/v1/health", timeout=2.5)
    if code == 200 and isinstance(res, dict) and res.get("ok"):
        return {
            "connected": True,
            "engine": res.get("engine") or "ready",
            "app": res.get("app") or "",
            "port": creds["port"],
        }
    return {
        "connected": False,
        "engine": "unreachable",
        "app": "",
        "port": creds["port"],
        "detail": _s(res.get("message") if isinstance(res, dict) else ""),
    }


def _read_desktop_settings() -> dict:
    try:
        if DESKTOP_SETTINGS_JSON.is_file():
            return json.loads(DESKTOP_SETTINGS_JSON.read_text(encoding="utf-8"))
    except Exception:
        pass
    return {}


# ---------------------------------------------------------------- 消息与会话解析

def _parse_ts(val) -> float:
    if isinstance(val, (int, float)):
        return float(val) / 1000.0 if val > 1e12 else float(val)
    if not isinstance(val, str) or not val:
        return 0.0
    try:
        return datetime.fromisoformat(val.replace("Z", "+00:00")).timestamp()
    except Exception:
        return 0.0


def sanitize_session_title(raw_text: str) -> str:
    if not raw_text:
        return ""
    s = re.sub(r"<system-reminder>.*?</system-reminder>", "", raw_text, flags=re.S)
    s = re.sub(r"<ide_[^>]*>.*?</ide_[^>]*>", "", s, flags=re.S).strip()
    m_file = re.search(r"@file:(?:`([^`\r\n]+)`|([^\s\r\n]+))|请阅读并处理附加文件:\s*([^\r\n]+)", s)
    if m_file:
        raw_path = m_file.group(1) or m_file.group(2) or m_file.group(3) or ""
        fname = Path(raw_path).name or "附件文件"
        rest = re.sub(r"@file:(?:`[^`\r\n]+`|[^\s\r\n]+)|请阅读并处理附加文件:\s*[^\r\n]+", "", s).strip()
        return (f"[文件] {fname}: {rest}" if rest else f"[文件] {fname}")[:45].replace("\n", " ")
    if re.search(r"\[Image attached|@image:|请查看附加图片", s, re.I):
        rest = re.sub(r"\[Image attached[^\]]*\]|@image:[^\s\]\r\n]+|请查看附加图片文件:\s*[^\r\n]+", "", s).strip()
        return (f"[图片] {rest}" if rest else "[图片] 图像分析")[:45].replace("\n", " ")
    return s.splitlines()[0][:45] if s else ""


def _extract_error_text(err_obj) -> str:
    if not isinstance(err_obj, dict):
        return _s(err_obj)
    data = err_obj.get("data")
    if isinstance(data, dict):
        msg = _s(data.get("message"))
        if not msg and isinstance(data.get("responseBody"), str):
            try:
                rb = json.loads(data["responseBody"])
                msg = _s((rb.get("error") or {}).get("message"))
            except Exception:
                pass
        code = _s(data.get("code")) or _s(err_obj.get("hostCode"))
        status = data.get("statusCode")
        if msg:
            return f"{msg}" + (f" (HTTP {status})" if status else "")
        if code:
            return code
    return _s(err_obj.get("message")) or _s(err_obj.get("name")) or json.dumps(err_obj, ensure_ascii=False)


def _opencode_messages_to_ui(raw_messages: list[dict], active_job: bool = False, session_cwd: str = "") -> tuple[list[dict], str, str]:
    """将 OpenCode ({info, parts}) 格式列表转换为 WebUI 消息列表。
    返回: (ui_messages, detected_model, first_user_text)
    """
    ui_msgs = []
    idx = 0
    detected_model = ""
    first_user_text = ""

    raw_list = [x for x in (raw_messages or []) if isinstance(x, dict)]
    last_idx = len(raw_list) - 1

    for pos, item in enumerate(raw_list):
        info = item.get("info") if isinstance(item.get("info"), dict) else {}
        parts = item.get("parts") if isinstance(item.get("parts"), list) else []
        role = _s(info.get("role")) or "assistant"
        msg_uid = _s(info.get("id"))
        path_obj = info.get("path") if isinstance(info.get("path"), dict) else {}
        msg_cwd = _s(path_obj.get("cwd")) or session_cwd
        time_obj = info.get("time") if isinstance(info.get("time"), dict) else {}
        ts = _parse_ts(time_obj.get("completed") or time_obj.get("created") or info.get("time_created"))

        model_id = _s(info.get("modelID"))
        provider_id = _s(info.get("providerID"))
        if not model_id and isinstance(info.get("model"), dict):
            model_id = _s(info["model"].get("modelID"))
            if not provider_id:
                provider_id = _s(info["model"].get("providerID"))
        if role == "assistant" and model_id:
            detected_model = f"{provider_id}/{model_id}" if (provider_id == "xiaomi" and "/" not in model_id) else model_id

        texts = []
        thinkings = []
        tool_calls = []
        tool_outputs = []
        file_refs = []
        msg_files: list[str] = []

        def _add_msg_file(fp_str: str | None) -> None:
            if fp_str and fp_str not in msg_files:
                msg_files.append(fp_str)

        for p in parts:
            if not isinstance(p, dict):
                continue
            if p.get("synthetic") or p.get("ignored"):
                continue
            ptype = _s(p.get("type"))
            if ptype == "text":
                t = _s(p.get("text"))
                if not t:
                    continue
                if t.lstrip().startswith("<system-reminder>") and t.rstrip().endswith("</system-reminder>"):
                    continue
                texts.append(t)
                _register_files_in_text(t, base_cwd=msg_cwd)
            elif ptype == "reasoning":
                th = _s(p.get("text"))
                if th:
                    thinkings.append(th)
            elif ptype == "tool":
                tname = _s(p.get("tool")) or "tool"
                call_id = _s(p.get("callID")) or _s(p.get("id"))
                state = p.get("state") if isinstance(p.get("state"), dict) else {}
                inp = state.get("input")
                for fp_str in _extract_files_from_tool_args(tname, inp, base_cwd=msg_cwd):
                    _add_msg_file(fp_str)
                try:
                    arg_str = json.dumps(inp, ensure_ascii=False) if inp is not None else "{}"
                except Exception:
                    arg_str = str(inp)
                tool_calls.append({
                    "id": call_id,
                    "name": tname,
                    "arguments": arg_str[:600],
                })
                out = state.get("output")
                err = state.get("error")
                status = _s(state.get("status"))
                out_str = out if isinstance(out, str) else (json.dumps(out, ensure_ascii=False) if out is not None else "")
                err_str = err if isinstance(err, str) else (json.dumps(err, ensure_ascii=False) if err is not None else "")
                if err_str or out_str:
                    tool_outputs.append({
                        "call_id": call_id,
                        "name": tname,
                        "is_error": bool(err_str or status == "error"),
                        "content": err_str or out_str,
                    })
            elif ptype == "file":
                url = _s(p.get("url"))
                fname = _s(p.get("filename")) or (Path(url).name if url else "") or "附件"
                if url:
                    reg = _register_session_file(url, base_cwd=msg_cwd)
                    if reg:
                        _add_msg_file(reg)
                    else:
                        file_refs.append(f"- 附件 `{fname}`: {url}")
            elif ptype == "patch":
                files_list = p.get("files") if isinstance(p.get("files"), list) else []
                if files_list:
                    for fx in files_list[:20]:
                        reg = _register_session_file(_s(fx), base_cwd=msg_cwd)
                        if reg:
                            _add_msg_file(reg)
                    file_refs.append("修改文件：" + ", ".join(str(x) for x in files_list[:10]))

        body_text = "\n\n".join(x for x in texts if x.strip()).strip()
        if file_refs:
            body_text = (body_text + "\n\n" + "\n".join(file_refs)).strip()

        if role == "user":
            if not body_text and not msg_files:
                continue
            if not first_user_text:
                first_user_text = body_text or (Path(msg_files[0]).name if msg_files else "")
            idx += 1
            rec = {
                "id": idx,
                "uid": msg_uid or f"user-{idx}",
                "streaming": False,
                "role": "user",
                "content": body_text,
                "reasoning": None,
                "tool_name": None,
                "tool_calls": None,
                "timestamp": ts or None,
                "display_kind": None,
                "truncated": False,
            }
            if msg_files:
                rec["files"] = msg_files
            ui_msgs.append(rec)
        else:
            err_obj = info.get("error")
            is_completed = bool(time_obj.get("completed") or err_obj)
            is_streaming = (not is_completed) or (active_job and pos == last_idx and not is_completed)
            if err_obj and not body_text:
                body_text = f"⚠️ 请求出错：{_extract_error_text(err_obj)}"
            elif err_obj and body_text:
                body_text = f"{body_text}\n\n⚠️ 错误：{_extract_error_text(err_obj)}"

            # 保留尚未 completed 的进行中 assistant 消息，避免流式阶段行号来回消失/跳变
            if body_text or thinkings or tool_calls or msg_files or is_streaming:
                idx += 1
                rec = {
                    "id": idx,
                    "uid": msg_uid or f"asst-{idx}",
                    "streaming": is_streaming,
                    "role": "assistant",
                    "content": body_text,
                    "reasoning": "\n\n".join(thinkings).strip() or None,
                    "tool_name": None,
                    "tool_calls": tool_calls or None,
                    "timestamp": ts or None,
                    "display_kind": None,
                    "truncated": False,
                }
                if msg_files:
                    rec["files"] = msg_files
                ui_msgs.append(rec)
            for t_i, to in enumerate(tool_outputs):
                idx += 1
                t_uid = f"{msg_uid or f'asst-{idx}'}:tool:{to['call_id'] or t_i}"
                ui_msgs.append({
                    "id": idx,
                    "uid": t_uid,
                    "streaming": False,
                    "role": "tool",
                    "content": to["content"],
                    "reasoning": None,
                    "tool_name": f"{to['name']}{' (出错)' if to['is_error'] else ''}",
                    "tool_calls": None,
                    "timestamp": ts or None,
                    "display_kind": None,
                    "truncated": False,
                })

    return ui_msgs, detected_model, first_user_text


def _db_list_sessions() -> list[dict]:
    """桌面端未运行时，从 ~/.local/share/mimocode/mimocode.db 只读历史会话。"""
    if not MIMOCODE_DB.is_file():
        return []
    out = []
    conn = None
    try:
        conn = sqlite3.connect(f"file:{MIMOCODE_DB}?mode=ro", uri=True, timeout=3.0)
        conn.row_factory = sqlite3.Row
        rows = conn.execute(
            """
            SELECT s.id, s.title, s.directory, s.time_created, s.time_updated, s.time_archived,
                   (SELECT COUNT(*) FROM message m WHERE m.session_id = s.id) AS msg_cnt
            FROM session s
            WHERE s.parent_id IS NULL
            ORDER BY COALESCE(s.time_updated, s.time_created, 0) DESC
            LIMIT 200
            """
        ).fetchall()
        for r in rows:
            out.append({
                "id": r["id"],
                "title": _s(r["title"]) or "(新对话)",
                "directory": _s(r["directory"]),
                "time_created": r["time_created"],
                "time_updated": r["time_updated"],
                "archived_db": bool(r["time_archived"]),
                "msg_cnt": int(r["msg_cnt"] or 0),
            })
    except Exception as exc:
        log(f"sqlite list sessions err: {exc}")
    finally:
        if conn:
            conn.close()
    return out


def _db_search_session_ids(kw: str) -> set[str] | None:
    """用单次 SQLite 查询匹配消息内容，避免 ?q= 搜索触发 N+1 HTTP 请求。"""
    if not kw or not MIMOCODE_DB.is_file():
        return None
    conn = None
    try:
        conn = sqlite3.connect(f"file:{MIMOCODE_DB}?mode=ro", uri=True, timeout=3.0)
        like = f"%{kw.lower()}%"
        rows = conn.execute(
            """
            SELECT DISTINCT session_id FROM part WHERE LOWER(data) LIKE ?
            UNION
            SELECT DISTINCT session_id FROM message WHERE LOWER(data) LIKE ?
            """,
            (like, like),
        ).fetchall()
        return {str(r[0]) for r in rows if r[0]}
    except Exception as exc:
        log(f"sqlite search err: {exc}")
        return None
    finally:
        if conn:
            conn.close()


def _db_get_session_raw(sid: str) -> tuple[dict | None, list[dict]]:
    if not MIMOCODE_DB.is_file():
        return None, []
    conn = None
    try:
        conn = sqlite3.connect(f"file:{MIMOCODE_DB}?mode=ro", uri=True, timeout=3.0)
        conn.row_factory = sqlite3.Row
        srow = conn.execute("SELECT * FROM session WHERE id = ?", (sid,)).fetchone()
        if not srow:
            return None, []
        mrows = conn.execute(
            "SELECT id, time_created, time_updated, data FROM message WHERE session_id = ? ORDER BY time_created, id",
            (sid,),
        ).fetchall()
        prows = conn.execute(
            "SELECT id, message_id, time_created, data FROM part WHERE session_id = ? ORDER BY time_created, id",
            (sid,),
        ).fetchall()
        parts_by_msg: dict[str, list[dict]] = {}
        for pr in prows:
            try:
                pdata = json.loads(pr["data"])
                if isinstance(pdata, dict):
                    pdata.setdefault("id", pr["id"])
                    parts_by_msg.setdefault(pr["message_id"], []).append(pdata)
            except Exception:
                pass
        raw_msgs = []
        for mr in mrows:
            try:
                mdata = json.loads(mr["data"])
            except Exception:
                mdata = {}
            if not isinstance(mdata, dict):
                mdata = {}
            mdata.setdefault("id", mr["id"])
            mdata.setdefault("time_created", mr["time_created"])
            raw_msgs.append({"info": mdata, "parts": parts_by_msg.get(mr["id"], [])})
        sess_info = {
            "id": srow["id"],
            "title": _s(srow["title"]) or "(新对话)",
            "directory": _s(srow["directory"]),
            "time_created": srow["time_created"],
            "time_updated": srow["time_updated"],
            "archived_db": bool(srow["time_archived"]),
        }
        return sess_info, raw_msgs
    except Exception as exc:
        log(f"sqlite read session err: {exc}")
        return None, []
    finally:
        if conn:
            conn.close()


def _format_session_record(sid: str, title: str, cwd: str, last_ts: float, msg_count: int,
                           meta_entry: dict, db_archived: bool = False, model: str = "",
                           messages: list[dict] | None = None) -> dict:
    m = meta_entry or {}
    final_title = _s(m.get("title")) or title or "(新对话)"
    archived = m.get("archived") if "archived" in m else db_archived
    return {
        "id": sid,
        "title": final_title,
        "source": "mimocode",
        "cwd": _s(m.get("cwd")) or cwd or DEFAULT_CWD,
        "model": _s(m.get("model")) or model or "",
        "effort": _s(m.get("effort")) or "high",
        "last_activity_at": last_ts,
        "message_count": msg_count,
        "archived": bool(archived),
        "pinned": bool(m.get("pinned")),
        "messages": messages or [],
    }


def list_all_sessions() -> list[dict]:
    meta = _load_meta()
    seen: dict[str, dict] = {}

    code, res = _desktop_request("GET", "/v1/sessions?limit=200", timeout=5.0)
    if code == 200 and isinstance(res, list):
        for s in res:
            if not isinstance(s, dict) or not s.get("id"):
                continue
            sid = str(s["id"])
            t_obj = s.get("time") if isinstance(s.get("time"), dict) else {}
            last_ts = _parse_ts(t_obj.get("updated") or t_obj.get("created"))
            seen[sid] = _format_session_record(
                sid=sid,
                title=_s(s.get("title")) or "(新对话)",
                cwd=_s(s.get("directory")),
                last_ts=last_ts,
                msg_count=0,
                meta_entry=meta.get(sid) or {},
            )

    for row in _db_list_sessions():
        sid = row["id"]
        if sid in seen:
            if seen[sid]["message_count"] == 0:
                seen[sid]["message_count"] = row["msg_cnt"]
            continue
        last_ts = _parse_ts(row["time_updated"] or row["time_created"])
        seen[sid] = _format_session_record(
            sid=sid,
            title=row["title"],
            cwd=row["directory"],
            last_ts=last_ts,
            msg_count=row["msg_cnt"],
            meta_entry=meta.get(sid) or {},
            db_archived=row["archived_db"],
        )

    sessions = list(seen.values())
    sessions.sort(key=lambda x: (1 if x["pinned"] else 0, x["last_activity_at"]), reverse=True)
    return sessions


def get_session(sid: str, include_messages: bool = True, active_job: bool | None = None) -> dict | None:
    meta = _load_meta()
    m_entry = meta.get(sid) or {}
    if active_job is None:
        with JOBS_LOCK:
            active_job = sid in SESSION_JOB

    # 1. 优先从 Desktop HTTP API 查基本元信息
    base_rec = None
    code, res = _desktop_request("GET", "/v1/sessions?limit=200", timeout=4.0)
    if code == 200 and isinstance(res, list):
        for s in res:
            if isinstance(s, dict) and s.get("id") == sid:
                t_obj = s.get("time") if isinstance(s.get("time"), dict) else {}
                base_rec = {
                    "id": sid,
                    "title": _s(s.get("title")) or "(新对话)",
                    "cwd": _s(s.get("directory")),
                    "last_ts": _parse_ts(t_obj.get("updated") or t_obj.get("created")),
                    "archived": False,
                }
                break

    # 当 Desktop API 成功返回会话且不需要消息时，不再冗余读取整张 SQLite 表
    if base_rec and not include_messages:
        return _format_session_record(
            sid=sid,
            title=base_rec["title"],
            cwd=base_rec["cwd"],
            last_ts=base_rec["last_ts"],
            msg_count=0,
            meta_entry=m_entry,
            db_archived=base_rec["archived"],
        )

    ui_msgs = []
    detected_model = ""
    first_user_text = ""

    # 若 Desktop API 已有会话且需要消息，先直接拉取 Desktop 消息，成功则跳过 SQLite 兜底
    if base_rec and include_messages:
        dir_q = f"?dir={urllib.parse.quote(base_rec['cwd'])}" if base_rec.get("cwd") else ""
        mc, mres = _desktop_request("GET", f"/v1/sessions/{urllib.parse.quote(sid)}/messages{dir_q}", timeout=6.0)
        if mc == 200 and isinstance(mres, list):
            ui_msgs, detected_model, first_user_text = _opencode_messages_to_ui(mres, active_job=active_job, session_cwd=base_rec.get("cwd") or "")
            title = base_rec["title"]
            if (not title or title == "(新对话)") and first_user_text:
                title = sanitize_session_title(first_user_text)
            return _format_session_record(
                sid=sid,
                title=title,
                cwd=base_rec["cwd"],
                last_ts=base_rec["last_ts"],
                msg_count=len(ui_msgs),
                meta_entry=m_entry,
                db_archived=base_rec["archived"],
                model=detected_model,
                messages=ui_msgs,
            )

    # Desktop API 未命中或离线时，回退只读 SQLite
    db_sess, db_raw_msgs = _db_get_session_raw(sid)
    if not base_rec and db_sess:
        base_rec = {
            "id": sid,
            "title": db_sess["title"],
            "cwd": db_sess["directory"],
            "last_ts": _parse_ts(db_sess["time_updated"] or db_sess["time_created"]),
            "archived": db_sess["archived_db"],
        }

    if not base_rec:
        if sid in meta or active_job:
            return _format_session_record(
                sid=sid, title=m_entry.get("title") or "新会话…", cwd=m_entry.get("cwd") or DEFAULT_CWD,
                last_ts=time.time(), msg_count=0, meta_entry=m_entry,
            )
        return None

    if include_messages and db_raw_msgs:
        ui_msgs, detected_model, first_user_text = _opencode_messages_to_ui(db_raw_msgs, active_job=active_job, session_cwd=base_rec.get("cwd") or "")

    title = base_rec["title"]
    if (not title or title == "(新对话)") and first_user_text:
        title = sanitize_session_title(first_user_text)

    return _format_session_record(
        sid=sid,
        title=title,
        cwd=base_rec["cwd"],
        last_ts=base_rec["last_ts"],
        msg_count=len(ui_msgs) if include_messages else len(db_raw_msgs),
        meta_entry=m_entry,
        db_archived=base_rec["archived"],
        model=detected_model,
        messages=ui_msgs,
    )


# ---------------------------------------------------------------- 模型 & 工作区

def get_models_payload() -> dict:
    settings = _read_desktop_settings()
    cur_model = _s(settings.get("model")) or os.environ.get("MIMO_MODEL") or "xiaomi/mimo-v2.6-pro"

    xiaomi_direct = [
        {"key": "xiaomi/mimo-v2.6-pro", "model": "xiaomi/mimo-v2.6-pro", "label": "MiMo V2.6 Pro (默认/直连)"},
        {"key": "xiaomi/mimo-v2.6-flash", "model": "xiaomi/mimo-v2.6-flash", "label": "MiMo V2.6 Flash (快速)"},
    ]
    catalog_extra = []
    byok_models = []
    code, res = _desktop_request("GET", "/v2/models", v2=True, timeout=4.0)
    if code == 200 and isinstance(res, dict) and isinstance(res.get("items"), list):
        for item in res["items"]:
            if not isinstance(item, dict):
                continue
            mid = _s(item.get("id")).strip()
            if not mid:
                continue
            lbl = _s(item.get("displayName")) or mid
            if item.get("source") == "byok":
                byok_models.append({"key": mid, "model": mid, "label": lbl})
            elif mid not in ("mimo-v2.6-pro", "mimo-v2.6-flash"):
                catalog_extra.append({"key": mid, "model": mid, "label": lbl})

    if not catalog_extra:
        catalog_extra = [
            {"key": m, "model": m, "label": lbl}
            for m, lbl in OFFICIAL_MODELS_FALLBACK
            if m not in ("mimo-v2.6-pro", "mimo-v2.6-flash")
        ]

    groups = [
        {"provider": "xiaomi", "name": "Xiaomi MiMo 核心模型", "models": xiaomi_direct},
        {"provider": "mimo-desktop", "name": "Desktop 扩展模型池 (需会员/额度)", "models": catalog_extra},
    ]
    if byok_models:
        groups.append({"provider": "byok", "name": "自定义 BYOK 模型", "models": byok_models})

    effort_levels = [
        {"value": "low", "label": "Low"},
        {"value": "medium", "label": "Medium"},
        {"value": "high", "label": "High"},
        {"value": "max", "label": "Max"},
    ]
    return {
        "current_model": cur_model,
        "current_provider": "xiaomi",
        "current_effort": _s(settings.get("think")) or "high",
        "effort_levels": effort_levels,
        "groups": groups,
    }


def _list_desktop_projects() -> list[dict]:
    code, res = _desktop_request("GET", "/v2/projects", v2=True, timeout=4.0)
    if code == 200 and isinstance(res, dict) and isinstance(res.get("projects"), list):
        return [p for p in res["projects"] if isinstance(p, dict) and p.get("available")]
    return []


def list_workspaces() -> list[dict]:
    seen = {}

    def add(p: str, label: str = ""):
        p = (p or "").strip()
        if not p:
            return
        try:
            rp = str(Path(p).resolve())
        except Exception:
            rp = p
        if rp.lower() not in seen and os.path.isdir(rp):
            seen[rp.lower()] = {"path": rp, "label": label or Path(rp).name or rp}

    add(DEFAULT_CWD, f"{Path(DEFAULT_CWD).name} (默认)")
    mimo_proj_dir = Path.home() / "XiaomiMiMoProjects"
    if mimo_proj_dir.is_dir():
        add(str(mimo_proj_dir), "XiaomiMiMoProjects")
    add(str(Path.home()), "用户主目录")

    for p in _list_desktop_projects():
        if p.get("id") and os.path.isdir(str(p["id"])):
            add(str(p["id"]), _s(p.get("name")) or Path(str(p["id"])).name)

    for s in list_all_sessions():
        if s.get("cwd"):
            add(s["cwd"])
    return list(seen.values())


def _is_broad_root(p: Path) -> bool:
    try:
        rp = p.resolve()
    except Exception:
        return True
    home = Path.home().resolve()
    if rp == home or rp == rp.anchor or len(rp.parts) <= 1:
        return True
    if os.name == "nt" and len(rp.parts) <= 2 and str(rp).endswith(":\\"):
        return True
    return False


def _allowed_file_roots() -> list[Path]:
    """返回允许 /api/file 预览读取的白名单根目录（排除用户主目录/盘符根目录）。"""
    roots: list[Path] = [UPLOADS_DIR.resolve()]
    candidates: list[str] = [DEFAULT_CWD, str(Path.home() / "XiaomiMiMoProjects")] + _user_common_dirs()
    for p in _list_desktop_projects():
        if p.get("id"):
            candidates.append(str(p["id"]))
    for row in _db_list_sessions():
        if row.get("directory"):
            candidates.append(str(row["directory"]))
    for entry in _load_meta().values():
        if isinstance(entry, dict) and entry.get("cwd"):
            candidates.append(str(entry["cwd"]))
    seen = {str(UPLOADS_DIR.resolve()).lower()}
    for c in candidates:
        try:
            rp = Path(c).resolve()
        except Exception:
            continue
        key = str(rp).lower()
        if key in seen or not rp.is_dir() or _is_broad_root(rp):
            continue
        seen.add(key)
        roots.append(rp)
    return roots


def _is_sensitive_path(fp: Path) -> bool:
    if _is_system_blocked_path(fp):
        return True
    name = fp.name.lower()
    if name in SENSITIVE_NAME or name.startswith(".env"):
        return True
    if fp.suffix.lower() in {".pem", ".key", ".p12", ".pfx", ".sqlite", ".sqlite3"}:
        return True
    if re.search(r"\.db(?:$|[-.])", name):
        return True
    if "credentials" in name:
        return True
    if any(part.lower() in {".git", ".ssh", ".gnupg", ".aws"} for part in fp.parts):
        return True
    return False


# ---------------------------------------------------------------- 任务执行

def _build_prompt(text: str, image: str | None, file_path: str | None) -> str:
    body = (text or "").strip()
    refs = []
    if image and os.path.isfile(image):
        refs.append(f"请查看附加图片文件: {image}")
    if file_path and os.path.isfile(file_path):
        refs.append(f"请阅读并处理附加文件: {file_path}")
    if refs and body:
        return "\n".join(refs) + "\n\n" + body
    if refs:
        return "\n".join(refs) + "\n\n请分析以上附件内容。"
    return body or "你好"


def _normalize_desktop_model(model: str | None) -> str:
    m = (model or "").strip()
    if m:
        if "/" not in m and m.startswith("mimo-"):
            return f"xiaomi/{m}"
        return m
    settings = _read_desktop_settings()
    sm = _s(settings.get("model")).strip()
    if sm:
        return sm if ("/" in sm or not sm.startswith("mimo-")) else f"xiaomi/{sm}"
    return "xiaomi/mimo-v2.6-pro"


def _desktop_get_raw_messages(sid: str, cwd: str | None) -> list[dict]:
    dir_q = f"?dir={urllib.parse.quote(cwd)}" if cwd else ""
    code, res = _desktop_request("GET", f"/v1/sessions/{urllib.parse.quote(sid)}/messages{dir_q}", timeout=6.0)
    if code == 200 and isinstance(res, list):
        return res
    return []


def _assistant_turn_finished(msg_item: dict) -> tuple[bool, str | None]:
    """检查单条 assistant 消息是否已结束，若出错返回错误信息。"""
    if not isinstance(msg_item, dict):
        return False, None
    info = msg_item.get("info") if isinstance(msg_item.get("info"), dict) else {}
    if info.get("role") != "assistant":
        return False, None
    err = info.get("error")
    if err:
        return True, _extract_error_text(err)
    time_obj = info.get("time") if isinstance(info.get("time"), dict) else {}
    if time_obj.get("completed"):
        return True, None
    return False, None


def _set_job_state(job_id: str, **updates) -> None:
    with JOBS_LOCK:
        job = JOBS.get(job_id)
        if job is not None:
            job.update(updates)


def _is_job_aborted(job_id: str) -> bool:
    with JOBS_LOCK:
        job = JOBS.get(job_id)
        return bool(job and job.get("aborted"))


def run_turn(session_id: str | None, text: str, job_id: str, is_new: bool = False,
             model: str | None = None, effort: str | None = None,
             cwd: str | None = None, image: str | None = None, file_path: str | None = None) -> None:
    meta = _load_meta().get(session_id) or {} if session_id else {}
    run_cwd = cwd or meta.get("cwd") or DEFAULT_CWD
    if not os.path.isdir(run_cwd):
        run_cwd = DEFAULT_CWD
    run_model = _normalize_desktop_model(model or meta.get("model"))
    run_effort = effort or meta.get("effort") or None

    if session_id:
        _update_session_meta(session_id, cwd=run_cwd, model=run_model, effort=run_effort)

    health = get_desktop_status()
    if not health.get("connected"):
        with JOBS_LOCK:
            job = JOBS.get(job_id)
            if job is not None:
                job["status"] = "error"
                job["error"] = "Xiaomi MiMo 桌面端未运行或未就绪，请先在电脑端启动并登录 Xiaomi MiMo。"
                job["ended_at"] = time.time()
            if session_id and SESSION_JOB.get(session_id) == job_id:
                SESSION_JOB.pop(session_id, None)
        _pump_queue()
        return

    prompt = _build_prompt(text, image, file_path)
    attach_files = [p for p in (image, file_path) if p and os.path.isfile(p)]
    target_sid = session_id

    try:
        if is_new:
            projects = _list_desktop_projects()
            chosen = None
            for p in projects:
                if str(p.get("id") or "").lower() == run_cwd.lower():
                    chosen = p
                    break
            if not chosen and projects:
                chosen = projects[0]
            if not chosen:
                _set_job_state(
                    job_id,
                    status="error",
                    error=(
                        "Xiaomi MiMo Desktop 当前尚未添加工作区项目（/v2/projects 为空），"
                        "桌面端 API 暂不支持直接创建无项目空白会话。请先在电脑桌面端点击「打开文件夹」或发起一次新对话，"
                        "之后即可从网页端随时继续对话。"
                    ),
                )
                return

            run_cwd = str(chosen["id"])
            create_code, create_res = _desktop_request(
                "POST",
                "/v2/tasks",
                body={
                    "createCommandId": str(uuid.uuid4()),
                    "projectId": chosen["id"],
                    "title": sanitize_session_title(text) or "远程新对话",
                },
                v2=True,
                timeout=10.0,
            )
            if create_code not in (200, 201) or not isinstance(create_res, dict) or not create_res.get("taskId"):
                err_msg = _s((create_res or {}).get("message")) or f"HTTP {create_code}"
                _set_job_state(job_id, status="error", error=f"创建桌面端任务失败：{err_msg}")
                return

            target_sid = str(create_res["taskId"])
            with JOBS_LOCK:
                job = JOBS.get(job_id)
                if job is not None:
                    job["session_id"] = target_sid
                SESSION_JOB[target_sid] = job_id
            _update_session_meta(target_sid, cwd=run_cwd, model=run_model, effort=run_effort)

        if not target_sid:
            _set_job_state(job_id, status="error", error="会话 ID 无效")
            return

        if _is_job_aborted(job_id):
            _set_job_state(job_id, status="done")
            return

        before_msgs = _desktop_get_raw_messages(target_sid, run_cwd)
        prev_len = len(before_msgs)
        last_id_before = ((before_msgs[-1].get("info") or {}).get("id") if before_msgs else "") or ""

        perm_mode = (os.environ.get("MIMO_PERMISSION_MODE") or "bypass").strip().lower()
        perm_val = "full-access" if perm_mode in ("bypass", "full-access", "danger", "auto") else "default"

        turn_payload: dict = {
            "message": prompt,
            "model": run_model,
            "origin": target_sid,
            "perm": perm_val,
        }
        if os.path.isdir(run_cwd):
            turn_payload["dir"] = run_cwd
        if attach_files:
            turn_payload["files"] = attach_files
        if run_effort:
            turn_payload["effort"] = run_effort

        log(f"job {job_id} dispatch: sid={target_sid} new={is_new} model={run_model} cwd={run_cwd}")
        tcode, tres = _desktop_request(
            "POST",
            f"/v1/sessions/{urllib.parse.quote(target_sid)}/turns",
            body=turn_payload,
            timeout=15.0,
        )
        if tcode not in (200, 202):
            if is_new:
                cmd_id = str(uuid.uuid4())
                fallback_body: dict = {
                    "clientCommandId": cmd_id,
                    "conversationId": target_sid,
                    "message": prompt,
                    "model": run_model,
                    "perm": perm_val,
                }
                if os.path.isdir(run_cwd):
                    fallback_body["dir"] = run_cwd
                if attach_files:
                    fallback_body["files"] = attach_files
                if run_effort:
                    fallback_body["effort"] = run_effort
                tcode2, tres2 = _desktop_request(
                    "POST",
                    "/v2/turns",
                    body=fallback_body,
                    v2=True,
                    timeout=15.0,
                )
                if tcode2 in (200, 202):
                    _set_job_state(job_id, client_command_id=cmd_id)
                else:
                    msg2 = _s((tres2 or {}).get("message")) or _s((tres2 or {}).get("code")) or f"HTTP {tcode2}"
                    _set_job_state(job_id, status="error", error=f"发送回合失败：{msg2}")
                    return
            else:
                err_msg = _s((tres or {}).get("message")) or _s((tres or {}).get("code")) or f"HTTP {tcode}"
                _set_job_state(job_id, status="error", error=f"桌面端拒绝发送回合：{err_msg}")
                return

        deadline = time.time() + JOB_TIMEOUT
        seen_new_turn = False
        while time.time() < deadline:
            if _is_job_aborted(job_id):
                _set_job_state(job_id, status="done")
                log(f"job {job_id} aborted")
                return
            time.sleep(0.8)
            if _is_job_aborted(job_id):
                _set_job_state(job_id, status="done")
                log(f"job {job_id} aborted")
                return
            now_msgs = _desktop_get_raw_messages(target_sid, run_cwd)
            if len(now_msgs) > prev_len or (now_msgs and ((now_msgs[-1].get("info") or {}).get("id") != last_id_before)):
                tail_slice = now_msgs[prev_len:] if len(now_msgs) > prev_len else now_msgs[-2:]
                for m in tail_slice:
                    if (m.get("info") or {}).get("role") in ("user", "assistant"):
                        seen_new_turn = True
                for m in reversed(tail_slice):
                    done, err_text = _assistant_turn_finished(m)
                    if done:
                        if err_text:
                            _set_job_state(job_id, status="error", error=err_text[-1500:])
                        else:
                            _set_job_state(job_id, status="done")
                        log(f"job {job_id} end")
                        return

        _set_job_state(
            job_id,
            status="error",
            error=(
                f"等待桌面端响应超时（>{JOB_TIMEOUT} 秒）"
                if seen_new_turn
                else "回合已投递但未在规定时间内收到桌面端回复"
            ),
        )
        log(f"job {job_id} timeout")
    except Exception as exc:
        _set_job_state(job_id, status="error", error=f"执行异常：{exc}")
        log(f"job {job_id} fail: {exc}")
    finally:
        with JOBS_LOCK:
            job = JOBS.get(job_id)
            if job is not None:
                job["ended_at"] = time.time()
                key = job.get("session_id") or session_id
            else:
                key = target_sid or session_id
            if key and SESSION_JOB.get(key) == job_id:
                SESSION_JOB.pop(key, None)
        _pump_queue()


def start_job(session_id: str | None, text: str, is_new: bool = False,
              model: str | None = None, effort: str | None = None,
              cwd: str | None = None, image: str | None = None, file_path: str | None = None) -> dict:
    params = {
        "text": text, "is_new": is_new, "model": model, "effort": effort,
        "cwd": cwd, "image": image, "file_path": file_path,
    }
    with JOBS_LOCK:
        running = sum(1 for j in JOBS.values() if j["status"] == "running")
        busy = bool(session_id and session_id in SESSION_JOB)
        job_id = secrets.token_hex(8)
        queued = busy or running >= MAX_JOBS
        job = {
            "id": job_id, "session_id": session_id,
            "status": "queued" if queued else "running",
            "started_at": time.time(), "ended_at": None, "error": None,
            "aborted": False, "client_command_id": None,
            "params": params,
        }
        JOBS[job_id] = job
        if queued:
            qkey = session_id or ("new-" + job_id)
            SESSION_QUEUE.setdefault(qkey, []).append(job_id)
            return {"job_id": job_id, "session_id": session_id, "queued": True}
        if session_id:
            SESSION_JOB[session_id] = job_id
    _start_job_thread(job)
    return {"job_id": job_id, "session_id": session_id}


def _start_job_thread(job: dict) -> None:
    p = job["params"]
    threading.Thread(
        target=run_turn,
        args=(job["session_id"], p["text"], job["id"], p["is_new"],
              p["model"], p["effort"], p["cwd"], p["image"], p["file_path"]),
        daemon=True,
    ).start()


def _pump_queue() -> None:
    to_start: list[dict] = []
    with JOBS_LOCK:
        now = time.time()
        for jid in [k for k, v in JOBS.items() if v.get("status") in ("done", "error") and v.get("ended_at") and now - v["ended_at"] > 3600]:
            JOBS.pop(jid, None)
        running = sum(1 for j in JOBS.values() if j["status"] == "running")
        for qkey in list(SESSION_QUEUE.keys()):
            if running >= MAX_JOBS:
                break
            sid = None if qkey.startswith("new-") else qkey
            if sid and sid in SESSION_JOB:
                continue
            q = SESSION_QUEUE.get(qkey) or []
            while q:
                jid = q.pop(0)
                job = JOBS.get(jid)
                if job and job["status"] == "queued" and not job.get("aborted"):
                    job["status"] = "running"
                    if sid:
                        SESSION_JOB[sid] = jid
                    running += 1
                    to_start.append(job)
                    break
            if not q:
                SESSION_QUEUE.pop(qkey, None)
    for job in to_start:
        _start_job_thread(job)


# ---------------------------------------------------------------- HTTP 服务

def _accepts_gzip(headers) -> bool:
    ae = (headers.get("Accept-Encoding") or "").lower()
    if "gzip" not in ae:
        return False
    for part in ae.split(","):
        p = part.strip()
        if p == "gzip" or p.startswith("gzip;"):
            norm = p.replace(" ", "")
            if ";q=0" in norm and ";q=0." not in norm:
                return False
            return True
    return False


def _etag_matches(if_none_match: str, etag: str) -> bool:
    raw = (if_none_match or "").strip()
    if not raw:
        return False
    if raw == "*":
        return True
    target = etag[2:] if etag.startswith("W/") else etag
    for part in raw.split(","):
        tok = part.strip()
        if tok == etag or (tok.startswith("W/") and tok[2:] == target) or tok == target:
            return True
    return False


class Handler(http.server.BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"
    server_version = "MiMoDesktopWeb/2.0"

    def setup(self):
        super().setup()
        try:
            self.connection.settimeout(30.0)
        except Exception:
            pass

    def log_message(self, fmt, *args):
        msg = fmt % args
        if re.search(r'"\s+(200|206|304)\s+', msg):
            return
        log(f"{self.address_string()} {msg}")

    def log_error(self, fmt, *args):
        if "Request timed out:" in fmt and args and isinstance(args[0], TimeoutError):
            return
        super().log_error(fmt, *args)

    def _send(self, code: int, body: bytes, ctype="application/json; charset=utf-8", extra=None):
        extra_dict = dict(extra or {})
        extra_keys_lower = {k.lower() for k in extra_dict}
        if code == 304:
            self.send_response(304)
            self.send_header("X-Content-Type-Options", "nosniff")
            self.send_header("Referrer-Policy", "same-origin")
            if "cache-control" not in extra_keys_lower:
                self.send_header("Cache-Control", "no-cache")
            if getattr(self, "close_connection", False) and "connection" not in extra_keys_lower:
                self.send_header("Connection", "close")
            for k, v in extra_dict.items():
                self.send_header(k, v)
            self.end_headers()
            return
        compressible = ctype.lower().startswith((
            "application/json", "application/javascript",
            "application/manifest+json", "text/", "image/svg+xml",
        ))
        use_gzip = (
            code == 200
            and not getattr(self, "_head", False)
            and compressible
            and len(body) >= 1024
            and "content-encoding" not in extra_keys_lower
            and _accepts_gzip(self.headers)
        )
        if use_gzip:
            body = gzip.compress(body, compresslevel=5)
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        if use_gzip:
            self.send_header("Content-Encoding", "gzip")
        if compressible and "vary" not in extra_keys_lower:
            self.send_header("Vary", "Accept-Encoding")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("Referrer-Policy", "same-origin")
        if "cache-control" not in extra_keys_lower:
            self.send_header("Cache-Control", "no-store")
        if getattr(self, "close_connection", False) and "connection" not in extra_keys_lower:
            self.send_header("Connection", "close")
        for k, v in extra_dict.items():
            self.send_header(k, v)
        self.end_headers()
        if getattr(self, "_head", False):
            return
        try:
            self.wfile.write(body)
        except (BrokenPipeError, ConnectionResetError, OSError):
            pass

    def do_HEAD(self):
        self._head = True
        try:
            self._handle_get()
        finally:
            self._head = False

    def do_GET(self):
        self._head = False
        self._handle_get()

    def _json(self, code: int, obj, extra=None):
        self._send(code, json.dumps(obj, ensure_ascii=False).encode("utf-8"), extra=extra)

    def _read_body(self, max_bytes: int = MAX_JSON_BODY_BYTES) -> dict:
        try:
            length = int(self.headers.get("Content-Length") or 0)
        except ValueError:
            length = 0
        if length <= 0:
            return {}
        if length > max_bytes:
            self.close_connection = True
            raise _PayloadTooLarge()
        extended_timeout = length > 1_000_000
        if extended_timeout:
            try:
                self.connection.settimeout(120.0)
            except Exception:
                pass
        try:
            raw = self.rfile.read(length)
        finally:
            if extended_timeout:
                try:
                    self.connection.settimeout(30.0)
                except Exception:
                    pass
        try:
            data = json.loads(raw.decode("utf-8"))
            return data if isinstance(data, dict) else {}
        except Exception:
            return {}

    def _path(self):
        parsed = urllib.parse.urlparse(self.path)
        return normalize_path(urllib.parse.unquote(parsed.path)), parsed.query

    def _origin_ok(self) -> bool:
        origin = self.headers.get("Origin")
        if not origin:
            return True
        host = self.headers.get("Host") or ""
        return origin in (f"http://{host}", f"https://{host}")

    def _is_https_request(self) -> bool:
        xfp = (self.headers.get("X-Forwarded-Proto") or "").split(",")[0].strip().lower()
        if xfp == "https":
            return True
        origin = (self.headers.get("Origin") or "").strip().lower()
        if origin.startswith("https://"):
            return True
        referer = (self.headers.get("Referer") or "").strip().lower()
        if referer.startswith("https://"):
            return True
        return False

    def _cookie_header(self, value: str, max_age: int) -> str:
        sec = "; Secure" if self._is_https_request() else ""
        return f"{COOKIE_NAME}={value}; Max-Age={max_age}; Path=/; HttpOnly; SameSite=Lax{sec}"

    def _client_ip(self) -> str:
        xff = (self.headers.get("X-Forwarded-For") or "").split(",")[0].strip()
        if xff:
            return xff
        return self.client_address[0] if self.client_address else "unknown"

    def _authed(self) -> bool:
        cfg = load_auth_cfg()
        cookie = http.cookies.SimpleCookie()
        try:
            cookie.load(self.headers.get("Cookie", ""))
        except Exception:
            pass
        c = cookie.get(COOKIE_NAME)
        if c and check_cookie(cfg, c.value):
            self._user = cfg["username"]
            return True
        auth = self.headers.get("Authorization", "")
        if auth.startswith("Basic "):
            try:
                user_pass = base64.b64decode(auth[6:]).decode("utf-8")
                u, p = user_pass.split(":", 1)
                if verify_password(cfg, u, p):
                    self._user = u
                    return True
            except Exception:
                pass
        return False

    def _require_auth(self) -> bool:
        if self._authed():
            return True
        self._json(401, {"error": "未登录或登录已过期"})
        return False

    def _handle_get(self):
        path, query = self._path()
        if path == "/api/health":
            return self._json(200, {
                "ok": True,
                "time": time.time(),
                "mode": "xiaomi-mimo-desktop",
                "desktop": get_desktop_status(),
                "offline_db": MIMOCODE_DB.is_file(),
            })
        if path == "/api/me":
            if not self._require_auth():
                return
            return self._json(200, {"user": getattr(self, "_user", ""), "desktop": get_desktop_status()})
        if path == "/favicon.ico":
            return self._static("favicon.ico")
        if path == "/sw.js":
            return self._static("sw.js")
        if path.startswith("/static/"):
            return self._static(path[len("/static/"):])
        if path.startswith("/api/"):
            if not self._require_auth():
                return
            return self._api_get(path, query)
        return self._static("index.html")

    def do_POST(self):
        path, _ = self._path()
        try:
            if path == "/api/login":
                return self._login()
            if not self._require_auth():
                self.close_connection = True
                return
            if not self._origin_ok():
                self.close_connection = True
                return self._json(403, {"error": "跨站请求被拒绝"})
            if self.headers.get("X-MiMo-Web") != "1":
                self.close_connection = True
                return self._json(403, {"error": "缺少请求头校验"})
            if path == "/api/logout":
                self._read_body(max_bytes=16_000)
                return self._json(200, {"ok": True}, extra={"Set-Cookie": self._cookie_header("", 0)})
            body = self._read_body()
        except _PayloadTooLarge:
            return self._json(413, {"error": "请求体超过 38MB 限制"})

        if path == "/api/upload":
            return self._api_upload(body)
        if path.startswith("/api/sessions/") and path.endswith("/send"):
            return self._api_send(path, body)
        if path.startswith("/api/sessions/") and path.endswith("/abort"):
            return self._api_abort(path)
        if path.startswith("/api/sessions/") and path.endswith("/rename"):
            return self._api_rename(path, body)
        if path.startswith("/api/sessions/") and path.endswith("/model"):
            return self._api_switch_model(path, body)
        if path.startswith("/api/sessions/") and path.endswith("/reasoning"):
            return self._api_switch_effort(path, body)
        if path.startswith("/api/sessions/") and path.endswith("/archive"):
            return self._api_archive(path, body)
        if path == "/api/conversations":
            return self._api_new_conversation(body)
        return self._json(404, {"error": "接口不存在"})

    def _static(self, name: str):
        name = name.strip("/") or "index.html"
        if not re.fullmatch(r"[A-Za-z0-9._-]+", name):
            return self._json(404, {"error": "非法路径"})
        fp = STATIC_DIR / name
        if not fp.is_file():
            fp = SHARED_STATIC_DIR / name
        if not fp.is_file():
            return self._json(404, {"error": "文件不存在"})
        ext = name.rsplit(".", 1)[-1].lower() if "." in name else ""
        ctype = {
            "html": "text/html; charset=utf-8",
            "js": "application/javascript; charset=utf-8",
            "css": "text/css; charset=utf-8",
            "png": "image/png",
            "svg": "image/svg+xml",
            "ico": "image/x-icon",
            "webmanifest": "application/manifest+json; charset=utf-8",
            "json": "application/json; charset=utf-8",
        }.get(ext, "application/octet-stream")
        if name in ("sw.js", "manifest.webmanifest", "index.html"):
            cache_ctl = "no-cache"
        elif ext in ("js", "css", "png", "svg", "ico", "woff2"):
            cache_ctl = "public, max-age=86400"
        else:
            cache_ctl = "no-cache"
        st = fp.stat()
        etag = f'W/"{st.st_mtime_ns:x}-{st.st_size:x}"'
        if _etag_matches(self.headers.get("If-None-Match") or "", etag):
            return self._send(304, b"", ctype, extra={"Cache-Control": cache_ctl, "ETag": etag})
        self._send(200, fp.read_bytes(), ctype, extra={"Cache-Control": cache_ctl, "ETag": etag})

    def _login(self):
        if not self._origin_ok():
            self.close_connection = True
            return self._json(403, {"error": "跨站请求被拒绝"})
        ip = self._client_ip()
        now = time.monotonic()
        with _LOGIN_LOCK:
            fails = [t for t in _LOGIN_FAILS.get(ip, []) if now - t < 60.0]
            if fails:
                _LOGIN_FAILS[ip] = fails
            else:
                _LOGIN_FAILS.pop(ip, None)
            if len(fails) >= 8:
                self.close_connection = True
                return self._json(429, {"error": "登录失败次数过多，请 1 分钟后再试"})

        body = self._read_body(max_bytes=64_000)
        cfg = load_auth_cfg()
        username = str(body.get("username") or "")
        password = str(body.get("password") or "")
        if not verify_password(cfg, username, password):
            with _LOGIN_LOCK:
                if len(_LOGIN_FAILS) > 1000:
                    _LOGIN_FAILS.clear()
                cur = [t for t in _LOGIN_FAILS.get(ip, []) if now - t < 60.0]
                cur.append(now)
                _LOGIN_FAILS[ip] = cur
            return self._json(401, {"error": "用户名或密码错误"})

        with _LOGIN_LOCK:
            _LOGIN_FAILS.pop(ip, None)
        cookie = make_cookie(cfg, username)
        log(f"login ok: {username}")
        return self._json(
            200, {"ok": True, "user": username},
            extra={"Set-Cookie": self._cookie_header(cookie, COOKIE_TTL)},
        )

    def _api_get(self, path: str, query: str):
        qs = urllib.parse.parse_qs(query)

        def q(key, default=None):
            return (qs.get(key) or [default])[0]

        def qi(key, default):
            try:
                return int((qs.get(key) or [default])[0])
            except (TypeError, ValueError):
                return default

        if path == "/api/sessions":
            kw = (q("q") or "").strip().lower()
            source = (q("source") or "chats").strip()
            limit = max(1, min(qi("limit", 50), 200))
            offset = max(0, qi("offset", 0))
            all_s = list_all_sessions()
            db_matched_ids = _db_search_session_ids(kw) if kw else None
            filtered = []
            for s in all_s:
                if source == "archived":
                    if not s["archived"]:
                        continue
                elif source == "chats":
                    if s["archived"]:
                        continue
                elif source != "all":
                    if s["archived"] or (s.get("cwd") or "").lower() != source.lower():
                        continue
                if kw:
                    hay = f"{s['title']} {s['cwd']} {s['id']}".lower()
                    if kw not in hay:
                        if db_matched_ids is not None:
                            if s["id"] not in db_matched_ids:
                                continue
                        else:
                            full = get_session(s["id"], include_messages=True)
                            if not full or not any(kw in (m.get("content") or "").lower() for m in full["messages"]):
                                continue
                filtered.append({
                    "id": s["id"],
                    "title": s["title"],
                    "source": s["source"],
                    "cwd": s["cwd"],
                    "model": s["model"],
                    "effort": s["effort"],
                    "last_activity_at": s["last_activity_at"],
                    "message_count": s["message_count"],
                    "pinned": s["pinned"],
                    "archived": s["archived"],
                })
            total = len(filtered)
            return self._json(200, {"sessions": filtered[offset:offset + limit], "total": total})

        m = re.fullmatch(r"/api/sessions/([^/]+)/events", path)
        if m:
            return self._api_session_events(m.group(1), q("dir", ""))

        m = re.fullmatch(r"/api/sessions/([^/]+)/messages", path)
        if m:
            sid = m.group(1)
            tail = max(1, min(qi("tail", 100), 500))
            before = qi("before", None) if q("before") is not None else None
            since = qi("since", None) if q("since") is not None else None
            with JOBS_LOCK:
                has_active = sid in SESSION_JOB
            sess = get_session(sid, include_messages=True, active_job=has_active)
            if not sess:
                return self._json(404, {"error": "会话不存在"})
            all_msgs = sess["messages"]
            if since is not None:
                msgs = [x for x in all_msgs if x["id"] > since][:500]
                has_more = False
            elif before is not None:
                older = [x for x in all_msgs if x["id"] < before]
                msgs = older[-tail:]
                has_more = len(older) > tail
            else:
                msgs = all_msgs[-tail:]
                has_more = len(all_msgs) > tail
            out_msgs = []
            for x in msgs:
                item = dict(x)
                if len(item.get("content") or "") > 12000:
                    item["content"] = item["content"][:12000]
                    item["truncated"] = True
                out_msgs.append(item)
            return self._json(200, {
                "session": {
                    "id": sess["id"], "title": sess["title"], "source": sess["source"],
                    "cwd": sess["cwd"], "model": sess["model"], "effort": sess["effort"],
                    "last_activity_at": sess["last_activity_at"],
                    "message_count": sess["message_count"],
                },
                "messages": out_msgs,
                "has_more_before": has_more,
                "has_active_job": has_active,
            })

        m = re.fullmatch(r"/api/sessions/([^/]+)/messages/(\d+)", path)
        if m:
            sid, mid = m.group(1), int(m.group(2))
            sess = get_session(sid, include_messages=True)
            if not sess:
                return self._json(404, {"error": "会话不存在"})
            msg = next((x for x in sess["messages"] if x["id"] == mid), None)
            if not msg:
                return self._json(404, {"error": "消息不存在"})
            return self._json(200, {"message": msg})

        m = re.fullmatch(r"/api/jobs/([0-9a-f]+)", path)
        if m:
            jid = m.group(1)
            with JOBS_LOCK:
                job = JOBS.get(jid)
                if not job:
                    return self._json(404, {"error": "任务不存在"})
                snap = {
                    "id": job["id"], "session_id": job.get("session_id"),
                    "status": job["status"], "error": job["error"],
                    "started_at": job["started_at"], "ended_at": job["ended_at"],
                    "aborted": bool(job.get("aborted")),
                }
            return self._json(200, snap)

        if path == "/api/file" or path.startswith("/api/file/"):
            file_param = q("path", "")
            if not file_param and path.startswith("/api/file/"):
                sub = urllib.parse.unquote(path[len("/api/file/"):])
                if not sub:
                    return self._json(404, {"error": "文件不存在"})
                uploads_root = UPLOADS_DIR.resolve()
                cand = (uploads_root / sub).resolve()
                try:
                    cand.relative_to(uploads_root)
                except ValueError:
                    return self._json(403, {"error": "非法文件路径"})
                file_param = str(cand)
            return self._api_file(file_param, q("download", ""), q("session_id", ""))

        if path == "/api/models":
            return self._json(200, get_models_payload())

        if path == "/api/workspaces":
            return self._json(200, {"workspaces": list_workspaces(), "default": DEFAULT_CWD})

        return self._json(404, {"error": "接口不存在"})

    def _api_session_events(self, sid: str, cwd: str = ""):
        """转发 Xiaomi MiMo Desktop 原生 SSE 事件流 (/v1/sessions/:id/events)。"""
        self.send_response(200)
        self.send_header("Content-Type", "text/event-stream; charset=utf-8")
        self.send_header("Cache-Control", "no-cache, no-transform")
        self.send_header("X-Accel-Buffering", "no")
        self.send_header("Connection", "close")
        self.end_headers()
        if getattr(self, "_head", False):
            return

        creds = _read_desktop_api_creds()
        if not creds:
            try:
                self.wfile.write(b'event: offline\ndata: {"offline":true}\n\n')
                self.wfile.flush()
            except OSError:
                pass
            return

        qdir = f"?dir={urllib.parse.quote(cwd)}" if cwd else ""
        target = f"/v1/sessions/{urllib.parse.quote(sid)}/events{qdir}"
        conn = None
        try:
            self.connection.settimeout(None)
        except Exception:
            pass
        try:
            conn = http.client.HTTPConnection("127.0.0.1", int(creds["port"]), timeout=10.0)
            conn.request("GET", target, headers={
                "Authorization": f"Bearer {creds['token']}",
                "Accept": "text/event-stream",
                "Connection": "keep-alive",
            })
            resp = conn.getresponse()
            if resp.status != 200:
                payload = json.dumps({"status": resp.status}).encode("utf-8")
                self.wfile.write(b"event: stream_error\ndata: " + payload + b"\n\n")
                self.wfile.flush()
                return
            if conn.sock is not None:
                conn.sock.settimeout(2.0)

            buf = bytearray()
            last_write = time.monotonic()
            while True:
                chunk = b""
                try:
                    chunk = resp.read1(4096)
                except socket.timeout:
                    if time.monotonic() - last_write >= 15.0:
                        self.wfile.write(b": keepalive\n\n")
                        self.wfile.flush()
                        last_write = time.monotonic()
                    continue
                if not chunk:
                    if buf:
                        self.wfile.write(bytes(buf))
                        if not buf.endswith(b"\n"):
                            self.wfile.write(b"\n\n")
                        self.wfile.flush()
                    break
                buf.extend(chunk)
                while b"\n" in buf:
                    nl_idx = buf.index(b"\n")
                    line = bytes(buf[:nl_idx + 1])
                    del buf[:nl_idx + 1]
                    self.wfile.write(line)
                    last_write = time.monotonic()
                    if line in (b"\n", b"\r\n"):
                        self.wfile.flush()
        except (BrokenPipeError, ConnectionResetError, OSError):
            pass
        except Exception as exc:
            log(f"sse proxy error sid={sid}: {exc}")
        finally:
            try:
                self.connection.settimeout(30.0)
            except Exception:
                pass
            if conn is not None:
                try:
                    conn.close()
                except Exception:
                    pass

    def _api_file(self, raw_path: str, download: str = "", session_id: str = ""):
        raw_path = (raw_path or "").strip()
        if session_id and raw_path.lower().startswith("file://"):
            code, res = _desktop_request(
                "GET",
                f"/v1/sessions/{urllib.parse.quote(session_id)}/files?u={urllib.parse.quote(raw_path)}",
                timeout=15.0,
                raw_bytes=True,
            )
            if code == 200 and isinstance(res, tuple):
                payload, hdrs = res
                ctype = hdrs.get("Content-Type") or "application/octet-stream"
                return self._send(200, payload, ctype)

        raw_path = _normalize_local_path(raw_path)
        if not raw_path:
            return self._json(400, {"error": "缺少文件路径"})
        try:
            fp = Path(raw_path).resolve()
            if _is_sensitive_path(fp):
                return self._json(403, {"error": "敏感文件禁止读取"})
            if not fp.is_file():
                return self._json(404, {"error": "文件不存在"})

            is_upload = False
            try:
                fp.relative_to(UPLOADS_DIR.resolve())
                is_upload = True
            except ValueError:
                pass

            if not is_upload:
                key = os.path.normcase(str(fp))
                with _SESSION_FILES_LOCK:
                    in_session_files = key in _SESSION_ALLOWED_FILES
                allowed = in_session_files
                if not allowed:
                    for root in _allowed_file_roots():
                        try:
                            fp.relative_to(root)
                            allowed = True
                            break
                        except ValueError:
                            continue
                if not allowed:
                    return self._json(403, {"error": "路径不在允许的工作区范围内"})
                if fp.suffix.lower() not in MEDIA_EXT:
                    return self._json(403, {"error": "该文件类型不允许预览"})
            file_size = fp.stat().st_size
        except Exception as exc:
            return self._json(404, {"error": f"读取失败：{exc}"})

        office_mimes = {
            ".docx": "application/vnd.openxmlformats-officedocument.wordprocessingml.document",
            ".doc": "application/msword",
            ".pptx": "application/vnd.openxmlformats-officedocument.presentationml.presentation",
            ".ppt": "application/vnd.ms-powerpoint",
            ".xlsx": "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
            ".xls": "application/vnd.ms-excel",
            ".pdf": "application/pdf",
            ".txt": "text/plain; charset=utf-8",
            ".md": "text/markdown; charset=utf-8",
            ".markdown": "text/markdown; charset=utf-8",
            ".csv": "text/csv; charset=utf-8",
            ".tsv": "text/tab-separated-values; charset=utf-8",
            ".json": "application/json; charset=utf-8",
            ".jsonl": "application/x-ndjson; charset=utf-8",
            ".ipynb": "application/json; charset=utf-8",
            ".py": "text/plain; charset=utf-8",
            ".pyw": "text/plain; charset=utf-8",
            ".js": "text/javascript; charset=utf-8",
            ".mjs": "text/javascript; charset=utf-8",
            ".cjs": "text/javascript; charset=utf-8",
            ".jsx": "text/plain; charset=utf-8",
            ".ts": "text/plain; charset=utf-8",
            ".tsx": "text/plain; charset=utf-8",
            ".vue": "text/plain; charset=utf-8",
            ".svelte": "text/plain; charset=utf-8",
            ".css": "text/css; charset=utf-8",
            ".scss": "text/plain; charset=utf-8",
            ".less": "text/plain; charset=utf-8",
            ".log": "text/plain; charset=utf-8",
            ".yaml": "text/plain; charset=utf-8",
            ".yml": "text/plain; charset=utf-8",
            ".sh": "text/plain; charset=utf-8",
            ".bash": "text/plain; charset=utf-8",
            ".zsh": "text/plain; charset=utf-8",
            ".bat": "text/plain; charset=utf-8",
            ".cmd": "text/plain; charset=utf-8",
            ".ps1": "text/plain; charset=utf-8",
            ".ini": "text/plain; charset=utf-8",
            ".conf": "text/plain; charset=utf-8",
            ".cfg": "text/plain; charset=utf-8",
            ".toml": "text/plain; charset=utf-8",
            ".sql": "text/plain; charset=utf-8",
            ".svg": "image/svg+xml",
            ".html": "text/html; charset=utf-8",
            ".htm": "text/html; charset=utf-8",
            ".xml": "application/xml; charset=utf-8",
            ".png": "image/png", ".jpg": "image/jpeg", ".jpeg": "image/jpeg",
            ".gif": "image/gif", ".webp": "image/webp", ".bmp": "image/bmp",
            ".ico": "image/x-icon", ".avif": "image/avif",
            ".mp4": "video/mp4", ".m4v": "video/mp4", ".webm": "video/webm",
            ".mov": "video/quicktime", ".mkv": "video/x-matroska", ".avi": "video/x-msvideo",
            ".mp3": "audio/mpeg", ".wav": "audio/wav", ".m4a": "audio/mp4",
            ".flac": "audio/flac", ".ogg": "audio/ogg", ".opus": "audio/opus", ".aac": "audio/aac",
            ".zip": "application/zip",
        }
        ext_lower = fp.suffix.lower()
        ctype = office_mimes.get(ext_lower) or mimetypes.guess_type(str(fp))[0] or "application/octet-stream"
        force_dl = ext_lower in FORCE_DOWNLOAD_EXT
        disp = "attachment" if (force_dl or (download or "").strip() in ("1", "true", "yes")) else "inline"
        clean_stem = re.sub(r"[^A-Za-z0-9_.-]", "", fp.stem)[:30] or "document"
        safe_ascii = clean_stem + ext_lower

        range_hdr = (self.headers.get("Range") or "").strip()
        start = 0
        end = file_size - 1
        is_partial = False
        if range_hdr and file_size > 0:
            rm = re.fullmatch(r"bytes=(\d*)-(\d*)", range_hdr)
            if rm and (rm.group(1) or rm.group(2)):
                s_str, e_str = rm.group(1), rm.group(2)
                if s_str and e_str:
                    start, end = int(s_str), min(int(e_str), file_size - 1)
                elif s_str:
                    start, end = int(s_str), file_size - 1
                else:
                    suffix_len = int(e_str)
                    start = max(0, file_size - suffix_len)
                    end = file_size - 1
                if start > end or start >= file_size:
                    self.send_response(416)
                    self.send_header("Content-Range", f"bytes */{file_size}")
                    self.send_header("Accept-Ranges", "bytes")
                    self.end_headers()
                    return
                is_partial = True

        send_len = (end - start + 1) if file_size > 0 else 0
        self.send_response(206 if is_partial else 200)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(send_len))
        self.send_header("Accept-Ranges", "bytes")
        if is_partial:
            self.send_header("Content-Range", f"bytes {start}-{end}/{file_size}")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("Referrer-Policy", "same-origin")
        self.send_header("Cache-Control", "no-store")
        if force_dl:
            self.send_header("Content-Security-Policy", "sandbox")
        self.send_header("Content-Disposition", f'{disp}; filename="{safe_ascii}"; filename*=UTF-8\'\'{urllib.parse.quote(fp.name)}')
        self.end_headers()
        if getattr(self, "_head", False) or send_len == 0:
            return
        try:
            with open(fp, "rb") as f:
                if start > 0:
                    f.seek(start)
                remaining = send_len
                while remaining > 0:
                    chunk = f.read(min(64 * 1024, remaining))
                    if not chunk:
                        break
                    self.wfile.write(chunk)
                    remaining -= len(chunk)
        except (BrokenPipeError, ConnectionResetError, OSError):
            pass

    def _api_upload(self, body: dict):
        _prune_old_uploads()
        orig_filename = _s(body.get("filename")).strip() or "upload.bin"
        data_str = _s(body.get("data"))
        if not data_str:
            return self._json(400, {"error": "未提供文件数据"})
        ext = Path(orig_filename).suffix.lower() or ".bin"
        if ext in (".exe", ".bat", ".cmd", ".ps1", ".vbs", ".msi", ".dll"):
            return self._json(403, {"error": "不允许上传可执行文件"})
        is_image = ext in {".png", ".jpg", ".jpeg", ".gif", ".webp", ".bmp"}
        if "," in data_str:
            data_str = data_str.split(",", 1)[1]
        try:
            raw_bytes = base64.b64decode(data_str)
        except Exception:
            return self._json(400, {"error": "文件 Base64 解析失败"})
        if len(raw_bytes) > MAX_UPLOAD_BYTES:
            return self._json(413, {"error": "文件大小超过 25MB 限制"})
        clean_name = re.sub(r"[^\w\-.]", "_", Path(orig_filename).stem)[:40] or "file"
        save_name = f"{int(time.time())}_{secrets.token_hex(4)}_{clean_name}{ext}"
        save_path = UPLOADS_DIR / save_name
        save_path.write_bytes(raw_bytes)
        log(f"uploaded {'image' if is_image else 'file'}: {save_name} ({len(raw_bytes)} bytes)")
        return self._json(200, {
            "ok": True,
            "filename": orig_filename,
            "saved_name": save_name,
            "is_image": is_image,
            "size": len(raw_bytes),
            "path": str(save_path.resolve()),
            "url": f"/api/file?path={urllib.parse.quote(str(save_path.resolve()))}",
        })

    def _api_send(self, path: str, body: dict):
        m = re.fullmatch(r"/api/sessions/([^/]+)/send", path)
        if not m:
            return self._json(404, {"error": "接口不存在"})
        sid = m.group(1)
        text = _s(body.get("text")).strip()
        image = _s(body.get("image")).strip() or None
        file_path = _s(body.get("file")).strip() or None
        if not text and not image and not file_path:
            return self._json(400, {"error": "消息、图片或文件不能全部为空"})
        if len(text) > 28000:
            return self._json(400, {"error": "消息过长"})
        if image and not os.path.isfile(image):
            return self._json(400, {"error": "图片文件不存在"})
        if file_path and not os.path.isfile(file_path):
            return self._json(400, {"error": "上传文件不存在"})
        sess = get_session(sid, include_messages=False)
        if not sess:
            return self._json(404, {"error": "会话不存在"})
        res = start_job(sid, text, is_new=False, cwd=sess.get("cwd"), image=image, file_path=file_path)
        return self._json(200, res)

    def _api_abort(self, path: str):
        m = re.fullmatch(r"/api/sessions/([^/]+)/abort", path)
        if not m:
            return self._json(404, {"error": "接口不存在"})
        sid = m.group(1)
        cmd_id = None
        with JOBS_LOCK:
            jid = SESSION_JOB.get(sid)
            if jid and jid in JOBS:
                JOBS[jid]["aborted"] = True
                cmd_id = JOBS[jid].get("client_command_id")
            q = SESSION_QUEUE.pop(sid, None) or []
            for qjid in q:
                if qjid in JOBS:
                    JOBS[qjid]["aborted"] = True
                    JOBS[qjid]["status"] = "done"
                    JOBS[qjid]["ended_at"] = time.time()

        code, res = _desktop_request("POST", f"/v1/sessions/{urllib.parse.quote(sid)}/abort", body={}, timeout=5.0)
        if code not in (200, 202, 204) and cmd_id:
            _desktop_request("POST", f"/v2/turns/{urllib.parse.quote(cmd_id)}/abort", body={}, v2=True, timeout=5.0)
        log(f"abort requested: sid={sid} desktop_code={code}")
        return self._json(200, {"ok": True, "aborted": True, "desktop_code": code})

    def _api_rename(self, path: str, body: dict):
        m = re.fullmatch(r"/api/sessions/([^/]+)/rename", path)
        if not m:
            return self._json(404, {"error": "接口不存在"})
        sid = m.group(1)
        title = _s(body.get("title")).strip()[:80]
        if not title:
            return self._json(400, {"error": "标题为空"})
        if not get_session(sid, include_messages=False):
            return self._json(404, {"error": "会话不存在"})
        _update_session_meta(sid, title=title)
        return self._json(200, {"ok": True})

    def _api_archive(self, path: str, body: dict):
        m = re.fullmatch(r"/api/sessions/([^/]+)/archive", path)
        if not m:
            return self._json(404, {"error": "接口不存在"})
        sid = m.group(1)
        archived = bool(body.get("archived", True))
        if not get_session(sid, include_messages=False):
            return self._json(404, {"error": "会话不存在"})
        _update_session_meta(sid, archived=archived)
        return self._json(200, {"ok": True})

    def _api_switch_model(self, path: str, body: dict):
        m = re.fullmatch(r"/api/sessions/([^/]+)/model", path)
        if not m:
            return self._json(404, {"error": "接口不存在"})
        sid = m.group(1)
        model = _s(body.get("model")).strip()
        if not re.fullmatch(r"[A-Za-z0-9._:/-]{1,100}", model):
            return self._json(400, {"error": "模型名不合法"})
        if not get_session(sid, include_messages=False):
            return self._json(404, {"error": "会话不存在"})
        _update_session_meta(sid, model=model)
        return self._json(200, {"ok": True, "model": model})

    def _api_switch_effort(self, path: str, body: dict):
        m = re.fullmatch(r"/api/sessions/([^/]+)/reasoning", path)
        if not m:
            return self._json(404, {"error": "接口不存在"})
        sid = m.group(1)
        level = _s(body.get("effort")).strip().lower()
        if level not in ("low", "medium", "high", "max"):
            return self._json(400, {"error": "强度档位不合法（支持 low/medium/high/max）"})
        if not get_session(sid, include_messages=False):
            return self._json(404, {"error": "会话不存在"})
        _update_session_meta(sid, effort=level)
        return self._json(200, {"ok": True, "effort": level})

    def _api_new_conversation(self, body: dict):
        text = _s(body.get("text")).strip()
        image = _s(body.get("image")).strip() or None
        file_path = _s(body.get("file")).strip() or None
        model = _s(body.get("model")).strip() or None
        effort = _s(body.get("effort")).strip().lower() or None
        cwd = _s(body.get("cwd")).strip() or DEFAULT_CWD
        if not text and not image and not file_path:
            return self._json(400, {"error": "消息、图片或文件不能全部为空"})
        if len(text) > 28000:
            return self._json(400, {"error": "消息过长"})
        if not os.path.isdir(cwd):
            return self._json(400, {"error": f"工作目录不存在：{cwd}"})
        if image and not os.path.isfile(image):
            return self._json(400, {"error": "图片文件不存在"})
        if file_path and not os.path.isfile(file_path):
            return self._json(400, {"error": "上传文件不存在"})
        if model and not re.fullmatch(r"[A-Za-z0-9._:/-]{1,100}", model):
            return self._json(400, {"error": "模型名不合法"})
        if effort and effort not in ("low", "medium", "high", "max"):
            return self._json(400, {"error": "强度档位不合法"})
        res = start_job(None, text, is_new=True, model=model, effort=effort,
                        cwd=cwd, image=image, file_path=file_path)
        return self._json(200, res)


class ThreadingHTTPServer(socketserver.ThreadingMixIn, http.server.HTTPServer):
    daemon_threads = True
    allow_reuse_address = True
    request_queue_size = 64


def _is_python_pid(pid: int) -> bool:
    try:
        chk = subprocess.run(["tasklist", "/FI", f"PID eq {pid}", "/FO", "CSV", "/NH"],
                             capture_output=True, text=True, creationflags=0x08000000)
        if "python" not in (chk.stdout or "").lower():
            return False
        ps = subprocess.run(
            ["powershell", "-NoProfile", "-Command",
             f"(Get-CimInstance Win32_Process -Filter 'ProcessId={pid}').CommandLine"],
            capture_output=True, text=True, timeout=4, creationflags=0x08000000,
        )
        cmdline = (ps.stdout or "").strip().lower()
        if cmdline and "server.py" not in cmdline:
            return False
        return True
    except Exception:
        return False


def _find_pid_by_port(port: int):
    try:
        res = subprocess.run(["netstat", "-ano"], capture_output=True, text=True, creationflags=0x08000000)
        needle = f":{port} "
        for line in res.stdout.splitlines():
            if needle in line and "LISTENING" in line:
                return int(line.strip().split()[-1])
    except Exception:
        pass
    return None


def main():
    import sys
    if "--stop" in sys.argv:
        try:
            pid = None
            if PID_FILE.exists():
                try:
                    pid = int(PID_FILE.read_text().strip())
                except ValueError:
                    pid = None
            if not pid or not _is_python_pid(pid):
                port_pid = _find_pid_by_port(PORT)
                if port_pid and _is_python_pid(port_pid):
                    pid = port_pid
            if not pid or not _is_python_pid(pid):
                print("未找到正在运行的 MiMo Desktop 远程服务进程")
                return
            r = subprocess.run(["taskkill", "/PID", str(pid), "/F", "/T"],
                               capture_output=True, creationflags=0x08000000)
            print(f"已停止 PID {pid}" if r.returncode == 0 else f"停止失败：{r.stderr.decode('gbk', 'replace')}")
            PID_FILE.unlink(missing_ok=True)
        except Exception as exc:
            print(f"停止失败：{exc}")
        return

    _ensure_env_secret("MIMOCODE_WEB_SECRET")
    _prune_old_uploads()
    if LOG_FILE.exists() and LOG_FILE.stat().st_size > 5 * 1024 * 1024:
        try:
            LOG_FILE.replace(LOG_FILE.with_suffix(LOG_FILE.suffix + ".1"))
        except OSError:
            pass
    try:
        with ThreadingHTTPServer((BIND, PORT), Handler) as httpd:
            PID_FILE.write_text(str(os.getpid()), encoding="utf-8")
            st = get_desktop_status()
            log(f"server start on {BIND}:{PORT} pid={os.getpid()} desktop_connected={st['connected']} db={MIMOCODE_DB.is_file()}")
            try:
                httpd.serve_forever()
            except KeyboardInterrupt:
                pass
    except OSError as exc:
        log(f"server start failed: {exc}")
        return
    log("server stop")


if __name__ == "__main__":
    main()
