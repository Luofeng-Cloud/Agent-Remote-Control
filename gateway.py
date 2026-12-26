#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Unified / Single-Mode Web Gateway for Agent Remote Control."""

from __future__ import annotations

import argparse
import concurrent.futures
import html
import http.server
import json
import mimetypes
import os
import queue
import re
import socketserver
import sys
import threading
import time
import traceback
import urllib.parse
from pathlib import Path
from typing import Any

APP_DIR = Path(__file__).resolve().parent
if str(APP_DIR) not in sys.path:
    sys.path.insert(0, str(APP_DIR))

ENV_FILE = APP_DIR / ".env"
WEB_DIST_DIR = APP_DIR / "web" / "dist"
WEB_STATIC_DIR = APP_DIR / "web" / "static"
UPLOADS_DIR = APP_DIR / "uploads"

from shared.auth import (  # noqa: E402
    COOKIE_NAME,
    COOKIE_TTL,
    clear_login_fail,
    is_rate_limited,
    load_credentials,
    make_cookie,
    parse_request_auth,
    record_login_fail,
    verify_login,
)
from shared.events import EVENT_BUS, format_sse  # noqa: E402
from shared.files import (  # noqa: E402
    list_directory_tree,
    register_allowed_files,
    save_upload,
    search_workspace_files,
    serve_file,
)
from shared.proc import kill_proc_tree, parse_env_file, pid_alive  # noqa: E402
from shared.queue import QUEUE_MANAGER  # noqa: E402
from shared.checkpoints import CHECKPOINT_MANAGER  # noqa: E402

ADAPTER_SPECS = [
    ("antigravity", "adapters.antigravity", "AntigravityAdapter"),
    ("claude", "adapters.claude", "ClaudeAdapter"),
    ("codex", "adapters.codex", "CodexAdapter"),
    ("deepseek", "adapters.deepseek", "DeepSeekAdapter"),
    ("hermes", "adapters.hermes", "HermesAdapter"),
    ("kimi", "adapters.kimi", "KimiAdapter"),
    ("minimax", "adapters.minimax", "MinimaxAdapter"),
    ("mimo", "adapters.mimo", "MimoAdapter"),
    ("opencode", "adapters.opencode", "OpenCodeAdapter"),
    ("workbuddy", "adapters.workbuddy", "WorkBuddyAdapter"),
]
VALID_AGENTS = {spec[0] for spec in ADAPTER_SPECS}

RUNTIME_CFG: dict[str, Any] = {
    "host": "127.0.0.1",
    "port": 9300,
    "mode": "multi",
    "single_agent": "",
    "enabled_agents": [],
    "pid_file": APP_DIR / "arc2.pid",
    "log_file": APP_DIR / "arc2.log",
}
ADAPTERS: dict[str, Any] = {}
AGENT_SUBPATHS = {spec[0] for spec in ADAPTER_SPECS}


class _PayloadTooLarge(Exception):
    pass


def _supports_checkpoints(ad: Any) -> bool:
    try:
        return ad.capabilities().get("file_checkpoint", True) is not False
    except Exception:
        return False


def _count_user_turns(ad: Any, sid: str) -> int | None:
    try:
        if hasattr(ad, "count_user_turns"):
            res = ad.count_user_turns(sid)
            if isinstance(res, int) and not isinstance(res, bool) and res >= 0:
                return res
            return None
        code, res = ad.get_session(sid)
        if code == 200 and isinstance(res, dict):
            msgs = res.get("messages") or []
            return sum(1 for m in msgs if isinstance(m, dict) and m.get("role") == "user")
    except Exception:
        pass
    return None


def _is_safe_sid(sid: str) -> bool:
    if not sid or sid in (".", ".."):
        return False
    if any(ch in sid for ch in ("/", "\\", "*", "?", "[", "]")):
        return False
    if ".." in sid:
        return False
    if any(ord(ch) < 32 or ord(ch) == 127 for ch in sid):
        return False
    return True


def _log_file() -> Path:
    return Path(RUNTIME_CFG["log_file"])


def _pid_file() -> Path:
    return Path(RUNTIME_CFG["pid_file"])


def _web_dir() -> Path:
    return WEB_DIST_DIR


def _resolve_web_file(rel: str) -> Path | None:
    clean = rel.lstrip("/")
    if not clean or ".." in Path(clean).parts:
        return None
    for base in (WEB_DIST_DIR, WEB_STATIC_DIR):
        try:
            base_res = base.resolve()
            fp = (base_res / clean).resolve()
            fp.relative_to(base_res)
            if fp.is_file():
                return fp
        except (OSError, ValueError):
            continue
    return None


def _versioned_icon(icon_rel: str, fallback_id: str = "") -> str:
    rel = (icon_rel or (f"icons/{fallback_id}.png" if fallback_id else "")).strip()
    if not rel:
        return rel
    fp = _resolve_web_file(rel)
    try:
        if fp is not None and fp.is_file():
            v = int(fp.stat().st_mtime)
            sep = "&" if "?" in rel else "?"
            return f"{rel}{sep}v={v}"
    except OSError:
        pass
    return rel


def _all_versioned_icons() -> dict[str, str]:
    return {aid: _versioned_icon(f"icons/{aid}.png", aid) for aid in sorted(AGENT_SUBPATHS)}


_LOG_LOCK = threading.Lock()
_SORTED_ADAPTERS_LOCK = threading.Lock()
_SORTED_ADAPTERS_CACHE: tuple[float, list[tuple[Any, dict[str, Any]]]] = (0.0, [])
_SORTED_ADAPTERS_TTL = 5.0


def log(msg: str) -> None:
    lf = _log_file()
    line = f"[{time.strftime('%Y-%m-%d %H:%M:%S')}] {msg}\n"
    with _LOG_LOCK:
        try:
            if lf.is_file() and lf.stat().st_size > 2 * 1024 * 1024:
                bak = lf.with_suffix(lf.suffix + ".1")
                lf.replace(bak)
            with lf.open("a", encoding="utf-8", errors="replace") as f:
                f.write(line)
        except OSError:
            pass


def _load_runtime_cfg(
    *,
    mode_arg: str = "",
    agent_arg: str = "",
    host_arg: str = "",
    port_arg: int = 0,
    pid_arg: str = "",
    log_arg: str = "",
) -> dict[str, Any]:
    env = parse_env_file(ENV_FILE)

    mode = (mode_arg or env.get("ARC2_MODE") or os.environ.get("ARC2_MODE") or "multi").strip().lower()
    if mode not in ("multi", "single"):
        mode = "multi"

    single_agent = (agent_arg or env.get("ARC2_AGENT") or os.environ.get("ARC2_AGENT") or "").strip().lower()
    if mode == "single":
        if single_agent not in VALID_AGENTS:
            raise ValueError(f"单 Agent 模式必须指定有效 --agent ({', '.join(sorted(VALID_AGENTS))})")
    else:
        single_agent = ""

    host = (host_arg or env.get("ARC2_HOST") or os.environ.get("ARC2_HOST") or "127.0.0.1").strip() or "127.0.0.1"
    port_raw = (env.get("ARC2_PORT") or os.environ.get("ARC2_PORT") or "9300").strip()
    try:
        default_port = int(port_raw)
    except ValueError:
        default_port = 9300
    port = port_arg if port_arg > 0 else default_port

    enabled_raw = (env.get("ARC2_ENABLED_AGENTS") or os.environ.get("ARC2_ENABLED_AGENTS") or "").strip().lower()
    enabled_agents: list[str] = []
    if enabled_raw and enabled_raw not in ("auto", "all"):
        for tok in re.split(r"[\s,;]+", enabled_raw):
            tok = tok.strip()
            if tok in VALID_AGENTS and tok not in enabled_agents:
                enabled_agents.append(tok)

    default_pid = APP_DIR / (f"arc2-{single_agent}.pid" if mode == "single" else "arc2.pid")
    default_log = APP_DIR / (f"arc2-{single_agent}.log" if mode == "single" else "arc2.log")
    pid_file = Path(pid_arg).expanduser().resolve() if pid_arg else default_pid
    log_file = Path(log_arg).expanduser().resolve() if log_arg else default_log

    return {
        "host": host,
        "port": port,
        "mode": mode,
        "single_agent": single_agent,
        "enabled_agents": enabled_agents,
        "pid_file": pid_file,
        "log_file": log_file,
    }


def _build_adapters(
    mode: str,
    single_agent: str,
    enabled_agents: list[str] | None = None,
) -> dict[str, Any]:
    """Instantiate adapters for single mode or multi mode.

    When ``enabled_agents`` is empty (``ARC2_ENABLED_AGENTS=auto`` or unset),
    multi mode loads all registered adapters so unready agents stay visible in
    the switcher and activate as soon as they are installed/logged in.
    """
    adapters: dict[str, Any] = {}
    allowed = set(enabled_agents or [])
    for key, mod_name, cls_name in ADAPTER_SPECS:
        if mode == "single":
            if key != single_agent:
                continue
        elif allowed and key not in allowed:
            continue
        try:
            mod = __import__(mod_name, fromlist=[cls_name])
            cls = getattr(mod, cls_name)
            adapters[key] = cls()
        except Exception as exc:
            log(f"adapter load skipped ({key}): {exc}")
    return adapters


def _all_extra_roots(agent_key: str | None = None) -> list[Path]:
    roots: list[Path] = []
    seen: set[str] = set()
    items = [ADAPTERS[agent_key]] if agent_key and agent_key in ADAPTERS else list(ADAPTERS.values())
    for ad in items:
        try:
            for r in ad.extra_file_roots():
                k = os.path.normcase(str(r))
                if k not in seen:
                    seen.add(k)
                    roots.append(r)
        except Exception:
            continue
    return roots


class GatewayHandler(http.server.BaseHTTPRequestHandler):
    server_version = "AgentRemoteControl/2.1"
    protocol_version = "HTTP/1.1"

    def log_message(self, format: str, *args: Any) -> None:
        return

    def _client_ip(self) -> str:
        peer = self.client_address[0] if self.client_address else ""
        if peer in ("127.0.0.1", "::1", "::ffff:127.0.0.1") and self._is_https_req():
            parts = [p.strip() for p in (self.headers.get("X-Forwarded-For") or "").split(",") if p.strip()]
            if parts:
                return parts[-1]
        return peer

    def _is_https_req(self) -> bool:
        proto = (self.headers.get("X-Forwarded-Proto") or "").strip().lower()
        return proto == "https"

    def _cookie_header(self, val: str, max_age: int) -> str:
        sec = "; Secure" if self._is_https_req() else ""
        return f"{COOKIE_NAME}={val}; Max-Age={max_age}; Path=/; HttpOnly; SameSite=Lax{sec}"

    def _json(self, code: int, data: Any, extra: dict[str, str] | None = None) -> None:
        raw = json.dumps(data, ensure_ascii=False).encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(raw)))
        self.send_header("Cache-Control", "no-store")
        if extra:
            for k, v in extra.items():
                self.send_header(k, v)
        self.end_headers()
        self.wfile.write(raw)

    def _send_bytes(self, code: int, content_type: str, raw: bytes, cache_control: str = "no-cache") -> None:
        self.send_response(code)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(raw)))
        self.send_header("Cache-Control", cache_control)
        self.end_headers()
        self.wfile.write(raw)

    def _read_json(self, max_bytes: int = 38 * 1024 * 1024) -> dict[str, Any]:
        cl_raw = self.headers.get("Content-Length")
        if not cl_raw:
            return {}
        try:
            cl = int(cl_raw)
        except ValueError:
            return {}
        if cl < 0 or cl > max_bytes:
            raise _PayloadTooLarge("请求体过大")
        raw = self.rfile.read(cl) if cl > 0 else b""
        if not raw:
            return {}
        obj = json.loads(raw.decode("utf-8"))
        return obj if isinstance(obj, dict) else {}

    def _authed_info(self) -> tuple[str | None, str]:
        peer_ip = self.client_address[0] if self.client_address else ""
        return parse_request_auth(self.headers, ENV_FILE, client_ip=peer_ip)

    def _authed_user(self) -> str | None:
        return self._authed_info()[0]

    @staticmethod
    def _norm_host(host: str, scheme: str = "") -> str:
        h = (host or "").strip().lower()
        if scheme == "https" and h.endswith(":443"):
            return h[:-4]
        if scheme == "http" and h.endswith(":80"):
            return h[:-3]
        return h

    def _check_post_csrf(self) -> tuple[bool, str]:
        ctype = (self.headers.get("Content-Type") or "").split(";", 1)[0].strip().lower()
        if ctype != "application/json":
            return False, "仅允许 application/json 请求"

        fetch_site = (self.headers.get("Sec-Fetch-Site") or "").strip().lower()
        if fetch_site and fetch_site not in ("same-origin", "none"):
            return False, "拒绝跨站请求"

        origin = (self.headers.get("Origin") or "").strip()
        if origin:
            if origin.lower() == "null":
                return False, "拒绝空 Origin 请求"
            parsed = urllib.parse.urlparse(origin)
            o_host = self._norm_host(parsed.netloc, parsed.scheme.lower())
            if not o_host:
                return False, "Origin 格式非法"
            allowed_hosts: set[str] = set()
            for hdr in ("Host", "X-Forwarded-Host"):
                raw_h = (self.headers.get(hdr) or "").split(",", 1)[0].strip()
                if raw_h:
                    allowed_hosts.add(self._norm_host(raw_h, parsed.scheme.lower()))
                    allowed_hosts.add(raw_h.lower())
            if allowed_hosts and o_host not in allowed_hosts:
                return False, "拒绝跨站 Origin 请求"

        return True, ""

    def _normalize_req_path(self, raw_path: str) -> tuple[str, str]:
        p = raw_path.split("?", 1)[0]
        if p == "/v2":
            p = "/"
        elif p.startswith("/v2/"):
            p = p[3:]
        return p, (raw_path.split("?", 1)[1] if "?" in raw_path else "")

    def _sorted_adapters(self, *, use_cache: bool = True) -> list[tuple[Any, dict[str, Any]]]:
        global _SORTED_ADAPTERS_CACHE
        now = time.monotonic()
        if use_cache:
            with _SORTED_ADAPTERS_LOCK:
                ts, cached = _SORTED_ADAPTERS_CACHE
                if cached and (now - ts) < _SORTED_ADAPTERS_TTL and len(cached) == len(ADAPTERS):
                    return list(cached)

        ads = list(ADAPTERS.values())

        def _probe(ad: Any) -> tuple[Any, dict[str, Any]]:
            try:
                st = ad.health_info() or {}
            except Exception as exc:
                st = {"ok": False, "error": str(exc)}
            return (ad, st)

        if len(ads) <= 1:
            items = [_probe(ad) for ad in ads]
        else:
            with concurrent.futures.ThreadPoolExecutor(max_workers=min(len(ads), 10)) as pool:
                items = list(pool.map(_probe, ads))
        items.sort(key=lambda pair: (0 if bool(pair[1].get("ok")) else 1, (pair[0].label or pair[0].id).lower()))
        with _SORTED_ADAPTERS_LOCK:
            _SORTED_ADAPTERS_CACHE = (time.monotonic(), list(items))
        return items

    def _public_config(self) -> dict[str, Any]:
        mode = RUNTIME_CFG["mode"]
        single = RUNTIME_CFG["single_agent"]
        ordered = self._sorted_adapters()
        brands = [
            {
                "id": ad.id,
                "label": ad.label,
                "short_name": ad.short_name or ad.label,
                "badge": ad.badge,
                "accent": ad.accent,
                "icon": _versioned_icon(ad.icon_path or f"icons/{ad.id}.png", ad.id),
            }
            for ad, _ in ordered
        ]
        if mode == "single" and single in ADAPTERS:
            default_agent = single
        else:
            default_agent = ""
            for ad, st in ordered:
                if ad.id == "antigravity" and st.get("ok"):
                    default_agent = ad.id
                    break
            if not default_agent:
                for ad, st in ordered:
                    if st.get("ok"):
                        default_agent = ad.id
                        break
            if not default_agent:
                default_agent = brands[0]["id"] if brands else "antigravity"
        return {
            "version": "2.1",
            "mode": mode,
            "single_agent": single,
            "default_agent": default_agent,
            "brands": brands,
        }

    def _build_manifest(self) -> dict[str, Any]:
        mode = RUNTIME_CFG["mode"]
        single = RUNTIME_CFG["single_agent"]
        if mode == "single" and single in ADAPTERS:
            ad = ADAPTERS[single]
            name = f"{ad.short_name or ad.label} Remote"
            icon = _versioned_icon(f"icons/{ad.id}.png", ad.id)
            return {
                "name": name,
                "short_name": ad.short_name or ad.label,
                "description": f"{ad.label} 独立远程控制工作台",
                "start_url": "./",
                "scope": "./",
                "display": "standalone",
                "background_color": "#151513",
                "theme_color": ad.accent,
                "icons": [
                    {"src": icon, "sizes": "192x192", "type": "image/png", "purpose": "any"},
                    {"src": icon, "sizes": "512x512", "type": "image/png", "purpose": "any maskable"},
                ],
            }
        return {
            "name": "Agent Remote Control",
            "short_name": "ARC",
            "description": "统一多 Agent 远程控制工作台",
            "start_url": "./",
            "scope": "./",
            "display": "standalone",
            "background_color": "#151513",
            "theme_color": "#151513",
            "icons": [
                {"src": _versioned_icon("icon-192.png"), "sizes": "192x192", "type": "image/png", "purpose": "any"},
                {"src": _versioned_icon("icon-512.png"), "sizes": "512x512", "type": "image/png", "purpose": "any maskable"},
            ],
        }

    def _render_index_html(self, raw: bytes, rel_path: str, query: str = "") -> bytes:
        icon_map = _all_versioned_icons()
        seg = rel_path.lstrip("/").replace("v2/", "", 1).split("/", 1)[0]
        matched_agent_subpath = seg if seg in icon_map else ""
        initial_agent = ""
        if RUNTIME_CFG["mode"] == "single" and RUNTIME_CFG["single_agent"] in icon_map:
            initial_agent = RUNTIME_CFG["single_agent"]
        if not initial_agent:
            qs = urllib.parse.parse_qs(query, keep_blank_values=False)
            q_agent = (qs.get("agent") or [""])[0]
            if q_agent in icon_map:
                initial_agent = q_agent
        if not initial_agent and matched_agent_subpath:
            initial_agent = matched_agent_subpath
        if not initial_agent:
            initial_agent = "antigravity"
        initial_icon = icon_map.get(initial_agent) or _versioned_icon("icons/antigravity.png", "antigravity")
        ad = ADAPTERS.get(initial_agent)
        page_title = ""
        if ad is not None:
            if RUNTIME_CFG["mode"] == "single":
                page_title = f"{ad.label} Remote"
            elif self._authed_user():
                page_title = f"{ad.label} · ARC"
        text = raw.decode("utf-8", errors="replace")
        if page_title:
            text = text.replace(
                "<title>Agent Remote Control</title>",
                f"<title>{html.escape(page_title)}</title>",
            )
        text = text.replace('href="icons/antigravity.png"', f'href="{initial_icon}"')
        text = text.replace(
            "window.__ARC_ICONS__={};",
            (
                f"window.__ARC_ICONS__={json.dumps(icon_map, ensure_ascii=False)};"
                f"window.__ARC_AGENT_SUBPATH__={json.dumps(matched_agent_subpath, ensure_ascii=False)};"
            ),
        )
        return text.encode("utf-8")

    def _serve_static(self, rel_path: str, query: str = "") -> bool:
        clean = rel_path.lstrip("/")
        if clean in ("", *AGENT_SUBPATHS) or any(clean == f"{a}/" for a in AGENT_SUBPATHS):
            clean = "index.html"
        for a in AGENT_SUBPATHS:
            if clean.startswith(f"{a}/"):
                clean = clean[len(a) + 1:]
                break
        if ".." in Path(clean).parts:
            return False
        fp = _resolve_web_file(clean)
        if fp is None:
            return False
        ext = fp.suffix.lower()
        mime_map = {
            ".html": "text/html; charset=utf-8",
            ".css": "text/css; charset=utf-8",
            ".js": "application/javascript; charset=utf-8",
            ".mjs": "application/javascript; charset=utf-8",
            ".json": "application/json; charset=utf-8",
            ".webmanifest": "application/manifest+json; charset=utf-8",
            ".png": "image/png",
            ".jpg": "image/jpeg",
            ".jpeg": "image/jpeg",
            ".webp": "image/webp",
            ".ico": "image/x-icon",
            ".svg": "image/svg+xml",
            ".woff2": "font/woff2",
        }
        ct = mime_map.get(ext) or (mimetypes.guess_type(str(fp))[0] or "application/octet-stream")
        if clean.startswith("assets/"):
            cache = "public, max-age=31536000, immutable"
        elif clean.startswith("icons/") or clean in (
            "index.html",
            "sw.js",
            "manifest.webmanifest",
            "favicon.ico",
            "icon-192.png",
            "icon-512.png",
        ):
            cache = "no-cache, must-revalidate"
        else:
            cache = "public, max-age=604800"
        data = fp.read_bytes()
        if clean == "index.html":
            data = self._render_index_html(data, rel_path, query)
        self._send_bytes(200, ct, data, cache_control=cache)
        return True

    def _stream_sse(
        self,
        channel: str,
        initial_event: str,
        initial_data: Any,
        *,
        poll_fn: Any = None,
        poll_interval: float = 1.5,
    ) -> None:
        self.close_connection = True
        self.send_response(200)
        self.send_header("Content-Type", "text/event-stream; charset=utf-8")
        self.send_header("Cache-Control", "no-cache, no-transform")
        self.send_header("Connection", "keep-alive")
        self.send_header("X-Accel-Buffering", "no")
        self.end_headers()

        sub_q = EVENT_BUS.subscribe(channel)
        try:
            payload = initial_data() if callable(initial_data) else initial_data
            if isinstance(payload, tuple) and len(payload) == 2 and isinstance(initial_event, str):
                ev_name, ev_data = payload
                self.wfile.write(format_sse(str(ev_name), ev_data))
            else:
                self.wfile.write(format_sse(initial_event, payload))
            self.wfile.flush()
            now = time.monotonic()
            last_ping = now
            next_poll = now + poll_interval
            while True:
                now = time.monotonic()
                ping_left = max(0.05, 15.0 - (now - last_ping))
                if poll_fn is not None:
                    wait_sec = max(0.05, min(ping_left, next_poll - now))
                else:
                    wait_sec = ping_left
                try:
                    msg = sub_q.get(timeout=wait_sec)
                    frame = format_sse(msg["event"], msg["data"], event_id=msg.get("id"))
                    self.wfile.write(frame)
                    self.wfile.flush()
                    last_ping = time.monotonic()
                except queue.Empty:
                    now = time.monotonic()
                    if poll_fn is not None and now >= next_poll:
                        next_poll = now + poll_interval
                        try:
                            polled = poll_fn()
                        except Exception:
                            polled = None
                        if polled is not None:
                            self.wfile.write(format_sse(polled[0], polled[1]))
                            self.wfile.flush()
                            last_ping = now
                    if time.monotonic() - last_ping >= 15.0:
                        self.wfile.write(b": ping\n\n")
                        self.wfile.flush()
                        last_ping = time.monotonic()
        except (BrokenPipeError, ConnectionResetError, ConnectionAbortedError, TimeoutError, OSError):
            return
        finally:
            EVENT_BUS.unsubscribe(channel, sub_q)

    def do_GET(self) -> None:
        try:
            path, query = self._normalize_req_path(self.path)
            qs = urllib.parse.parse_qs(query, keep_blank_values=False)
            q = lambda k, d="": (qs.get(k) or [d])[0]

            if path == "/api/health":
                base_health = {
                    "ok": True,
                    "version": "2.1",
                    "mode": RUNTIME_CFG["mode"],
                    "single_agent": RUNTIME_CFG["single_agent"],
                }
                if q("quick", "").lower() in ("1", "true") or not self._authed_user():
                    return self._json(200, base_health)
                return self._json(200, {
                    **base_health,
                    "agents": {ad.id: st for ad, st in self._sorted_adapters()},
                })

            if path == "/api/config":
                return self._json(200, self._public_config())

            if path == "/manifest.webmanifest" or path.endswith("/manifest.webmanifest"):
                raw = json.dumps(self._build_manifest(), ensure_ascii=False, indent=2).encode("utf-8")
                return self._send_bytes(200, "application/manifest+json; charset=utf-8", raw, cache_control="no-cache, must-revalidate")

            if path == "/api/me":
                user, auth_method = self._authed_info()
                return self._json(200, {
                    "authenticated": bool(user),
                    "user": user or "",
                    "auth_method": auth_method,
                    "version": "2.1",
                    "mode": RUNTIME_CFG["mode"],
                    "single_agent": RUNTIME_CFG["single_agent"],
                })

            if path.startswith("/api/"):
                if not self._authed_user():
                    return self._json(401, {"error": "请先登录"})
                return self._handle_api_get(path, q)

            raw_p = self.path.split("?", 1)[0]
            if raw_p in ("/v2", *(f"/{a}" for a in AGENT_SUBPATHS), *(f"/v2/{a}" for a in AGENT_SUBPATHS)):
                seg_name = raw_p.rsplit("/", 1)[-1]
                loc = f"{seg_name}/" + (f"?{query}" if query else "")
                self.send_response(302)
                self.send_header("Location", loc)
                self.send_header("Content-Length", "0")
                self.end_headers()
                return

            if self._serve_static(path, query):
                return
            if not path.startswith("/api/") and "." not in Path(path.rstrip("/") or "/").name:
                # Subpath-safe relative redirect so non-root --serve-path proxies stay under their mount prefix
                segs = [s for s in path.split("/") if s]
                up_count = max(0, len(segs) - (0 if path.endswith("/") else 1))
                rel_up = ("../" * up_count) if up_count > 0 else "./"
                target = rel_up + (f"?{query}" if query else "")
                self.send_response(302)
                self.send_header("Location", target)
                self.send_header("Content-Length", "0")
                self.end_headers()
                return
            self._send_bytes(404, "text/plain; charset=utf-8", b"Not Found")
        except (BrokenPipeError, ConnectionResetError, ConnectionAbortedError, TimeoutError):
            return
        except Exception as exc:
            log(f"GET error {self.path}: {traceback.format_exc()}")
            try:
                self._json(500, {"error": f"服务器内部错误：{exc}"})
            except Exception:
                pass

    def do_POST(self) -> None:
        try:
            path, _ = self._normalize_req_path(self.path)
            csrf_ok, csrf_err = self._check_post_csrf()
            if not csrf_ok:
                self.close_connection = True
                return self._json(403, {"error": csrf_err}, extra={"Connection": "close"})
            try:
                body = self._read_json()
            except _PayloadTooLarge:
                self.close_connection = True
                return self._json(413, {"error": "请求体过大"}, extra={"Connection": "close"})
            except Exception:
                return self._json(400, {"error": "JSON 解析失败"})

            if path == "/api/login":
                ip = self._client_ip()
                if is_rate_limited(ip):
                    return self._json(429, {"error": "尝试次数过多，请 5 分钟后再试"})
                username = str(body.get("username") or "").strip()
                password = str(body.get("password") or "")
                ok, matched_user = verify_login(ENV_FILE, username, password)
                if not ok:
                    record_login_fail(ip)
                    time.sleep(0.4)
                    return self._json(401, {"error": "账号或密码错误"})
                clear_login_fail(ip)
                secret, _ = load_credentials(ENV_FILE)
                cookie = make_cookie(secret, matched_user)
                return self._json(
                    200,
                    {"ok": True, "user": matched_user},
                    extra={"Set-Cookie": self._cookie_header(cookie, COOKIE_TTL)},
                )

            if path == "/api/logout":
                return self._json(
                    200,
                    {"ok": True},
                    extra={"Set-Cookie": self._cookie_header("", 0)},
                )

            if not self._authed_user():
                return self._json(401, {"error": "请先登录"})

            if path == "/api/upload":
                code, res = save_upload(
                    UPLOADS_DIR,
                    str(body.get("filename") or ""),
                    str(body.get("data") or ""),
                )
                if code == 200 and res.get("path"):
                    register_allowed_files([res["path"]])
                return self._json(code, res)

            return self._handle_api_post(path, body)
        except (BrokenPipeError, ConnectionResetError, ConnectionAbortedError, TimeoutError):
            return
        except Exception as exc:
            log(f"POST error {self.path}: {traceback.format_exc()}")
            try:
                self._json(500, {"error": f"服务器内部错误：{exc}"})
            except Exception:
                pass

    def _handle_api_get(self, path: str, q: Any) -> None:
        if path == "/api/events":
            watch_agent = q("agent", "").strip()
            if watch_agent in ADAPTERS:
                ad_w = ADAPTERS[watch_agent]
                fp_box: dict[str, Any] = {"fp": None}

                def _init_events() -> dict[str, Any]:
                    try:
                        fp_box["fp"] = ad_w.sessions_fingerprint()
                    except Exception:
                        fp_box["fp"] = None
                    cur_active = {k: sorted(ad.active_session_ids()) for k, ad in ADAPTERS.items()}
                    return {"ok": True, "active": cur_active}

                def _poll_list() -> tuple[str, dict[str, Any]] | None:
                    try:
                        cur_fp = ad_w.sessions_fingerprint()
                    except Exception:
                        return None
                    if cur_fp is not None and cur_fp != fp_box["fp"]:
                        fp_box["fp"] = cur_fp
                        return ("sessions_changed", {"agent": watch_agent})
                    return None

                return self._stream_sse(
                    "global",
                    "connected",
                    _init_events,
                    poll_fn=_poll_list,
                    poll_interval=2.5,
                )

            def _init_events_all() -> dict[str, Any]:
                cur_active = {k: sorted(ad.active_session_ids()) for k, ad in ADAPTERS.items()}
                return {"ok": True, "active": cur_active}

            return self._stream_sse("global", "connected", _init_events_all)

        if path == "/api/agents":
            agents_payload = []
            for ad, st in self._sorted_adapters():
                m = ad.meta(status=st)
                m["icon"] = _versioned_icon(m.get("icon") or f"icons/{ad.id}.png", ad.id)
                agents_payload.append(m)
            return self._json(200, {
                "mode": RUNTIME_CFG["mode"],
                "single_agent": RUNTIME_CFG["single_agent"],
                "agents": agents_payload,
            })

        if path == "/api/file" or path.startswith("/api/file/"):
            agent_key = q("agent", "").strip()
            raw_path = q("path", "").strip()
            if not raw_path and path.startswith("/api/file/"):
                rel_name = urllib.parse.unquote(path[len("/api/file/"):]).strip()
                if not rel_name or "/" in rel_name or "\\" in rel_name or ".." in rel_name:
                    return self._json(403, {"error": "非法文件路径"})
                raw_path = str((UPLOADS_DIR / rel_name).resolve())
            return serve_file(
                self,
                raw_path,
                extra_roots=_all_extra_roots(agent_key or None),
                uploads_dir=UPLOADS_DIR,
                download=q("download", ""),
            )

        if path == "/api/tree":
            agent_key = q("agent", "").strip()
            dir_path = q("path", "").strip()
            code, res = list_directory_tree(
                dir_path,
                extra_roots=_all_extra_roots(agent_key or None),
                uploads_dir=UPLOADS_DIR,
            )
            return self._json(code, res)

        if path == "/api/files/search":
            agent_key = q("agent", "").strip()
            dir_path = q("dir", "").strip()
            query_str = q("q", "").strip()
            code, res = search_workspace_files(
                query_str,
                dir_path,
                extra_roots=_all_extra_roots(agent_key or None),
                uploads_dir=UPLOADS_DIR,
            )
            return self._json(code, res)

        m = re.fullmatch(r"/api/a/([a-z0-9_-]+)/sessions", path)
        if m:
            ad = ADAPTERS.get(m.group(1))
            if not ad:
                return self._json(404, {"error": "未知或未启用的 Agent"})
            code, res = ad.list_sessions(query=q("q", ""), filter_key=q("filter", ""))
            return self._json(code, res)

        m = re.fullmatch(r"/api/a/([a-z0-9_-]+)/sessions/([^/]+)/events", path)
        if m:
            agent_key = m.group(1)
            ad = ADAPTERS.get(agent_key)
            if not ad:
                return self._json(404, {"error": "未知或未启用的 Agent"})
            sid = urllib.parse.unquote(m.group(2))
            if not _is_safe_sid(sid):
                return self._json(400, {"error": "非法会话 ID"})
            sess_fp_box: dict[str, Any] = {"fp": None}

            def _init_session() -> dict[str, Any]:
                try:
                    sess_fp_box["fp"] = ad.session_fingerprint(sid)
                except Exception:
                    sess_fp_box["fp"] = None
                c, s_snap = ad.get_session(sid)
                if c != 200:
                    s_snap = {"error": s_snap.get("error", "会话不存在"), "session": {"id": sid, "status": "idle"}, "messages": []}
                elif isinstance(s_snap, dict):
                    s_snap["queue"] = QUEUE_MANAGER.snapshot(agent_key, sid)
                return s_snap

            def _poll_session() -> tuple[str, Any] | None:
                try:
                    is_arc_active = sid in ad.active_session_ids()
                    cur_fp = ad.session_fingerprint(sid)
                except Exception:
                    return None
                if is_arc_active:
                    sess_fp_box["fp"] = cur_fp
                    return None
                if cur_fp is not None and cur_fp != sess_fp_box["fp"]:
                    sess_fp_box["fp"] = cur_fp
                    try:
                        c, new_snap = ad.get_session(sid)
                    except Exception:
                        return None
                    if c == 200:
                        if isinstance(new_snap, dict):
                            new_snap["queue"] = QUEUE_MANAGER.snapshot(agent_key, sid)
                        return ("snapshot", new_snap)
                return None

            return self._stream_sse(
                f"session:{agent_key}:{sid}",
                "snapshot",
                _init_session,
                poll_fn=_poll_session,
                poll_interval=1.2,
            )

        m = re.fullmatch(r"/api/a/([a-z0-9_-]+)/sessions/([^/]+)/changes", path)
        if m:
            ad = ADAPTERS.get(m.group(1))
            if not ad:
                return self._json(404, {"error": "未知或未启用的 Agent"})
            sid = urllib.parse.unquote(m.group(2))
            if not _is_safe_sid(sid):
                return self._json(400, {"error": "非法会话 ID"})
            code, res = ad.get_changes(sid)
            return self._json(code, res)

        m = re.fullmatch(r"/api/a/([a-z0-9_-]+)/sessions/([^/]+)/checkpoints", path)
        if m:
            agent_key = m.group(1)
            ad = ADAPTERS.get(agent_key)
            if not ad:
                return self._json(404, {"error": "未知或未启用的 Agent"})
            sid = urllib.parse.unquote(m.group(2))
            if not _is_safe_sid(sid):
                return self._json(400, {"error": "非法会话 ID"})
            return self._json(200, {"checkpoints": CHECKPOINT_MANAGER.list_checkpoints(agent_key, sid)})

        m = re.fullmatch(r"/api/a/([a-z0-9_-]+)/sessions/([^/]+)/rewind-preview", path)
        if m:
            agent_key = m.group(1)
            ad = ADAPTERS.get(agent_key)
            if not ad:
                return self._json(404, {"error": "未知或未启用的 Agent"})
            if not _supports_checkpoints(ad):
                return self._json(400, {"error": "该 Agent 暂不支持工作区文件快照"})
            sid = urllib.parse.unquote(m.group(2))
            if not _is_safe_sid(sid):
                return self._json(400, {"error": "非法会话 ID"})
            ti_raw = q("turn_index", "").strip()
            if not ti_raw:
                return self._json(400, {"error": "缺少或无效的轮次索引"})
            try:
                turn_index = int(ti_raw)
            except (ValueError, TypeError):
                return self._json(400, {"error": "无效的轮次索引"})
            if turn_index < 0:
                return self._json(400, {"error": "缺少轮次索引"})
            return self._json(200, CHECKPOINT_MANAGER.preview_restore(agent_key, sid, turn_index))

        m = re.fullmatch(r"/api/a/([a-z0-9_-]+)/sessions/([^/]+)/queue", path)
        if m:
            agent_key = m.group(1)
            ad = ADAPTERS.get(agent_key)
            if not ad:
                return self._json(404, {"error": "未知或未启用的 Agent"})
            sid = urllib.parse.unquote(m.group(2))
            if not _is_safe_sid(sid):
                return self._json(400, {"error": "非法会话 ID"})
            return self._json(200, QUEUE_MANAGER.snapshot(agent_key, sid))

        m = re.fullmatch(r"/api/a/([a-z0-9_-]+)/sessions/([^/]+)", path)
        if m:
            agent_key = m.group(1)
            ad = ADAPTERS.get(agent_key)
            if not ad:
                return self._json(404, {"error": "未知或未启用的 Agent"})
            sid = urllib.parse.unquote(m.group(2))
            if not _is_safe_sid(sid):
                return self._json(400, {"error": "非法会话 ID"})
            code, res = ad.get_session(sid)
            if code == 200 and isinstance(res, dict):
                res["queue"] = QUEUE_MANAGER.snapshot(agent_key, sid)
            return self._json(code, res)

        m = re.fullmatch(r"/api/a/([a-z0-9_-]+)/jobs/([^/]+)", path)
        if m:
            agent_key = m.group(1)
            ad = ADAPTERS.get(agent_key)
            if not ad:
                return self._json(404, {"error": "未知或未启用的 Agent"})
            jid = urllib.parse.unquote(m.group(2))
            code, res = ad.get_job(jid)
            if code == 200 and isinstance(res, dict) and res.get("session_id"):
                real_sid = str(res["session_id"])
                CHECKPOINT_MANAGER.bind_job_session(agent_key, jid, real_sid)
                QUEUE_MANAGER.bind_job_session(agent_key, jid, real_sid)
            return self._json(code, res)

        m = re.fullmatch(r"/api/a/([a-z0-9_-]+)/models", path)
        if m:
            ad = ADAPTERS.get(m.group(1))
            if not ad:
                return self._json(404, {"error": "未知或未启用的 Agent"})
            code, res = ad.list_models()
            return self._json(code, res)

        m = re.fullmatch(r"/api/a/([a-z0-9_-]+)/workspaces", path)
        if m:
            ad = ADAPTERS.get(m.group(1))
            if not ad:
                return self._json(404, {"error": "未知或未启用的 Agent"})
            code, res = ad.list_workspaces()
            return self._json(code, res)

        return self._json(404, {"error": "接口不存在"})

    def _handle_api_post(self, path: str, body: dict[str, Any]) -> None:
        m = re.fullmatch(r"/api/a/([a-z0-9_-]+)/jobs/([^/]+)/abort", path)
        if m:
            ad = ADAPTERS.get(m.group(1))
            if not ad:
                return self._json(404, {"error": "未知或未启用的 Agent"})
            jid = urllib.parse.unquote(m.group(2))
            if not _is_safe_sid(jid):
                return self._json(400, {"error": "非法任务 ID"})
            code, res = ad.abort_job(jid)
            return self._json(code, res)

        m = re.fullmatch(r"/api/a/([a-z0-9_-]+)/conversations", path)
        if m:
            agent_key = m.group(1)
            ad = ADAPTERS.get(agent_key)
            if not ad:
                return self._json(404, {"error": "未知或未启用的 Agent"})
            snap = None
            if _supports_checkpoints(ad):
                eff_cwd = str(body.get("cwd") or "").strip() or (ad.default_cwd() if hasattr(ad, "default_cwd") else "")
                snap = CHECKPOINT_MANAGER.capture_snapshot(eff_cwd)
            code, res = ad.new_conversation(body)
            if code == 200 and isinstance(res, dict):
                if res.get("session_id"):
                    QUEUE_MANAGER.record_sent(agent_key, str(res["session_id"]), body)
                    if snap is not None:
                        CHECKPOINT_MANAGER.bind_turn(agent_key, str(res["session_id"]), 0, snap, str(body.get("text") or "")[:60])
                elif res.get("job_id"):
                    jid_str = str(res["job_id"])
                    QUEUE_MANAGER.stage_sent(agent_key, jid_str, body)
                    if snap is not None:
                        CHECKPOINT_MANAGER.stage_job(agent_key, jid_str, snap, str(body.get("text") or "")[:60])
            return self._json(code, res)

        m = re.fullmatch(r"/api/a/([a-z0-9_-]+)/sessions/([^/]+)/queue/(pause|resume|clear|remove|prioritize|send-now)", path)
        if m:
            agent_key = m.group(1)
            ad = ADAPTERS.get(agent_key)
            if not ad:
                return self._json(404, {"error": "未知或未启用的 Agent"})
            sid = urllib.parse.unquote(m.group(2))
            if not _is_safe_sid(sid):
                return self._json(400, {"error": "非法会话 ID"})
            qact = m.group(3)
            item_id = str(body.get("item_id") or "").strip()
            if qact == "pause":
                code, res = QUEUE_MANAGER.pause(agent_key, sid)
            elif qact == "resume":
                code, res = QUEUE_MANAGER.resume(agent_key, sid)
            elif qact == "clear":
                code, res = QUEUE_MANAGER.clear(agent_key, sid)
            elif qact == "remove":
                code, res = QUEUE_MANAGER.remove(agent_key, sid, item_id)
            elif qact == "prioritize":
                code, res = QUEUE_MANAGER.prioritize(agent_key, sid, item_id)
            else:
                code, res = QUEUE_MANAGER.send_now(agent_key, sid, item_id, ad)
            return self._json(code, res)

        m = re.fullmatch(r"/api/a/([a-z0-9_-]+)/sessions/([^/]+)/checkpoints/restore", path)
        if m:
            agent_key = m.group(1)
            ad = ADAPTERS.get(agent_key)
            if not ad:
                return self._json(404, {"error": "未知或未启用的 Agent"})
            if not _supports_checkpoints(ad):
                return self._json(400, {"error": "该 Agent 暂不支持工作区文件快照"})
            sid = urllib.parse.unquote(m.group(2))
            if not _is_safe_sid(sid):
                return self._json(400, {"error": "非法会话 ID"})
            ti_val = body.get("turn_index")
            if isinstance(ti_val, bool) or ti_val is None or str(ti_val).strip() == "":
                return self._json(400, {"error": "缺少或无效的轮次索引"})
            try:
                turn_index = int(ti_val)
            except (ValueError, TypeError):
                return self._json(400, {"error": "无效的轮次索引"})
            if turn_index < 0:
                return self._json(400, {"error": "无效的轮次索引"})
            if sid in ad.active_session_ids():
                return self._json(409, {"error": "当前会话正在运行，请先停止后再还原文件"})
            with QUEUE_MANAGER.session_lock(agent_key, sid):
                if sid in ad.active_session_ids():
                    return self._json(409, {"error": "当前会话正在运行，请先停止后再还原文件"})
                fres = CHECKPOINT_MANAGER.restore_checkpoint(
                    agent_key,
                    sid,
                    turn_index,
                    prune_after=bool(body.get("prune_after", False)),
                )
                if fres.get("ok"):
                    EVENT_BUS.publish(
                        f"session:{agent_key}:{sid}",
                        "session_updated",
                        {"session_id": sid, "files_restored": True},
                    )
                    return self._json(200, fres)
                return self._json(400, {**fres, "error": fres.get("error") or "还原文件快照失败"})

        m = re.fullmatch(r"/api/a/([a-z0-9_-]+)/sessions/([^/]+)/rewind-preview", path)
        if m:
            agent_key = m.group(1)
            ad = ADAPTERS.get(agent_key)
            if not ad:
                return self._json(404, {"error": "未知或未启用的 Agent"})
            if not _supports_checkpoints(ad):
                return self._json(400, {"error": "该 Agent 暂不支持工作区文件快照"})
            sid = urllib.parse.unquote(m.group(2))
            if not _is_safe_sid(sid):
                return self._json(400, {"error": "非法会话 ID"})
            ti_val = body.get("turn_index")
            if isinstance(ti_val, bool) or ti_val is None or str(ti_val).strip() == "":
                return self._json(400, {"error": "缺少或无效的轮次索引"})
            try:
                turn_index = int(ti_val)
            except (ValueError, TypeError):
                return self._json(400, {"error": "无效的轮次索引"})
            if turn_index < 0:
                return self._json(400, {"error": "缺少轮次索引"})
            return self._json(200, CHECKPOINT_MANAGER.preview_restore(agent_key, sid, turn_index))

        m = re.fullmatch(r"/api/a/([a-z0-9_-]+)/sessions/([^/]+)/queue", path)
        if m:
            agent_key = m.group(1)
            ad = ADAPTERS.get(agent_key)
            if not ad:
                return self._json(404, {"error": "未知或未启用的 Agent"})
            sid = urllib.parse.unquote(m.group(2))
            if not _is_safe_sid(sid):
                return self._json(400, {"error": "非法会话 ID"})
            code, res = QUEUE_MANAGER.enqueue(agent_key, sid, body)
            return self._json(code, res)

        m = re.fullmatch(r"/api/a/([a-z0-9_-]+)/sessions/([^/]+)/(send|abort|rename|archive|pin|model|reasoning|rewind)", path)
        if m:
            agent_key = m.group(1)
            ad = ADAPTERS.get(agent_key)
            if not ad:
                return self._json(404, {"error": "未知或未启用的 Agent"})
            sid = urllib.parse.unquote(m.group(2))
            if not _is_safe_sid(sid):
                return self._json(400, {"error": "非法会话 ID"})
            act = m.group(3)
            if act == "send":
                with QUEUE_MANAGER.session_lock(agent_key, sid):
                    cp_snap = None
                    cp_turn_idx: int | None = None
                    if _supports_checkpoints(ad) and sid not in ad.active_session_ids():
                        cp_turn_idx = _count_user_turns(ad, sid)
                        cp_snap = CHECKPOINT_MANAGER.capture_snapshot(ad.get_session_cwd(sid))
                    code, res = ad.send_message(sid, body)
                    if code == 200:
                        QUEUE_MANAGER.record_sent(agent_key, sid, body)
                        if cp_snap is not None and cp_turn_idx is not None:
                            CHECKPOINT_MANAGER.bind_turn(agent_key, sid, cp_turn_idx, cp_snap, str(body.get("text") or "")[:60])
            elif act == "abort":
                queue_snap = QUEUE_MANAGER.on_manual_abort(agent_key, sid)
                code, res = ad.abort_session(sid)
                if isinstance(res, dict):
                    res["last_sent"] = QUEUE_MANAGER.get_last_sent(agent_key, sid)
                    res["queue"] = queue_snap
            elif act == "rename":
                code, res = ad.rename_session(sid, body)
            elif act == "archive":
                code, res = ad.archive_session(sid, body)
            elif act == "pin":
                code, res = ad.pin_session(sid, body)
            elif act == "model":
                code, res = ad.switch_model(sid, body)
            elif act == "rewind":
                ti_raw = body.get("turn_index")
                parsed_ti: int | None = None
                if ti_raw is not None and str(ti_raw).strip() != "":
                    if isinstance(ti_raw, bool):
                        return self._json(400, {"error": "无效的轮次索引"})
                    try:
                        parsed_ti = int(ti_raw)
                    except (ValueError, TypeError):
                        return self._json(400, {"error": "无效的轮次索引"})
                    if parsed_ti < 0:
                        return self._json(400, {"error": "无效的轮次索引"})
                with QUEUE_MANAGER.session_lock(agent_key, sid):
                    QUEUE_MANAGER.on_manual_abort(agent_key, sid, force=True)
                    code, res = ad.rewind_session(sid, body)
                    if code == 200:
                        restore_files = bool(body.get("restore_files", False))
                        if parsed_ti is not None:
                            if restore_files:
                                fres = CHECKPOINT_MANAGER.restore_checkpoint(agent_key, sid, parsed_ti)
                                if isinstance(res, dict):
                                    res["file_restore"] = fres
                            else:
                                CHECKPOINT_MANAGER.prune_from_turn(agent_key, sid, parsed_ti)
                        EVENT_BUS.publish(f"session:{agent_key}:{sid}", "session_updated", {
                            "session_id": sid,
                            "rewound": True,
                        })
                        EVENT_BUS.publish("global", "sessions_changed", {"agent": agent_key})
            else:
                code, res = ad.switch_effort(sid, body)
            return self._json(code, res)

        return self._json(404, {"error": "接口不存在"})


class ThreadingHTTPServer(socketserver.ThreadingMixIn, http.server.HTTPServer):
    daemon_threads = True
    allow_reuse_address = (os.name != "nt")
    request_queue_size = 64

    def handle_error(self, request: Any, client_address: Any) -> None:
        _, exc, _ = sys.exc_info()
        if isinstance(exc, (BrokenPipeError, ConnectionResetError, ConnectionAbortedError, TimeoutError)):
            return
        log(f"HTTP server error from {client_address}:\n{traceback.format_exc()}")


def stop_running(pid_file: Path) -> None:
    if not pid_file.is_file():
        print("ARC 未运行")
        return
    try:
        pid = int(pid_file.read_text(encoding="utf-8").strip())
        if pid_alive(pid):
            kill_proc_tree(pid)
            print(f"已停止 ARC (PID {pid})")
    except Exception as exc:
        print(f"停止失败：{exc}")
    finally:
        pid_file.unlink(missing_ok=True)


def main() -> None:
    global ADAPTERS, RUNTIME_CFG
    parser = argparse.ArgumentParser(description="Agent Remote Control Gateway")
    parser.add_argument("--mode", choices=("multi", "single"), default="")
    parser.add_argument("--agent", default="")
    parser.add_argument("--host", default="")
    parser.add_argument("--port", type=int, default=0)
    parser.add_argument("--pid-file", default="")
    parser.add_argument("--log-file", default="")
    parser.add_argument("--stop", action="store_true")
    args = parser.parse_args()

    try:
        RUNTIME_CFG = _load_runtime_cfg(
            mode_arg=args.mode,
            agent_arg=args.agent,
            host_arg=args.host,
            port_arg=args.port,
            pid_arg=args.pid_file,
            log_arg=args.log_file,
        )
    except ValueError as exc:
        print(f"配置错误: {exc}", file=sys.stderr)
        raise SystemExit(2)

    pid_file = _pid_file()
    if args.stop:
        stop_running(pid_file)
        return

    host = RUNTIME_CFG["host"]
    port = RUNTIME_CFG["port"]

    if pid_file.is_file():
        try:
            old_pid = int(pid_file.read_text(encoding="utf-8").strip())
            if old_pid != os.getpid() and pid_alive(old_pid):
                print(f"ARC 网关已在运行 (PID {old_pid})")
                return
        except Exception:
            pass

    UPLOADS_DIR.mkdir(parents=True, exist_ok=True)
    ADAPTERS = _build_adapters(
        RUNTIME_CFG["mode"],
        RUNTIME_CFG["single_agent"],
        RUNTIME_CFG["enabled_agents"],
    )
    QUEUE_MANAGER.start(lambda: ADAPTERS)
    load_credentials(ENV_FILE)
    try:
        srv = ThreadingHTTPServer((host, port), GatewayHandler)
    except OSError as exc:
        log(f"[gateway] bind failed on {host}:{port}: {exc}")
        if sys.stderr is not None:
            try:
                print(f"[gateway] bind failed on {host}:{port}: {exc}", file=sys.stderr)
            except OSError:
                pass
        sys.exit(1)
    pid_file.write_text(str(os.getpid()), encoding="utf-8")
    log(
        f"ARC Gateway listening on http://{host}:{port} pid={os.getpid()} "
        f"mode={RUNTIME_CFG['mode']} single={RUNTIME_CFG['single_agent'] or '-'} adapters={list(ADAPTERS.keys())}"
    )
    if sys.stdout is not None:
        try:
            print(f"ARC listening on http://{host}:{port} (mode={RUNTIME_CFG['mode']})")
        except OSError:
            pass
    try:
        srv.serve_forever()
    except KeyboardInterrupt:
        log(f"ARC Gateway interrupted pid={os.getpid()}")
    except Exception:
        log(f"ARC Gateway fatal crash pid={os.getpid()}:\n{traceback.format_exc()}")
        raise
    finally:
        log(f"ARC Gateway stopped pid={os.getpid()}")
        srv.server_close()
        try:
            if pid_file.is_file() and pid_file.read_text(encoding="utf-8").strip() == str(os.getpid()):
                pid_file.unlink(missing_ok=True)
        except OSError:
            pass


if __name__ == "__main__":
    main()
