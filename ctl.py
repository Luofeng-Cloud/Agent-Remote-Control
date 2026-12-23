#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Control CLI for Agent Remote Control (supports multi & single-agent modes)."""

from __future__ import annotations

import argparse
import json
import os
import re
import shutil
import subprocess
import sys
import time
import urllib.error
import urllib.request
from pathlib import Path
from typing import Any

APP_DIR = Path(__file__).resolve().parent
sys.path.insert(0, str(APP_DIR))

from shared.auth import DEFAULT_WEB_PASSWORD, DEFAULT_WEB_USER, describe_credentials, generate_strong_password, load_credentials  # noqa: E402
from shared.proc import (  # noqa: E402
    CREATE_NO_WINDOW,
    decode_text,
    detect_tailscale_host,
    detect_tailscale_status,
    find_tailscale_bin,
    kill_proc_tree,
    parse_env_file,
    pid_alive,
    upsert_env_kv,
)

GATEWAY_PY = APP_DIR / "gateway.py"
ENV_FILE = APP_DIR / ".env"

NO_PROXY = urllib.request.build_opener(urllib.request.ProxyHandler({}))

AGENT_DEFS = [
    ("antigravity", "Antigravity", "adapters.antigravity", "AntigravityAdapter", "请安装 Antigravity CLI 并执行 `agy login`（或在 .env 中设置 AGY_BIN）"),
    ("claude", "Claude Code", "adapters.claude", "ClaudeAdapter", "请安装 Claude Code CLI 并执行 `claude auth login`（或在 .env 中设置 CLAUDE_BIN）"),
    ("codex", "Codex", "adapters.codex", "CodexAdapter", "请安装 Codex CLI 并执行 `codex login`（或在 .env 中设置 CODEX_BIN）"),
    ("deepseek", "DeepSeek Harness", "adapters.deepseek", "DeepSeekAdapter", "请安装 `@deepseek-ai/dsh` 并在 .env 中配置 DSH_BIN / DEEPSEEK_API_KEY"),
    ("hermes", "Hermes Agent", "adapters.hermes", "HermesAdapter", "请确认已安装 Hermes Agent 并至少初始化过一次会话（或设置 HERMES_HOME / HERMES_BIN）"),
    ("kimi", "Kimi Code", "adapters.kimi", "KimiAdapter", "请安装 Kimi Code CLI 并执行 `kimi login`（或在 .env 中设置 KIMI_BIN / KIMI_CODE_HOME）"),
    ("minimax", "MiniMax Code", "adapters.minimax", "MinimaxAdapter", "请安装 MiniMax Code CLI 并执行 `mcode login`（或在 .env 中设置 MCODE_BIN / MINIMAX_API_KEY）"),
    ("mimo", "Xiaomi MiMo", "adapters.mimo", "MimoAdapter", "请打开 Xiaomi MiMo Desktop 或在 .env 中设置 MIMOCODE_DB_PATH / MIMO_DESKTOP_DATA_DIR"),
    ("opencode", "OpenCode", "adapters.opencode", "OpenCodeAdapter", "请安装 OpenCode CLI 或在 .env 中设置 OPENCODE_BIN / OPENCODE_DB_PATH"),
    ("workbuddy", "WorkBuddy", "adapters.workbuddy", "WorkBuddyAdapter", "请完成 WorkBuddy 无头 CLI 登录或在 .env 中设置 CODEBUDDY_API_KEY / CODEBUDDY_AUTH_TOKEN"),
]
VALID_AGENT_KEYS = [x[0] for x in AGENT_DEFS]


def _port() -> int:
    env = parse_env_file(ENV_FILE)
    try:
        return int((env.get("ARC2_PORT") or "9300").strip())
    except ValueError:
        return 9300


def _enabled_agents_from_env(env: dict[str, str], loaded_agents: list[str] | None = None) -> list[str]:
    """Return agents enabled in gateway multi mode (matches gateway.py semantics)."""
    raw = (env.get("ARC2_ENABLED_AGENTS") or "").strip().lower()
    if not raw or raw in ("auto", "all"):
        return list(loaded_agents) if loaded_agents else list(VALID_AGENT_KEYS)
    out: list[str] = []
    for tok in re.split(r"[\s,;]+", raw):
        tok = tok.strip()
        if tok in VALID_AGENT_KEYS and tok not in out:
            out.append(tok)
    return out or (list(loaded_agents) if loaded_agents else list(VALID_AGENT_KEYS))


def _normalize_serve_path(raw: str) -> str:
    s = (raw or "/").strip()
    if not s.startswith("/"):
        s = "/" + s
    if len(s) > 1:
        s = s.rstrip("/")
    return s or "/"


def _resolve_target(mode: str, agent: str, port_override: int) -> tuple[str, str, int, Path, Path]:
    env = parse_env_file(ENV_FILE)
    eff_mode = (mode or env.get("ARC2_MODE") or "multi").strip().lower()
    if eff_mode not in ("multi", "single"):
        eff_mode = "multi"
    eff_agent = (agent or env.get("ARC2_AGENT") or "").strip().lower() if eff_mode == "single" else ""
    if eff_mode == "single" and eff_agent not in VALID_AGENT_KEYS:
        raise ValueError(f"单 Agent 模式需要指定 --agent ({'|'.join(VALID_AGENT_KEYS)})")

    port = port_override if port_override > 0 else _port()
    pid_file = APP_DIR / (f"arc2-{eff_agent}.pid" if eff_mode == "single" else "arc2.pid")
    log_file = APP_DIR / (f"arc2-{eff_agent}.log" if eff_mode == "single" else "arc2.log")
    return eff_mode, eff_agent, port, pid_file, log_file


def _http_get(url: str, timeout: float = 3.0) -> tuple[int, bytes]:
    req = urllib.request.Request(url, method="GET")
    try:
        with NO_PROXY.open(req, timeout=timeout) as resp:
            return int(resp.status), resp.read()
    except urllib.error.HTTPError as exc:
        try:
            body = exc.read()
        except Exception:
            body = b""
        return int(exc.code), body
    except Exception:
        return 0, b""


def _health(port: int) -> bool:
    code, body = _http_get(f"http://127.0.0.1:{port}/api/health?quick=1", timeout=2.5)
    if code != 200:
        return False
    try:
        obj = json.loads(body.decode("utf-8"))
        return bool(obj.get("ok"))
    except Exception:
        return False


def _tail_log(log_file: Path, max_lines: int = 20) -> list[str]:
    if not log_file.is_file():
        return []
    try:
        lines = decode_text(log_file.read_bytes()).splitlines()
        return lines[-max_lines:]
    except OSError:
        return []


def _resolve_python(windowed: bool = True) -> str:
    if os.name != "nt":
        return sys.executable
    exe_name = "pythonw.exe" if windowed else "python.exe"
    cands: list[Path] = [
        Path(sys.executable).parent / exe_name,
        Path(sys.executable),
    ]
    for found in (shutil.which(exe_name), shutil.which("python")):
        if found:
            cands.append(Path(found))
    for p in cands:
        if p.is_file() and "WindowsApps" not in str(p):
            return str(p)
    return sys.executable


def _parse_trusted_tailscale_users(raw: str) -> list[str]:
    out: list[str] = []
    for tok in re.split(r"[\s,;]+", (raw or "").strip()):
        t = tok.strip().lower()
        if t and t != "*" and t not in out:
            out.append(t)
    return out


def _spawn_detached(cmd: list[str]) -> None:
    if os.name == "nt":
        cmdline = subprocess.list2cmdline(cmd)
        escaped_cmd = cmdline.replace("'", "''")
        escaped_cwd = str(APP_DIR).replace("'", "''")
        ps_script = (
            "$startup = New-CimInstance -ClassName Win32_ProcessStartup -ClientOnly -Property @{ ShowWindow = [uint16]0 }; "
            f"$r = Invoke-CimMethod -ClassName Win32_Process -MethodName Create "
            f"-Arguments @{{ CommandLine = '{escaped_cmd}'; CurrentDirectory = '{escaped_cwd}'; ProcessStartupInformation = $startup }}; "
            f"if ($r.ReturnValue -ne 0) {{ exit $r.ReturnValue }}"
        )
        r = subprocess.run(
            ["powershell.exe", "-NoProfile", "-Command", ps_script],
            capture_output=True,
            text=True,
            timeout=10,
            creationflags=CREATE_NO_WINDOW,
        )
        if r.returncode == 0:
            return
    subprocess.Popen(
        cmd,
        cwd=str(APP_DIR),
        stdin=subprocess.DEVNULL,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        creationflags=0x08000208 if os.name == "nt" else 0,
        start_new_session=(os.name != "nt"),
        close_fds=True,
    )


def _probe_agents() -> tuple[dict[str, dict[str, Any]], list[str], list[dict[str, str]]]:
    agents_map: dict[str, dict[str, Any]] = {}
    ready: list[str] = []
    needs_manual: list[dict[str, str]] = []
    for key, label, mod_name, cls_name, hint in AGENT_DEFS:
        info: dict[str, Any] = {"label": label, "ok": False}
        try:
            mod = __import__(mod_name, fromlist=[cls_name])
            cls = getattr(mod, cls_name)
            ad = cls()
            h = ad.health_info()
            if isinstance(h, dict):
                info.update(h)
        except Exception as exc:
            info["error"] = str(exc)
        agents_map[key] = info
        if info.get("ok"):
            ready.append(key)
        else:
            needs_manual.append({
                "agent": key,
                "label": label,
                "reason": info.get("error") or "未检测到可用 CLI 或本地运行库",
                "hint": hint,
            })
    return agents_map, ready, needs_manual


def _start_gateway(mode: str, agent: str, port: int, pid_file: Path, log_file: Path, quiet: bool = False) -> dict[str, Any]:
    tag = f"{mode}:{agent}" if agent else mode
    if _health(port) and pid_file.is_file():
        pid = pid_file.read_text(encoding="utf-8", errors="replace").strip()
        if not quiet:
            print(f"ARC ({tag}) 已在运行: http://127.0.0.1:{port}/")
        return {"ok": True, "already_running": True, "pid": pid, "url": f"http://127.0.0.1:{port}/"}

    if pid_file.is_file():
        try:
            old_pid = int(pid_file.read_text(encoding="utf-8").strip())
            if pid_alive(old_pid):
                kill_proc_tree(old_pid)
        except Exception:
            pass
        pid_file.unlink(missing_ok=True)

    py = _resolve_python(windowed=True)
    cmd = [py, "-X", "utf8", str(GATEWAY_PY), "--mode", mode, "--port", str(port)]
    if agent:
        cmd += ["--agent", agent]
    _spawn_detached(cmd)

    deadline = time.time() + 12.0
    while time.time() < deadline:
        if _health(port):
            pid = pid_file.read_text(encoding="utf-8").strip() if pid_file.is_file() else "?"
            if not quiet:
                print(f"ARC ({tag}) 启动成功 (PID {pid}): http://127.0.0.1:{port}/")
            return {"ok": True, "already_running": False, "pid": pid, "url": f"http://127.0.0.1:{port}/"}
        time.sleep(0.3)

    if not quiet:
        print(f"ARC ({tag}) 启动超时，请检查日志:", log_file)
    return {"ok": False, "error": "启动超时", "log_file": str(log_file), "log_tail": _tail_log(log_file)}


def cmd_start(mode: str, agent: str, port: int, pid_file: Path, log_file: Path) -> int:
    res = _start_gateway(mode, agent, port, pid_file, log_file, quiet=False)
    return 0 if res.get("ok") else 1


def cmd_stop(pid_file: Path, tag: str, quiet: bool = False) -> int:
    if not pid_file.is_file():
        if not quiet:
            print(f"ARC ({tag}) 未运行")
        return 0
    try:
        pid = int(pid_file.read_text(encoding="utf-8").strip())
        if pid_alive(pid):
            kill_proc_tree(pid)
            if not quiet:
                print(f"ARC ({tag}) 已停止 (PID {pid})")
        elif not quiet:
            print(f"ARC ({tag}) 进程已不在")
    finally:
        pid_file.unlink(missing_ok=True)
    return 0


def cmd_status(port: int, pid_file: Path, tag: str, mode: str, agent: str, as_json: bool = False) -> int:
    env = parse_env_file(ENV_FILE)
    pid = pid_file.read_text(encoding="utf-8").strip() if pid_file.is_file() else "-"
    alive = pid.isdigit() and pid_alive(int(pid))
    healthy = _health(port)
    serve_path = _normalize_serve_path(env.get("ARC2_SERVE_PATH") or "/")
    ts_host = (env.get("ARC2_TAILSCALE_HOST") or detect_tailscale_host() or "").strip()
    remote_url = f"https://{ts_host}{serve_path if serve_path != '/' else '/'}" if ts_host else ""
    if mode == "single" and agent:
        enabled = [agent]
    else:
        raw_en = (env.get("ARC2_ENABLED_AGENTS") or "").strip().lower()
        loaded_list: list[str] | None = None
        if not raw_en or raw_en in ("auto", "all"):
            if healthy:
                c_cfg, b_cfg = _http_get(f"http://127.0.0.1:{port}/api/config", timeout=2.5)
                if c_cfg == 200:
                    try:
                        brands = json.loads(b_cfg.decode("utf-8")).get("brands") or []
                        loaded_list = [str(b.get("id")) for b in brands if isinstance(b, dict) and b.get("id")]
                    except Exception:
                        loaded_list = None
        enabled = _enabled_agents_from_env(env, loaded_list)

    if as_json:
        print(json.dumps({
            "ok": healthy,
            "mode": mode,
            "agent": agent,
            "port": port,
            "pid": pid,
            "proc_up": alive,
            "http_ok": healthy,
            "local_url": f"http://127.0.0.1:{port}/",
            "remote_url": remote_url,
            "serve_path": serve_path,
            "enabled_agents": enabled,
        }, ensure_ascii=False, indent=2))
    else:
        print(f"ARC ({tag}) | port={port} | pid={pid} | proc={'UP' if alive else 'DOWN'} | http={'OK' if healthy else 'DOWN'}")
    return 0 if healthy else 1


def cmd_doctor(port: int, as_json: bool = False) -> int:
    env = parse_env_file(ENV_FILE)
    ts = detect_tailscale_status()
    agents_map, ready_agents, needs_manual = _probe_agents()
    dist_index = APP_DIR / "web" / "dist" / "index.html"
    py_ok = sys.version_info >= (3, 10)
    ok = py_ok and GATEWAY_PY.is_file() and dist_index.is_file()

    report: dict[str, Any] = {
        "ok": ok,
        "app_dir": str(APP_DIR),
        "python": _resolve_python(windowed=False),
        "python_version": f"{sys.version_info.major}.{sys.version_info.minor}.{sys.version_info.micro}",
        "python_ok": py_ok,
        "gateway_exists": GATEWAY_PY.is_file(),
        "web_dist_exists": dist_index.is_file(),
        "env_exists": ENV_FILE.is_file(),
        "port": port,
        "http_healthy": _health(port),
        "enabled_agents": _enabled_agents_from_env(env),
        "ready_agents": ready_agents,
        "tailscale": ts,
        "tailscale_bin": ts["bin"],
        "tailscale_host": ts["host"],
        "tailscale_login_name": ts.get("login_name", ""),
        "agents": agents_map,
        "agent_guide": {
            "detected_ready_agents": ready_agents,
            "needs_manual_action": needs_manual,
            "questions_for_user": [
                f"要在工作台启用哪几个 Agent？（可直接采用检测到的已就绪 Agent，或指定 {','.join(VALID_AGENT_KEYS)} / all）",
                "需要通过 Tailscale 远程访问，还是仅限本机 127.0.0.1 使用（--local-only）？",
                "登录鉴权方式：仅用密码登录（程序自动生成强随机密码或自定义密码），还是在 Tailscale 远程访问时同时开启当前 Tailscale 账号免密直登（--trust-tailscale-self）？",
            ],
        },
    }
    if as_json:
        print(json.dumps(report, ensure_ascii=False, indent=2))
    else:
        print(f"应用目录: {report['app_dir']}")
        print(f"Python:   {report['python']} (v{report['python_version']})")
        print(f"构建产物: {'OK' if report['web_dist_exists'] else 'MISSING'} | .env: {'OK' if report['env_exists'] else '未初始化(onboard将自动生成)'}")
        print(f"本地网关: http://127.0.0.1:{port}/ ({'运行中' if report['http_healthy'] else '未运行'})")
        if ts["logged_in"]:
            ts_line = f"已登录 {ts['host']}" + (f" (账号: {ts['login_name']})" if ts.get("login_name") else "")
        else:
            ts_line = "已安装未登录" if ts["installed"] else "未安装"
        print(f"Tailscale: {ts_line}")
        print(f"就绪 Agent: {', '.join(ready_agents) if ready_agents else '无'}")
        if needs_manual:
            print("未就绪 Agent:")
            for m in needs_manual:
                print(f"  - {m['agent']}: {m['reason']} -> {m['hint']}")
    return 0 if ok else 1


def cmd_credentials(port: int, show_password: bool = False, as_json: bool = False) -> int:
    env = parse_env_file(ENV_FILE)
    summary = describe_credentials(ENV_FILE)
    _, creds = load_credentials(ENV_FILE)
    ts_host = (env.get("ARC2_TAILSCALE_HOST") or detect_tailscale_host() or "").strip()
    serve_path = _normalize_serve_path(env.get("ARC2_SERVE_PATH") or "/")
    local_url = f"http://127.0.0.1:{port}/"
    remote_url = f"https://{ts_host}{serve_path if serve_path != '/' else '/'}" if ts_host else ""
    primary = summary.get("primary") or {}
    trusted_ts = _parse_trusted_tailscale_users(env.get("ARC2_TRUST_TAILSCALE_USER") or "")

    if as_json:
        accounts = []
        for c in creds:
            item: dict[str, Any] = {
                "username": c.get("username", ""),
                "source": c.get("source", ""),
                "has_password": bool(c.get("password")),
                "has_hash": bool(c.get("password_hash")),
            }
            if show_password:
                item["password"] = c.get("password") or ("<scrypt hash>" if c.get("password_hash") else "<unset>")
            accounts.append(item)
        print(json.dumps({
            "ok": True,
            "local_url": local_url,
            "remote_url": remote_url,
            "serve_path": serve_path,
            "primary_user": primary.get("username", "admin"),
            "account_count": summary.get("count", len(creds)),
            "password_configured": bool(primary.get("has_password") or primary.get("has_hash")),
            "tailscale_trusted_users": trusted_ts,
            "accounts": accounts,
        }, ensure_ascii=False, indent=2))
        return 0

    print(f"本地地址: {local_url}")
    if remote_url:
        print(f"远程地址: {remote_url}")
    if trusted_ts:
        print(f"Tailscale 免密直登: {', '.join(trusted_ts)} (经 Tailscale Serve HTTPS 自动放行)")
    print(f"主账号: {primary.get('username', 'admin')} | 账户数: {summary.get('count', 1)}")
    if show_password:
        for c in creds:
            pw_disp = c.get("password") or ("<scrypt hash>" if c.get("password_hash") else "<unset>")
            print(f"  - {c.get('username')}: {pw_disp}")
    else:
        print("密码状态: 已配置（如需核对明文，请加 --show-password 查看）")
    return 0


def _configure_tailscale_serve(
    port: int,
    serve_path: str = "/",
    quiet: bool = False,
    reset_serve: bool = False,
) -> dict[str, Any]:
    ts = detect_tailscale_status()
    ts_bin = ts["bin"]
    if not ts_bin:
        msg = "未找到 tailscale 可执行文件"
        if not quiet:
            print(msg)
        return {
            "ok": False,
            "status": "tailscale_missing",
            "error": msg,
            "hint": "请先安装并登录 Tailscale，或追加 --local-only 参数改为仅本机访问。",
        }
    if not ts["logged_in"]:
        msg = f"Tailscale 尚未登录或未处于 Running 状态（BackendState={ts['backend_state'] or 'unknown'}）"
        if not quiet:
            print(msg)
        return {
            "ok": False,
            "status": "tailscale_not_logged_in",
            "error": msg,
            "hint": "请先在系统客户端登录 Tailscale（或执行 tailscale up），或追加 --local-only 参数改为仅本机访问。",
            "tailscale": ts,
        }

    norm_path = _normalize_serve_path(serve_path)
    routes = (norm_path,)
    target = f"http://127.0.0.1:{port}"
    kw: dict[str, Any] = {"capture_output": True, "text": True, "encoding": "utf-8", "errors": "replace", "timeout": 20}
    if os.name == "nt":
        kw["creationflags"] = CREATE_NO_WINDOW

    if reset_serve:
        subprocess.run([ts_bin, "serve", "reset"], **kw)
    mapped: list[str] = []
    errors: list[str] = []
    for route in routes:
        r = subprocess.run([ts_bin, "serve", "--bg", "--https=443", f"--set-path={route}", target], **kw)
        combined = f"{r.stdout or ''}\n{r.stderr or ''}".strip()
        m = re.search(r"https://login\.tailscale\.com/f/serve[^\s\"'<>]*", combined)
        if m or "Serve is not enabled" in combined:
            action_url = m.group(0) if m else ""
            if not quiet:
                print("需要在 Tailscale 控制台启用 Serve 功能:", action_url or combined)
            return {
                "ok": False,
                "status": "needs_tailscale_serve_approval",
                "action_url": action_url,
                "message": combined,
            }
        if r.returncode != 0:
            err = combined or f"exit={r.returncode}"
            errors.append(f"{route}: {err}")
            if not quiet:
                print(f"Tailscale 映射 {route} 失败: {err}")
        else:
            mapped.append(route)
            if not quiet:
                print(f"Tailscale 映射已更新: {route} -> {target}")

    if errors:
        out: dict[str, Any] = {
            "ok": False,
            "status": "tailscale_serve_failed",
            "mapped": mapped,
            "errors": errors,
            "host": ts["host"],
        }
        joined_err = "\n".join(errors).lower()
        if any(tok in joined_err for tok in ("access denied", "permission", "operator")):
            out["hint"] = "Linux/macOS 若提示权限不足，请先执行 sudo tailscale set --operator=$USER 后再重跑同一条 onboard 命令。"
        return out
    return {"ok": True, "status": "ok", "mapped": mapped, "host": ts["host"], "serve_path": norm_path}


def cmd_repair_tailscale(port: int, serve_path: str = "", as_json: bool = False, reset_serve: bool = False) -> int:
    env = parse_env_file(ENV_FILE)
    eff_path = _normalize_serve_path(serve_path or env.get("ARC2_SERVE_PATH") or "/")
    res = _configure_tailscale_serve(port, eff_path, quiet=as_json, reset_serve=reset_serve)
    if as_json:
        print(json.dumps(res, ensure_ascii=False, indent=2))
    return 0 if res.get("ok") else 1


def _run_verify(port: int, local_only: bool = False) -> dict[str, Any]:
    base = f"http://127.0.0.1:{port}"
    checks: dict[str, Any] = {}
    diagnostics: list[str] = []

    c_health, b_health = _http_get(f"{base}/api/health?quick=1")
    health_ok = False
    if c_health == 200:
        try:
            health_ok = bool(json.loads(b_health.decode("utf-8")).get("ok"))
        except Exception:
            health_ok = False
    checks["health"] = {"ok": health_ok, "status": c_health}
    if not health_ok:
        diagnostics.append(f"GET /api/health 异常 (HTTP {c_health})")

    c_cfg, b_cfg = _http_get(f"{base}/api/config")
    cfg_ok = False
    if c_cfg == 200:
        try:
            cfg_obj = json.loads(b_cfg.decode("utf-8"))
            cfg_ok = isinstance(cfg_obj.get("brands"), list) and bool(cfg_obj.get("mode"))
        except Exception:
            cfg_ok = False
    checks["config"] = {"ok": cfg_ok, "status": c_cfg}
    if not cfg_ok:
        diagnostics.append(f"GET /api/config 异常 (HTTP {c_cfg})")

    c_man, b_man = _http_get(f"{base}/manifest.webmanifest")
    man_ok = False
    if c_man == 200:
        try:
            man_ok = bool(json.loads(b_man.decode("utf-8")).get("name"))
        except Exception:
            man_ok = False
    checks["manifest"] = {"ok": man_ok, "status": c_man}
    if not man_ok:
        diagnostics.append(f"GET /manifest.webmanifest 异常 (HTTP {c_man})")

    c_idx, b_idx = _http_get(f"{base}/")
    idx_ok = c_idx == 200 and b"<html" in b_idx.lower()
    checks["index"] = {"ok": idx_ok, "status": c_idx}
    if not idx_ok:
        diagnostics.append(f"GET / 首页静态资源异常 (HTTP {c_idx})")

    c_guard, _ = _http_get(f"{base}/api/agents")
    guard_ok = c_guard == 401
    checks["auth_guard"] = {"ok": guard_ok, "status": c_guard}
    if not guard_ok:
        diagnostics.append(f"未登录访问 /api/agents 应返回 401，实际为 HTTP {c_guard}")

    if not local_only:
        ts = detect_tailscale_status()
        if ts["installed"]:
            kw: dict[str, Any] = {"capture_output": True, "text": True, "encoding": "utf-8", "errors": "replace", "timeout": 10}
            if os.name == "nt":
                kw["creationflags"] = CREATE_NO_WINDOW
            r = subprocess.run([ts["bin"], "serve", "status"], **kw)
            ts_ok = r.returncode == 0 and f"127.0.0.1:{port}" in (r.stdout or "")
            checks["tailscale_serve"] = {"ok": ts_ok, "host": ts["host"]}
            if not ts_ok:
                diagnostics.append(f"Tailscale Serve 未映射到 http://127.0.0.1:{port}")

    return {"ok": len(diagnostics) == 0, "port": port, "checks": checks, "diagnostics": diagnostics}


def cmd_verify(port: int, local_only: bool = False, as_json: bool = False) -> int:
    res = _run_verify(port, local_only=local_only)
    if as_json:
        print(json.dumps(res, ensure_ascii=False, indent=2))
    else:
        for k, v in res["checks"].items():
            print(f"  {k}: {'OK' if v.get('ok') else 'FAIL'} ({v})")
        if res["diagnostics"]:
            print("诊断信息:")
            for d in res["diagnostics"]:
                print(f"  - {d}")
    return 0 if res["ok"] else 1


def cmd_onboard(
    *,
    mode: str,
    agent: str,
    port: int,
    pid_file: Path,
    log_file: Path,
    agents_arg: str,
    local_only: bool,
    password: str,
    username: str,
    default_cwd: str,
    serve_path_arg: str,
    as_json: bool,
    reset_serve: bool = False,
    trust_tailscale_self: bool = False,
    trust_tailscale_user: str = "",
) -> int:
    if (trust_tailscale_self or trust_tailscale_user.strip()) and local_only:
        err = {
            "status": "invalid_args",
            "error": "--trust-tailscale-self / --trust-tailscale-user 仅适用于 Tailscale 远程访问模式，不能与 --local-only 同时使用",
        }
        if as_json:
            print(json.dumps(err, ensure_ascii=False, indent=2))
        else:
            print(err["error"], file=sys.stderr)
        return 2

    env = parse_env_file(ENV_FILE)
    raw_agents = (agents_arg or "auto").strip().lower()
    if raw_agents == "auto":
        _, ready, _ = _probe_agents()
        chosen = ready if ready else list(VALID_AGENT_KEYS)
    elif raw_agents == "all":
        chosen = list(VALID_AGENT_KEYS)
    else:
        chosen = []
        for tok in re.split(r"[\s,;]+", raw_agents):
            tok = tok.strip()
            if tok in VALID_AGENT_KEYS and tok not in chosen:
                chosen.append(tok)
        if not chosen:
            err = {"status": "invalid_args", "error": f"--agents 无有效值: {agents_arg}"}
            if as_json:
                print(json.dumps(err, ensure_ascii=False, indent=2))
            else:
                print(err["error"], file=sys.stderr)
            return 2

    if raw_agents == "auto":
        enabled_env_val = "auto"
    elif raw_agents == "all":
        enabled_env_val = "all"
    else:
        enabled_env_val = ",".join(chosen)
    eff_serve_path = _normalize_serve_path(serve_path_arg or env.get("ARC2_SERVE_PATH") or "/")
    eff_user = (username or env.get("ARC2_WEB_USER") or DEFAULT_WEB_USER).strip() or DEFAULT_WEB_USER

    updates: dict[str, str] = {
        "ARC2_HOST": "127.0.0.1",
        "ARC2_PORT": str(port),
        "ARC2_MODE": mode,
        "ARC2_AGENT": agent if mode == "single" else "",
        "ARC2_ENABLED_AGENTS": enabled_env_val,
        "ARC2_SERVE_PATH": eff_serve_path,
    }
    if default_cwd:
        updates["DEFAULT_CWD"] = str(Path(default_cwd).expanduser())

    pw_generated = False
    if password:
        updates["ARC2_WEB_USER"] = eff_user
        updates["ARC2_WEB_PASSWORD"] = password
        if "ARC2_WEB_PASSWORD_HASH" in env:
            updates["ARC2_WEB_PASSWORD_HASH"] = ""
        pw_display = password
    elif env.get("ARC2_WEB_PASSWORD") or env.get("ARC2_WEB_PASSWORD_HASH"):
        if username.strip():
            updates["ARC2_WEB_USER"] = eff_user
        pw_display = "（沿用现有 .env 密码，如需核对请运行 `python -X utf8 ctl.py credentials --show-password`）"
    else:
        gen_pw = DEFAULT_WEB_PASSWORD
        updates["ARC2_WEB_USER"] = eff_user
        updates["ARC2_WEB_PASSWORD"] = gen_pw
        pw_display = gen_pw
        pw_generated = False

    ts_info = detect_tailscale_status() if not local_only else {"installed": False, "logged_in": False, "host": "", "login_name": ""}
    if not local_only and ts_info.get("host"):
        updates["ARC2_TAILSCALE_HOST"] = str(ts_info["host"])

    requested_trusted = _parse_trusted_tailscale_users(trust_tailscale_user)
    if trust_tailscale_self:
        self_login = str(ts_info.get("login_name") or "").strip().lower()
        if self_login and self_login not in requested_trusted:
            requested_trusted.append(self_login)
        elif ts_info.get("logged_in") and not self_login:
            out = {
                "status": "partial_failure",
                "tailscale": ts_info,
                "verify": {
                    "ok": False,
                    "diagnostics": ["无法从 Tailscale 自动获取当前账号 LoginName，请改用 --trust-tailscale-user <邮箱> 指定"],
                },
            }
            if as_json:
                print(json.dumps(out, ensure_ascii=False, indent=2))
            else:
                print("无法从 Tailscale 自动获取当前账号 LoginName，请改用 --trust-tailscale-user <邮箱> 指定", file=sys.stderr)
            return 1
    if requested_trusted:
        updates["ARC2_TRUST_TAILSCALE_USER"] = ",".join(requested_trusted)
    eff_trusted = requested_trusted if requested_trusted else _parse_trusted_tailscale_users(env.get("ARC2_TRUST_TAILSCALE_USER") or "")

    upsert_env_kv(ENV_FILE, updates)
    load_credentials(ENV_FILE)

    cmd_stop(pid_file, f"{mode}:{agent}" if agent else mode, quiet=as_json)
    time.sleep(0.3)
    start_res = _start_gateway(mode, agent, port, pid_file, log_file, quiet=as_json)
    if not start_res.get("ok"):
        out = {"status": "start_failed", "start": start_res}
        if as_json:
            print(json.dumps(out, ensure_ascii=False, indent=2))
        else:
            print("网关启动失败:", start_res)
        return 1

    ts_res: dict[str, Any] = {"ok": True, "skipped": True}
    if not local_only:
        ts_res = _configure_tailscale_serve(port, eff_serve_path, quiet=as_json, reset_serve=reset_serve)
        if ts_res.get("status") == "needs_tailscale_serve_approval":
            out = {
                "status": "needs_tailscale_serve_approval",
                "action_url": ts_res.get("action_url", ""),
                "message": ts_res.get("message", ""),
                "start": start_res,
            }
            if as_json:
                print(json.dumps(out, ensure_ascii=False, indent=2))
            return 1

    verify_res = _run_verify(port, local_only=local_only)
    if not verify_res.get("ok") or (not local_only and not ts_res.get("ok")):
        out = {
            "status": "partial_failure",
            "start": start_res,
            "tailscale": ts_res,
            "verify": verify_res,
        }
        if as_json:
            print(json.dumps(out, ensure_ascii=False, indent=2))
        else:
            print("部署部分失败，请查看诊断信息:", verify_res.get("diagnostics"))
        return 1

    local_url = f"http://127.0.0.1:{port}/"
    ts_host = str(ts_res.get("host") or ts_info.get("host") or "").strip()
    remote_url = f"https://{ts_host}{eff_serve_path if eff_serve_path != '/' else '/'}" if (not local_only and ts_host) else ""
    active_agents = [agent] if (mode == "single" and agent) else chosen

    lines = [
        "### Agent Remote Control 部署完成",
        "",
        f"- **本机访问**：`{local_url}`",
    ]
    if remote_url:
        lines.append(f"- **手机 / 远程 HTTPS**：`{remote_url}`")
    lines += [
        f"- **运行模式**：`{mode}`" + (f" (`{agent}`)" if agent else ""),
        f"- **已启用 Agent**：`{', '.join(active_agents)}`",
    ]
    if eff_trusted:
        lines.append(f"- **Tailscale 免密直登**：`{', '.join(eff_trusted)}`（通过 Tailscale HTTPS 入口自动放行；本机入口仍使用下方账号密码兜底）")
    lines += [
        f"- **登录账号**：`{eff_user}`",
        f"- **登录密码**：`{pw_display}`",
        "",
        "> 手机端可用系统浏览器打开远程链接，使用「添加到主屏幕」安装为独立 PWA 应用。",
    ]
    summary_markdown = "\n".join(lines)

    out = {
        "status": "ok",
        "local_url": local_url,
        "remote_url": remote_url,
        "mode": mode,
        "agent": agent,
        "enabled_agents": active_agents,
        "username": eff_user,
        "password_generated": pw_generated,
        "tailscale_trusted_users": eff_trusted,
        "start": start_res,
        "tailscale": ts_res,
        "verify": verify_res,
        "summary_markdown": summary_markdown,
    }
    if as_json:
        print(json.dumps(out, ensure_ascii=False, indent=2))
    else:
        print("\n" + summary_markdown)
    return 0


def main() -> int:
    p = argparse.ArgumentParser()
    p.add_argument(
        "action",
        choices=("start", "stop", "restart", "status", "doctor", "credentials", "repair-tailscale", "onboard", "verify"),
    )
    p.add_argument("--mode", choices=("multi", "single"), default="")
    p.add_argument("--agent", default="")
    p.add_argument("--port", type=int, default=0)
    p.add_argument("--agents", default="")
    p.add_argument("--local-only", action="store_true")
    p.add_argument("--password", default="")
    p.add_argument("--username", default="")
    p.add_argument("--default-cwd", default="")
    p.add_argument("--serve-path", default="")
    p.add_argument("--reset-serve", action="store_true")
    p.add_argument("--trust-tailscale-self", action="store_true")
    p.add_argument("--trust-tailscale-user", default="")
    p.add_argument("--json", action="store_true")
    p.add_argument("--show-password", action="store_true")
    args = p.parse_args()

    try:
        mode, agent, port, pid_file, log_file = _resolve_target(args.mode, args.agent, args.port)
    except ValueError as exc:
        print(f"参数错误: {exc}", file=sys.stderr)
        return 2

    tag = f"{mode}:{agent}" if agent else mode
    if args.action == "start":
        return cmd_start(mode, agent, port, pid_file, log_file)
    if args.action == "stop":
        return cmd_stop(pid_file, tag)
    if args.action == "restart":
        cmd_stop(pid_file, tag)
        time.sleep(0.4)
        return cmd_start(mode, agent, port, pid_file, log_file)
    if args.action == "doctor":
        return cmd_doctor(port, as_json=args.json)
    if args.action == "credentials":
        return cmd_credentials(port, show_password=args.show_password, as_json=args.json)
    if args.action == "repair-tailscale":
        return cmd_repair_tailscale(port, serve_path=args.serve_path, as_json=args.json, reset_serve=args.reset_serve)
    if args.action == "verify":
        return cmd_verify(port, local_only=args.local_only, as_json=args.json)
    if args.action == "onboard":
        return cmd_onboard(
            mode=mode,
            agent=agent,
            port=port,
            pid_file=pid_file,
            log_file=log_file,
            agents_arg=args.agents,
            local_only=args.local_only,
            password=args.password,
            username=args.username,
            default_cwd=args.default_cwd,
            serve_path_arg=args.serve_path,
            as_json=args.json,
            reset_serve=args.reset_serve,
            trust_tailscale_self=args.trust_tailscale_self,
            trust_tailscale_user=args.trust_tailscale_user,
        )
    return cmd_status(port, pid_file, tag, mode, agent, as_json=args.json)


if __name__ == "__main__":
    raise SystemExit(main())
