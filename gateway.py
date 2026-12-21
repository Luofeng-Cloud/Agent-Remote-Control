#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Unified / Single-Mode Web Gateway for Agent Remote Control."""

from __future__ import annotations

import argparse
import http.server
import json
import mimetypes
import os
import queue
import re
import socketserver
import sys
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
UPLOADS_DIR = APP_DIR / "uploads"

from shared.auth import (  # noqa: E402
    COOKIE_NAME,
    COOKIE_TTL,
    clear_login_fail,
    is_rate_limited,
    load_credentials,
    make_cookie,
    parse_request_user,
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

ADAPTER_SPECS = [
    ("hermes", "adapters.hermes", "HermesAdapter"),
    ("mimo", "adapters.mimo", "MimoAdapter"),
    ("claude", "adapters.claude", "ClaudeAdapter"),
    ("codex", "adapters.codex", "CodexAdapter"),
    ("kimi", "adapters.kimi", "KimiAdapter"),
]
VALID_AGENTS = {spec[0] for spec in ADAPTER_SPECS}

RUNTIME_CFG: dict[str, Any] = {
    "host": "127.0.0.1",
    "port": 9300,
    "mode": "multi",
    "single_agent": "",
    "enabled_agents": [],
    "enabled_mode": "auto",
    "pid_file": APP_DIR / "arc2.pid",
    "log_file": APP_DIR / "arc2.log",
}
ADAPTERS: dict[str, Any] = {}
AGENT_SUBPATHS = {"hermes", "mimo", "claude", "codex", "kimi"}


class _PayloadTooLarge(Exception):
    pass


def _log_file() -> Path:
    return Path(RUNTIME_CFG["log_file"])


def _pid_file() -> Path:
    return Path(RUNTIME_CFG["pid_file"])


def _web_dir() -> Path:
    return WEB_DIST_DIR


def log(msg: str) -> None:
    lf = _log_file()
    line = f"[{time.strftime('%Y-%m-%d %H:%M:%S')}] {msg}\n"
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
    if not enabled_raw or enabled_raw == "auto":
        enabled_mode = "auto"
    elif enabled_raw == "all":
        enabled_mode = "all"
    else:
        for tok in re.split(r"[\s,;]+", enabled_raw):
            tok = tok.strip()
            if tok in VALID_AGENTS and tok not in enabled_agents:
                enabled_agents.append(tok)
        enabled_mode = "explicit" if enabled_agents else "auto"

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
        "enabled_mode": enabled_mode,
        "pid_file": pid_file,
        "log_file": log_file,
    }


def _build_adapters(
    mode: str,
    single_agent: str,
    enabled_agents: list[str] | None = None,
    enabled_mode: str = "all",
) -> dict[str, Any]:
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
        fwd = (self.headers.get("X-Forwarded-For") or "").split(",")[0].strip()
        return fwd or self.client_address[0]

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

    def _authed_user(self) -> str | None:
        return parse_request_user(self.headers, ENV_FILE)

    def _normalize_req_path(self, raw_path: str) -> tuple[str, str]:
        p = raw_path.split("?", 1)[0]
        if p == "/v2":
            p = "/"
        elif p.startswith("/v2/"):
            p = p[3:]
        return p, (raw_path.split("?", 1)[1] if "?" in raw_path else "")

    def _public_config(self) -> dict[str, Any]:
        mode = RUNTIME_CFG["mode"]
        single = RUNTIME_CFG["single_agent"]
        brands = [
            {
                "id": ad.id,
                "label": ad.label,
                "short_name": ad.short_name or ad.label,
                "badge": ad.badge,
                "accent": ad.accent,
                "icon": ad.icon_path or f"icons/{ad.id}.png",
            }
            for ad in ADAPTERS.values()
        ]
        if mode == "single" and single in ADAPTERS:
            default_agent = single
        else:
            default_agent = ""
            for ad in ADAPTERS.values():
                try:
                    if (ad.health_info() or {}).get("ok"):
                        default_agent = ad.id
                        break
                except Exception:
                    continue
            if not default_agent:
                default_agent = brands[0]["id"] if brands else "hermes"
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
            icon = f"icons/{ad.id}.png"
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
                {"src": "icon-192.png", "sizes": "192x192", "type": "image/png", "purpose": "any"},
                {"src": "icon-512.png", "sizes": "512x512", "type": "image/png", "purpose": "any maskable"},
            ],
        }

    def _serve_static(self, rel_path: str) -> bool:
        web_dir = _web_dir().resolve()
        clean = rel_path.lstrip("/")
        if clean in ("", *AGENT_SUBPATHS) or any(clean == f"{a}/" for a in AGENT_SUBPATHS):
            clean = "index.html"
        for a in AGENT_SUBPATHS:
            if clean.startswith(f"{a}/"):
                clean = clean[len(a) + 1:]
                break
        if ".." in Path(clean).parts:
            return False
        fp = (web_dir / clean).resolve()
        try:
            fp.relative_to(web_dir)
        except ValueError:
            return False
        if not fp.is_file():
            # SPA route fallback for paths without file extension
            if "." not in Path(clean).name:
                fp = (web_dir / "index.html").resolve()
                clean = "index.html"
            if not fp.is_file():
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
        elif clean in ("index.html", "sw.js", "manifest.webmanifest"):
            cache = "no-cache, must-revalidate"
        else:
            cache = "public, max-age=604800"
        self._send_bytes(200, ct, fp.read_bytes(), cache_control=cache)
        return True

    def _stream_sse(self, channel: str, initial_event: str, initial_data: Any) -> None:
        self.send_response(200)
        self.send_header("Content-Type", "text/event-stream; charset=utf-8")
        self.send_header("Cache-Control", "no-cache, no-transform")
        self.send_header("Connection", "keep-alive")
        self.send_header("X-Accel-Buffering", "no")
        self.end_headers()

        sub_q = EVENT_BUS.subscribe(channel)
        try:
            self.wfile.write(format_sse(initial_event, initial_data))
            self.wfile.flush()
            while True:
                try:
                    msg = sub_q.get(timeout=15.0)
                    frame = format_sse(msg["event"], msg["data"], event_id=msg.get("id"))
                    self.wfile.write(frame)
                    self.wfile.flush()
                except queue.Empty:
                    self.wfile.write(b": ping\n\n")
                    self.wfile.flush()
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
                return self._json(200, {
                    "ok": True,
                    "version": "2.1",
                    "mode": RUNTIME_CFG["mode"],
                    "single_agent": RUNTIME_CFG["single_agent"],
                    "agents": {k: ad.health_info() for k, ad in ADAPTERS.items()},
                })

            if path == "/api/config":
                return self._json(200, self._public_config())

            if path == "/manifest.webmanifest" or path.endswith("/manifest.webmanifest"):
                raw = json.dumps(self._build_manifest(), ensure_ascii=False, indent=2).encode("utf-8")
                return self._send_bytes(200, "application/manifest+json; charset=utf-8", raw, cache_control="no-cache, must-revalidate")

            if path == "/api/me":
                user = self._authed_user()
                return self._json(200, {
                    "authenticated": bool(user),
                    "user": user or "",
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
                loc = raw_p + "/" + (f"?{query}" if query else "")
                self.send_response(302)
                self.send_header("Location", loc)
                self.send_header("Content-Length", "0")
                self.end_headers()
                return

            if self._serve_static(path):
                return
            self._send_bytes(404, "text/plain; charset=utf-8", b"Not Found")
        except Exception as exc:
            log(f"GET error {self.path}: {traceback.format_exc()}")
            try:
                self._json(500, {"error": f"服务器内部错误：{exc}"})
            except Exception:
                pass

    def do_POST(self) -> None:
        try:
            path, _ = self._normalize_req_path(self.path)
            try:
                body = self._read_json()
            except _PayloadTooLarge:
                return self._json(413, {"error": "请求体过大"})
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
        except Exception as exc:
            log(f"POST error {self.path}: {traceback.format_exc()}")
            try:
                self._json(500, {"error": f"服务器内部错误：{exc}"})
            except Exception:
                pass

    def _handle_api_get(self, path: str, q: Any) -> None:
        if path == "/api/events":
            active = {k: sorted(ad.active_session_ids()) for k, ad in ADAPTERS.items()}
            return self._stream_sse("global", "connected", {"ok": True, "active": active})

        if path == "/api/agents":
            return self._json(200, {
                "mode": RUNTIME_CFG["mode"],
                "single_agent": RUNTIME_CFG["single_agent"],
                "agents": [ad.meta() for ad in ADAPTERS.values()],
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
            code, snap = ad.get_session(sid)
            if code != 200:
                snap = {"error": snap.get("error", "会话不存在"), "session": {"id": sid, "status": "idle"}, "messages": []}
            return self._stream_sse(f"session:{agent_key}:{sid}", "snapshot", snap)

        m = re.fullmatch(r"/api/a/([a-z0-9_-]+)/sessions/([^/]+)/changes", path)
        if m:
            ad = ADAPTERS.get(m.group(1))
            if not ad:
                return self._json(404, {"error": "未知或未启用的 Agent"})
            sid = urllib.parse.unquote(m.group(2))
            code, res = ad.get_changes(sid)
            return self._json(code, res)

        m = re.fullmatch(r"/api/a/([a-z0-9_-]+)/sessions/([^/]+)", path)
        if m:
            ad = ADAPTERS.get(m.group(1))
            if not ad:
                return self._json(404, {"error": "未知或未启用的 Agent"})
            sid = urllib.parse.unquote(m.group(2))
            code, res = ad.get_session(sid)
            return self._json(code, res)

        m = re.fullmatch(r"/api/a/([a-z0-9_-]+)/jobs/([^/]+)", path)
        if m:
            ad = ADAPTERS.get(m.group(1))
            if not ad:
                return self._json(404, {"error": "未知或未启用的 Agent"})
            jid = urllib.parse.unquote(m.group(2))
            code, res = ad.get_job(jid)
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
        m = re.fullmatch(r"/api/a/([a-z0-9_-]+)/conversations", path)
        if m:
            ad = ADAPTERS.get(m.group(1))
            if not ad:
                return self._json(404, {"error": "未知或未启用的 Agent"})
            code, res = ad.new_conversation(body)
            return self._json(code, res)

        m = re.fullmatch(r"/api/a/([a-z0-9_-]+)/sessions/([^/]+)/(send|abort|rename|archive|pin|model|reasoning)", path)
        if m:
            ad = ADAPTERS.get(m.group(1))
            if not ad:
                return self._json(404, {"error": "未知或未启用的 Agent"})
            sid = urllib.parse.unquote(m.group(2))
            act = m.group(3)
            if act == "send":
                code, res = ad.send_message(sid, body)
            elif act == "abort":
                code, res = ad.abort_session(sid)
            elif act == "rename":
                code, res = ad.rename_session(sid, body)
            elif act == "archive":
                code, res = ad.archive_session(sid, body)
            elif act == "pin":
                code, res = ad.pin_session(sid, body)
            elif act == "model":
                code, res = ad.switch_model(sid, body)
            else:
                code, res = ad.switch_effort(sid, body)
            return self._json(code, res)

        return self._json(404, {"error": "接口不存在"})


class ThreadingHTTPServer(socketserver.ThreadingMixIn, http.server.HTTPServer):
    daemon_threads = True
    allow_reuse_address = True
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
        enabled_mode=RUNTIME_CFG["enabled_mode"],
    )
    load_credentials(ENV_FILE)
    pid_file.write_text(str(os.getpid()), encoding="utf-8")

    srv = ThreadingHTTPServer((host, port), GatewayHandler)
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
