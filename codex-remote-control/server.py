#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Codex 远程控制网站 —— 读取 ~/.codex/state_5.sqlite (RO) & sessions/*.jsonl + 调用 codex exec --json + SSE。

设计要点：
- 默认只绑定 127.0.0.1:9224，由 tailscale serve --set-path /codex 反向代理对外。
- 只读查询 C:\\Users\\<user>\\.codex\\state_5.sqlite 与 ~/.codex/sessions/**/*.jsonl 历史记录，
  并按 (mtime_ns, size) 内存缓存，避免高频轮询重复解析。
- 收到网页新消息或新建会话指令后，优先调用原生 codex.exe（回退 node codex.js），
  通过 stdin ('-') 传入 prompt，并通过 SSE 实时推送流式输出。
- 支持复用本机 ChatGPT/Codex 登录态，或在 .env 中配置 OPENAI_API_KEY / OPENAI_BASE_URL。
"""
import argparse
import base64
import gzip
import hashlib
import hmac
import http.cookies
import http.server
import json
import mimetypes
import os
import queue
import re
import secrets
import shutil
import socketserver
import sqlite3
import subprocess
import threading
import time
import urllib.parse
from datetime import datetime
from pathlib import Path

APP_DIR = Path(__file__).resolve().parent
STATIC_DIR = APP_DIR / "static"
SHARED_STATIC_DIR = APP_DIR.parent / "shared" / "static"
LOG_FILE = APP_DIR / "server.log"
PID_FILE = APP_DIR / "server.pid"
META_FILE = APP_DIR / "sessions_meta.json"
UPLOADS_DIR = APP_DIR / "uploads"
LOCAL_SESS_DIR = APP_DIR / "local_sessions"
UPLOADS_DIR.mkdir(parents=True, exist_ok=True)
LOCAL_SESS_DIR.mkdir(parents=True, exist_ok=True)

ENV_FILE = APP_DIR / ".env"
_ENV_LOCK = threading.Lock()
_ENV_CACHE: dict = {"mtime_ns": None, "size": None, "values": {}}
_EPHEMERAL_SECRET = secrets.token_hex(32)
_LEGACY_STATIC_SECRET = "codex-web-remote-secret-key-2026"

LOG_LOCK = threading.Lock()
MAX_LOG_BYTES = 5 * 1024 * 1024

LOGIN_LOCK = threading.Lock()
LOGIN_FAILS: dict[str, list[float]] = {}
LOGIN_WINDOW_SEC = 60.0
LOGIN_MAX_FAILS = 8

MAX_BODY_BYTES = 38 * 1024 * 1024
MAX_UPLOAD_BYTES = 25 * 1024 * 1024
UPLOAD_RETENTION_DAYS = 14
_LAST_UPLOAD_PRUNE = 0.0
_UPLOAD_PRUNE_LOCK = threading.Lock()
_WORKSPACE_ROOTS_LOCK = threading.Lock()
_WORKSPACE_ROOTS_CACHE: dict = {"ts": 0.0, "roots": []}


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


def _decode_env_bytes(raw_bytes: bytes) -> str:
    for enc in ("utf-8-sig", "utf-8"):
        try:
            return raw_bytes.decode(enc)
        except UnicodeDecodeError:
            pass
    return raw_bytes.decode("gbk", errors="replace")


def _parse_env_text(content: str) -> dict[str, str]:
    parsed: dict[str, str] = {}
    for line in content.splitlines():
        s = line.strip()
        if not s or s.startswith("#") or "=" not in s:
            continue
        k, v = s.split("=", 1)
        k = k.strip()
        v = v.strip()
        if len(v) >= 2 and ((v[0] == v[-1] == '"') or (v[0] == v[-1] == "'")):
            v = v[1:-1]
        if k:
            parsed[k] = v
    return parsed


def _get_env_map() -> dict[str, str]:
    """线程安全地按 mtime_ns/size 缓存读取 .env，绝不篡改全局 os.environ。"""
    with _ENV_LOCK:
        if not ENV_FILE.is_file():
            _ENV_CACHE["mtime_ns"] = None
            _ENV_CACHE["size"] = None
            _ENV_CACHE["values"] = {}
            return {}
        try:
            st = ENV_FILE.stat()
            if _ENV_CACHE["mtime_ns"] == st.st_mtime_ns and _ENV_CACHE["size"] == st.st_size:
                return dict(_ENV_CACHE["values"])
            content = _decode_env_bytes(ENV_FILE.read_bytes())
            vals = _parse_env_text(content)
            _ENV_CACHE["mtime_ns"] = st.st_mtime_ns
            _ENV_CACHE["size"] = st.st_size
            _ENV_CACHE["values"] = vals
            return dict(vals)
        except Exception:
            return dict(_ENV_CACHE["values"])


def get_cfg_val(key: str, default: str = "") -> str:
    env_map = _get_env_map()
    if key in env_map and env_map[key] != "":
        return env_map[key]
    v = os.environ.get(key)
    if v is not None and v != "":
        return v
    return default


def ensure_env_secret() -> str:
    """启动时若 CODEX_WEB_SECRET 缺失或仍为静态默认值，自动生成 32 字节随机密钥并写回 .env。"""
    with _ENV_LOCK:
        env_map = {}
        content = ""
        if ENV_FILE.is_file():
            try:
                content = _decode_env_bytes(ENV_FILE.read_bytes())
                env_map = _parse_env_text(content)
            except Exception:
                pass
        cur = (env_map.get("CODEX_WEB_SECRET") or os.environ.get("CODEX_WEB_SECRET") or "").strip()
        if cur and cur != _LEGACY_STATIC_SECRET and len(cur) >= 32:
            return cur
        new_secret = secrets.token_hex(32)
        try:
            lines = content.splitlines() if content else []
            replaced = False
            new_lines = []
            for line in lines:
                stripped = line.strip()
                if stripped and not stripped.startswith("#") and "=" in stripped:
                    k, _ = stripped.split("=", 1)
                    if k.strip() == "CODEX_WEB_SECRET":
                        new_lines.append(f"CODEX_WEB_SECRET={new_secret}")
                        replaced = True
                        continue
                new_lines.append(line)
            if not replaced:
                if new_lines and new_lines[-1].strip():
                    new_lines.append("")
                new_lines.append(f"CODEX_WEB_SECRET={new_secret}")
            out_text = "\n".join(new_lines) + "\n"
            tmp = ENV_FILE.with_suffix(".env.tmp")
            tmp.write_text(out_text, encoding="utf-8")
            tmp.replace(ENV_FILE)
            _ENV_CACHE["mtime_ns"] = None
            _ENV_CACHE["size"] = None
            return new_secret
        except Exception:
            return _EPHEMERAL_SECRET


ensure_env_secret()

PORT = int(get_cfg_val("PORT", "9224") or "9224")
BIND = get_cfg_val("BIND", "127.0.0.1") or "127.0.0.1"
BASE_PREFIX = "/codex"
JOB_TIMEOUT = int(get_cfg_val("JOB_TIMEOUT", "900") or "900")
MAX_JOBS = 4
COOKIE_NAME = "codex_web_session"
COOKIE_TTL = 365 * 24 * 3600

CODEX_HOME = Path(get_cfg_val("CODEX_HOME") or (Path.home() / ".codex"))
CODEX_DB = CODEX_HOME / "state_5.sqlite"
CODEX_SESSIONS = CODEX_HOME / "sessions"
DEFAULT_CWD = get_cfg_val("DEFAULT_CWD", str(Path.home()))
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
SENSITIVE_EXACT = {
    ".env", "auth.json", "credentials", ".credentials.json", "id_rsa", "id_ed25519",
    "sessions_meta.json", "server.log", "server.log.1", "watchdog.log", "watchdog.log.1",
    "server.pid", "watchdog.pid",
}
SENSITIVE_EXT = {".key", ".pem", ".p12", ".pfx"}
DANGEROUS_ATTACH_EXT = {".html", ".htm", ".svg", ".xml", ".xhtml"}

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

META_LOCK = threading.Lock()
JOBS_LOCK = threading.Lock()
SSE_LOCK = threading.Lock()
CACHE_LOCK = threading.Lock()

JOBS: dict[str, dict] = {}
SESSION_JOB: dict[str, str] = {}
QUEUED_JOBS: list[dict] = []
ACTIVE_COUNT = 0
STREAM_SUBS: dict[str, list[queue.Queue]] = {}
ROLLOUT_CACHE: dict[str, tuple[int, int, dict, list[dict]]] = {}
DB_CACHE: dict = {"sig": None, "rows": {}}


def _resolve_codex_cmd() -> list[str]:
    env_bin = get_cfg_val("CODEX_BIN", "").strip()
    if env_bin and Path(env_bin).is_file():
        return [env_bin]
    appdata = Path(os.environ.get("APPDATA", str(Path.home() / "AppData" / "Roaming")))
    roots = [
        APP_DIR / "node_modules",
        APP_DIR.parent / "node_modules",
        appdata / "npm" / "node_modules",
    ]
    for r in roots:
        native_exe = r / "@openai" / "codex-win32-x64" / "vendor" / "x86_64-pc-windows-msvc" / "bin" / "codex.exe"
        if native_exe.is_file():
            return [str(native_exe)]
    w = shutil.which("codex.exe") or shutil.which("codex") or shutil.which("codex.cmd")
    if w:
        return [w]
    for r in roots:
        codex_js = r / "@openai" / "codex" / "bin" / "codex.js"
        if codex_js.is_file():
            node = shutil.which("node") or "node"
            return [node, str(codex_js)]
    return ["codex"]


CODEX_CMD = _resolve_codex_cmd()


def log(msg: str) -> None:
    line = f"[{time.strftime('%Y-%m-%d %H:%M:%S')}] {msg}"
    with LOG_LOCK:
        try:
            if LOG_FILE.is_file() and LOG_FILE.stat().st_size >= MAX_LOG_BYTES:
                rot = LOG_FILE.with_name(LOG_FILE.name + ".1")
                try:
                    if rot.is_file():
                        rot.unlink()
                    LOG_FILE.replace(rot)
                except Exception:
                    pass
            with open(LOG_FILE, "a", encoding="utf-8") as f:
                f.write(line + "\n")
        except Exception:
            pass
    print(line, flush=True)


def _s(val) -> str:
    if val is None:
        return ""
    if isinstance(val, bytes):
        return val.decode("utf-8", errors="replace")
    return str(val)


def sanitize_title(raw: str, limit: int = 80) -> str:
    txt = (raw or "").strip()
    m_file = re.search(r"\[用户附带了文件，请先读取该路径分析:\s*([^\]\r\n]+)\]", txt)
    if m_file:
        fname = Path(m_file.group(1).strip()).name or "附件文件"
        rest = re.sub(r"\[用户附带了文件，请先读取该路径分析:[^\]\r\n]+\]", "", txt).strip()
        txt = f"[文件] {fname}: {rest}" if rest else f"[文件] {fname}"
    txt = re.sub(r"\s+", " ", txt).strip()
    return txt[:limit] if txt else ""


def _valid_sid(sid: str) -> bool:
    return bool(sid and re.fullmatch(r"[A-Za-z0-9_-]+", sid))


def _load_meta() -> dict:
    with META_LOCK:
        if not META_FILE.is_file():
            return {}
        try:
            data = json.loads(META_FILE.read_text(encoding="utf-8"))
            return data if isinstance(data, dict) else {}
        except Exception:
            return {}


def _update_meta(sid: str, **updates) -> None:
    if not _valid_sid(sid):
        return
    with META_LOCK:
        data = {}
        try:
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
            log(f"meta save err: {exc}")


def _delete_meta(sid: str) -> None:
    if not _valid_sid(sid):
        return
    with META_LOCK:
        if not META_FILE.is_file():
            return
        try:
            raw = json.loads(META_FILE.read_text(encoding="utf-8"))
            if isinstance(raw, dict) and sid in raw:
                raw.pop(sid, None)
                tmp = META_FILE.with_suffix(".tmp")
                tmp.write_text(json.dumps(raw, ensure_ascii=False, indent=2), encoding="utf-8")
                tmp.replace(META_FILE)
        except Exception as exc:
            log(f"meta delete err: {exc}")


def _local_sess_path(sid: str) -> Path | None:
    if not _valid_sid(sid):
        return None
    root = LOCAL_SESS_DIR.resolve()
    fp = (root / f"{sid}.jsonl").resolve()
    try:
        fp.relative_to(root)
    except ValueError:
        return None
    return fp


def _append_local_msg(sid: str, role: str, content: str, reasoning: str = "", tool_calls: list | None = None) -> None:
    fp = _local_sess_path(sid)
    if not fp:
        return
    try:
        entry = {
            "role": role,
            "content": content,
            "timestamp": time.time(),
        }
        if reasoning:
            entry["reasoning"] = reasoning
        if tool_calls:
            entry["tool_calls"] = tool_calls
        with open(fp, "a", encoding="utf-8") as f:
            f.write(json.dumps(entry, ensure_ascii=False) + "\n")
    except Exception as exc:
        log(f"append local msg err: {exc}")


def _retire_local_backup(sid: str) -> None:
    fp = _local_sess_path(sid)
    if fp and fp.is_file():
        try:
            fp.unlink()
        except Exception:
            pass


# -------------------------------- 鉴权与状态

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
    cur = (get_cfg_val(pass_key, "") or "").strip()
    if cur and cur != "changeme":
        return cur
    gen = secrets.token_urlsafe(9)
    try:
        if not get_cfg_val(user_key, "").strip():
            _persist_env_kv(user_key, default_user)
        _persist_env_kv(pass_key, gen)
        log(f"initialized random initial password in .env for {default_user}")
    except Exception:
        pass
    return gen


def load_auth_cfg() -> dict:
    sec = get_cfg_val("CODEX_WEB_SECRET", "").strip()
    if not sec or sec == _LEGACY_STATIC_SECRET:
        sec = _EPHEMERAL_SECRET
    return {
        "username": get_cfg_val("CODEX_WEB_USER", "codex") or "codex",
        "password": _ensure_env_password("CODEX_WEB_USER", "CODEX_WEB_PASSWORD", "codex"),
        "secret": sec,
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
        return path[len(BASE_PREFIX):]
    return path


def _has_auth() -> bool:
    if get_cfg_val("OPENAI_API_KEY", "").strip():
        return True
    auth_json = CODEX_HOME / "auth.json"
    if auth_json.is_file() and auth_json.stat().st_size > 10:
        try:
            data = json.loads(auth_json.read_text(encoding="utf-8", errors="replace"))
            if isinstance(data, dict):
                if (data.get("OPENAI_API_KEY") or "").strip():
                    return True
                tokens = data.get("tokens")
                if isinstance(tokens, dict) and any(tokens.get(k) for k in ("access_token", "id_token", "refresh_token")):
                    return True
                if data.get("access_token") or data.get("id_token"):
                    return True
        except Exception:
            return True
    return False


def get_status_info() -> dict:
    cli_ok = False
    if CODEX_CMD:
        if len(CODEX_CMD) >= 2 and CODEX_CMD[1].endswith((".js", ".cjs", ".mjs")):
            cli_ok = bool((Path(CODEX_CMD[0]).is_file() or shutil.which(CODEX_CMD[0])) and Path(CODEX_CMD[1]).is_file())
        else:
            p0 = CODEX_CMD[0]
            cli_ok = bool(p0 and (Path(p0).is_file() or shutil.which(p0)))
    return {
        "cli_ready": cli_ok,
        "cli": " ".join(CODEX_CMD),
        "db_exists": CODEX_DB.is_file(),
        "sessions_dir": str(CODEX_SESSIONS),
        "auth_configured": _has_auth(),
    }


# -------------------------------- SQLite (RO) + Rollout JSONL 扫描

def _parse_ts(val) -> float:
    if isinstance(val, (int, float)):
        v = float(val)
        return v / 1000.0 if v > 1e12 else v
    if isinstance(val, str) and val.strip():
        try:
            return datetime.fromisoformat(val.strip().replace("Z", "+00:00")).timestamp()
        except Exception:
            pass
    return 0.0


def _read_db_threads() -> dict[str, dict]:
    if not CODEX_DB.is_file():
        return {}
    wal = CODEX_DB.with_name(CODEX_DB.name + "-wal")
    try:
        st = CODEX_DB.stat()
        wst = wal.stat() if wal.is_file() else None
        sig = (st.st_mtime_ns, st.st_size, wst.st_mtime_ns if wst else 0, wst.st_size if wst else 0)
    except OSError:
        sig = None
    with CACHE_LOCK:
        if sig is not None and DB_CACHE["sig"] == sig:
            return {k: dict(v) for k, v in DB_CACHE["rows"].items()}
    res = {}
    try:
        uri = CODEX_DB.resolve().as_uri() + "?mode=ro"
        con = sqlite3.connect(uri, uri=True, timeout=2.0)
        con.row_factory = sqlite3.Row
        rows = con.execute(
            "SELECT id, rollout_path, created_at, updated_at, cwd, title, model, "
            "reasoning_effort, archived, first_user_message, is_pinned FROM threads"
        ).fetchall()
        con.close()
        for r in rows:
            d = dict(r)
            res[_s(d.get("id"))] = d
        with CACHE_LOCK:
            DB_CACHE["sig"] = sig
            DB_CACHE["rows"] = {k: dict(v) for k, v in res.items()}
    except Exception as exc:
        log(f"sqlite ro read err: {exc}")
    return res


def _scan_rollout_files() -> dict[str, Path]:
    out = {}
    if CODEX_SESSIONS.is_dir():
        for fp in CODEX_SESSIONS.rglob("*.jsonl"):
            m = re.search(r"([0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12})", fp.name, re.I)
            sid = m.group(1) if m else fp.stem
            try:
                mtime = fp.stat().st_mtime
            except OSError:
                continue
            prev = out.get(sid)
            if prev is None:
                out[sid] = fp
            else:
                try:
                    if mtime > prev.stat().st_mtime:
                        out[sid] = fp
                except OSError:
                    out[sid] = fp
    return out


def _summarize_args(raw_args) -> str:
    if isinstance(raw_args, str):
        s = raw_args.strip()
        if s.startswith("{"):
            try:
                raw_args = json.loads(s)
            except Exception:
                return sanitize_title(s, 100)
        else:
            return sanitize_title(s, 100)
    if isinstance(raw_args, dict) and raw_args:
        for k in ("command", "cmd", "file_path", "path", "pattern", "query", "url", "workdir", "input"):
            if raw_args.get(k):
                v = raw_args[k]
                if isinstance(v, list):
                    v = " ".join(_s(x) for x in v)
                return sanitize_title(_s(v), 100)
        try:
            return sanitize_title(json.dumps(raw_args, ensure_ascii=False), 100)
        except Exception:
            return ""
    return ""


def _parse_rollout_jsonl(fp: Path, include_messages: bool = True) -> tuple[dict, list[dict]]:
    try:
        st = fp.stat()
    except OSError:
        return {"cwd": "", "model": "", "title": "", "last_ts": 0.0, "_msg_count": 0}, []

    cache_key = str(fp)
    with CACHE_LOCK:
        cached = ROLLOUT_CACHE.get(cache_key)
        if cached and cached[0] == st.st_mtime_ns and cached[1] == st.st_size:
            ROLLOUT_CACHE.pop(cache_key, None)
            ROLLOUT_CACHE[cache_key] = cached
            c_info = dict(cached[2])
            c_info["_msg_count"] = len(cached[3])
            if not include_messages:
                return c_info, []
            raw_msgs = cached[3]
        else:
            raw_msgs = None
    if raw_msgs is not None:
        return c_info, [dict(m) for m in raw_msgs]

    info: dict = {"cwd": "", "model": "", "title": "", "last_ts": st.st_mtime}
    msgs: list[dict] = []
    pending_reasoning: list[str] = []
    call_name_by_id: dict[str, str] = {}

    try:
        lines = fp.read_text(encoding="utf-8", errors="replace").splitlines()
    except Exception:
        return info, msgs

    def _hash_txt(s: str) -> str:
        return hashlib.sha1(s.encode("utf-8", errors="replace")).hexdigest()[:16]

    def _is_dual_stream_dup(role: str, txt: str, ts_val: float, stream_name: str) -> bool:
        h = _hash_txt(txt)
        for prev in reversed(msgs[-8:]):
            if prev.get("role") != role:
                continue
            if prev.get("_hash") == h and not prev.get("_paired") and prev.get("_stream") != stream_name:
                if abs(float(prev.get("timestamp") or 0) - float(ts_val or 0)) <= 5.0:
                    prev["_paired"] = True
                    return True
        return False

    def _attach_pending_reasoning(item: dict) -> None:
        nonlocal pending_reasoning
        if pending_reasoning:
            joined = "\n\n".join(x for x in pending_reasoning if x).strip()
            if joined:
                item["reasoning"] = (item.get("reasoning", "") + "\n\n" + joined).strip() if item.get("reasoning") else joined
            pending_reasoning = []

    for line in lines:
        line = line.strip()
        if not line:
            continue
        try:
            obj = json.loads(line)
        except Exception:
            continue
        if not isinstance(obj, dict):
            continue
        ts = _parse_ts(obj.get("timestamp")) or info["last_ts"]
        info["last_ts"] = max(info["last_ts"], ts)
        typ = obj.get("type")
        payload = obj.get("payload") if isinstance(obj.get("payload"), dict) else {}

        if typ == "session_meta":
            if payload.get("cwd"):
                info["cwd"] = _s(payload.get("cwd"))
            if payload.get("id"):
                info["id"] = _s(payload.get("id"))
        elif typ == "turn_context":
            if payload.get("cwd") and not info["cwd"]:
                info["cwd"] = _s(payload.get("cwd"))
            if payload.get("model"):
                info["model"] = _s(payload.get("model"))
        elif typ == "response_item":
            ptype = payload.get("type")
            if ptype == "message":
                role = _s(payload.get("role") or "")
                if role not in ("user", "assistant"):
                    continue
                parts = []
                for c in payload.get("content") or []:
                    if isinstance(c, dict):
                        ct = c.get("type")
                        if ct in ("input_text", "output_text", "text"):
                            t = _s(c.get("text"))
                            if t:
                                parts.append(t)
                        elif ct in ("input_image", "image"):
                            parts.append("[图片附件]")
                txt = "\n\n".join(parts).strip()
                if not txt or txt.startswith("# AGENTS.md") or txt.startswith("<environment_context>") or txt.startswith("<permissions instructions>"):
                    continue
                if role == "user" and not info["title"]:
                    info["title"] = sanitize_title(txt)
                if _is_dual_stream_dup(role, txt, ts, "response_item"):
                    if role == "assistant" and pending_reasoning:
                        for prev in reversed(msgs):
                            if prev.get("role") == "assistant" and prev.get("_hash") == _hash_txt(txt):
                                _attach_pending_reasoning(prev)
                                break
                    continue
                item = {
                    "role": role,
                    "content": txt,
                    "timestamp": ts,
                    "_stream": "response_item",
                    "_hash": _hash_txt(txt),
                    "_paired": False,
                }
                if role == "assistant":
                    _attach_pending_reasoning(item)
                _register_files_in_text(txt, base_cwd=info.get("cwd") or "")
                msgs.append(item)
            elif ptype == "reasoning":
                summary = payload.get("summary") or []
                r_parts = [_s(x.get("text")) for x in summary if isinstance(x, dict) and x.get("text")]
                if not r_parts and payload.get("text"):
                    r_parts.append(_s(payload.get("text")))
                rtxt = "\n".join(x for x in r_parts if x).strip()
                if rtxt:
                    pending_reasoning.append(rtxt)
            elif ptype in ("function_call", "custom_tool_call"):
                tname = _s(payload.get("name") or ptype)
                cid = _s(payload.get("call_id") or "")
                if cid:
                    call_name_by_id[cid] = tname
                raw_tool_inp = payload.get("arguments") or payload.get("input")
                tfiles = _extract_files_from_tool_args(tname, raw_tool_inp, base_cwd=info.get("cwd") or "")
                arg_sum = _summarize_args(raw_tool_inp)
                tc = {"name": tname}
                if arg_sum:
                    tc["summary"] = arg_sum
                item = {"role": "assistant", "content": "", "tool_calls": [tc], "timestamp": ts}
                if tfiles:
                    item["files"] = tfiles
                _attach_pending_reasoning(item)
                msgs.append(item)
            elif ptype == "local_shell_call":
                act = payload.get("action") if isinstance(payload.get("action"), dict) else {}
                cmd_val = act.get("command") or payload.get("command") or ""
                if isinstance(cmd_val, list):
                    cmd_str = " ".join(_s(x) for x in cmd_val)
                else:
                    cmd_str = _s(cmd_val)
                cid = _s(payload.get("call_id") or "")
                if cid:
                    call_name_by_id[cid] = "shell"
                tc = {"name": "shell"}
                if cmd_str.strip():
                    tc["summary"] = sanitize_title(cmd_str, 100)
                item = {"role": "assistant", "content": "", "tool_calls": [tc], "timestamp": ts}
                _attach_pending_reasoning(item)
                msgs.append(item)
            elif ptype == "web_search_call":
                act = payload.get("action") if isinstance(payload.get("action"), dict) else {}
                q_str = _s(act.get("query") or payload.get("query") or "")
                tc = {"name": "web_search"}
                if q_str.strip():
                    tc["summary"] = sanitize_title(q_str, 100)
                item = {"role": "assistant", "content": "", "tool_calls": [tc], "timestamp": ts}
                _attach_pending_reasoning(item)
                msgs.append(item)
            elif ptype in ("function_call_output", "custom_tool_call_output"):
                cid = _s(payload.get("call_id") or "")
                tname = call_name_by_id.get(cid, "ToolResult")
                out_raw = payload.get("output")
                if isinstance(out_raw, str):
                    out_txt = out_raw.strip()
                elif isinstance(out_raw, list):
                    out_txt = "\n".join(_s(x.get("text") if isinstance(x, dict) else x) for x in out_raw).strip()
                elif out_raw is not None:
                    try:
                        out_txt = json.dumps(out_raw, ensure_ascii=False)
                    except Exception:
                        out_txt = _s(out_raw).strip()
                else:
                    out_txt = ""
                if out_txt:
                    msgs.append({"role": "tool", "tool_name": tname, "content": out_txt, "timestamp": ts})
        elif typ == "event_msg":
            pt = payload.get("type")
            if pt == "user_message":
                txt = _s(payload.get("message")).strip()
                if txt and not _is_dual_stream_dup("user", txt, ts, "event_msg"):
                    if not info["title"]:
                        info["title"] = sanitize_title(txt)
                    _register_files_in_text(txt, base_cwd=info.get("cwd") or "")
                    msgs.append({
                        "role": "user",
                        "content": txt,
                        "timestamp": ts,
                        "_stream": "event_msg",
                        "_hash": _hash_txt(txt),
                        "_paired": False,
                    })
            elif pt == "agent_message":
                txt = _s(payload.get("message")).strip()
                if txt and not _is_dual_stream_dup("assistant", txt, ts, "event_msg"):
                    _register_files_in_text(txt, base_cwd=info.get("cwd") or "")
                    item = {
                        "role": "assistant",
                        "content": txt,
                        "timestamp": ts,
                        "_stream": "event_msg",
                        "_hash": _hash_txt(txt),
                        "_paired": False,
                    }
                    _attach_pending_reasoning(item)
                    msgs.append(item)
            elif pt == "agent_reasoning":
                rtxt = _s(payload.get("text") or payload.get("reasoning") or "").strip()
                if rtxt:
                    pending_reasoning.append(rtxt)

    if pending_reasoning:
        joined = "\n\n".join(x for x in pending_reasoning if x).strip()
        if joined:
            msgs.append({"role": "assistant", "content": "", "reasoning": joined, "timestamp": info["last_ts"]})

    clean_msgs = []
    for idx, m in enumerate(msgs, 1):
        m.pop("_stream", None)
        m.pop("_hash", None)
        m.pop("_paired", None)
        m["id"] = idx
        clean_msgs.append(m)

    info["_msg_count"] = len(clean_msgs)
    with CACHE_LOCK:
        if len(ROLLOUT_CACHE) > 800:
            for old_k in list(ROLLOUT_CACHE.keys())[:400]:
                ROLLOUT_CACHE.pop(old_k, None)
        ROLLOUT_CACHE[cache_key] = (st.st_mtime_ns, st.st_size, dict(info), [dict(m) for m in clean_msgs])
    if not include_messages:
        return dict(info), []
    return dict(info), [dict(m) for m in clean_msgs]


def _parse_local_backup(sid: str) -> list[dict]:
    fp = _local_sess_path(sid)
    if not fp or not fp.is_file():
        return []
    out = []
    for i, line in enumerate(fp.read_text("utf-8", errors="replace").splitlines(), 1):
        line = line.strip()
        if not line:
            continue
        try:
            o = json.loads(line)
            o["id"] = i
            out.append(o)
        except Exception:
            pass
    return out


def list_all_sessions() -> list[dict]:
    meta_map = _load_meta()
    threads = _read_db_threads()
    rollouts = _scan_rollout_files()
    all_ids = set(threads.keys()) | set(rollouts.keys())
    for sid, m in meta_map.items():
        if m.get("created_at") and _valid_sid(sid):
            all_ids.add(sid)

    out = []
    for sid in all_ids:
        if not _valid_sid(sid):
            continue
        t = threads.get(sid) or {}
        rp = _s(t.get("rollout_path"))
        fp = Path(rp) if rp and Path(rp).is_file() else rollouts.get(sid)
        m = meta_map.get(sid) or {}
        r_info, _ = _parse_rollout_jsonl(fp, include_messages=False) if (fp and fp.is_file()) else ({}, [])
        r_cnt = int(r_info.get("_msg_count") or 0)
        local_msgs = _parse_local_backup(sid)
        if r_cnt and local_msgs:
            with JOBS_LOCK:
                is_running = sid in SESSION_JOB
            if not is_running and r_cnt >= len(local_msgs):
                _retire_local_backup(sid)
                local_msgs = []
        msg_cnt = r_cnt if r_cnt else len(local_msgs)
        if not msg_cnt and not t and not m.get("created_at"):
            continue
        title = _s(m.get("title") or t.get("title") or t.get("first_user_message") or r_info.get("title") or f"Codex 会话 {sid[:8]}")
        cwd = _s(m.get("cwd") or t.get("cwd") or r_info.get("cwd") or DEFAULT_CWD)
        model = _s(m.get("model") or t.get("model") or r_info.get("model") or get_cfg_val("CODEX_DEFAULT_MODEL", "gpt-5.4") or "gpt-5.4")
        effort = _s(m.get("effort") or t.get("reasoning_effort") or get_cfg_val("CODEX_DEFAULT_EFFORT", "high") or "high")
        last_ts = max(
            _parse_ts(t.get("updated_at")),
            float(r_info.get("last_ts") or 0),
            float(m.get("updated_at") or m.get("created_at") or 0),
        )
        out.append({
            "id": sid,
            "title": sanitize_title(title, 100) or f"Codex 会话 {sid[:8]}",
            "source": "codex",
            "cwd": cwd,
            "model": model,
            "effort": effort,
            "last_activity_at": last_ts,
            "message_count": msg_cnt,
            "pinned": bool(m.get("pinned", t.get("is_pinned", False))),
            "archived": bool(m.get("archived", t.get("archived", False))),
        })
    out.sort(key=lambda x: (1 if x.get("pinned") else 0, float(x.get("last_activity_at") or 0)), reverse=True)
    return out


def get_session(sid: str, include_messages: bool = True) -> dict | None:
    if not _valid_sid(sid):
        return None
    threads = _read_db_threads()
    rollouts = _scan_rollout_files()
    t = threads.get(sid) or {}
    rp = _s(t.get("rollout_path"))
    fp = Path(rp) if rp and Path(rp).is_file() else rollouts.get(sid)
    meta = _load_meta().get(sid) or {}
    if not t and not fp and not meta.get("created_at"):
        return None
    r_info, r_msgs = _parse_rollout_jsonl(fp) if (fp and fp.is_file()) else ({}, [])
    local_msgs = _parse_local_backup(sid)
    if r_msgs and local_msgs:
        with JOBS_LOCK:
            is_running = sid in SESSION_JOB
        if not is_running and len(r_msgs) >= len(local_msgs):
            _retire_local_backup(sid)
            local_msgs = []
    msgs = r_msgs if r_msgs else local_msgs
    title = _s(meta.get("title") or t.get("title") or t.get("first_user_message") or r_info.get("title") or f"Codex 会话 {sid[:8]}")
    cwd = _s(meta.get("cwd") or t.get("cwd") or r_info.get("cwd") or DEFAULT_CWD)
    model = _s(meta.get("model") or t.get("model") or r_info.get("model") or get_cfg_val("CODEX_DEFAULT_MODEL", "gpt-5.4") or "gpt-5.4")
    effort = _s(meta.get("effort") or t.get("reasoning_effort") or get_cfg_val("CODEX_DEFAULT_EFFORT", "high") or "high")
    last_ts = max(_parse_ts(t.get("updated_at")), float(r_info.get("last_ts") or 0), float(meta.get("updated_at") or 0))
    return {
        "id": sid,
        "title": sanitize_title(title, 100) or f"Codex 会话 {sid[:8]}",
        "source": "codex",
        "cwd": cwd,
        "model": model,
        "effort": effort,
        "last_activity_at": last_ts,
        "message_count": len(msgs),
        "pinned": bool(meta.get("pinned", t.get("is_pinned", False))),
        "archived": bool(meta.get("archived", t.get("archived", False))),
        "messages": msgs if include_messages else [],
    }


def get_models_payload() -> dict:
    default_model = get_cfg_val("CODEX_DEFAULT_MODEL", "gpt-5.4").strip() or "gpt-5.4"
    default_effort = get_cfg_val("CODEX_DEFAULT_EFFORT", "high").strip() or "high"
    raw_groups = [
        {
            "id": "codex-official",
            "label": "OpenAI Codex 官方模型",
            "provider": "openai",
            "models": [
                {"id": "gpt-5.4", "label": "GPT-5.4 (最新通用旗舰)"},
                {"id": "gpt-5.3-codex", "label": "GPT-5.3-Codex (编码专用主力)"},
                {"id": "gpt-5.2-codex", "label": "GPT-5.2-Codex"},
                {"id": "gpt-5.1-codex-max", "label": "GPT-5.1-Codex-Max"},
                {"id": "o3", "label": "o3 (高难度推理)"},
                {"id": "o4-mini", "label": "o4-mini (轻量高速)"},
            ],
        }
    ]
    custom_raw = get_cfg_val("CODEX_CUSTOM_MODELS", "").strip()
    if custom_raw:
        cmodels = [{"id": x.strip(), "label": x.strip()} for x in custom_raw.split(",") if x.strip()]
        if cmodels:
            raw_groups.append({"id": "custom", "label": "自定义 / 中转模型", "provider": "custom", "models": cmodels})

    groups = []
    flat = []
    for g in raw_groups:
        models_norm = []
        for m in g["models"]:
            mid = m["id"]
            item = {"id": mid, "key": mid, "model": mid, "label": m["label"]}
            models_norm.append(item)
            flat.append({"id": mid, "key": mid, "model": mid, "label": m["label"], "provider": g["provider"]})
        groups.append({
            "id": g["id"],
            "label": g["label"],
            "name": g["label"],
            "provider": g["provider"],
            "models": models_norm,
        })

    efforts = [
        {"id": "low", "value": "low", "label": "Low · 快速"},
        {"id": "medium", "value": "medium", "label": "Medium · 均衡"},
        {"id": "high", "value": "high", "label": "High · 推荐"},
        {"id": "xhigh", "value": "xhigh", "label": "XHigh · 极限深度"},
    ]
    return {
        "groups": groups,
        "models": flat,
        "default": default_model,
        "efforts": efforts,
        "effort_levels": efforts,
        "default_effort": default_effort,
        "current_effort": default_effort,
    }


def list_workspaces() -> list[dict]:
    dirs = []
    seen = set()

    def add_dir(p: str):
        p = (p or "").strip()
        if not p or not os.path.isdir(p):
            return
        k = os.path.normcase(os.path.abspath(p))
        if k not in seen:
            seen.add(k)
            dirs.append({"path": p, "label": Path(p).name or p})

    add_dir(DEFAULT_CWD)
    for s in list_all_sessions():
        add_dir(s.get("cwd") or "")
    for extra in (DEFAULT_CWD, str(Path.home()), str(Path.home() / "Projects")):
        add_dir(extra)
    return dirs[:30]


def _allowed_workspace_roots() -> list[Path]:
    now = time.time()
    with _WORKSPACE_ROOTS_LOCK:
        if now - _WORKSPACE_ROOTS_CACHE["ts"] < 20.0 and _WORKSPACE_ROOTS_CACHE["roots"]:
            roots = list(_WORKSPACE_ROOTS_CACHE["roots"])
        else:
            roots = []
    if roots:
        seen = {os.path.normcase(str(r)) for r in roots}
        with JOBS_LOCK:
            for j in JOBS.values():
                p = (j.get("cwd") or "").strip()
                if not p:
                    continue
                try:
                    rp = Path(p).resolve()
                    if rp.is_dir():
                        k = os.path.normcase(str(rp))
                        if k not in seen:
                            seen.add(k)
                            roots.append(rp)
                except Exception:
                    pass
        return roots

    roots = [UPLOADS_DIR.resolve()]
    seen = {os.path.normcase(str(roots[0]))}

    def add_root(p: str):
        p = (p or "").strip()
        if not p:
            return
        try:
            rp = Path(p).resolve()
            if not rp.is_dir():
                return
            k = os.path.normcase(str(rp))
            if k not in seen:
                seen.add(k)
                roots.append(rp)
        except Exception:
            pass

    add_root(DEFAULT_CWD)
    for extra_dir in _user_common_dirs():
        add_root(extra_dir)
    for w in list_workspaces():
        add_root(w["path"] if isinstance(w, dict) else w)
    with _WORKSPACE_ROOTS_LOCK:
        _WORKSPACE_ROOTS_CACHE["ts"] = now
        _WORKSPACE_ROOTS_CACHE["roots"] = list(roots)
    with JOBS_LOCK:
        for j in JOBS.values():
            add_root(j.get("cwd") or "")
    return roots


def _is_sensitive_path(fp: Path) -> bool:
    if _is_system_blocked_path(fp):
        return True
    name_low = fp.name.lower()
    if name_low in SENSITIVE_EXACT or name_low.startswith(".env"):
        return True
    if "credentials" in name_low:
        return True
    if name_low.startswith("state_5.sqlite"):
        return True
    if name_low.startswith("id_rsa") or name_low.startswith("id_ed25519"):
        return True
    if fp.suffix.lower() in SENSITIVE_EXT:
        return True
    for part in fp.parts:
        pl = part.lower()
        if pl in (".git", ".ssh", ".gnupg", ".aws"):
            return True
    return False


# -------------------------------- SSE 事件广播中心

def _publish_sse(sid: str, event_name: str, data: dict) -> None:
    payload = f"event: {event_name}\ndata: {json.dumps(data, ensure_ascii=False)}\n\n".encode("utf-8")
    with SSE_LOCK:
        subs = list(STREAM_SUBS.get(sid) or [])
    for q_sub in subs:
        try:
            q_sub.put_nowait(payload)
        except queue.Full:
            if event_name == "session.idle":
                try:
                    q_sub.get_nowait()
                    q_sub.put_nowait(payload)
                except Exception:
                    pass
        except Exception:
            pass


# -------------------------------- 进程树清理与任务调度

def kill_proc_tree(pid: int | None) -> None:
    if not pid or pid <= 0:
        return
    try:
        if os.name == "nt":
            subprocess.run(
                ["taskkill", "/F", "/T", "/PID", str(pid)],
                capture_output=True,
                creationflags=subprocess.CREATE_NO_WINDOW,
                timeout=10,
            )
        else:
            os.kill(pid, 9)
    except Exception:
        pass


def _prune_old_jobs_locked() -> None:
    now = time.time()
    finished = [
        (jid, j.get("ended_at") or 0)
        for jid, j in JOBS.items()
        if j.get("status") in ("done", "error", "aborted") and j.get("ended_at")
    ]
    for jid, ended in finished:
        if now - ended > 3600:
            JOBS.pop(jid, None)
    if len(JOBS) > 200:
        finished.sort(key=lambda x: x[1])
        for jid, _ in finished[: len(JOBS) - 200]:
            JOBS.pop(jid, None)


# -------------------------------- CLI 执行与流式转发

def _build_prompt(text: str, file_path: str = "") -> str:
    parts = []
    if text and text.strip():
        parts.append(text.strip())
    if file_path and os.path.isfile(file_path):
        parts.append(f"[用户附带了文件，请先读取该路径分析: {file_path}]")
    return "\n\n".join(parts) if parts else "请查看我附带的图片/文件并分析。"


def run_turn(session_id: str, text: str, job_id: str, is_new: bool = False,
             cwd: str | None = None, image: str = "", file_path: str = "",
             model: str | None = None, effort: str | None = None) -> None:
    meta = _load_meta().get(session_id) or {}
    run_cwd = cwd or meta.get("cwd") or DEFAULT_CWD
    if not os.path.isdir(run_cwd):
        run_cwd = DEFAULT_CWD
    run_model = (model or meta.get("model") or get_cfg_val("CODEX_DEFAULT_MODEL", "")).strip()
    run_effort = (effort or meta.get("effort") or get_cfg_val("CODEX_DEFAULT_EFFORT", "")).strip()

    with JOBS_LOCK:
        job = JOBS[job_id]
        job["cwd"] = run_cwd

    prompt = _build_prompt(text, file_path)
    env = os.environ.copy()
    env.update(_get_env_map())
    env.setdefault("PYTHONUTF8", "1")

    if is_new:
        cmd = list(CODEX_CMD) + [
            "exec",
            "--json",
            "--skip-git-repo-check",
            "--dangerously-bypass-approvals-and-sandbox",
        ]
        if os.path.isdir(run_cwd):
            cmd += ["-C", run_cwd]
        if run_model:
            cmd += ["-m", run_model]
        if run_effort in ("low", "medium", "high", "xhigh"):
            cmd += ["-c", f'model_reasoning_effort="{run_effort}"']
        if image and os.path.isfile(image):
            cmd += ["-i", image]
        cmd.append("-")
    else:
        cmd = list(CODEX_CMD) + [
            "exec",
            "resume",
            "--json",
            "--skip-git-repo-check",
            "--dangerously-bypass-approvals-and-sandbox",
            "--all",
        ]
        if run_model:
            cmd += ["-m", run_model]
        if run_effort in ("low", "medium", "high", "xhigh"):
            cmd += ["-c", f'model_reasoning_effort="{run_effort}"']
        if image and os.path.isfile(image):
            cmd += ["-i", image]
        cmd += [session_id, "-"]

    target_sid = session_id
    if not is_new:
        _append_local_msg(target_sid, "user", prompt)
    stream_msg_id = f"live_{job_id}"
    answer_parts: dict[str, str] = {}
    answer_order: list[str] = []
    reason_parts: dict[str, str] = {}
    reason_order: list[str] = []
    tool_list = []
    proc = None
    timeout_timer = None

    log(f"job {job_id} start sid={target_sid} new={is_new} model={run_model or 'default'} cwd={run_cwd}")
    try:
        with JOBS_LOCK:
            if job.get("aborted"):
                raise InterruptedError("任务已中止")

        kwargs = {
            "cwd": run_cwd,
            "env": env,
            "stdin": subprocess.PIPE,
            "stdout": subprocess.PIPE,
            "stderr": subprocess.PIPE,
        }
        if os.name == "nt":
            kwargs["creationflags"] = subprocess.CREATE_NO_WINDOW
        proc = subprocess.Popen(cmd, **kwargs)
        with JOBS_LOCK:
            job["pid"] = proc.pid
            aborted_early = bool(job.get("aborted"))
        if aborted_early:
            kill_proc_tree(proc.pid)
            raise InterruptedError("任务已中止")

        def _on_timeout():
            with JOBS_LOCK:
                job["timed_out"] = True
            log(f"job {job_id} timeout after {JOB_TIMEOUT}s, killing tree pid={proc.pid}")
            kill_proc_tree(proc.pid)

        timeout_timer = threading.Timer(JOB_TIMEOUT, _on_timeout)
        timeout_timer.daemon = True
        timeout_timer.start()

        # 通过 stdin 传入 prompt，支持 '-' 前缀与长文本
        try:
            if proc.stdin:
                proc.stdin.write(prompt.encode("utf-8"))
                proc.stdin.flush()
                proc.stdin.close()
        except (BrokenPipeError, OSError):
            pass

        err_buf: list[str] = []

        def _drain_err():
            if not proc.stderr:
                return
            for rl in iter(proc.stderr.readline, b""):
                err_buf.append(_s(rl).strip())

        t_err = threading.Thread(target=_drain_err, daemon=True)
        t_err.start()

        err_msg = ""
        if proc.stdout:
            for raw_line in iter(proc.stdout.readline, b""):
                with JOBS_LOCK:
                    if job.get("aborted") or job.get("timed_out"):
                        break
                line = _s(raw_line).strip()
                if not line:
                    continue
                try:
                    ev = json.loads(line)
                except Exception:
                    continue
                if not isinstance(ev, dict):
                    continue
                etype = ev.get("type")
                if etype == "thread.started" and ev.get("thread_id"):
                    real_sid = _s(ev.get("thread_id")).strip()
                    if real_sid and _valid_sid(real_sid):
                        target_sid = real_sid
                        with JOBS_LOCK:
                            job["session_id"] = real_sid
                            SESSION_JOB[real_sid] = job_id
                        if is_new:
                            _update_meta(
                                real_sid,
                                created_at=time.time(),
                                updated_at=time.time(),
                                title=sanitize_title(text) or "Codex 新对话",
                                cwd=run_cwd,
                                model=run_model or "gpt-5.4",
                                effort=run_effort or "high",
                            )
                            _append_local_msg(real_sid, "user", prompt)
                        else:
                            _update_meta(real_sid, updated_at=time.time())
                elif etype in ("item.started", "item.updated", "item.completed"):
                    item = ev.get("item") or {}
                    itype = item.get("type")
                    iid = _s(item.get("id") or itype or "part")
                    txt = _s(item.get("text"))
                    if itype == "agent_message" and txt:
                        if iid not in answer_parts:
                            answer_order.append(iid)
                        answer_parts[iid] = txt
                        _publish_sse(target_sid, "message.part.updated", {
                            "type": "message.part.updated",
                            "properties": {"part": {"id": f"txt_{iid}", "messageID": stream_msg_id, "type": "text", "text": txt}},
                        })
                    elif itype == "reasoning" and txt:
                        if iid not in reason_parts:
                            reason_order.append(iid)
                        reason_parts[iid] = txt
                        _publish_sse(target_sid, "message.part.updated", {
                            "type": "message.part.updated",
                            "properties": {"part": {"id": f"rsn_{iid}", "messageID": stream_msg_id, "type": "reasoning", "text": txt}},
                        })
                    elif itype in ("command_execution", "mcp_tool_call", "file_change", "web_search"):
                        tname = _s(item.get("command") or item.get("tool") or item.get("query") or itype)[:60]
                        status_val = "completed" if etype == "item.completed" else "running"
                        _publish_sse(target_sid, "message.part.updated", {
                            "type": "message.part.updated",
                            "properties": {"part": {
                                "id": f"tool_{iid}", "messageID": stream_msg_id,
                                "type": "tool", "tool": tname, "status": status_val,
                            }},
                        })
                        if etype == "item.completed":
                            tool_list.append({"name": tname})
                elif etype in ("error", "turn.failed"):
                    err_obj = ev.get("error") or {}
                    err_msg = _s(ev.get("message") or (err_obj.get("message") if isinstance(err_obj, dict) else err_obj))

        try:
            rc = proc.wait(timeout=15)
        except subprocess.TimeoutExpired:
            kill_proc_tree(proc.pid)
            rc = -1
        t_err.join(timeout=2)

        final_answer = "\n\n".join(answer_parts[k] for k in answer_order if answer_parts.get(k)).strip()
        final_reason = "\n\n".join(reason_parts[k] for k in reason_order if reason_parts.get(k)).strip()

        with JOBS_LOCK:
            was_aborted = bool(job.get("aborted"))
            was_timed_out = bool(job.get("timed_out"))

        if was_aborted:
            with JOBS_LOCK:
                job["status"] = "aborted"
                job["error"] = "已中止"
        elif was_timed_out:
            with JOBS_LOCK:
                job["status"] = "error"
                job["error"] = f"Codex 执行超过 {JOB_TIMEOUT} 秒超时"
        elif err_msg or rc != 0:
            detail = err_msg or "\n".join(x for x in err_buf if x)[-600:] or f"退出码 {rc}"
            low = detail.lower()
            if "not logged in" in low or "unauthorized" in low or "api key" in low:
                detail = f"Codex 尚未完成登录或未配置 OPENAI_API_KEY（请在本机运行 codex login 或在 .env 中填写 OPENAI_API_KEY）。原始信息：{detail}"
            with JOBS_LOCK:
                job["status"] = "error"
                job["error"] = detail
        else:
            if final_answer or final_reason or tool_list:
                _append_local_msg(target_sid, "assistant", final_answer, reasoning=final_reason, tool_calls=tool_list or None)
            _update_meta(target_sid, updated_at=time.time())
            with JOBS_LOCK:
                job["status"] = "done"

        if is_new and job["status"] != "done":
            rollouts = _scan_rollout_files()
            if target_sid not in rollouts and not _parse_local_backup(target_sid):
                _delete_meta(target_sid)

        _publish_sse(target_sid, "session.idle", {"type": "session.idle", "properties": {"sessionID": target_sid}})
        log(f"job {job_id} finished status={job['status']} sid={target_sid}")
    except InterruptedError:
        with JOBS_LOCK:
            job["status"] = "aborted"
            job["error"] = "已中止"
        if is_new and target_sid not in _scan_rollout_files() and not _parse_local_backup(target_sid):
            _delete_meta(target_sid)
        _publish_sse(target_sid, "session.idle", {"type": "session.idle", "properties": {"sessionID": target_sid}})
        log(f"job {job_id} aborted sid={target_sid}")
    except Exception as exc:
        with JOBS_LOCK:
            job["status"] = "error"
            job["error"] = str(exc)
        if is_new and target_sid not in _scan_rollout_files() and not _parse_local_backup(target_sid):
            _delete_meta(target_sid)
        _publish_sse(target_sid, "session.idle", {"type": "session.idle", "properties": {"sessionID": target_sid}})
        log(f"job {job_id} exception: {exc}")
    finally:
        if timeout_timer:
            timeout_timer.cancel()
        with JOBS_LOCK:
            job["ended_at"] = time.time()
            job["pid"] = None
            if SESSION_JOB.get(session_id) == job_id:
                SESSION_JOB.pop(session_id, None)
            if SESSION_JOB.get(target_sid) == job_id:
                SESSION_JOB.pop(target_sid, None)
            _prune_old_jobs_locked()
        _pump_queue()


def _pump_queue() -> None:
    global ACTIVE_COUNT
    with JOBS_LOCK:
        ACTIVE_COUNT = max(0, ACTIVE_COUNT - 1)
        remaining = list(QUEUED_JOBS)
        QUEUED_JOBS.clear()
        for item in remaining:
            sid = item["session_id"]
            if ACTIVE_COUNT < MAX_JOBS and sid not in SESSION_JOB:
                ACTIVE_COUNT += 1
                SESSION_JOB[sid] = item["job_id"]
                JOBS[item["job_id"]]["status"] = "running"
                threading.Thread(
                    target=run_turn,
                    args=(sid, item["text"], item["job_id"]),
                    kwargs={
                        "is_new": item["is_new"], "cwd": item["cwd"],
                        "image": item["image"], "file_path": item["file_path"],
                        "model": item["model"], "effort": item["effort"],
                    },
                    daemon=True,
                ).start()
            else:
                QUEUED_JOBS.append(item)


def enqueue_job(session_id: str, text: str, is_new: bool = False, cwd: str | None = None,
                image: str = "", file_path: str = "", model: str | None = None,
                effort: str | None = None) -> tuple[str, bool]:
    global ACTIVE_COUNT
    job_id = secrets.token_hex(8)
    with JOBS_LOCK:
        JOBS[job_id] = {
            "id": job_id,
            "session_id": None if is_new else session_id,
            "status": "running",
            "error": None,
            "started_at": time.time(),
            "ended_at": None,
            "pid": None,
            "aborted": False,
            "timed_out": False,
            "cwd": cwd or "",
        }
        if ACTIVE_COUNT >= MAX_JOBS or session_id in SESSION_JOB:
            JOBS[job_id]["status"] = "queued"
            QUEUED_JOBS.append({
                "job_id": job_id, "session_id": session_id, "text": text,
                "is_new": is_new, "cwd": cwd, "image": image, "file_path": file_path,
                "model": model, "effort": effort,
            })
            return job_id, True
        ACTIVE_COUNT += 1
        SESSION_JOB[session_id] = job_id
    threading.Thread(
        target=run_turn,
        args=(session_id, text, job_id),
        kwargs={"is_new": is_new, "cwd": cwd, "image": image, "file_path": file_path, "model": model, "effort": effort},
        daemon=True,
    ).start()
    return job_id, False


def abort_session_jobs(sid: str) -> tuple[bool, str | None]:
    pid_to_kill = None
    jid_found = None
    with JOBS_LOCK:
        kept = []
        for item in QUEUED_JOBS:
            if item.get("session_id") == sid or JOBS.get(item.get("job_id", ""), {}).get("session_id") == sid:
                qjid = item.get("job_id")
                if qjid and qjid in JOBS:
                    JOBS[qjid]["aborted"] = True
                    JOBS[qjid]["status"] = "aborted"
                    JOBS[qjid]["ended_at"] = time.time()
                    jid_found = jid_found or qjid
            else:
                kept.append(item)
        QUEUED_JOBS[:] = kept

        jid = SESSION_JOB.get(sid)
        if not jid:
            for k_jid, j in JOBS.items():
                if j.get("session_id") == sid and j.get("status") == "running":
                    jid = k_jid
                    break
        if jid and jid in JOBS:
            j = JOBS[jid]
            j["aborted"] = True
            pid_to_kill = j.get("pid")
            jid_found = jid
    if pid_to_kill:
        kill_proc_tree(pid_to_kill)
    return bool(jid_found), jid_found


# -------------------------------- HTTP Handler

class _PayloadTooLarge(Exception):
    pass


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
    server_version = "CodexWebRemote/1.1"

    def setup(self):
        super().setup()
        try:
            self.connection.settimeout(30.0)
        except Exception:
            pass

    def log_message(self, format, *args):
        pass

    def log_error(self, fmt, *args):
        if "Request timed out:" in fmt and args and isinstance(args[0], TimeoutError):
            return
        super().log_error(fmt, *args)

    def _client_ip(self) -> str:
        peer = self.client_address[0] if self.client_address else "unknown"
        if peer in ("127.0.0.1", "::1"):
            xff = (self.headers.get("X-Forwarded-For") or "").split(",")[0].strip()
            if xff:
                return xff
        return peer

    def _is_https(self) -> bool:
        proto = (self.headers.get("X-Forwarded-Proto") or "").split(",")[0].strip().lower()
        return proto == "https"

    def _cookie_attrs(self) -> str:
        attrs = "Path=/; HttpOnly; SameSite=Lax"
        if self._is_https():
            attrs += "; Secure"
        return attrs

    def _send(self, code: int, body: bytes, ctype: str, extra: dict | None = None, cache_control: str = "no-store"):
        extra_dict = dict(extra or {})
        extra_keys_lower = {k.lower() for k in extra_dict}
        if code == 304:
            self.send_response(304)
            self.send_header("X-Content-Type-Options", "nosniff")
            self.send_header("Referrer-Policy", "same-origin")
            self.send_header("Cache-Control", cache_control)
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
        self.send_header("Cache-Control", cache_control)
        for k, v in extra_dict.items():
            self.send_header(k, v)
        if getattr(self, "command", "") == "POST" and not getattr(self, "_body_consumed", False):
            try:
                cl = int(self.headers.get("Content-Length") or "0")
            except ValueError:
                cl = 0
            if cl > 0:
                self.close_connection = True
                self.send_header("Connection", "close")
        self.end_headers()
        if getattr(self, "_head", False):
            return
        try:
            self.wfile.write(body)
        except (BrokenPipeError, ConnectionResetError, OSError):
            pass

    def _json(self, code: int, obj, extra: dict | None = None):
        self._send(code, json.dumps(obj, ensure_ascii=False).encode("utf-8"), "application/json; charset=utf-8", extra)

    def _path(self) -> tuple[str, str]:
        p = urllib.parse.urlsplit(self.path)
        return normalize_path(urllib.parse.unquote(p.path)), p.query

    def _origin_ok(self) -> bool:
        sfs = (self.headers.get("Sec-Fetch-Site") or "").strip().lower()
        if sfs in ("cross-site",):
            return False
        origin = (self.headers.get("Origin") or "").strip()
        if not origin:
            return True
        host = (self.headers.get("X-Forwarded-Host") or self.headers.get("Host") or "").strip().lower()
        try:
            return urllib.parse.urlsplit(origin).netloc.lower() == host
        except Exception:
            return False

    def _authed(self) -> bool:
        raw = self.headers.get("Cookie") or ""
        c = http.cookies.SimpleCookie()
        try:
            c.load(raw)
        except Exception:
            return False
        if COOKIE_NAME not in c:
            return False
        cfg = load_auth_cfg()
        if check_cookie(cfg, c[COOKIE_NAME].value):
            self._user = cfg["username"]
            return True
        return False

    def _require_auth(self) -> bool:
        if self._authed():
            return True
        self._json(401, {"error": "未登录或登录已过期"})
        return False

    def _read_body(self) -> dict:
        try:
            n = int(self.headers.get("Content-Length") or "0")
        except ValueError:
            return {}
        if n > MAX_BODY_BYTES:
            raise _PayloadTooLarge()
        if n <= 0:
            self._body_consumed = True
            return {}
        try:
            extended_timeout = n > 1_000_000
            if extended_timeout:
                try:
                    self.connection.settimeout(120.0)
                except Exception:
                    pass
            try:
                raw = self.rfile.read(n)
            finally:
                if extended_timeout:
                    try:
                        self.connection.settimeout(30.0)
                    except Exception:
                        pass
            self._body_consumed = True
            return json.loads(raw.decode("utf-8"))
        except Exception:
            return {}

    def do_HEAD(self):
        self._head = True
        try:
            self._handle_get()
        finally:
            self._head = False

    def do_GET(self):
        self._head = False
        self._handle_get()

    def _handle_get(self):
        path, query = self._path()
        if path == "/api/health":
            return self._json(200, {"ok": True, "time": time.time(), "mode": "codex"})
        if path == "/api/me":
            if not self._require_auth():
                return
            return self._json(200, {"user": getattr(self, "_user", ""), "status": get_status_info()})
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
        self._body_consumed = False
        path, _ = self._path()
        if path == "/api/login":
            return self._login()
        if not self._require_auth():
            return
        if not self._origin_ok():
            return self._json(403, {"error": "跨站请求被拒绝"})
        if self.headers.get("X-Codex-Web") != "1":
            return self._json(403, {"error": "缺少请求头校验"})
        if path == "/api/logout":
            return self._json(200, {"ok": True},
                              extra={"Set-Cookie": f"{COOKIE_NAME}=; Max-Age=0; {self._cookie_attrs()}"})
        try:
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
        if path.startswith("/api/sessions/") and path.endswith("/archive"):
            return self._api_archive(path, body)
        if path.startswith("/api/sessions/") and path.endswith("/pin"):
            return self._api_pin(path, body)
        if path.startswith("/api/sessions/") and path.endswith("/model"):
            return self._api_switch_model(path, body)
        if path.startswith("/api/sessions/") and path.endswith("/reasoning"):
            return self._api_switch_effort(path, body)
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
        if name.endswith(".min.js") or name.endswith(".min.css") or name in ("icon-192.png", "icon-512.png"):
            cc = "public, max-age=86400"
        else:
            cc = "no-cache"
        st = fp.stat()
        etag = f'W/"{st.st_mtime_ns:x}-{st.st_size:x}"'
        if _etag_matches(self.headers.get("If-None-Match") or "", etag):
            return self._send(304, b"", ctype, extra={"ETag": etag}, cache_control=cc)
        self._send(200, fp.read_bytes(), ctype, extra={"ETag": etag}, cache_control=cc)

    def _login(self):
        if not self._origin_ok():
            return self._json(403, {"error": "跨站请求被拒绝"})
        ip = self._client_ip()
        now = time.time()
        with LOGIN_LOCK:
            hist = [t for t in LOGIN_FAILS.get(ip, []) if now - t < LOGIN_WINDOW_SEC]
            if hist:
                LOGIN_FAILS[ip] = hist
            else:
                LOGIN_FAILS.pop(ip, None)
            if len(hist) >= LOGIN_MAX_FAILS:
                return self._json(429, {"error": "登录失败次数过多，请 60 秒后再试"})
        try:
            body = self._read_body()
        except _PayloadTooLarge:
            return self._json(413, {"error": "请求体过大"})
        cfg = load_auth_cfg()
        username = _s(body.get("username"))
        password = _s(body.get("password"))
        if not verify_password(cfg, username, password):
            with LOGIN_LOCK:
                LOGIN_FAILS.setdefault(ip, []).append(time.time())
            time.sleep(0.5)
            return self._json(401, {"error": "用户名或密码错误"})
        with LOGIN_LOCK:
            LOGIN_FAILS.pop(ip, None)
        cookie = make_cookie(cfg, username)
        return self._json(
            200, {"ok": True, "user": username},
            extra={"Set-Cookie": f"{COOKIE_NAME}={cookie}; Max-Age={COOKIE_TTL}; {self._cookie_attrs()}"},
        )

    def _api_get(self, path: str, query: str):
        qs = urllib.parse.parse_qs(query)
        q = lambda key, default=None: (qs.get(key) or [default])[0]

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
            filtered = []
            for s in all_s:
                if source == "archived" and not s["archived"]:
                    continue
                if source == "chats" and s["archived"]:
                    continue
                if source not in ("archived", "chats", "all") and (s["archived"] or (s.get("cwd") or "").lower() != source.lower()):
                    continue
                if kw:
                    hay = f"{s['title']} {s['cwd']} {s['id']}".lower()
                    if kw not in hay:
                        full = get_session(s["id"], include_messages=True)
                        if not full or not any(kw in (m.get("content") or "").lower() for m in full["messages"]):
                            continue
                filtered.append(s)
            return self._json(200, {"sessions": filtered[offset:offset + limit], "total": len(filtered)})

        m = re.fullmatch(r"/api/sessions/([^/]+)/events", path)
        if m:
            if not _valid_sid(m.group(1)):
                return self._json(400, {"error": "会话 ID 无效"})
            return self._api_session_events(m.group(1))

        m = re.fullmatch(r"/api/sessions/([^/]+)/messages", path)
        if m:
            sid = m.group(1)
            if not _valid_sid(sid):
                return self._json(400, {"error": "会话 ID 无效"})
            tail = max(1, min(qi("tail", 100), 500))
            before = qi("before", None) if q("before") is not None else None
            since = qi("since", None) if q("since") is not None else None
            sess = get_session(sid, include_messages=True)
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
                "session": {k: sess[k] for k in ("id", "title", "source", "cwd", "model", "effort", "last_activity_at", "message_count", "pinned", "archived")},
                "messages": out_msgs,
                "has_more_before": has_more,
            })

        m = re.fullmatch(r"/api/sessions/([^/]+)/messages/(\d+)", path)
        if m:
            sid, mid = m.group(1), int(m.group(2))
            if not _valid_sid(sid):
                return self._json(400, {"error": "会话 ID 无效"})
            sess = get_session(sid, include_messages=True)
            if not sess:
                return self._json(404, {"error": "会话不存在"})
            msg = next((x for x in sess["messages"] if x["id"] == mid), None)
            return self._json(200, {"message": msg}) if msg else self._json(404, {"error": "消息不存在"})

        m = re.fullmatch(r"/api/jobs/([0-9a-f]+)", path)
        if m:
            with JOBS_LOCK:
                job = JOBS.get(m.group(1))
                snap = {k: job.get(k) for k in ("id", "session_id", "status", "error", "started_at", "ended_at")} if job else None
            if not snap:
                return self._json(404, {"error": "任务不存在"})
            return self._json(200, snap)

        if path == "/api/file" or path.startswith("/api/file/"):
            fp = q("path", "")
            if not fp and path.startswith("/api/file/"):
                sub = urllib.parse.unquote(path[len("/api/file/"):]).lstrip("/\\")
                if not sub:
                    return self._json(404, {"error": "文件不存在"})
                uploads_root = UPLOADS_DIR.resolve()
                try:
                    cand = (uploads_root / sub).resolve()
                    cand.relative_to(uploads_root)
                except ValueError:
                    return self._json(403, {"error": "非法文件路径"})
                fp = str(cand)
            return self._api_file(fp, q("download", ""))

        if path == "/api/models":
            return self._json(200, get_models_payload())

        if path == "/api/workspaces":
            return self._json(200, {"workspaces": list_workspaces(), "default": DEFAULT_CWD})

        return self._json(404, {"error": "接口不存在"})

    def _api_session_events(self, sid: str):
        try:
            self.connection.settimeout(None)
        except Exception:
            pass
        self.send_response(200)
        self.send_header("Content-Type", "text/event-stream; charset=utf-8")
        self.send_header("Cache-Control", "no-cache, no-transform")
        self.send_header("X-Accel-Buffering", "no")
        self.send_header("Connection", "close")
        self.end_headers()
        if getattr(self, "_head", False):
            return
        q_sub: queue.Queue = queue.Queue(maxsize=256)
        with SSE_LOCK:
            STREAM_SUBS.setdefault(sid, []).append(q_sub)
        try:
            self.wfile.write(f"event: meta\ndata: {json.dumps({'sessionId': sid})}\n\n".encode("utf-8"))
            self.wfile.flush()
            while True:
                try:
                    chunk = q_sub.get(timeout=15.0)
                    self.wfile.write(chunk)
                    self.wfile.flush()
                except queue.Empty:
                    self.wfile.write(b": keepalive\n\n")
                    self.wfile.flush()
        except (BrokenPipeError, ConnectionResetError, OSError):
            pass
        finally:
            with SSE_LOCK:
                subs = STREAM_SUBS.get(sid)
                if subs and q_sub in subs:
                    subs.remove(q_sub)
                    if not subs:
                        STREAM_SUBS.pop(sid, None)

    def _api_file(self, raw_path: str, download: str = ""):
        raw_path = _normalize_local_path(raw_path)
        if not raw_path:
            return self._json(400, {"error": "缺少文件路径"})
        try:
            fp = Path(raw_path).resolve()
            if not fp.is_file():
                return self._json(404, {"error": "文件不存在"})
            if _is_sensitive_path(fp):
                return self._json(403, {"error": "禁止访问敏感文件"})
            uploads_root = UPLOADS_DIR.resolve()
            is_upload = False
            try:
                fp.relative_to(uploads_root)
                is_upload = True
            except ValueError:
                pass
            if not is_upload:
                key = os.path.normcase(str(fp))
                with _SESSION_FILES_LOCK:
                    in_session_files = key in _SESSION_ALLOWED_FILES
                in_allowed_ws = in_session_files
                if not in_allowed_ws:
                    for root in _allowed_workspace_roots():
                        try:
                            fp.relative_to(root)
                            in_allowed_ws = True
                            break
                        except ValueError:
                            continue
                if not in_allowed_ws:
                    return self._json(403, {"error": "不允许访问工作区之外的文件"})
                if fp.suffix.lower() not in MEDIA_EXT:
                    return self._json(403, {"error": "该文件类型不允许预览"})
            fsize = fp.stat().st_size
        except Exception as exc:
            return self._json(404, {"error": f"读取失败：{exc}"})
        mimes = {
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
            ".png": "image/png", ".jpg": "image/jpeg", ".jpeg": "image/jpeg",
            ".gif": "image/gif", ".webp": "image/webp", ".bmp": "image/bmp",
            ".ico": "image/x-icon", ".avif": "image/avif",
            ".mp4": "video/mp4", ".m4v": "video/mp4", ".webm": "video/webm",
            ".mov": "video/quicktime", ".mkv": "video/x-matroska", ".avi": "video/x-msvideo",
            ".mp3": "audio/mpeg", ".wav": "audio/wav", ".m4a": "audio/mp4",
            ".flac": "audio/flac", ".ogg": "audio/ogg", ".opus": "audio/opus", ".aac": "audio/aac",
            ".zip": "application/zip",
            ".svg": "image/svg+xml", ".html": "text/html; charset=utf-8",
            ".htm": "text/html; charset=utf-8", ".xml": "application/xml; charset=utf-8",
        }
        ext_low = fp.suffix.lower()
        ctype = mimes.get(ext_low) or mimetypes.guess_type(str(fp))[0] or "application/octet-stream"
        force_attach = ext_low in DANGEROUS_ATTACH_EXT
        disp = "attachment" if (force_attach or (download or "").strip() in ("1", "true", "yes")) else "inline"
        clean_stem = re.sub(r"[^A-Za-z0-9_.-]", "", fp.stem)[:30] or "document"
        safe_ascii = clean_stem + ext_low

        range_hdr = (self.headers.get("Range") or "").strip()
        start = 0
        end = fsize - 1
        is_partial = False
        if range_hdr and fsize > 0:
            rm = re.fullmatch(r"bytes=(\d*)-(\d*)", range_hdr)
            if rm and (rm.group(1) or rm.group(2)):
                s_str, e_str = rm.group(1), rm.group(2)
                if s_str and e_str:
                    start, end = int(s_str), min(int(e_str), fsize - 1)
                elif s_str:
                    start, end = int(s_str), fsize - 1
                else:
                    suffix_len = int(e_str)
                    start = max(0, fsize - suffix_len)
                    end = fsize - 1
                if start > end or start >= fsize:
                    self.send_response(416)
                    self.send_header("Content-Range", f"bytes */{fsize}")
                    self.send_header("Accept-Ranges", "bytes")
                    self.end_headers()
                    return
                is_partial = True

        send_len = (end - start + 1) if fsize > 0 else 0
        self.send_response(206 if is_partial else 200)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(send_len))
        self.send_header("Accept-Ranges", "bytes")
        if is_partial:
            self.send_header("Content-Range", f"bytes {start}-{end}/{fsize}")
        self.send_header("X-Content-Type-Options", "nosniff")
        if force_attach:
            self.send_header("Content-Security-Policy", "sandbox")
        self.send_header("Cache-Control", "no-store")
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
        orig_filename = _s(body.get("filename") or body.get("name")).strip() or "upload.bin"
        data_str = _s(body.get("data"))
        if not data_str:
            return self._json(400, {"error": "未提供文件数据"})
        ext = Path(orig_filename).suffix.lower() or ".bin"
        if ext in (".exe", ".bat", ".cmd", ".ps1", ".vbs", ".msi", ".dll"):
            return self._json(403, {"error": "不允许上传可执行文件"})
        if "," in data_str and data_str.startswith("data:"):
            data_str = data_str.split(",", 1)[1]
        try:
            raw = base64.b64decode(data_str)
        except Exception:
            return self._json(400, {"error": "文件内容解码失败"})
        if len(raw) > MAX_UPLOAD_BYTES:
            return self._json(413, {"error": "文件超过 25MB 限制"})
        safe_stem = re.sub(r"[^\w\u4e00-\u9fa5.-]", "_", Path(orig_filename).stem)[:40] or "file"
        out_name = f"{time.strftime('%Y%m%d_%H%M%S')}_{secrets.token_hex(4)}_{safe_stem}{ext}"
        out_path = UPLOADS_DIR / out_name
        out_path.write_bytes(raw)
        is_image = ext in (".png", ".jpg", ".jpeg", ".gif", ".webp", ".bmp")
        return self._json(200, {
            "ok": True,
            "path": str(out_path),
            "url": f"api/file/{urllib.parse.quote(out_name)}",
            "name": orig_filename,
            "filename": orig_filename,
            "size": len(raw),
            "is_image": is_image,
        })

    def _api_send(self, path: str, body: dict):
        m = re.fullmatch(r"/api/sessions/([^/]+)/send", path)
        if not m or not _valid_sid(m.group(1)):
            return self._json(404, {"error": "会话无效"})
        sid = m.group(1)
        text = _s(body.get("text")).strip()
        image = _s(body.get("image")).strip()
        file_path = _s(body.get("file")).strip()
        if not text and not image and not file_path:
            return self._json(400, {"error": "消息不能为空"})
        job_id, queued = enqueue_job(sid, text, is_new=False, image=image, file_path=file_path)
        return self._json(200, {"job_id": job_id, "queued": queued})

    def _api_abort(self, path: str):
        m = re.fullmatch(r"/api/sessions/([^/]+)/abort", path)
        if not m or not _valid_sid(m.group(1)):
            return self._json(404, {"error": "会话无效"})
        aborted, jid = abort_session_jobs(m.group(1))
        return self._json(200, {"ok": True, "aborted": aborted, "job_id": jid})

    def _api_new_conversation(self, body: dict):
        text = _s(body.get("text")).strip()
        image = _s(body.get("image")).strip()
        file_path = _s(body.get("file")).strip()
        cwd = _s(body.get("cwd")).strip() or DEFAULT_CWD
        model = _s(body.get("model")).strip() or None
        effort = _s(body.get("effort")).strip() or None
        if not text and not image and not file_path:
            return self._json(400, {"error": "首条消息不能为空"})
        temp_sid = f"pending_{secrets.token_hex(6)}"
        job_id, queued = enqueue_job(temp_sid, text, is_new=True, cwd=cwd, image=image, file_path=file_path, model=model, effort=effort)
        return self._json(200, {"job_id": job_id, "queued": queued})

    def _api_rename(self, path: str, body: dict):
        m = re.fullmatch(r"/api/sessions/([^/]+)/rename", path)
        if not m or not _valid_sid(m.group(1)):
            return self._json(404, {"error": "会话无效"})
        title = sanitize_title(_s(body.get("title")), 100)
        if not title:
            return self._json(400, {"error": "标题不能为空"})
        _update_meta(m.group(1), title=title)
        return self._json(200, {"ok": True, "title": title})

    def _api_archive(self, path: str, body: dict):
        m = re.fullmatch(r"/api/sessions/([^/]+)/archive", path)
        if not m or not _valid_sid(m.group(1)):
            return self._json(404, {"error": "会话无效"})
        arch = bool(body.get("archived", True))
        _update_meta(m.group(1), archived=arch)
        return self._json(200, {"ok": True, "archived": arch})

    def _api_pin(self, path: str, body: dict):
        m = re.fullmatch(r"/api/sessions/([^/]+)/pin", path)
        if not m or not _valid_sid(m.group(1)):
            return self._json(404, {"error": "会话无效"})
        pinned = bool(body.get("pinned", True))
        _update_meta(m.group(1), pinned=pinned)
        return self._json(200, {"ok": True, "pinned": pinned})

    def _api_switch_model(self, path: str, body: dict):
        m = re.fullmatch(r"/api/sessions/([^/]+)/model", path)
        if not m or not _valid_sid(m.group(1)):
            return self._json(404, {"error": "会话无效"})
        model = _s(body.get("model")).strip()
        if not model:
            return self._json(400, {"error": "模型不能为空"})
        _update_meta(m.group(1), model=model)
        return self._json(200, {"ok": True, "model": model})

    def _api_switch_effort(self, path: str, body: dict):
        m = re.fullmatch(r"/api/sessions/([^/]+)/reasoning", path)
        if not m or not _valid_sid(m.group(1)):
            return self._json(404, {"error": "会话无效"})
        effort = _s(body.get("effort")).strip() or "high"
        _update_meta(m.group(1), effort=effort)
        return self._json(200, {"ok": True, "effort": effort})


class ThreadingHTTPServer(socketserver.ThreadingMixIn, http.server.HTTPServer):
    daemon_threads = True
    allow_reuse_address = True
    request_queue_size = 64


def _pid_alive(pid: int) -> bool:
    if pid <= 0:
        return False
    if os.name == "nt":
        import csv
        import io
        try:
            r = subprocess.run(
                ["tasklist", "/FI", f"PID eq {pid}", "/FO", "CSV", "/NH"],
                capture_output=True, text=True,
                encoding="utf-8", errors="replace",
                timeout=5, creationflags=subprocess.CREATE_NO_WINDOW,
            )
            matched_python = False
            for row in csv.reader(io.StringIO(r.stdout or "")):
                if len(row) >= 2 and row[1].strip() == str(pid):
                    if row[0].strip().lower().startswith("python"):
                        matched_python = True
                    break
            if not matched_python:
                return False
            ps = subprocess.run(
                [
                    "powershell.exe", "-NoProfile", "-Command",
                    f"(Get-CimInstance Win32_Process -Filter 'ProcessId={pid}').CommandLine",
                ],
                capture_output=True, text=True,
                encoding="utf-8", errors="replace",
                timeout=5, creationflags=subprocess.CREATE_NO_WINDOW,
            )
            cmdline = (ps.stdout or "").strip().lower()
            if not cmdline or "server.py" not in cmdline:
                return False
            if "remote-control" in cmdline and APP_DIR.name.lower() not in cmdline:
                return False
            return True
        except Exception:
            return False
    try:
        os.kill(pid, 0)
        return True
    except OSError:
        return False


def stop_running() -> None:
    if not PID_FILE.is_file():
        print("未找到 Codex Web 服务 PID 文件")
        return
    try:
        pid = int(PID_FILE.read_text(encoding="utf-8").strip())
        if _pid_alive(pid):
            kill_proc_tree(pid)
            print(f"已停止 PID {pid}")
    except Exception as exc:
        print(f"停止失败：{exc}")
    finally:
        PID_FILE.unlink(missing_ok=True)


def main():
    p = argparse.ArgumentParser()
    p.add_argument("--stop", action="store_true")
    p.add_argument("--port", type=int, default=PORT)
    args = p.parse_args()
    if args.stop:
        stop_running()
        return
    if PID_FILE.is_file():
        try:
            old = int(PID_FILE.read_text(encoding="utf-8").strip())
            if old != os.getpid() and _pid_alive(old):
                print(f"Codex Web 服务已在运行 (PID {old})")
                return
        except Exception:
            pass
    PID_FILE.write_text(str(os.getpid()), encoding="utf-8")
    try:
        srv = ThreadingHTTPServer((BIND, args.port), Handler)
        log(f"codex-web-remote started on http://{BIND}:{args.port} (cli={CODEX_CMD})")
        srv.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        if PID_FILE.is_file() and PID_FILE.read_text(encoding="utf-8").strip() == str(os.getpid()):
            PID_FILE.unlink(missing_ok=True)


if __name__ == "__main__":
    main()
