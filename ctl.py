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

from shared.auth import DEFAULT_WEB_PASSWORD, DEFAULT_WEB_USER, describe_credentials, load_credentials  # noqa: E402
from shared.proc import (  # noqa: E402
    CREATE_NO_WINDOW,
    decode_text,
    detect_tailscale_host,
    detect_tailscale_status,
    kill_proc_tree,
    parse_env_file,
    pid_alive,
    tcp_port_open,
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


def _probe_host(env: dict[str, str] | None = None) -> str:
    cfg = env if env is not None else parse_env_file(ENV_FILE)
    h = (cfg.get("ARC2_HOST") or os.environ.get("ARC2_HOST") or "127.0.0.1").strip()
    if not h or h in ("0.0.0.0", "::", "*"):
        return "127.0.0.1"
    return h


def _port() -> int:
    env = parse_env_file(ENV_FILE)
    try:
        return int((env.get("ARC2_PORT") or os.environ.get("ARC2_PORT") or "9300").strip())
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


def _format_remote_url(ts_host: str, serve_path: str) -> str:
    host = (ts_host or "").strip()
    if not host:
        return ""
    norm = _normalize_serve_path(serve_path)
    if norm == "/":
        return f"https://{host}/"
    return f"https://{host}{norm.rstrip('/')}/"


def _read_pid(pid_file: Path) -> int | None:
    try:
        raw = pid_file.read_text(encoding="utf-8", errors="replace").strip()
    except OSError:
        return None
    if not raw:
        return None
    try:
        val = int(raw)
        return val if val > 0 else None
    except ValueError:
        return None


def _inspect_pid_cmdline(pid: int) -> tuple[bool, str]:
    """Inspect OS process name/cmdline for ``pid``. Returns (ok, text)."""
    if pid <= 0:
        return True, ""
    if os.name == "nt":
        ps_script = (
            "[Console]::OutputEncoding = [System.Text.UTF8Encoding]::new($false); "
            f"$p = Get-CimInstance Win32_Process -Filter 'ProcessId={int(pid)}' -ErrorAction Stop; "
            "if ($p) { [Console]::Out.Write(($p.Name + \"`n\" + $p.CommandLine)) }"
        )
        try:
            r = subprocess.run(
                ["powershell.exe", "-NoProfile", "-Command", ps_script],
                capture_output=True,
                timeout=8,
                creationflags=CREATE_NO_WINDOW,
            )
            if r.returncode != 0:
                return False, ""
            return True, decode_text(r.stdout or b"").strip()
        except Exception:
            return False, ""

    proc_cmd = Path(f"/proc/{int(pid)}/cmdline")
    if proc_cmd.is_file():
        try:
            raw = proc_cmd.read_bytes()
            return True, raw.replace(b"\x00", b" ").decode("utf-8", errors="replace").strip()
        except OSError:
            pass
    try:
        r = subprocess.run(
            ["ps", "-p", str(int(pid)), "-o", "args="],
            capture_output=True,
            timeout=5,
        )
        if r.returncode == 0:
            return True, decode_text(r.stdout or b"").strip()
    except Exception:
        pass
    return False, ""


def _is_gateway_pid(pid: int) -> tuple[bool | None, str]:
    """Verify whether ``pid`` belongs to ARC's ``gateway.py``.

    Returns ``(True, cmdline)`` if confirmed, ``(False, detail)`` if another
    process or absent, or ``(None, detail)`` when OS inspection could not confirm.
    """
    ok, info = _inspect_pid_cmdline(pid)
    if not ok:
        return None, ""
    if not info:
        return False, ""

    if os.name == "nt":
        lines = info.splitlines()
        proc_name = lines[0].strip().lower() if lines else ""
        cmdline = "\n".join(lines[1:]).strip() if len(lines) > 1 else ""
        if not cmdline:
            if "python" in proc_name:
                return None, proc_name
            return False, proc_name
    else:
        cmdline = info

    gw_full = os.path.normcase(str(GATEWAY_PY))
    if gw_full and gw_full in os.path.normcase(cmdline):
        return True, cmdline
    if re.search(r"(?:^|[/\\\"'\s])gateway\.py(?=$|[\"' \t\r\n])", cmdline, re.IGNORECASE):
        return True, cmdline
    return False, cmdline


def _extract_port_from_cmdline(cmdline: str) -> int:
    m = re.search(r"--port(?:=|\s+)(\d+)", cmdline or "")
    if m:
        try:
            p = int(m.group(1))
            if 1 <= p <= 65535:
                return p
        except ValueError:
            pass
    return 0


def _wait_stopped(pid: int, host: str, port: int = 0, timeout: float = 5.0) -> bool:
    """Wait briefly for a stopped gateway PID to exit and release its listening port."""
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        proc_dead = not pid_alive(pid)
        port_free = (port <= 0) or (not tcp_port_open(host, port, timeout=0.15))
        if proc_dead and port_free:
            return True
        time.sleep(0.15)
    return (not pid_alive(pid)) and ((port <= 0) or (not tcp_port_open(host, port, timeout=0.15)))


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


def _health_info(port: int, host: str = "127.0.0.1") -> dict[str, Any] | None:
    code, body = _http_get(f"http://{host}:{port}/api/health?quick=1", timeout=2.5)
    if code != 200:
        return None
    try:
        obj = json.loads(body.decode("utf-8"))
        if isinstance(obj, dict) and obj.get("ok"):
            return obj
    except Exception:
        pass
    return None


def _health(port: int, *, mode: str = "", agent: str = "", host: str = "127.0.0.1") -> bool:
    info = _health_info(port, host=host)
    if not info:
        return False
    if mode and str(info.get("mode") or "").strip().lower() != mode.strip().lower():
        return False
    if mode == "single" and agent:
        if str(info.get("single_agent") or "").strip().lower() != agent.strip().lower():
            return False
    return True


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


def _append_log(log_file: Path | None, message: str) -> None:
    if not log_file:
        return
    try:
        ts = time.strftime("%Y-%m-%d %H:%M:%S")
        with log_file.open("a", encoding="utf-8", errors="replace") as f:
            f.write(f"[{ts}] [ctl] {message}\n")
    except OSError:
        pass


def _spawn_detached(cmd: list[str], log_file: Path | None = None) -> int | None:
    if os.name == "nt":
        cmdline = subprocess.list2cmdline(cmd)
        escaped_cmd = cmdline.replace("'", "''")
        escaped_cwd = str(APP_DIR).replace("'", "''")
        ps_script = (
            "$startup = New-CimInstance -ClassName Win32_ProcessStartup -ClientOnly -Property @{ ShowWindow = [uint16]0 }; "
            f"$r = Invoke-CimMethod -ClassName Win32_Process -MethodName Create "
            f"-Arguments @{{ CommandLine = '{escaped_cmd}'; CurrentDirectory = '{escaped_cwd}'; ProcessStartupInformation = $startup }}; "
            "if ($r.ReturnValue -ne 0) { exit $r.ReturnValue }; "
            "if ($r.ProcessId) { Write-Output $r.ProcessId }"
        )
        try:
            r = subprocess.run(
                ["powershell.exe", "-NoProfile", "-Command", ps_script],
                capture_output=True,
                text=True,
                timeout=10,
                creationflags=CREATE_NO_WINDOW,
            )
            if r.returncode == 0:
                raw_pid = (r.stdout or "").strip().splitlines()
                if raw_pid and raw_pid[-1].strip().isdigit():
                    return int(raw_pid[-1].strip())
                return None
            _append_log(log_file, f"CIM spawn returned {r.returncode}; falling back to Popen")
        except Exception as exc:
            _append_log(log_file, f"CIM spawn exception ({exc!r}); falling back to Popen")

    err_fh = None
    try:
        if log_file is not None:
            try:
                log_file.parent.mkdir(parents=True, exist_ok=True)
                err_fh = log_file.open("ab")
            except OSError:
                err_fh = None
        proc = subprocess.Popen(
            cmd,
            cwd=str(APP_DIR),
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=err_fh if err_fh is not None else subprocess.DEVNULL,
            creationflags=(CREATE_NO_WINDOW | getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0x00000200)) if os.name == "nt" else 0,
            start_new_session=(os.name != "nt"),
            close_fds=True,
        )
        return proc.pid
    finally:
        if err_fh is not None:
            try:
                err_fh.close()
            except OSError:
                pass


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
    host = _probe_host()

    existing_pid = _read_pid(pid_file)
    if existing_pid is not None and pid_alive(existing_pid) and _health(port, mode=mode, agent=agent, host=host):
        is_gw, _ = _is_gateway_pid(existing_pid)
        if is_gw is not False:
            if not quiet:
                print(f"ARC ({tag}) 已在运行: http://{host}:{port}/")
            return {"ok": True, "already_running": True, "pid": str(existing_pid), "url": f"http://{host}:{port}/"}

    if pid_file.is_file():
        old_pid = _read_pid(pid_file)
        if old_pid is not None and pid_alive(old_pid):
            is_gw, cmdline = _is_gateway_pid(old_pid)
            if is_gw is True:
                actual_port = _extract_port_from_cmdline(cmdline) or (port if mode == "multi" else 0)
                kill_proc_tree(old_pid)
                _wait_stopped(old_pid, host, actual_port, timeout=5.0)
                pid_file.unlink(missing_ok=True)
            elif is_gw is False:
                _append_log(log_file, f"PID {old_pid} 不属于 gateway.py，已跳过终止并清理过期 PID 文件: {cmdline}")
                pid_file.unlink(missing_ok=True)
            else:
                msg = f"无法核验现有 PID {old_pid} 是否属于 gateway.py，已取消自动终止以防误杀"
                _append_log(log_file, f"ARC ({tag}) {msg}")
                if not quiet:
                    print(f"ARC ({tag}) 启动失败: {msg}")
                return {"ok": False, "error": msg, "log_file": str(log_file), "log_tail": _tail_log(log_file)}
        else:
            pid_file.unlink(missing_ok=True)

    if tcp_port_open(host, port, timeout=0.25):
        other = _health_info(port, host=host)
        extra = ""
        if other:
            omode = other.get("mode") or "unknown"
            oagent = other.get("single_agent") or ""
            extra = f"（当前由另一 ARC 实例 {omode}{':' + oagent if oagent else ''} 占用）"
        _append_log(log_file, f"ARC ({tag}) bind failed on {host}:{port}: Address already in use (WinError 10048 / port in use){extra}")
        err_msg = f"端口 {port} 已被占用 (Address already in use){extra}"
        if not quiet:
            print(f"ARC ({tag}) 启动失败: {err_msg}")
        return {
            "ok": False,
            "code": "port_in_use",
            "error": err_msg,
            "log_file": str(log_file),
            "log_tail": _tail_log(log_file),
        }

    py = _resolve_python(windowed=True)
    cmd = [py, "-X", "utf8", str(GATEWAY_PY), "--mode", mode, "--port", str(port)]
    if agent:
        cmd += ["--agent", agent]
    try:
        spawned_pid = _spawn_detached(cmd, log_file=log_file)
    except Exception as exc:
        _append_log(log_file, f"ARC ({tag}) 启动拉起进程失败: {exc!r}")
        if not quiet:
            print(f"ARC ({tag}) 启动失败: {exc}")
        return {"ok": False, "error": str(exc), "log_file": str(log_file), "log_tail": _tail_log(log_file)}

    start_ts = time.time()
    deadline = start_ts + 20.0
    while time.time() < deadline:
        if _health(port, mode=mode, agent=agent, host=host):
            pid_num = _read_pid(pid_file)
            if pid_num is not None and pid_alive(pid_num):
                if not quiet:
                    print(f"ARC ({tag}) 启动成功 (PID {pid_num}): http://{host}:{port}/")
                return {"ok": True, "already_running": False, "pid": str(pid_num), "url": f"http://{host}:{port}/"}
        if spawned_pid is not None and (time.time() - start_ts) >= 2.0:
            if not pid_alive(spawned_pid) and not pid_file.is_file() and not _health(port, mode=mode, agent=agent, host=host):
                _append_log(log_file, f"ARC ({tag}) 进程提前退出 (pid={spawned_pid}, port={port}, py={py})")
                if not quiet:
                    print(f"ARC ({tag}) 启动失败（进程提前退出），请检查日志:", log_file)
                return {"ok": False, "error": "进程提前退出", "log_file": str(log_file), "log_tail": _tail_log(log_file)}
        time.sleep(0.3)

    _append_log(log_file, f"ARC ({tag}) 启动超时 (20s, port={port}, py={py})")
    if not quiet:
        print(f"ARC ({tag}) 启动超时，请检查日志:", log_file)
    return {"ok": False, "error": "启动超时", "log_file": str(log_file), "log_tail": _tail_log(log_file)}


def cmd_start(mode: str, agent: str, port: int, pid_file: Path, log_file: Path) -> int:
    res = _start_gateway(mode, agent, port, pid_file, log_file, quiet=False)
    return 0 if res.get("ok") else 1


def cmd_stop(
    pid_file: Path,
    tag: str,
    quiet: bool = False,
    *,
    port: int = 0,
    log_file: Path | None = None,
) -> int:
    if not pid_file.is_file():
        if not quiet:
            print(f"ARC ({tag}) 未运行")
        return 0

    pid = _read_pid(pid_file)
    if pid is None:
        _append_log(log_file, f"ARC ({tag}) PID 文件无效或为空，已清理: {pid_file.name}")
        if not quiet:
            print(f"ARC ({tag}) PID 文件无效，已清理")
        pid_file.unlink(missing_ok=True)
        return 0

    if not pid_alive(pid):
        if not quiet:
            print(f"ARC ({tag}) 进程已不在")
        pid_file.unlink(missing_ok=True)
        return 0

    is_gw, cmdline = _is_gateway_pid(pid)
    if is_gw is False:
        msg = f"ARC ({tag}) PID {pid} 不属于 gateway.py（可能已被系统复用），已跳过终止并清理过期 PID 文件"
        _append_log(log_file, f"{msg}: {cmdline}")
        if not quiet:
            print(msg)
        pid_file.unlink(missing_ok=True)
        return 0
    if is_gw is None:
        msg = f"ARC ({tag}) 无法核验 PID {pid} 命令行，已跳过强制终止以防误杀"
        _append_log(log_file, msg)
        if not quiet:
            print(msg)
        return 1

    kill_proc_tree(pid)
    host = _probe_host()
    wait_port = _extract_port_from_cmdline(cmdline) or (port if tag == "multi" else 0)
    _wait_stopped(pid, host, wait_port, timeout=5.0)
    pid_file.unlink(missing_ok=True)
    if not quiet:
        print(f"ARC ({tag}) 已停止 (PID {pid})")
    return 0


def cmd_status(port: int, pid_file: Path, tag: str, mode: str, agent: str, as_json: bool = False) -> int:
    env = parse_env_file(ENV_FILE)
    pid_num = _read_pid(pid_file)
    pid = str(pid_num) if pid_num is not None else "-"
    alive = pid_num is not None and pid_alive(pid_num)
    host = _probe_host(env)
    healthy = _health(port, mode=mode, agent=agent, host=host)
    serve_path = _normalize_serve_path(env.get("ARC2_SERVE_PATH") or "/")
    ts_host = (env.get("ARC2_TAILSCALE_HOST") or detect_tailscale_host() or "").strip()
    remote_url = _format_remote_url(ts_host, serve_path)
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
                "登录鉴权方式：仅用密码登录（默认 admin / 123456，或由用户指定自定义密码），还是在 Tailscale 远程访问时同时开启当前 Tailscale 账号免密直登（--trust-tailscale-self）？",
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
    remote_url = _format_remote_url(ts_host, serve_path)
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
        try:
            rr = subprocess.run([ts_bin, "serve", "reset"], **kw)
            if rr.returncode != 0:
                reset_err = f"{rr.stdout or ''}\n{rr.stderr or ''}".strip() or f"exit={rr.returncode}"
                if not quiet:
                    print(f"Tailscale serve reset 失败: {reset_err}")
                out_reset: dict[str, Any] = {
                    "ok": False,
                    "status": "tailscale_serve_failed",
                    "mapped": [],
                    "errors": [f"reset: {reset_err}"],
                    "host": ts["host"],
                }
                if any(tok in reset_err.lower() for tok in ("access denied", "permission", "operator")):
                    out_reset["hint"] = "Linux/macOS 若提示权限不足，请先执行 sudo tailscale set --operator=$USER 后再重跑同一条 onboard 命令。"
                return out_reset
        except (subprocess.TimeoutExpired, OSError) as exc:
            err_msg = f"reset: 执行 tailscale serve reset 异常 ({exc})"
            if not quiet:
                print(err_msg)
            return {
                "ok": False,
                "status": "tailscale_serve_failed",
                "mapped": [],
                "errors": [err_msg],
                "host": ts["host"],
            }
    mapped: list[str] = []
    errors: list[str] = []
    for route in routes:
        try:
            r = subprocess.run([ts_bin, "serve", "--bg", "--https=443", f"--set-path={route}", target], **kw)
        except (subprocess.TimeoutExpired, OSError) as exc:
            err = f"执行 tailscale serve 异常 ({exc})"
            errors.append(f"{route}: {err}")
            if not quiet:
                print(f"Tailscale 映射 {route} 失败: {err}")
            continue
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
            try:
                r = subprocess.run([ts["bin"], "serve", "status"], **kw)
                stdout = r.stdout or ""
                ts_ok = r.returncode == 0 and bool(re.search(rf"127\.0\.0\.1:{port}(?:\D|$)", stdout))
                checks["tailscale_serve"] = {"ok": ts_ok, "host": ts["host"]}
                if not ts_ok:
                    diagnostics.append(f"Tailscale Serve 未映射到 http://127.0.0.1:{port}")
            except (subprocess.TimeoutExpired, OSError) as exc:
                checks["tailscale_serve"] = {"ok": False, "host": ts["host"], "error": str(exc)}
                diagnostics.append(f"检查 Tailscale Serve 状态失败: {exc}")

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

    stop_rc = cmd_stop(pid_file, f"{mode}:{agent}" if agent else mode, quiet=as_json, port=port, log_file=log_file)
    if stop_rc != 0:
        err_start = {"ok": False, "error": "停止旧网关失败，请检查 PID 状态或日志", "log_file": str(log_file), "log_tail": _tail_log(log_file)}
        out = {"status": "start_failed", "start": err_start}
        if as_json:
            print(json.dumps(out, ensure_ascii=False, indent=2))
        else:
            print("停止旧网关失败:", err_start)
        return 1
    time.sleep(0.2)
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
    remote_url = _format_remote_url(ts_host, eff_serve_path) if (not local_only and ts_host) else ""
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
        return cmd_stop(pid_file, tag, port=port, log_file=log_file)
    if args.action == "restart":
        if cmd_stop(pid_file, tag, port=port, log_file=log_file) != 0:
            return 1
        time.sleep(0.2)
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
