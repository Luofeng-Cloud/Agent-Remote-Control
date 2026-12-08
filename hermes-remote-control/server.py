#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Hermes 远程对话网站 —— 只读 state.db 浏览全部会话 + 通过 hermes -z 续写对话。

设计要点：
- 只绑定 127.0.0.1，由 tailscale serve 反向代理对外（仅尾内网可达）。
- 登录复用官方面板 config.yaml 里 dashboard.basic_auth 的账号密码（scrypt 哈希校验）或 .env 凭据。
- 浏览：只读连接 state.db（WAL，可与桌面端并发读）。
- 续写：后台线程执行 hermes chat -q "<文本>" --resume <会话ID>，消息实时写入同一
  state.db，桌面端重新打开该对话即可看到；网页端靠轮询 messages 表增量展示。
"""
import base64
import contextlib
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
import socketserver
import sqlite3
import struct
import subprocess
import threading
import time
import urllib.parse
from pathlib import Path

APP_DIR = Path(__file__).resolve().parent
STATIC_DIR = APP_DIR / "static"
SHARED_STATIC_DIR = APP_DIR.parent / "shared" / "static"
LOG_FILE = APP_DIR / "server.log"
PID_FILE = APP_DIR / "server.pid"
UPLOADS_DIR = APP_DIR / "uploads"
UPLOADS_DIR.mkdir(parents=True, exist_ok=True)

_ENV_LOCK = threading.Lock()
_ENV_CACHE: dict = {"mtime_ns": None, "size": None, "data": {}}
_LOG_LOCK = threading.Lock()
_LOGIN_LOCK = threading.Lock()
_LOGIN_FAILS: dict[str, list[float]] = {}
_LAST_UPLOAD_PRUNE = 0.0
_UPLOAD_PRUNE_LOCK = threading.Lock()

_HARDCODED_FALLBACK_SECRET = "hermes-web-remote-secret-key-2026"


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
    """轻量加载 APP_DIR 下的 .env 环境变量（兼容 UTF-8 BOM/无 BOM 与 GBK）。"""
    for k, v in get_env_map().items():
        if override or k not in os.environ:
            os.environ[k] = v


def _ensure_env_secret(secret_key: str = "HERMES_WEB_SECRET") -> str:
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

LOCALAPPDATA = os.environ.get("LOCALAPPDATA", "")
DEFAULT_HERMES_HOME = Path(LOCALAPPDATA) / "hermes" if LOCALAPPDATA else Path.home() / ".hermes"
HERMES_HOME = Path(os.environ.get("HERMES_HOME", DEFAULT_HERMES_HOME)).expanduser().resolve()
STATE_DB = HERMES_HOME / "state.db"
CONFIG_YAML = HERMES_HOME / "config.yaml"


def _resolve_hermes_bin(home: Path) -> Path:
    candidates = [
        home / "hermes-agent" / ".hermes" / "bin" / "hermes.exe",
        home / "bin" / "hermes.exe",
        home / "bin" / "hermes",
    ]
    for c in candidates:
        if c.exists():
            return c
    import shutil
    w = shutil.which("hermes.exe") or shutil.which("hermes")
    if w:
        return Path(w)
    return candidates[0]


HERMES_BIN = _resolve_hermes_bin(HERMES_HOME)

PORT = int(os.environ.get("PORT", "9220") or "9220")
BIND = os.environ.get("BIND", "127.0.0.1") or "127.0.0.1"
BASE_PREFIX = "/app"          # tailscale serve --set-path=/app 的挂载前缀（兼容被剥离/不被剥离两种情况）
JOB_TIMEOUT = int(os.environ.get("JOB_TIMEOUT", "900") or "900")
MAX_JOBS = 3                  # 全局并发回合上限
COOKIE_NAME = "hermes_web_session"
COOKIE_TTL = 365 * 24 * 3600   # 登录态长期有效（保持一直登录）

MAX_UPLOAD_BYTES = 25 * 1024 * 1024
MAX_JSON_BODY_BYTES = 38_000_000
UPLOAD_RETENTION_DAYS = 7

# 可通过 /api/file 预览的媒体扩展名（防止任意文件泄露）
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
# 绝不允许下载的敏感文件名
SENSITIVE_NAME = {
    "config.yaml", ".env", "auth.json", "state.db", "mimocode.db", "credentials",
    "id_rsa", "id_ed25519", "desktop-api.json", "agent-gateway.json",
    "server.log", "watchdog.log", "server.pid", "watchdog.pid",
}

_SESSION_ALLOWED_FILES: dict[str, float] = {}
_SESSION_FILES_LOCK = threading.Lock()

JOBS: dict[str, dict] = {}
JOBS_LOCK = threading.Lock()
SESSION_QUEUE: dict[str, list[str]] = {}  # 排队中的回合：qkey(session_id 或 new-*) -> [job_id]
SESSION_JOB: dict[str, str] = {}         # session_id -> job_id（同一会话同时只跑一个回合）
CLAIMED_SIDS: set[str] = set()           # 已被新建回合认领的会话 id，防止两个回合抢同一个


class _PayloadTooLarge(Exception):
    pass


# ---------------------------------------------------------------- 桌面偏好读取
_LS_DIR = Path(os.environ.get("APPDATA", "")) / "Hermes" / "Local Storage" / "leveldb"


def _varint(data, i):
    v = 0
    shift = 0
    while True:
        if i >= len(data):
            raise ValueError("varint overflow")
        b = data[i]
        i += 1
        v |= (b & 0x7f) << shift
        if not b & 0x80:
            return v, i
        shift += 7


def _snappy_dec(data):
    i = 0
    _ln, i = _varint(data, i)
    out = bytearray()
    while i < len(data):
        tag = data[i]
        i += 1
        t = tag & 3
        if t == 0:
            l = tag >> 2
            if l < 60:
                ln = l + 1
            else:
                nb = l - 59
                ln = int.from_bytes(data[i:i + nb], 'little') + 1
                i += nb
            out += data[i:i + ln]
            i += ln
        else:
            if t == 1:
                ln = ((tag >> 2) & 7) + 4
                off = ((tag >> 5) << 8) | data[i]
                i += 1
            elif t == 2:
                ln = (tag >> 2) + 1
                off = int.from_bytes(data[i:i + 2], 'little')
                i += 2
            else:
                ln = (tag >> 2) + 1
                off = int.from_bytes(data[i:i + 4], 'little')
                i += 4
            start = len(out) - off
            if start < 0:
                raise ValueError("snappy bad offset")
            for k in range(ln):
                out.append(out[start + k])
    return bytes(out)


def _ldb_entries(path):
    """SSTable 内部键 = 用户键 + 8 字节序号尾缀；返回 {用户键: (seq, 值)}。"""
    data = Path(path).read_bytes()
    if len(data) < 48:
        return {}
    footer = data[-48:]
    try:
        _mo, i = _varint(footer, 0)
        _ms, i = _varint(footer, i)
        io, i = _varint(footer, i)
        isz, i = _varint(footer, i)
    except ValueError:
        return {}

    def read_block(off, size):
        seg = data[off:off + size + 5]
        body, typ = seg[:size], seg[size] if len(seg) > size else 0
        return _snappy_dec(body) if typ == 1 else body

    def parse_block(bl):
        if len(bl) < 4:
            return []
        n = struct.unpack('<I', bl[-4:])[0]
        roff = len(bl) - 4 - 4 * n
        out = []
        i = 0
        prev = b''
        while 0 <= i < roff:
            try:
                shared, i = _varint(bl, i)
                nonshared, i = _varint(bl, i)
                vlen, i = _varint(bl, i)
            except ValueError:
                break
            key = prev[:shared] + bl[i:i + nonshared]
            i += nonshared
            val = bl[i:i + vlen]
            i += vlen
            out.append((key, val))
            prev = key
        return out

    result = {}
    try:
        idx = read_block(io, isz)
        for _k, handle in parse_block(idx):
            off, j = _varint(handle, 0)
            size, j = _varint(handle, j)
            for k, v in parse_block(read_block(off, size)):
                if len(k) < 8:
                    continue
                user, tail = k[:-8], k[-8:]
                packed = struct.unpack('<Q', tail)[0]
                seq, typ = packed >> 8, packed & 0xff
                if typ == 1:
                    old = result.get(user)
                    if old is None or seq >= old[0]:
                        result[user] = (seq, v)
    except Exception:
        pass
    return result


def _ldb_log_entries(path):
    """WAL(.log) 记录解析（最新未压缩写入），返回 {用户键: (seq, 值)}。"""
    data = Path(path).read_bytes()
    BLOCK = 32768
    result = {}
    pos = 0
    frag = b''

    def eat_batch(rec):
        if len(rec) < 12:
            return
        cnt = struct.unpack('<I', rec[8:12])[0]
        i = 12
        for _ in range(cnt):
            if i >= len(rec):
                return
            typ = rec[i]
            i += 1
            try:
                klen, i = _varint(rec, i)
                key = rec[i:i + klen]
                i += klen
                vlen, i = _varint(rec, i)
                val = rec[i:i + vlen]
                i += vlen
            except ValueError:
                return
            if typ == 1 and len(key) >= 8:
                user = key[:-8]
                packed = struct.unpack('<Q', key[-8:])[0]
                s = packed >> 8
                old = result.get(user)
                if old is None or s >= old[0]:
                    result[user] = (s, val)

    while pos + 7 <= len(data):
        blk_end = (pos // BLOCK + 1) * BLOCK
        if pos + 7 > blk_end:
            pos = blk_end
            continue
        _crc, ln, typ = struct.unpack('<IHB', data[pos:pos + 7])
        if ln == 0 and typ == 0:
            pos = blk_end
            continue
        if pos + 7 + ln > min(blk_end, len(data)):
            break
        rec = data[pos + 7:pos + 7 + ln]
        pos += 7 + ln
        if typ == 1:
            eat_batch(rec)
        elif typ == 2:
            frag = rec
        elif typ == 3:
            frag += rec
        elif typ == 4:
            eat_batch(frag + rec)
            frag = b''
    return result


_PREFS_CACHE = {"t": 0.0, "data": None}
_PREFS_LOCK = threading.Lock()


def read_desktop_prefs(ttl=60.0):
    """读取桌面客户端偏好：勾选模型(蓝色开关) / 思考强度 / 收藏。读不到返回空。"""
    out = {"visible": [], "effort": "", "favorites": [], "ok": False}
    if not _LS_DIR.is_dir():
        return out
    now = time.time()
    if _PREFS_CACHE["data"] is not None and now - _PREFS_CACHE["t"] < ttl:
        return _PREFS_CACHE["data"]
    with _PREFS_LOCK:
        if _PREFS_CACHE["data"] is not None and time.time() - _PREFS_CACHE["t"] < ttl:
            return _PREFS_CACHE["data"]
        data = _read_desktop_prefs_uncached(out)
        _PREFS_CACHE["data"] = data
        _PREFS_CACHE["t"] = time.time()
        return data


def _read_desktop_prefs_uncached(out):
    entries = {}
    try:
        for f in sorted(_LS_DIR.iterdir()):
            try:
                if f.suffix == '.ldb':
                    part = _ldb_entries(f)
                elif f.suffix == '.log':
                    part = _ldb_log_entries(f)
                else:
                    continue
                for k, sv in part.items():
                    if k not in entries or sv[0] >= entries[k][0]:
                        entries[k] = sv
            except Exception:
                continue
    except OSError:
        return out
    want = {
        b'hermes.desktop.visible-models': 'visible',
        b'hermes.desktop.composer.reasoning-effort': 'effort',
        b'hermes.desktop.favorite-models': 'favorites',
    }
    chosen = {}
    for key, (seq, val) in entries.items():
        name = next((v for k, v in want.items() if key.endswith(k)), None)
        if not name:
            continue
        if name not in chosen or seq >= chosen[name][0]:
            chosen[name] = (seq, val)
    for name, (seq, val) in chosen.items():
        text = val.decode('utf-8', 'replace').lstrip('\x01')
        try:
            if name == 'effort':
                out[name] = text.strip().lower()
            else:
                arr = json.loads(text)
                if isinstance(arr, list):
                    out[name] = [x for x in arr if isinstance(x, str)]
            out["ok"] = True
        except Exception:
            continue
    return out


def model_display_name(model: str) -> str:
    """模仿桌面端 displayModelName。"""
    base = model.rsplit('/', 1)[-1]
    base = re.sub(r'-\d{8}$', '', base)
    words = base.replace('-', ' ').replace('_', ' ').split()
    out = []
    for w in words:
        w = re.sub(r'\b(a?)(\d+(?:\.\d+)?)b\b',
                   lambda mm: mm.group(1).upper() + mm.group(2) + 'B', w, flags=re.I)
        w = w[:1].upper() + w[1:] if w else w
        out.append(w)
    titled = ' '.join(out)
    titled = re.sub(r'\bMimo\b', 'MiMo', titled)
    return titled or model


def _s(v) -> str:
    """JSON 值防抖：非字符串一律视为空串（避免 int/dict.strip() 崩掉请求线程）。"""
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


def load_basic_auth_cfg() -> dict:
    """从 config.yaml 与 .env 读取登录配置（config.yaml 缺失或不可读时不阻断 .env 加载）。"""
    cfg = {"username": "hermes", "secret": "", "password": "", "password_hash": ""}
    try:
        text = CONFIG_YAML.read_text(encoding="utf-8")
        m = re.search(r"basic_auth:\s*\n((?:\s+[a-z_]+:\s*.+\n)+)", text)
        block = m.group(1) if m else ""
        for key in ("username", "secret", "password", "password_hash"):
            km = re.search(rf"{key}:\s*(?:'([^']*)'|\"((?:[^\"\\\\]|\\\\.)*)\"|(\S+))", block)
            if km:
                cfg[key] = next(g for g in km.groups() if g is not None)
    except OSError:
        pass

    env = get_env_map()
    env_user = (env.get("HERMES_WEB_USER") or os.environ.get("HERMES_WEB_USER") or "").strip()
    env_pass = env.get("HERMES_WEB_PASSWORD")
    if env_pass is None:
        env_pass = os.environ.get("HERMES_WEB_PASSWORD")
    env_secret = (env.get("HERMES_WEB_SECRET") or os.environ.get("HERMES_WEB_SECRET") or "").strip()

    if env_user:
        cfg["username"] = env_user
    if env_pass and env_pass != "changeme":
        cfg["password"] = env_pass
    if env_secret and env_secret != _HARDCODED_FALLBACK_SECRET:
        cfg["secret"] = env_secret

    if (not cfg["password"] or cfg["password"] == "changeme") and not cfg["password_hash"]:
        cfg["password"] = _ensure_env_password("HERMES_WEB_USER", "HERMES_WEB_PASSWORD", "hermes")
    if not cfg["secret"] or cfg["secret"] == _HARDCODED_FALLBACK_SECRET:
        cfg["secret"] = _ensure_env_secret("HERMES_WEB_SECRET")
    return cfg


def verify_password(cfg: dict, username: str, password: str) -> bool:
    if not hmac.compare_digest(username, cfg["username"]):
        return False
    if cfg.get("password") and hmac.compare_digest(password, cfg["password"]):
        return True
    h = cfg.get("password_hash")
    if h:
        try:
            algo, n, r, p, salt_b64, hash_b64 = h.split("$")
            if algo != "scrypt":
                return False
            salt = base64.b64decode(salt_b64)
            want = base64.b64decode(hash_b64)
            got = hashlib.scrypt(password.encode("utf-8"), salt=salt,
                                 n=int(n), r=int(r), p=int(p), dklen=len(want))
            return hmac.compare_digest(got, want)
        except Exception:
            return False
    return False


def make_cookie(cfg: dict, username: str) -> str:
    exp = int(time.time()) + COOKIE_TTL
    payload = f"{exp}.{username}"
    sig = hmac.new(cfg["secret"].encode("utf-8"), payload.encode("utf-8"),
                   hashlib.sha256).hexdigest()
    return f"{payload}.{sig}"


def check_cookie(cfg: dict, value: str) -> bool:
    try:
        exp_s, username, sig = value.split(".", 2)
        payload = f"{exp_s}.{username}"
        want = hmac.new(cfg["secret"].encode("utf-8"), payload.encode("utf-8"),
                        hashlib.sha256).hexdigest()
        if not hmac.compare_digest(sig, want):
            return False
        return int(exp_s) > time.time() and hmac.compare_digest(username, cfg["username"])
    except Exception:
        return False


def normalize_path(path: str) -> str:
    """兼容 tailscale serve 剥离/保留挂载前缀两种转发方式。"""
    for prefix in (BASE_PREFIX,):
        if path == prefix or path == prefix + "/":
            return "/"
        if path.startswith(prefix + "/"):
            path = path[len(prefix):]
    return path


@contextlib.contextmanager
def db():
    conn = sqlite3.connect(f"file:{STATE_DB}?mode=ro", uri=True, timeout=8)
    conn.row_factory = sqlite3.Row
    try:
        conn.execute("PRAGMA busy_timeout=8000")
        yield conn
    finally:
        conn.close()


def _is_broad_root(p: Path) -> bool:
    try:
        rp = p.resolve()
    except Exception:
        return True
    home = Path.home().resolve()
    hermes_root = HERMES_HOME.resolve()
    if rp == home or rp == hermes_root or rp == rp.anchor or len(rp.parts) <= 1:
        return True
    if os.name == "nt" and len(rp.parts) <= 2 and str(rp).endswith(":\\"):
        return True
    return False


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
    for extra in (str(Path.home() / "Projects"),):
        if Path(extra).is_dir():
            out.append(extra)
    return out


def _allowed_file_roots() -> list[Path]:
    """返回允许 /api/file 预览读取的白名单根目录（排除用户主目录/HERMES_HOME/盘符根目录）。"""
    roots: list[Path] = [UPLOADS_DIR.resolve()]
    candidates: list[str] = [
        str(HERMES_HOME / "images"),
        str(HERMES_HOME / "attachments"),
        str(HERMES_HOME / "image_cache"),
        str(HERMES_HOME / "audio_cache"),
        str(HERMES_HOME / "scratch"),
        str(HERMES_HOME / "workspace"),
    ] + _user_common_dirs()
    default_cwd = (os.environ.get("DEFAULT_CWD") or "").strip()
    if default_cwd:
        candidates.append(default_cwd)
    if STATE_DB.is_file():
        try:
            with db() as conn:
                for row in conn.execute(
                    "SELECT DISTINCT cwd, git_repo_root FROM sessions "
                    "WHERE (cwd IS NOT NULL AND cwd != '') OR (git_repo_root IS NOT NULL AND git_repo_root != '') "
                    "LIMIT 200"
                ).fetchall():
                    if row["cwd"]:
                        candidates.append(str(row["cwd"]))
                    if row["git_repo_root"]:
                        candidates.append(str(row["git_repo_root"]))
        except Exception:
            pass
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


def sanitize_session_title(raw_text: str) -> str:
    """净化会话标题：移除 @file: 路径为 [文件] 文件名，移除 [Image attached...] 为 [图片]"""
    if not raw_text:
        return ""
    s = raw_text.strip()
    m_file = re.search(r"@file:(?:`([^`\r\n]+)`|([^\s\r\n]+))", s)
    if m_file:
        raw_path = m_file.group(1) or m_file.group(2) or ""
        fname = Path(raw_path).name or "附件文件"
        rest = re.sub(r"@file:(?:`[^`\r\n]+`|[^\s\r\n]+)", "", s).strip()
        if rest:
            return f"[文件] {fname}: {rest}"[:40].replace("\n", " ")
        return f"[文件] {fname}"[:40]
    if re.search(r"\[Image attached at:|image_url:|@image:", s, re.I):
        rest = re.sub(r"\[Image attached at:[^\]]+\]", "", s)
        rest = re.sub(r"image_url:[^\s~\]\r\n]+", "", rest)
        rest = re.sub(r"@image:[^\s\]\r\n]+", "", rest).strip()
        if rest:
            return f"[图片] {rest}"[:40].replace("\n", " ")
        return "[图片] 图像分析"
    return s[:40].replace("\n", " ")


def row_to_msg(r, full=False, base_cwd: str = "") -> dict:
    content = r["content"] or ""
    truncated = False
    if not full and len(content) > 12000:
        content = content[:12000]
        truncated = True
    if (r["role"] or "") != "tool" and r["content"]:
        _register_files_in_text(r["content"], base_cwd=base_cwd)
    tool_calls = None
    extracted_files: list[str] = []
    if r["tool_calls"]:
        try:
            raw = json.loads(r["tool_calls"])
            tool_calls = []
            for tc in raw:
                fn = tc.get("function") or {}
                tname = fn.get("name") or tc.get("name") or "?"
                targs = fn.get("arguments") or ""
                for fpath in _extract_files_from_tool_args(tname, targs, base_cwd=base_cwd):
                    if fpath not in extracted_files:
                        extracted_files.append(fpath)
                tool_calls.append({"name": tname,
                                   "arguments": targs[:600]})
        except Exception:
            tool_calls = None
    reasoning = (r["reasoning"] or r["reasoning_content"] or "").strip()
    out = {
        "id": r["id"], "role": r["role"], "content": content,
        "reasoning": reasoning or None,
        "tool_name": r["tool_name"], "tool_calls": tool_calls,
        "timestamp": r["timestamp"], "display_kind": r["display_kind"],
        "truncated": truncated,
    }
    if extracted_files:
        out["files"] = extracted_files
    return out


# ---------------------------------------------------------------- 任务执行

def _discover_new_session_id(before_ids, t0, expect_text=None):
    """认领本次回合新建的会话 id（使用 JOBS_LOCK 保护 CLAIMED_SIDS）。"""
    row_only = []
    try:
        with db() as conn:
            if expect_text:
                rows = conn.execute(
                    "SELECT m.session_id FROM messages m "
                    "JOIN sessions s ON s.id = m.session_id "
                    "WHERE m.role='user' AND s.started_at >= ? AND m.content = ? "
                    "ORDER BY m.id DESC LIMIT 8", (t0 - 5, expect_text)).fetchall()
                if not rows:
                    prefix = (expect_text[:40].replace("\\", "\\\\")
                              .replace("%", "\\%").replace("_", "\\_"))
                    rows = conn.execute(
                        "SELECT m.session_id FROM messages m "
                        "JOIN sessions s ON s.id = m.session_id "
                        "WHERE m.role='user' AND s.started_at >= ? "
                        "AND m.content LIKE ? ESCAPE '\\' "
                        "ORDER BY m.id DESC LIMIT 8", (t0 - 5, prefix + "%")).fetchall()
            else:
                rows = conn.execute(
                    "SELECT id FROM sessions WHERE started_at >= ? "
                    "ORDER BY started_at DESC LIMIT 20", (t0 - 5,)).fetchall()
            row_only = conn.execute(
                "SELECT id FROM sessions WHERE started_at >= ? "
                "ORDER BY started_at DESC LIMIT 20", (t0 - 1,)).fetchall()
        with JOBS_LOCK:
            for r in rows:
                if r[0] not in before_ids and r[0] not in CLAIMED_SIDS:
                    CLAIMED_SIDS.add(r[0])
                    return r[0]
            cand = [r[0] for r in row_only
                    if r[0] not in before_ids and r[0] not in CLAIMED_SIDS]
            if len(cand) == 1:
                CLAIMED_SIDS.add(cand[0])
                return cand[0]
    except Exception:
        pass
    return None


SSE_LOCK = threading.Lock()
STREAM_SUBS: dict[str, list[queue.Queue]] = {}


def _notify_session(sid: str | None, event: str = "job", payload: dict | None = None) -> None:
    if not sid:
        return
    item = (event, payload or {})
    with SSE_LOCK:
        subs = list(STREAM_SUBS.get(sid) or ())
    for q_sub in subs:
        try:
            q_sub.put_nowait(item)
        except queue.Full:
            try:
                q_sub.get_nowait()
                q_sub.put_nowait(item)
            except Exception:
                pass


def _kill_proc_tree(proc) -> None:
    if proc is None:
        return
    try:
        if proc.poll() is None:
            subprocess.run(["taskkill", "/F", "/T", "/PID", str(proc.pid)],
                           capture_output=True, timeout=10, creationflags=0x08000000)
    except Exception:
        pass
    try:
        if proc.poll() is None:
            proc.kill()
    except Exception:
        pass


def run_turn(session_id, text, job_id, discover_new=False, model=None, effort=None, image=None, file=None):
    """在后台执行 hermes chat -q 回合。discover_new=True 时自动发现新建会话 id。"""
    before_ids = set()
    t0 = time.time()
    if discover_new:
        try:
            with db() as conn:
                before_ids = {r[0] for r in conn.execute("SELECT id FROM sessions")}
        except Exception:
            pass
    prompt_body = (text or "").strip()
    file_ref = ""
    if file and os.path.isfile(file):
        file_ref = f"@file:`{file}`"

    if file_ref and prompt_body:
        query_text = f"{file_ref}\n\n{prompt_body}"
    elif file_ref:
        if image:
            query_text = f"{file_ref}\n\n请结合此文件和图片进行分析"
        else:
            query_text = f"{file_ref}\n\n请阅读并分析此文件"
    elif image and not prompt_body:
        query_text = "请分析这张图片"
    else:
        query_text = prompt_body or "你好"

    cmd = [str(HERMES_BIN), "chat", "-q", query_text]
    if image and os.path.isfile(image):
        cmd += ["--image", str(image)]
    if session_id:
        cmd += ["--resume", session_id]
    else:
        cmd += ["--source", "gui"]
        if model:
            cmd += ["-m", model]
        if effort:
            cmd += ["--reasoning", effort]
    env = dict(os.environ)
    env["HERMES_HOME"] = str(HERMES_HOME)
    env["PYTHONIOENCODING"] = "utf-8"
    log(f"job {job_id} start: resume={session_id or '(new)'} len(text)={len(query_text)} image={bool(image)} file={bool(file)}")
    proc = None
    try:
        with JOBS_LOCK:
            job_ref = JOBS.get(job_id)
            if job_ref and job_ref.get("aborted"):
                job_ref["status"] = "done"
                return
        proc = subprocess.Popen(
            cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
            env=env, cwd=str(HERMES_HOME), creationflags=0x08000000,
            text=True, encoding="utf-8", errors="replace")
        with JOBS_LOCK:
            if job_id in JOBS:
                JOBS[job_id]["proc"] = proc

        def _watch():
            while proc.poll() is None:
                with JOBS_LOCK:
                    cur = JOBS.get(job_id)
                    if not cur or cur.get("aborted") or cur.get("session_id"):
                        break
                if discover_new and time.time() - t0 > 0.5:
                    sid = _discover_new_session_id(before_ids, t0, query_text)
                    if sid:
                        with JOBS_LOCK:
                            cur = JOBS.get(job_id)
                            if cur is not None:
                                cur["session_id"] = sid
                            SESSION_JOB.setdefault(sid, job_id)
                        _notify_session(sid, "job", {"id": job_id, "session_id": sid, "status": "running"})
                        break
                time.sleep(0.7)

        if discover_new:
            threading.Thread(target=_watch, daemon=True).start()
        try:
            out, err = proc.communicate(timeout=JOB_TIMEOUT)
        except subprocess.TimeoutExpired:
            _kill_proc_tree(proc)
            try:
                proc.communicate(timeout=15)
            except Exception:
                pass
            with JOBS_LOCK:
                if job_id in JOBS:
                    JOBS[job_id]["status"] = "error"
                    JOBS[job_id]["error"] = f"回合超时（>{JOB_TIMEOUT} 秒），已终止"
            log(f"job {job_id} timeout")
            return

        with JOBS_LOCK:
            aborted = bool(JOBS.get(job_id, {}).get("aborted"))
        if aborted:
            with JOBS_LOCK:
                if job_id in JOBS:
                    JOBS[job_id]["status"] = "done"
            log(f"job {job_id} aborted")
            return

        combined = ((err or "") + "\n" + (out or "")).strip()
        has_err_text = any(l.startswith("Error:") or l.startswith("hermes: error:")
                           for l in combined.splitlines())
        if proc.returncode != 0 or has_err_text:
            with JOBS_LOCK:
                if job_id in JOBS:
                    JOBS[job_id]["status"] = "error"
                    JOBS[job_id]["error"] = combined[-1500:] or "hermes 退出码非 0"
        else:
            final_sid = session_id
            if discover_new:
                with JOBS_LOCK:
                    final_sid = (JOBS.get(job_id) or {}).get("session_id")
                if not final_sid:
                    final_sid = _discover_new_session_id(before_ids, t0, query_text)
            with JOBS_LOCK:
                if job_id in JOBS:
                    JOBS[job_id]["status"] = "done"
                    if final_sid:
                        JOBS[job_id]["session_id"] = final_sid
                        SESSION_JOB.setdefault(final_sid, job_id)
        log(f"job {job_id} end rc={proc.returncode}")
    except Exception as exc:
        with JOBS_LOCK:
            if job_id in JOBS:
                JOBS[job_id]["status"] = "error"
                JOBS[job_id]["error"] = f"执行失败：{exc}"
        log(f"job {job_id} fail: {exc}")
    finally:
        final_snap = None
        notify_sid = session_id
        with JOBS_LOCK:
            job = JOBS.get(job_id)
            key = session_id
            if job is not None:
                job["ended_at"] = time.time()
                job["proc"] = None
                key = job.get("session_id") or session_id
                notify_sid = key
                final_snap = {
                    "id": job["id"],
                    "session_id": key,
                    "status": job["status"],
                    "error": job.get("error"),
                    "aborted": bool(job.get("aborted")),
                }
            if key and SESSION_JOB.get(key) == job_id:
                SESSION_JOB.pop(key, None)
        _notify_session(notify_sid, "job", final_snap)
        _pump_queue()


def start_job(session_id, text, discover_new=False, model=None, effort=None, image=None, file=None) -> dict:
    """启动回合；会话正忙/并发满时不拒绝，而是入队（回复中也能继续发消息）。"""
    params = {"text": text, "discover_new": discover_new, "model": model,
              "effort": effort, "image": image, "file": file}
    with JOBS_LOCK:
        running = sum(1 for j in JOBS.values() if j["status"] == "running")
        busy = bool(session_id and session_id in SESSION_JOB)
        job_id = secrets.token_hex(8)
        queued = busy or running >= MAX_JOBS
        job = {"id": job_id, "session_id": session_id,
               "status": "queued" if queued else "running",
               "started_at": time.time(), "ended_at": None, "error": None,
               "aborted": False, "proc": None, "params": params}
        JOBS[job_id] = job
        if queued:
            qkey = session_id or ("new-" + job_id)
            SESSION_QUEUE.setdefault(qkey, []).append(job_id)
            return {"job_id": job_id, "queued": True}
        if session_id:
            SESSION_JOB[session_id] = job_id
    _notify_session(session_id, "job", {"id": job_id, "session_id": session_id, "status": "running"})
    _start_job_thread(job)
    return {"job_id": job_id}


def _start_job_thread(job):
    p = job["params"]
    threading.Thread(
        target=run_turn,
        args=(job["session_id"], p["text"], job["id"], p["discover_new"],
              p["model"], p["effort"], p["image"], p["file"]),
        daemon=True).start()


def _pump_queue():
    """回合结束/槽位空出后，把排队中的回合放行（同会话保持先来后到），并修剪过期的历史 Job。"""
    to_start = []
    with JOBS_LOCK:
        now = time.time()
        finished_jids = [
            jid for jid, j in JOBS.items()
            if j.get("status") in ("done", "error") and j.get("ended_at")
        ]
        for jid in finished_jids:
            if now - JOBS[jid]["ended_at"] > 3600:
                JOBS.pop(jid, None)
        if len(JOBS) > 100:
            remaining_finished = sorted(
                [j for j in JOBS.values() if j.get("status") in ("done", "error") and j.get("ended_at")],
                key=lambda x: x["ended_at"]
            )
            for j in remaining_finished[:len(JOBS) - 100]:
                JOBS.pop(j["id"], None)

        if len(CLAIMED_SIDS) > 300:
            CLAIMED_SIDS.clear()

        running = sum(1 for j in JOBS.values() if j["status"] == "running")
        for qkey in list(SESSION_QUEUE.keys()):
            if running >= MAX_JOBS:
                break
            q = SESSION_QUEUE.get(qkey) or []
            sid = None if qkey.startswith("new-") else qkey
            if sid and sid in SESSION_JOB:
                continue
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


# ---------------------------------------------------------------- HTTP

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
    server_version = "HermesWeb/1.0"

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

    def _send(self, code, body: bytes, ctype="application/json; charset=utf-8",
              extra=None):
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

    def _json(self, code, obj, extra=None):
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
        cfg = load_basic_auth_cfg()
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
                username, password = user_pass.split(":", 1)
                if verify_password(cfg, username, password):
                    self._user = username
                    return True
            except Exception:
                pass
        return False

    def _require_auth(self) -> bool:
        if self._authed():
            return True
        self._json(401, {"error": "未登录或登录已过期"})
        return False

    # ---- 路由
    def _handle_get(self):
        path, query = self._path()
        if path == "/api/health":
            return self._json(200, {"ok": True, "time": time.time()})
        if path == "/api/me":
            if not self._require_auth():
                return
            return self._json(200, {"user": getattr(self, "_user", "")})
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
            if self.headers.get("X-Hermes-Web") != "1":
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
        if path == "/api/conversations":
            return self._api_new_conversation(body)
        return self._json(404, {"error": "接口不存在"})

    # ---- 静态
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

    # ---- 登录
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
        cfg = load_basic_auth_cfg()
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
        return self._json(200, {"ok": True, "user": username},
                          extra={"Set-Cookie": self._cookie_header(cookie, COOKIE_TTL)})

    # ---- API
    def _api_get(self, path, query):
        qs = urllib.parse.parse_qs(query)

        def q(key, default=None):
            return (qs.get(key) or [default])[0]

        def qi(key, default):
            try:
                return int((qs.get(key) or [default])[0])
            except (TypeError, ValueError):
                return default

        if path == "/api/sessions":
            kw = (q("q") or "").strip()
            source = (q("source") or "").strip()
            limit = max(1, min(qi("limit", 50), 200))
            offset = max(0, qi("offset", 0))
            where, args = [], []
            if not source or source == "chats":
                where.append("s.hidden = 0")
                where.append("s.archived = 0")
                where.append("s.source NOT IN ('cron', 'oneshot', 'subagent', 'kanban', 'acp', 'tool')")
            elif source == "archived":
                where.append("s.archived = 1")
            elif source == "all":
                pass
            elif source in ("local", "desktop"):
                where.append("s.archived = 0")
                where.append("s.source IN ('local', 'desktop', 'gui')")
            else:
                where.append("s.archived = 0")
                where.append("s.source = ?")
                args.append(source)

            if kw:
                like = f"%{kw}%"
                where.append("(s.title LIKE ? OR s.id IN "
                             "(SELECT session_id FROM messages WHERE content LIKE ? LIMIT 200))")
                args += [like, like]
            sql = ("SELECT s.id, s.title, s.source, s.model, s.last_activity_at, "
                   "s.message_count, s.chat_type, s.pinned, s.archived "
                   "FROM sessions s")
            if where:
                sql += " WHERE " + " AND ".join(where)
            sql += " ORDER BY s.pinned DESC, COALESCE(s.last_activity_at, s.started_at) DESC, s.id DESC LIMIT ? OFFSET ?"
            args += [limit, offset]
            with db() as conn:
                rows = conn.execute(sql, args).fetchall()
                total = conn.execute(
                    "SELECT COUNT(*) FROM sessions s" +
                    (" WHERE " + " AND ".join(where) if where else ""), args[:-2]).fetchone()[0]
                first_user = {}
                missing = [r["id"] for r in rows if not r["title"]]
                if missing:
                    marks = ",".join("?" * len(missing))
                    for rr in conn.execute(
                            f"SELECT session_id, content FROM messages "
                            f"WHERE role='user' AND session_id IN ({marks}) ORDER BY id",
                            missing):
                        first_user.setdefault(rr[0], rr[1] or "")
            sessions = []
            for r in rows:
                raw_title = r["title"] or first_user.get(r["id"], "")
                title = sanitize_session_title(raw_title)
                sessions.append({
                    "id": r["id"], "title": title or "(无标题)", "source": r["source"],
                    "model": r["model"], "last_activity_at": r["last_activity_at"],
                    "message_count": r["message_count"], "chat_type": r["chat_type"],
                    "pinned": bool(r["pinned"]), "archived": bool(r["archived"]),
                })
            return self._json(200, {"sessions": sessions, "total": total})

        m = re.fullmatch(r"/api/sessions/([^/]+)/events", path)
        if m:
            since_val = qi("since", 0)
            return self._api_session_events(m.group(1), since_val if since_val is not None else 0)

        m = re.fullmatch(r"/api/sessions/([^/]+)/messages", path)
        if m:
            sid = m.group(1)
            tail = max(1, min(qi("tail", 100), 500))
            before_s, since_s = q("before"), q("since")
            before = qi("before", None)
            since = qi("since", None)
            if (before_s is not None and before is None) or (since_s is not None and since is None):
                return self._json(400, {"error": "before/since 参数不是数字"})
            with db() as conn:
                sess = conn.execute(
                    "SELECT id, title, source, model, cwd, last_activity_at, message_count "
                    "FROM sessions WHERE id=?", (sid,)).fetchone()
                if not sess:
                    return self._json(404, {"error": "会话不存在"})
                has_more = False
                if since is not None:
                    rows = conn.execute(
                        "SELECT * FROM messages WHERE session_id=? AND id > ? "
                        "ORDER BY id LIMIT 500", (sid, since)).fetchall()
                elif before is not None:
                    rows = conn.execute(
                        "SELECT * FROM messages WHERE session_id=? AND id < ? "
                        "ORDER BY id DESC LIMIT ?", (sid, before, tail + 1)).fetchall()
                    has_more = len(rows) > tail
                    rows = list(reversed(rows[:tail]))
                else:
                    rows = conn.execute(
                        "SELECT * FROM messages WHERE session_id=? "
                        "ORDER BY id DESC LIMIT ?", (sid, tail + 1)).fetchall()
                    has_more = len(rows) > tail
                    rows = list(reversed(rows[:tail]))
            sess_cwd = _s(sess["cwd"])
            msgs = [row_to_msg(r, base_cwd=sess_cwd) for r in rows
                    if (r["display_kind"] or "") not in ("hidden", "internal_notification")]
            return self._json(200, {
                "session": {"id": sess["id"], "title": sess["title"] or "",
                            "source": sess["source"], "model": sess["model"],
                            "last_activity_at": sess["last_activity_at"],
                            "message_count": sess["message_count"]},
                "messages": msgs,
                "has_more_before": has_more,
            })

        m = re.fullmatch(r"/api/messages/(\d+)", path)
        if m:
            with db() as conn:
                r = conn.execute("SELECT * FROM messages WHERE id=?", (int(m.group(1)),)).fetchone()
            if not r:
                return self._json(404, {"error": "消息不存在"})
            return self._json(200, {"message": row_to_msg(r, full=True)})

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
            return self._api_file(file_param, q("download", ""))

        if path == "/api/models":
            return self._api_models()

        if path == "/api/workspaces":
            default_cwd = (get_env_map().get("DEFAULT_CWD") or os.environ.get("DEFAULT_CWD") or str(Path.home())).strip()
            if not os.path.isdir(default_cwd):
                default_cwd = str(Path.home())
            dirs = []
            seen = set()
            for cand in (default_cwd, str(Path.home() / "Projects"), str(Path.home())):
                c = (cand or "").strip()
                if not c or not os.path.isdir(c):
                    continue
                k = os.path.normcase(os.path.abspath(c))
                if k not in seen:
                    seen.add(k)
                    dirs.append({"path": c, "label": Path(c).name or c})
            return self._json(200, {"workspaces": dirs, "default": default_cwd})

        return self._json(404, {"error": "接口不存在"})

    def _api_session_events(self, sid: str, since_id: int = 0):
        with db() as conn:
            sess = conn.execute(
                "SELECT id, title, source, model, cwd, last_activity_at, message_count "
                "FROM sessions WHERE id=?", (sid,)).fetchone()
        if not sess:
            return self._json(404, {"error": "会话不存在"})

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

        q_sub: queue.Queue = queue.Queue(maxsize=64)
        with SSE_LOCK:
            STREAM_SUBS.setdefault(sid, []).append(q_sub)

        last_id = max(0, int(since_id or 0))
        last_write = time.monotonic()

        def _write_event(ev_name: str, data_obj: dict):
            nonlocal last_write
            payload = json.dumps(data_obj, ensure_ascii=False)
            self.wfile.write(f"event: {ev_name}\ndata: {payload}\n\n".encode("utf-8"))
            self.wfile.flush()
            last_write = time.monotonic()

        def _push_new_msgs() -> bool:
            nonlocal last_id
            with db() as conn:
                probe = conn.execute(
                    "SELECT MAX(id) FROM messages WHERE session_id=?", (sid,)).fetchone()
                max_id = int(probe[0] or 0) if probe else 0
                if max_id <= last_id:
                    return False
                srow = conn.execute(
                    "SELECT id, title, source, model, cwd, last_activity_at, message_count "
                    "FROM sessions WHERE id=?", (sid,)).fetchone()
                rows = conn.execute(
                    "SELECT * FROM messages WHERE session_id=? AND id > ? "
                    "ORDER BY id LIMIT 500", (sid, last_id)).fetchall()
            if not rows:
                return False
            last_id = max(last_id, max(int(r["id"]) for r in rows))
            sess_cwd = _s(srow["cwd"]) if srow else ""
            msgs = [row_to_msg(r, base_cwd=sess_cwd) for r in rows
                    if (r["display_kind"] or "") not in ("hidden", "internal_notification")]
            if not msgs:
                return False
            s_obj = {
                "id": srow["id"], "title": srow["title"] or "",
                "source": srow["source"], "model": srow["model"],
                "last_activity_at": srow["last_activity_at"],
                "message_count": srow["message_count"],
            } if srow else {"id": sid}
            _write_event("messages", {"session": s_obj, "messages": msgs})
            return True

        try:
            _write_event("meta", {"sessionId": sid})
            _push_new_msgs()
            while True:
                with JOBS_LOCK:
                    is_active = sid in SESSION_JOB
                wait_sec = 0.6 if is_active else 2.5
                try:
                    ev_name, ev_data = q_sub.get(timeout=wait_sec)
                    _push_new_msgs()
                    _write_event(ev_name, ev_data)
                except queue.Empty:
                    sent = _push_new_msgs()
                    if not sent and time.monotonic() - last_write >= 15.0:
                        self.wfile.write(b": keepalive\n\n")
                        self.wfile.flush()
                        last_write = time.monotonic()
        except (BrokenPipeError, ConnectionResetError, OSError):
            pass
        finally:
            try:
                self.connection.settimeout(30.0)
            except Exception:
                pass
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

        OFFICE_MIMES = {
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
            ".png": "image/png",
            ".jpg": "image/jpeg",
            ".jpeg": "image/jpeg",
            ".gif": "image/gif",
            ".webp": "image/webp",
            ".bmp": "image/bmp",
            ".ico": "image/x-icon",
            ".avif": "image/avif",
            ".mp4": "video/mp4",
            ".m4v": "video/mp4",
            ".webm": "video/webm",
            ".mov": "video/quicktime",
            ".mkv": "video/x-matroska",
            ".avi": "video/x-msvideo",
            ".mp3": "audio/mpeg",
            ".wav": "audio/wav",
            ".m4a": "audio/mp4",
            ".flac": "audio/flac",
            ".ogg": "audio/ogg",
            ".opus": "audio/opus",
            ".aac": "audio/aac",
            ".zip": "application/zip",
        }
        ext_lower = fp.suffix.lower()
        ctype = OFFICE_MIMES.get(ext_lower) or mimetypes.guess_type(str(fp))[0] or "application/octet-stream"
        force_dl = ext_lower in FORCE_DOWNLOAD_EXT
        disp = "attachment" if (force_dl or (download or "").strip() in ("1", "true", "yes")) else "inline"
        clean_stem = re.sub(r'[^A-Za-z0-9_.-]', '', fp.stem)[:30] or "document"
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
        self.send_header("Content-Disposition", f"{disp}; filename=\"{safe_ascii}\"; filename*=UTF-8''{urllib.parse.quote(fp.name)}")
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

    def _api_upload(self, body):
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
        try:
            save_path.write_bytes(raw_bytes)
        except Exception as exc:
            return self._json(500, {"error": f"保存文件失败：{exc}"})

        log(f"uploaded {'image' if is_image else 'file'}: {save_name} ({len(raw_bytes)} bytes)")
        return self._json(200, {
            "ok": True,
            "filename": orig_filename,
            "saved_name": save_name,
            "is_image": is_image,
            "size": len(raw_bytes),
            "path": str(save_path.resolve()),
            "url": f"/api/file?path={urllib.parse.quote(str(save_path.resolve()))}"
        })

    def _api_send(self, path, body):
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
        with db() as conn:
            exists = conn.execute("SELECT 1 FROM sessions WHERE id=?", (sid,)).fetchone()
        if not exists:
            return self._json(404, {"error": "会话不存在"})
        res = start_job(sid, text, image=image, file=file_path)
        if "error" in res:
            return self._json(429, res)
        return self._json(200, res)

    def _api_abort(self, path):
        m = re.fullmatch(r"/api/sessions/([^/]+)/abort", path)
        if not m:
            return self._json(404, {"error": "接口不存在"})
        sid = m.group(1)
        proc = None
        killed = False
        with JOBS_LOCK:
            jid = SESSION_JOB.get(sid)
            if jid and jid in JOBS:
                JOBS[jid]["aborted"] = True
                proc = JOBS[jid].get("proc")
            q = SESSION_QUEUE.pop(sid, None) or []
            for qjid in q:
                if qjid in JOBS:
                    JOBS[qjid]["aborted"] = True
                    JOBS[qjid]["status"] = "done"
                    JOBS[qjid]["ended_at"] = time.time()
        if proc is not None and proc.poll() is None:
            _kill_proc_tree(proc)
            killed = True
        _notify_session(sid, "job", {"session_id": sid, "status": "done", "aborted": True})
        log(f"abort requested: sid={sid} killed={killed}")
        return self._json(200, {"ok": True, "aborted": True, "killed": killed})

    def _api_rename(self, path, body):
        m = re.fullmatch(r"/api/sessions/([^/]+)/rename", path)
        if not m:
            return self._json(404, {"error": "接口不存在"})
        sid = m.group(1)
        title = _s(body.get("title")).strip()[:80]
        if not title:
            return self._json(400, {"error": "标题为空"})
        with db() as conn:
            exists = conn.execute("SELECT 1 FROM sessions WHERE id=?", (sid,)).fetchone()
        if not exists:
            return self._json(404, {"error": "会话不存在"})
        try:
            r = subprocess.run([str(HERMES_BIN), "sessions", "rename", sid, title],
                               capture_output=True, text=True, encoding="utf-8",
                               errors="replace", timeout=60, creationflags=0x08000000,
                               env={**os.environ, "HERMES_HOME": str(HERMES_HOME)})
            if r.returncode != 0:
                return self._json(500, {"error": (r.stderr or r.stdout or "重命名失败")[-400:]})
        except Exception as exc:
            return self._json(500, {"error": f"重命名失败：{exc}"})
        return self._json(200, {"ok": True})

    def _api_models(self):
        """Hermes 模型清单：只含桌面端蓝色开关勾选的模型；附思考强度档位与当前值。"""
        prefs = read_desktop_prefs()
        out = {"current_model": "", "current_provider": "", "current_effort": "",
               "effort_levels": [{"value": v, "label": l} for v, l in [
                   ("none", "None"), ("minimal", "Minimal"), ("low", "Low"),
                   ("medium", "Medium"), ("high", "High"), ("xhigh", "Extra High"),
                   ("max", "Max"), ("ultra", "Ultra")]],
               "groups": [], "visible_only": False}
        try:
            text = CONFIG_YAML.read_text(encoding="utf-8")
        except OSError:
            text = ""
        m = re.search(r"^model:\s*\n((?:[ ]{2,}\S.*\n)*)", text, re.M)
        if m:
            block = m.group(1)
            dm = re.search(r"^[ ]{2}default:\s*(\S+)", block, re.M)
            pm = re.search(r"^[ ]{2}provider:\s*(\S+)", block, re.M)
            if dm:
                out["current_model"] = dm.group(1).strip("'\"")
            if pm:
                out["current_provider"] = pm.group(1).strip("'\"")
        efforts = re.findall(r"reasoning_effort:\s*['\"]?([A-Za-z]*)['\"]?", text)
        cfg_effort = next((e.lower() for e in efforts if e), "")
        out["current_effort"] = prefs.get("effort") or cfg_effort or "max"

        visible = [k for k in prefs.get("visible", []) if k and not k.endswith("::")]
        out["visible_only"] = bool(visible)
        groups = {}

        def group(slug):
            return groups.setdefault(slug, {"provider": slug, "name": slug,
                                            "models": [], "_seen": set()})

        def add(slug, model):
            g = group(slug)
            if model and model not in g["_seen"]:
                g["_seen"].add(model)
                g["models"].append(model)

        if visible:
            for key in visible:
                prov, _, model = key.rpartition("::")
                add(prov, model)
        else:
            pm2 = re.search(r"^providers:\s*\n((?:[ \t]+\S.*\n|(?:[ \t]*\n))*)", text, re.M)
            if pm2:
                cur, in_models = None, False
                for line in pm2.group(1).splitlines():
                    km = re.match(r"^  ([A-Za-z0-9_.-]+):\s*$", line)
                    if km:
                        cur, in_models = km.group(1), False
                        group(cur)
                        continue
                    if cur is None:
                        continue
                    if re.match(r"^    models:\s*$", line):
                        in_models = True
                        continue
                    if in_models:
                        em2 = re.match(r"^      ['\"]?([^:'\"]+)['\"]?\s*:", line)
                        if em2:
                            add(cur, em2.group(1).strip())
                            continue
                        in_models = False
                    dm2 = re.match(r"^    model:\s*(\S+)", line)
                    if dm2:
                        add(cur, dm2.group(1).strip("'\""))
            try:
                cache = json.loads((HERMES_HOME / "provider_models_cache.json")
                                   .read_text(encoding="utf-8"))
                for slug, data in cache.items():
                    for model in (data.get("models") or []):
                        add(slug, model)
            except Exception:
                pass

        builtin = {"xiaomi": "Xiaomi MiMo", "alibaba": "Alibaba", "copilot": "GitHub Copilot",
                   "ollama-cloud": "Ollama Cloud", "opencode-free": "OpenCode Free",
                   "nvidia": "NVIDIA NIM", "nvidia-build": "NVIDIA Build",
                   "sensenova": "商汤 Sensenova", "openai": "DeepSeek 本地代理",
                   "openai-api": "OpenAI API", "moa": "MoA", "custom": "自定义",
                   "alibaba-cn": "Alibaba CN", "alibaba-coding-plan": "Alibaba 编码套餐"}
        names = {}
        pm3 = re.search(r"^providers:\s*\n((?:[ \t]+\S.*\n|(?:[ \t]*\n))*)", text, re.M)
        if pm3:
            cur = None
            for line in pm3.group(1).splitlines():
                km = re.match(r"^  ([A-Za-z0-9_.-]+):\s*$", line)
                if km:
                    cur = km.group(1)
                nm = re.match(r"^    name:\s*(.+?)\s*$", line)
                if nm and cur:
                    names[cur] = nm.group(1).strip("'\"")

        out["groups"] = []
        for slug, g in groups.items():
            models = []
            for model in g["models"]:
                models.append({
                    "key": f"{slug}::{model}",
                    "model": model,
                    "label": model_display_name(model),
                })
            if not models:
                continue
            out["groups"].append({
                "provider": slug,
                "name": names.get(slug) or builtin.get(slug) or g["name"],
                "models": models,
            })
        return self._json(200, out)

    def _api_switch_model(self, path, body):
        m = re.fullmatch(r"/api/sessions/([^/]+)/model", path)
        if not m:
            return self._json(404, {"error": "接口不存在"})
        sid = m.group(1)
        model = _s(body.get("model")).strip()
        if not re.fullmatch(r"[A-Za-z0-9._:/-]{1,100}", model):
            return self._json(400, {"error": "模型名不合法"})
        with db() as conn:
            exists = conn.execute("SELECT 1 FROM sessions WHERE id=?", (sid,)).fetchone()
        if not exists:
            return self._json(404, {"error": "会话不存在"})
        res = start_job(sid, f"/model {model}")
        if "error" in res:
            return self._json(429, res)
        return self._json(200, res)

    def _api_switch_effort(self, path, body):
        m = re.fullmatch(r"/api/sessions/([^/]+)/reasoning", path)
        if not m:
            return self._json(404, {"error": "接口不存在"})
        sid = m.group(1)
        level = _s(body.get("effort")).strip().lower()
        if level not in ("none", "minimal", "low", "medium", "high", "xhigh", "max", "ultra"):
            return self._json(400, {"error": "强度档位不合法"})
        with db() as conn:
            exists = conn.execute("SELECT 1 FROM sessions WHERE id=?", (sid,)).fetchone()
        if not exists:
            return self._json(404, {"error": "会话不存在"})
        res = start_job(sid, f"/reasoning {level}")
        if "error" in res:
            return self._json(429, res)
        return self._json(200, res)

    def _api_new_conversation(self, body):
        text = _s(body.get("text")).strip()
        image = _s(body.get("image")).strip() or None
        file_path = _s(body.get("file")).strip() or None
        model = _s(body.get("model")).strip() or None
        effort = _s(body.get("effort")).strip().lower() or None
        if not text and not image and not file_path:
            return self._json(400, {"error": "消息、图片或文件不能全部为空"})
        if len(text) > 28000:
            return self._json(400, {"error": "消息过长"})
        if image and not os.path.isfile(image):
            return self._json(400, {"error": "图片文件不存在"})
        if file_path and not os.path.isfile(file_path):
            return self._json(400, {"error": "上传文件不存在"})
        if model and not re.fullmatch(r"[A-Za-z0-9._:/-]{1,100}", model):
            return self._json(400, {"error": "模型名不合法"})
        if effort and effort not in ("none", "minimal", "low", "medium", "high", "xhigh", "max", "ultra"):
            return self._json(400, {"error": "强度档位不合法"})
        res = start_job(None, text, discover_new=True, model=model, effort=effort, image=image, file=file_path)
        if "error" in res:
            return self._json(429, res)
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
                parts = line.strip().split()
                return int(parts[-1])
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
                print("未找到正在运行的 Hermes 服务进程")
                return
            r = subprocess.run(["taskkill", "/PID", str(pid), "/F", "/T"],
                               capture_output=True, creationflags=0x08000000)
            print(f"已停止 PID {pid}" if r.returncode == 0 else f"停止失败：{r.stderr.decode('gbk', 'replace')}")
            try:
                PID_FILE.unlink(missing_ok=True)
            except OSError:
                pass
        except Exception as exc:
            print(f"停止失败：{exc}")
        return

    _ensure_env_secret("HERMES_WEB_SECRET")
    _prune_old_uploads()
    try:
        if LOG_FILE.exists() and LOG_FILE.stat().st_size > 5 * 1024 * 1024:
            LOG_FILE.replace(LOG_FILE.with_suffix(LOG_FILE.suffix + ".1"))
    except OSError:
        pass
    try:
        with ThreadingHTTPServer((BIND, PORT), Handler) as httpd:
            PID_FILE.write_text(str(os.getpid()), encoding="utf-8")
            log(f"server start on {BIND}:{PORT} pid={os.getpid()}")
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
