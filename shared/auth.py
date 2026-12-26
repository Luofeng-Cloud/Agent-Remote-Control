"""Standalone authentication for Agent Remote Control (reads solely from .env)."""

from __future__ import annotations

import base64
import hashlib
import hmac
import http.cookies
import json
import os
import re
import secrets
import threading
import time
from pathlib import Path
from typing import Any

from .proc import parse_env_file, upsert_env_kv

_PASS_ALPHABET = "ABCDEFGHJKLMNPQRSTUVWXYZabcdefghijkmnopqrstuvwxyz23456789"


def generate_strong_password(length: int = 16) -> str:
    """Generate an unambiguous random alphanumeric password."""
    return "".join(secrets.choice(_PASS_ALPHABET) for _ in range(max(12, length)))

COOKIE_NAME = "arc2_session"
COOKIE_TTL = 365 * 24 * 3600
DEFAULT_WEB_USER = "admin"
DEFAULT_WEB_PASSWORD = "123456"

_LOGIN_LOCK = threading.Lock()
_LOGIN_FAILS: dict[str, list[float]] = {}
_MAX_LOGIN_FAIL_IPS = 1024
_SECRET_LOCK = threading.Lock()
_SECRET_CACHE: str | None = None


def _ct_eq(a: str, b: str) -> bool:
    """Constant-time string comparison safe for non-ASCII UTF-8 strings."""
    return hmac.compare_digest(a.encode("utf-8"), b.encode("utf-8"))


def _ensure_arc2_secret(env_path: Path) -> str:
    global _SECRET_CACHE
    with _SECRET_LOCK:
        if _SECRET_CACHE:
            return _SECRET_CACHE
        env = parse_env_file(env_path)
        sec = (env.get("ARC2_WEB_SECRET") or os.environ.get("ARC2_WEB_SECRET") or "").strip()
        if len(sec) >= 32:
            _SECRET_CACHE = sec
            return sec
        sec = secrets.token_hex(32)
        env_path.parent.mkdir(parents=True, exist_ok=True)
        lines: list[str] = []
        if env_path.is_file():
            lines = env_path.read_text(encoding="utf-8", errors="replace").splitlines()
        replaced = False
        new_lines: list[str] = []
        for line in lines:
            if re.match(r"^\s*ARC2_WEB_SECRET\s*=", line):
                new_lines.append(f"ARC2_WEB_SECRET={sec}")
                replaced = True
            else:
                new_lines.append(line)
        if not replaced:
            new_lines.append(f"ARC2_WEB_SECRET={sec}")
        tmp = env_path.parent / f"{env_path.name}.tmp"
        tmp.write_text("\n".join(new_lines) + "\n", encoding="utf-8")
        tmp.replace(env_path)
        _SECRET_CACHE = sec
        return sec


def load_credentials(arc2_env_path: Path) -> tuple[str, list[dict[str, str]]]:
    """Load standalone credentials strictly from .env and environment."""
    secret = _ensure_arc2_secret(arc2_env_path)
    env = parse_env_file(arc2_env_path)
    creds: list[dict[str, str]] = []

    primary_user = (env.get("ARC2_WEB_USER") or os.environ.get("ARC2_WEB_USER") or DEFAULT_WEB_USER).strip() or DEFAULT_WEB_USER
    primary_pw = env.get("ARC2_WEB_PASSWORD") or os.environ.get("ARC2_WEB_PASSWORD") or ""
    primary_hash = (env.get("ARC2_WEB_PASSWORD_HASH") or os.environ.get("ARC2_WEB_PASSWORD_HASH") or "").strip()

    if primary_pw or primary_hash:
        creds.append({
            "source": "arc2",
            "username": primary_user,
            "password": primary_pw,
            "password_hash": primary_hash,
        })

    extra_raw = (env.get("ARC2_EXTRA_ACCOUNTS_JSON") or os.environ.get("ARC2_EXTRA_ACCOUNTS_JSON") or "").strip()
    if extra_raw:
        try:
            items = json.loads(extra_raw)
            if isinstance(items, list):
                for item in items:
                    if not isinstance(item, dict):
                        continue
                    uname = str(item.get("username") or "").strip()
                    pw = str(item.get("password") or "")
                    pw_hash = str(item.get("password_hash") or "").strip()
                    if uname and (pw or pw_hash):
                        creds.append({
                            "source": "arc2_extra",
                            "username": uname,
                            "password": pw,
                            "password_hash": pw_hash,
                        })
        except Exception:
            pass

    if not creds:
        with _SECRET_LOCK:
            env2 = parse_env_file(arc2_env_path)
            u2 = (env2.get("ARC2_WEB_USER") or os.environ.get("ARC2_WEB_USER") or DEFAULT_WEB_USER).strip() or DEFAULT_WEB_USER
            pw2 = env2.get("ARC2_WEB_PASSWORD") or os.environ.get("ARC2_WEB_PASSWORD") or ""
            hash2 = (env2.get("ARC2_WEB_PASSWORD_HASH") or os.environ.get("ARC2_WEB_PASSWORD_HASH") or "").strip()
            if pw2 or hash2:
                creds.append({
                    "source": "arc2",
                    "username": u2,
                    "password": pw2,
                    "password_hash": hash2,
                })
            else:
                generated_pw = DEFAULT_WEB_PASSWORD
                upsert_env_kv(
                    arc2_env_path,
                    {
                        "ARC2_WEB_USER": u2,
                        "ARC2_WEB_PASSWORD": generated_pw,
                    },
                )
                creds.append({
                    "source": "auto_generated",
                    "username": u2,
                    "password": generated_pw,
                    "password_hash": "",
                })

    return secret, creds


def describe_credentials(arc2_env_path: Path) -> dict[str, Any]:
    """Return structured credential summary (without exposing in HTTP responses)."""
    _, creds = load_credentials(arc2_env_path)
    primary_src = creds[0] if creds else None
    primary = None
    if primary_src:
        primary = {
            "source": primary_src.get("source", ""),
            "username": primary_src.get("username", "admin"),
            "has_password": bool(primary_src.get("password")),
            "has_hash": bool(primary_src.get("password_hash")),
        }
    return {"mode": "standalone", "primary": primary, "count": len(creds)}


def _verify_scrypt(password: str, encoded: str) -> bool:
    try:
        algo, n, r, p, salt_b64, hash_b64 = encoded.split("$")
        if algo != "scrypt":
            return False
        salt = base64.b64decode(salt_b64)
        want = base64.b64decode(hash_b64)
        got = hashlib.scrypt(
            password.encode("utf-8"),
            salt=salt,
            n=int(n),
            r=int(r),
            p=int(p),
            dklen=len(want),
        )
        return hmac.compare_digest(got, want)
    except Exception:
        return False


def verify_login(arc2_env_path: Path, username: str, password: str) -> tuple[bool, str]:
    """Validate username/password against configured Agent Remote Control accounts.

    If username is omitted/empty, matches against any configured account password.
    """
    if not password:
        return False, ""
    _, creds = load_credentials(arc2_env_path)
    u = (username or "").strip()
    for c in creds:
        if u and not _ct_eq(u, c["username"]):
            continue
        matched = False
        if c.get("password") and _ct_eq(password, c["password"]):
            matched = True
        elif c.get("password_hash") and _verify_scrypt(password, c["password_hash"]):
            matched = True
        if matched:
            return True, c["username"]
    return False, ""


def make_cookie(secret: str, username: str) -> str:
    exp = int(time.time()) + COOKIE_TTL
    payload = f"{username}|{exp}".encode("utf-8")
    sig = hmac.new(secret.encode("utf-8"), payload, hashlib.sha256).hexdigest()
    raw = f"{username}|{exp}|{sig}".encode("utf-8")
    return base64.urlsafe_b64encode(raw).decode("ascii")


def check_cookie(secret: str, val: str) -> str | None:
    if not val:
        return None
    try:
        decoded = base64.urlsafe_b64decode(val.encode("ascii")).decode("utf-8")
        parts = decoded.split("|")
        if len(parts) != 3:
            return None
        user, exp_s, sig = parts
        exp = int(exp_s)
        if exp < int(time.time()):
            return None
        expected = hmac.new(secret.encode("utf-8"), f"{user}|{exp}".encode("utf-8"), hashlib.sha256).hexdigest()
        if hmac.compare_digest(sig, expected):
            return user
    except Exception:
        return None
    return None


def _trusted_tailscale_users(arc2_env_path: Path) -> list[str]:
    env = parse_env_file(arc2_env_path)
    raw = (env.get("ARC2_TRUST_TAILSCALE_USER") or os.environ.get("ARC2_TRUST_TAILSCALE_USER") or "").strip()
    if not raw:
        return []
    users: list[str] = []
    for tok in re.split(r"[\s,;]+", raw):
        t = tok.strip().lower()
        if t and t != "*" and t not in users:
            users.append(t)
    return users


def parse_request_auth(headers: Any, arc2_env_path: Path, client_ip: str = "") -> tuple[str | None, str]:
    raw_cookie = headers.get("Cookie", "")
    if raw_cookie:
        c = http.cookies.SimpleCookie()
        try:
            c.load(raw_cookie)
            morsel = c.get(COOKIE_NAME)
            if morsel:
                secret, _ = load_credentials(arc2_env_path)
                user = check_cookie(secret, morsel.value)
                if user:
                    return user, "cookie"
        except Exception:
            pass

    trusted = _trusted_tailscale_users(arc2_env_path)
    if trusted and client_ip in ("127.0.0.1", "::1", "::ffff:127.0.0.1"):
        proto = (headers.get("X-Forwarded-Proto") or "").strip().lower()
        fetch_site = (headers.get("Sec-Fetch-Site") or "").strip().lower()
        ts_login = (headers.get("Tailscale-User-Login") or "").strip()
        if proto == "https" and fetch_site != "cross-site" and ts_login:
            ts_lower = ts_login.lower()
            for allow in trusted:
                if _ct_eq(ts_lower, allow):
                    return ts_login, "tailscale"

    return None, ""


def parse_request_user(headers: Any, arc2_env_path: Path, client_ip: str = "") -> str | None:
    user, _ = parse_request_auth(headers, arc2_env_path, client_ip=client_ip)
    return user


def _prune_login_fails_unlocked(now: float) -> None:
    expired = [k for k, ts_list in _LOGIN_FAILS.items() if not any(now - t < 300 for t in ts_list)]
    for k in expired:
        _LOGIN_FAILS.pop(k, None)
    while len(_LOGIN_FAILS) > _MAX_LOGIN_FAIL_IPS:
        _LOGIN_FAILS.pop(next(iter(_LOGIN_FAILS)))


def is_rate_limited(ip: str) -> bool:
    now = time.time()
    with _LOGIN_LOCK:
        _prune_login_fails_unlocked(now)
        fails = [t for t in _LOGIN_FAILS.get(ip, []) if now - t < 300]
        if fails:
            _LOGIN_FAILS[ip] = fails
        else:
            _LOGIN_FAILS.pop(ip, None)
        return len(fails) >= 10


def record_login_fail(ip: str) -> None:
    now = time.time()
    with _LOGIN_LOCK:
        _prune_login_fails_unlocked(now)
        fails = [t for t in _LOGIN_FAILS.get(ip, []) if now - t < 300]
        fails.append(now)
        _LOGIN_FAILS[ip] = fails
        while len(_LOGIN_FAILS) > _MAX_LOGIN_FAIL_IPS:
            _LOGIN_FAILS.pop(next(iter(_LOGIN_FAILS)))


def clear_login_fail(ip: str) -> None:
    with _LOGIN_LOCK:
        _LOGIN_FAILS.pop(ip, None)
