"""Unified control center for all 6 AI remote web services and Tailscale Serve."""

from __future__ import annotations

import argparse
import csv
import ctypes
import io
import json
import os
import re
import socket
import subprocess
import sys
import threading
import time
import urllib.error
import urllib.request
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import Any

SUITE_DIR = Path(__file__).resolve().parent
BASE_MIMO = SUITE_DIR
STATE_FILE = SUITE_DIR / "suite_state.json"
_STATE_LOCK = threading.Lock()
DEFAULT_TAILSCALE_HOST = "your-node.ts.net"
TASK_NAME = "Agent_Remote_Control_Autostart"
MASTER_MUTEX_NAME = "Local\\AIWebSuite_MasterWatchdog"

CREATE_NO_WINDOW = 0x08000000
CREATE_NEW_PROCESS_GROUP = 0x00000200
SYNCHRONIZE = 0x00100000

NO_PROXY_OPENER = urllib.request.build_opener(urllib.request.ProxyHandler({}))

SERVICES: dict[str, dict[str, Any]] = {
    "hermes": {
        "label": "Hermes",
        "dir": BASE_MIMO / "hermes-remote-control",
        "kind": "python_server",
        "entry": "server.py",
        "watchdog": "watchdog.py",
        "default_port": 9220,
        "port_envs": ("HERMES_WEB_PORT", "PORT"),
        "health_path": "/api/health",
        "alive_codes": (200,),
        "serve_type": "path",
        "serve_path": "/app",
        "serve_https_port": 443,
        "url_tpl": "https://{host}/app/",
    },
    "mimo": {
        "label": "Xiaomi MiMo",
        "dir": BASE_MIMO / "mimocode-remote-control",
        "kind": "python_server",
        "entry": "server.py",
        "watchdog": "watchdog.py",
        "default_port": 9221,
        "port_envs": ("MIMOCODE_WEB_PORT", "PORT"),
        "health_path": "/api/health",
        "alive_codes": (200,),
        "serve_type": "path",
        "serve_path": "/mimo",
        "serve_https_port": 443,
        "url_tpl": "https://{host}/mimo/",
    },
    "claude": {
        "label": "Claude Code",
        "dir": BASE_MIMO / "claude-remote-control",
        "kind": "python_server",
        "entry": "server.py",
        "watchdog": "watchdog.py",
        "default_port": 9223,
        "port_envs": ("CLAUDE_WEB_PORT", "PORT"),
        "health_path": "/api/health",
        "alive_codes": (200,),
        "serve_type": "path",
        "serve_path": "/claude",
        "serve_https_port": 443,
        "url_tpl": "https://{host}/claude/",
    },
    "codex": {
        "label": "Codex",
        "dir": BASE_MIMO / "codex-remote-control",
        "kind": "python_server",
        "entry": "server.py",
        "watchdog": "watchdog.py",
        "default_port": 9224,
        "port_envs": ("CODEX_WEB_PORT", "PORT"),
        "health_path": "/api/health",
        "alive_codes": (200,),
        "serve_type": "path",
        "serve_path": "/codex",
        "serve_https_port": 443,
        "url_tpl": "https://{host}/codex/",
    },
    "dsh": {
        "label": "DeepSeek Harness",
        "dir": SUITE_DIR / "deepseek-remote-control",
        "kind": "runner",
        "entry": "runner.py",
        "watchdog": "watchdog.py",
        "default_port": 3080,
        "port_envs": ("DSH_WEB_PORT", "PORT"),
        "health_path": "/",
        "alive_codes": (200, 302, 303, 401, 403),
        "serve_type": "path",
        "serve_path": "/dsh",
        "serve_https_port": 443,
        "url_tpl": "https://{host}/dsh/",
        "token_url_file": "dsh-url.txt",
        "image_hint": "node.exe",
    },
    "kimi": {
        "label": "Kimi Code",
        "dir": SUITE_DIR / "kimi-remote-control",
        "kind": "runner",
        "entry": "runner.py",
        "watchdog": "watchdog.py",
        "default_port": 58627,
        "port_envs": ("KIMI_WEB_PORT", "PORT"),
        "health_path": "/",
        "alive_codes": (200, 302, 303, 401, 403),
        "serve_type": "port",
        "serve_path": "/",
        "serve_https_port": 8443,
        "url_tpl": "https://{host}:8443/",
        "token_url_file": "kimi-url.txt",
        "image_hint": "node.exe",
    },
}


def resolve_python(windowed: bool = False) -> str:
    local_app = Path(os.environ.get("LOCALAPPDATA", str(Path.home() / "AppData/Local")))
    exe_name = "pythonw.exe" if windowed else "python.exe"
    candidates = [
        local_app / "hermes" / "hermes-agent" / ".hermes-runtime" / "python" / "cpython-3.11-windows-x86_64-none" / exe_name,
        local_app / "hermes" / "hermes-agent" / "venv" / "Scripts" / exe_name,
        Path(sys.executable).parent / exe_name,
        Path(sys.executable),
    ]
    for cand in candidates:
        if cand.is_file() and "WindowsApps" not in str(cand):
            return str(cand)
    return sys.executable


def resolve_tailscale() -> str | None:
    for cand in (
        Path(os.environ.get("ProgramFiles", r"C:\Program Files")) / "Tailscale" / "tailscale.exe",
        Path(r"C:\Program Files (x86)\Tailscale\tailscale.exe"),
    ):
        if cand.is_file():
            return str(cand)
    r = subprocess.run(
        ["where.exe", "tailscale"],
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        creationflags=CREATE_NO_WINDOW,
    )
    if r.returncode == 0:
        for line in r.stdout.splitlines():
            p = line.strip()
            if p and Path(p).is_file():
                return p
    return None


def read_dotenv(env_path: Path) -> dict[str, str]:
    out: dict[str, str] = {}
    if not env_path.is_file():
        return out
    raw = env_path.read_bytes()
    text = None
    for enc in ("utf-8-sig", "utf-8", "gbk"):
        try:
            text = raw.decode(enc)
            break
        except UnicodeDecodeError:
            continue
    if text is None:
        text = raw.decode("utf-8", errors="replace")
    for raw_line in text.splitlines():
        line = raw_line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        k, v = line.split("=", 1)
        out[k.strip()] = v.strip().strip('"').strip("'")
    return out


def get_service_port(key: str) -> int:
    svc = SERVICES[key]
    env = read_dotenv(svc["dir"] / ".env")
    for env_key in svc["port_envs"]:
        val = env.get(env_key) or os.environ.get(env_key)
        if val:
            try:
                p = int(val)
                if 1 <= p <= 65535:
                    return p
            except ValueError:
                pass
    return int(svc["default_port"])


def get_tailscale_host() -> str:
    ts = resolve_tailscale()
    if ts:
        try:
            r = subprocess.run(
                [ts, "status", "--json"],
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                timeout=6,
                creationflags=CREATE_NO_WINDOW,
            )
            if r.returncode == 0 and r.stdout.strip():
                data = json.loads(r.stdout)
                dns = ((data.get("Self") or {}).get("DNSName") or "").strip().rstrip(".")
                if dns:
                    return dns
        except Exception:
            pass
    return DEFAULT_TAILSCALE_HOST


def pid_image_name(pid: int) -> str | None:
    if pid <= 0:
        return None
    try:
        r = subprocess.run(
            ["tasklist", "/FI", f"PID eq {pid}", "/FO", "CSV", "/NH"],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=5,
            creationflags=CREATE_NO_WINDOW,
        )
        if r.returncode != 0:
            return None
        for row in csv.reader(io.StringIO(r.stdout)):
            if len(row) >= 2 and row[1].strip() == str(pid):
                return row[0].strip()
    except Exception:
        pass
    return None


def is_pid_expected(pid: int, expected_prefix: str) -> bool:
    img = pid_image_name(pid)
    return bool(img and img.lower().startswith(expected_prefix.lower()))


def list_all_listening_pids() -> dict[int, list[int]]:
    port_map: dict[int, list[int]] = {}
    try:
        r = subprocess.run(
            ["netstat", "-ano", "-p", "TCP"],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=6,
            creationflags=CREATE_NO_WINDOW,
        )
        pat = re.compile(r":(\d+)\s+\S+\s+LISTENING\s+(\d+)\s*$", re.IGNORECASE)
        for line in r.stdout.splitlines():
            m = pat.search(line)
            if m:
                port = int(m.group(1))
                pid = int(m.group(2))
                if pid > 0:
                    lst = port_map.setdefault(port, [])
                    if pid not in lst:
                        lst.append(pid)
    except Exception:
        pass
    return port_map


def find_listening_pids(port: int) -> list[int]:
    return list_all_listening_pids().get(port, [])


def read_suite_state() -> dict[str, Any]:
    with _STATE_LOCK:
        if not STATE_FILE.is_file():
            return {"disabled": [], "maint_until": {}}
        try:
            raw = json.loads(STATE_FILE.read_text(encoding="utf-8"))
            if not isinstance(raw, dict):
                return {"disabled": [], "maint_until": {}}
            disabled = [str(x) for x in (raw.get("disabled") or []) if str(x) in SERVICES]
            maint_raw = raw.get("maint_until") or {}
            maint: dict[str, float] = {}
            now = time.time()
            if isinstance(maint_raw, dict):
                for k, v in maint_raw.items():
                    if str(k) in SERVICES:
                        try:
                            ts = float(v)
                            if ts > now:
                                maint[str(k)] = ts
                        except (TypeError, ValueError):
                            pass
            return {"disabled": sorted(set(disabled)), "maint_until": maint}
        except Exception:
            return {"disabled": [], "maint_until": {}}


def _write_suite_state_unlocked(state: dict[str, Any]) -> None:
    try:
        tmp = STATE_FILE.with_suffix(".json.tmp")
        tmp.write_text(json.dumps(state, ensure_ascii=False, indent=2), encoding="utf-8")
        tmp.replace(STATE_FILE)
    except OSError:
        pass


def update_suite_state(
    *,
    disable: list[str] | None = None,
    enable: list[str] | None = None,
    maint_keys: list[str] | None = None,
    maint_seconds: float = 0.0,
) -> dict[str, Any]:
    with _STATE_LOCK:
        cur: dict[str, Any] = {"disabled": [], "maint_until": {}}
        if STATE_FILE.is_file():
            try:
                raw = json.loads(STATE_FILE.read_text(encoding="utf-8"))
                if isinstance(raw, dict):
                    cur["disabled"] = [str(x) for x in (raw.get("disabled") or []) if str(x) in SERVICES]
                    if isinstance(raw.get("maint_until"), dict):
                        cur["maint_until"] = {
                            str(k): float(v)
                            for k, v in raw["maint_until"].items()
                            if str(k) in SERVICES
                        }
            except Exception:
                pass
        disabled_set = set(cur["disabled"])
        for k in (disable or ()):
            if k in SERVICES:
                disabled_set.add(k)
        for k in (enable or ()):
            disabled_set.discard(k)
        now = time.time()
        maint: dict[str, float] = {k: v for k, v in cur["maint_until"].items() if v > now}
        for k in (maint_keys or ()):
            if k in SERVICES:
                if maint_seconds > 0:
                    maint[k] = now + maint_seconds
                else:
                    maint.pop(k, None)
        out = {"disabled": sorted(disabled_set), "maint_until": maint}
        _write_suite_state_unlocked(out)
        return out


def is_service_watchdog_suppressed(key: str, now: float | None = None) -> tuple[bool, str]:
    st = read_suite_state()
    if key in st["disabled"]:
        return True, "disabled"
    ts_now = time.time() if now is None else now
    if st["maint_until"].get(key, 0.0) > ts_now:
        return True, "maintenance"
    return False, ""


def kill_pid_tree(pid: int) -> bool:
    if pid <= 0 or pid == os.getpid():
        return False
    try:
        r = subprocess.run(
            ["taskkill", "/F", "/T", "/PID", str(pid)],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=10,
            creationflags=CREATE_NO_WINDOW,
        )
        return r.returncode == 0
    except Exception:
        return False


def find_process_pids_by_match(pattern: str) -> list[int]:
    """Query Win32_Process CommandLine safely using PowerShell CIM."""
    ps_cmd = (
        f"Get-CimInstance Win32_Process | Where-Object {{ $_.ProcessId -ne {os.getpid()} -and $_.Name -match '^(python|node)' -and "
        f"$_.CommandLine -match '{pattern}' }} | Select-Object -ExpandProperty ProcessId"
    )
    try:
        r = subprocess.run(
            ["powershell.exe", "-NoProfile", "-Command", ps_cmd],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=10,
            creationflags=CREATE_NO_WINDOW,
        )
        out: list[int] = []
        for line in r.stdout.splitlines():
            line = line.strip()
            if line.isdigit():
                out.append(int(line))
        return out
    except Exception:
        return []


def probe_service(key: str, timeout: float = 2.5) -> tuple[bool, int | None, dict[str, Any] | None]:
    svc = SERVICES[key]
    port = get_service_port(key)
    url = f"http://127.0.0.1:{port}{svc['health_path']}"
    req = urllib.request.Request(url, method="GET")
    try:
        with NO_PROXY_OPENER.open(req, timeout=timeout) as resp:
            code = int(resp.status)
            body = None
            if code == 200 and svc["health_path"].endswith("/health"):
                try:
                    body = json.loads(resp.read(4096).decode("utf-8", errors="replace"))
                except Exception:
                    body = None
            return code in svc["alive_codes"], code, body
    except urllib.error.HTTPError as e:
        return e.code in svc["alive_codes"], int(e.code), None
    except Exception:
        return False, None, None


def is_master_watchdog_running() -> bool:
    kernel32 = ctypes.windll.kernel32
    handle = kernel32.OpenMutexW(SYNCHRONIZE, False, MASTER_MUTEX_NAME)
    if handle:
        kernel32.CloseHandle(handle)
        return True
    return False


def get_master_watchdog_pids() -> list[int]:
    return find_process_pids_by_match(r"suite_watchdog\.py")


def stop_per_project_watchdogs() -> int:
    """Stop legacy or redundant per-service watchdogs so only suite_watchdog runs."""
    pids = find_process_pids_by_match(
        r"(hermes-web-remote|mimocode-web-remote|claude-web-remote|codex-web-remote|hermes-remote-control|mimocode-remote-control|claude-remote-control|codex-remote-control|DeepSeekHarness|KimiCode|deepseek-remote-control|kimi-remote-control)\\watchdog\.py"
    )
    killed = 0
    for pid in pids:
        if is_pid_expected(pid, "python") and kill_pid_tree(pid):
            killed += 1
    for svc in SERVICES.values():
        wd_pid_file = svc["dir"] / "watchdog.pid"
        if not wd_pid_file.is_file():
            continue
        try:
            raw_pid = wd_pid_file.read_text(encoding="utf-8", errors="replace").strip()
            pid_alive = raw_pid.isdigit() and is_pid_expected(int(raw_pid), "python")
            if not pid_alive:
                wd_pid_file.unlink(missing_ok=True)
        except OSError:
            pass
    return killed


def read_tailscale_serve_status() -> str:
    ts = resolve_tailscale()
    if not ts:
        return ""
    try:
        r = subprocess.run(
            [ts, "serve", "status"],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=8,
            creationflags=CREATE_NO_WINDOW,
        )
        return r.stdout if r.returncode == 0 else ""
    except Exception:
        return ""


def check_tailscale_route(key: str, serve_text: str, host: str) -> bool:
    svc = SERVICES[key]
    port = get_service_port(key)
    target = f"http://127.0.0.1:{port}"
    if svc["serve_type"] == "path":
        pat = re.compile(rf"^\|\-\-\s+{re.escape(svc['serve_path'])}\s+proxy\s+{re.escape(target)}(?:\s|$)")
        for line in serve_text.splitlines():
            if pat.search(line.strip()):
                return True
        return False
    https_port = svc["serve_https_port"]
    hdr_pat = re.compile(rf"^https://{re.escape(host)}:{https_port}(?:\s|$)")
    route_pat = re.compile(rf"^\|\-\-\s+/\s+proxy\s+{re.escape(target)}(?:\s|$)")
    in_block = False
    for line in serve_text.splitlines():
        s = line.strip()
        if s.startswith("https://"):
            in_block = bool(hdr_pat.search(s))
        elif in_block and route_pat.search(s):
            return True
    return False


def repair_tailscale(keys: list[str] | None = None) -> dict[str, bool]:
    ts = resolve_tailscale()
    results: dict[str, bool] = {}
    if not ts:
        return {k: False for k in (keys or list(SERVICES))}
    host = get_tailscale_host()
    serve_text = read_tailscale_serve_status()
    for key in (keys or list(SERVICES)):
        svc = SERVICES[key]
        if check_tailscale_route(key, serve_text, host):
            results[key] = True
            continue
        port = get_service_port(key)
        target = f"http://127.0.0.1:{port}"
        if svc["serve_type"] == "path":
            args = [ts, "serve", "--bg", "--set-path", svc["serve_path"], target]
        else:
            args = [ts, "serve", "--bg", f"--https={svc['serve_https_port']}", target]
        r = subprocess.run(
            args,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=15,
            creationflags=CREATE_NO_WINDOW,
        )
        results[key] = r.returncode == 0
    return results


def spawn_detached(cmd: list[str], cwd: Path) -> None:
    if os.environ.get("AI_SUITE_DETACH_WMI") == "1":
        escaped_args = " ".join('"' + a.replace('"', '\\"') + '"' for a in cmd)
        escaped_cwd = str(cwd).replace("'", "''")
        ps = (
            "$startup = New-CimInstance -ClassName Win32_ProcessStartup -ClientOnly -Property @{ ShowWindow = [uint16]0 }; "
            f"$r = Invoke-CimMethod -ClassName Win32_Process -MethodName Create -Arguments @{{ CommandLine = '{escaped_args.replace(chr(39), chr(39)*2)}'; CurrentDirectory = '{escaped_cwd}'; ProcessStartupInformation = $startup }}; "
            "if ($r.ReturnValue -ne 0) { exit $r.ReturnValue }"
        )
        r = subprocess.run(
            ["powershell.exe", "-NoProfile", "-Command", ps],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=15,
            creationflags=CREATE_NO_WINDOW,
        )
        if r.returncode == 0:
            return
    subprocess.Popen(
        cmd,
        cwd=str(cwd),
        stdin=subprocess.DEVNULL,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        creationflags=CREATE_NO_WINDOW | CREATE_NEW_PROCESS_GROUP,
        close_fds=True,
    )


def stop_service(key: str) -> bool:
    svc = SERVICES[key]
    port = get_service_port(key)
    d: Path = svc["dir"]
    if svc["kind"] == "runner":
        py_cli = resolve_python(windowed=False)
        runner = d / svc["entry"]
        if runner.is_file():
            subprocess.run(
                [py_cli, "-X", "utf8", str(runner), "--stop"],
                cwd=str(d),
                capture_output=True,
                text=True,
                timeout=15,
                creationflags=CREATE_NO_WINDOW,
            )
    else:
        pid_file = d / svc.get("pid_file", "server.pid")
        if pid_file.is_file():
            try:
                pid = int(pid_file.read_text(encoding="utf-8").strip())
                if is_pid_expected(pid, "python"):
                    kill_pid_tree(pid)
            except Exception:
                pass
            try:
                pid_file.unlink()
            except OSError:
                pass
    # Clean any stray process holding the service port or matching script path
    expected_img = svc.get("image_hint", "python")
    for pid in find_listening_pids(port):
        if is_pid_expected(pid, expected_img):
            kill_pid_tree(pid)
    # Wait briefly for port release
    for _ in range(10):
        if not find_listening_pids(port):
            break
        time.sleep(0.2)
    return not bool(find_listening_pids(port))


def start_service(key: str, repair_ts: bool = True, skip_stop: bool = False) -> tuple[bool, str]:
    svc = SERVICES[key]
    d: Path = svc["dir"]
    if not d.is_dir():
        return False, f"directory missing: {d}"
    ok, code, _ = probe_service(key, timeout=1.5)
    if ok:
        if repair_ts:
            repair_tailscale([key])
        return True, f"already running (HTTP {code})"

    # Ensure no broken/stuck listener occupies the port
    if not skip_stop:
        stop_service(key)

    if svc["kind"] == "runner":
        py_cli = resolve_python(windowed=False)
        runner = d / svc["entry"]
        rc_info = ""
        if os.environ.get("AI_SUITE_DETACH_WMI") == "1":
            spawn_detached([py_cli, "-X", "utf8", str(runner), "--start"], cwd=d)
        else:
            r = subprocess.run(
                [py_cli, "-X", "utf8", str(runner), "--start"],
                cwd=str(d),
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                timeout=30,
                creationflags=CREATE_NO_WINDOW,
            )
            rc_info = f" rc={r.returncode}: {r.stderr.strip()[:200]}"
        ok, code, _ = probe_service(key, timeout=2.5)
        if not ok:
            # Poll in case node finished binding slightly after
            for _ in range(36):
                time.sleep(0.5)
                ok, code, _ = probe_service(key, timeout=2.0)
                if ok:
                    break
        if ok and repair_ts:
            repair_tailscale([key])
        return ok, f"started (HTTP {code})" if ok else f"failed{rc_info or ': timeout waiting for HTTP probe'}"

    py_win = resolve_python(windowed=True)
    server_py = d / svc["entry"]
    spawn_detached([py_win, "-X", "utf8", str(server_py)], cwd=d)
    for _ in range(24):
        time.sleep(0.4)
        ok, code, _ = probe_service(key, timeout=1.5)
        if ok:
            if repair_ts:
                repair_tailscale([key])
            return True, f"started (HTTP {code})"
    return False, "timeout waiting for HTTP health probe"


def start_watchdog() -> tuple[bool, str]:
    stop_per_project_watchdogs()
    if is_master_watchdog_running() or get_master_watchdog_pids():
        return True, "master watchdog already running"
    py_win = resolve_python(windowed=True)
    wd = SUITE_DIR / "suite_watchdog.py"
    spawn_detached([py_win, "-X", "utf8", str(wd)], cwd=SUITE_DIR)
    for _ in range(15):
        time.sleep(0.25)
        if is_master_watchdog_running() or get_master_watchdog_pids():
            return True, "master watchdog started"
    return False, "master watchdog failed to acquire mutex"


def stop_watchdog() -> int:
    killed = 0
    for pid in get_master_watchdog_pids():
        if is_pid_expected(pid, "python") and kill_pid_tree(pid):
            killed += 1
    killed += stop_per_project_watchdogs()
    pid_file = SUITE_DIR / "suite_watchdog.pid"
    try:
        pid_file.unlink()
    except OSError:
        pass
    return killed


def read_token_url_masked(url_file: Path, show_tokens: bool) -> str | None:
    if not url_file.is_file():
        return None
    raw = url_file.read_text(encoding="utf-8", errors="replace").strip()
    if not raw:
        return None
    if show_tokens:
        return raw
    return re.sub(r"([?#]token=)[^&\s]+", r"\1<hidden>", raw)


def collect_status(show_tokens: bool = False) -> dict[str, Any]:
    suite_state = read_suite_state()
    disabled_set = set(suite_state.get("disabled") or [])
    with ThreadPoolExecutor(max_workers=10) as ex:
        f_host = ex.submit(get_tailscale_host)
        f_serve = ex.submit(read_tailscale_serve_status)
        f_ports = ex.submit(list_all_listening_pids)
        f_wd_pids = ex.submit(get_master_watchdog_pids)
        f_probes = {k: ex.submit(probe_service, k, 2.0) for k in SERVICES}

        host = f_host.result()
        serve_text = f_serve.result()
        port_map = f_ports.result()
        wd_pids = f_wd_pids.result()
        probes = {k: fut.result() for k, fut in f_probes.items()}

    items = []
    for key, svc in SERVICES.items():
        port = get_service_port(key)
        ok, code, body = probes[key]
        pids = port_map.get(port, [])
        ts_ok = check_tailscale_route(key, serve_text, host)
        clean_url = svc["url_tpl"].format(host=host)
        token_url = None
        local_token_url = None
        if svc.get("token_url_file"):
            token_url = read_token_url_masked(svc["dir"] / svc["token_url_file"], show_tokens)
            if token_url:
                m_tok = re.search(r"([?#]token=[^\s]+)", token_url)
                if m_tok:
                    local_token_url = f"http://127.0.0.1:{port}/{m_tok.group(1)}"
        items.append({
            "key": key,
            "label": svc["label"],
            "port": port,
            "healthy": ok,
            "http_code": code,
            "pids": pids,
            "tailscale_ok": ts_ok,
            "watchdog_disabled": key in disabled_set,
            "url": clean_url,
            "token_url": token_url,
            "local_token_url": local_token_url,
            "health": body,
        })
    return {
        "tailscale_host": host,
        "master_watchdog_running": is_master_watchdog_running(),
        "master_watchdog_pids": wd_pids,
        "services": items,
    }


def print_status(st: dict[str, Any]) -> None:
    wd_state = "RUNNING" if st["master_watchdog_running"] else "STOPPED"
    print(f"Tailscale Host: {st['tailscale_host']} | Master Watchdog: {wd_state} {st['master_watchdog_pids']}")
    print("-" * 102)
    print(f"{'Key':<8} {'Service':<18} {'Port':<6} {'Health':<11} {'PIDs':<12} {'Tailscale':<10} {'URL'}")
    print("-" * 102)
    for it in st["services"]:
        if it["healthy"]:
            h = f"OK ({it['http_code']})"
        elif it.get("watchdog_disabled"):
            h = "PAUSED"
        else:
            h = f"DOWN ({it['http_code'] or '-'})"
        pids = ",".join(str(p) for p in it["pids"]) or "-"
        ts = "OK" if it["tailscale_ok"] else "MISSING"
        print(f"{it['key']:<8} {it['label']:<18} {it['port']:<6} {h:<11} {pids:<12} {ts:<10} {it['url']}")
        if it.get("local_token_url"):
            print(f"         -> Local Auth URL:  {it['local_token_url']}")
        if it.get("token_url"):
            print(f"         -> Remote Auth URL: {it['token_url']}")


def install_autostart() -> tuple[bool, str]:
    py_win = resolve_python(windowed=True)
    ctl = SUITE_DIR / "suite_ctl.py"
    ps = (
        f"$action = New-ScheduledTaskAction -Execute '{py_win}' -Argument '-X utf8 \"{ctl}\" start all' -WorkingDirectory '{SUITE_DIR}'; "
        f"$trigger = New-ScheduledTaskTrigger -AtLogOn -User $env:USERNAME; "
        f"$trigger.Delay = 'PT15S'; "
        f"$settings = New-ScheduledTaskSettingsSet -AllowStartIfOnBatteries -DontStopIfGoingOnBatteries -StartWhenAvailable -ExecutionTimeLimit (New-TimeSpan -Minutes 5); "
        f"Register-ScheduledTask -TaskName '{TASK_NAME}' -Action $action -Trigger $trigger -Settings $settings -Force | Out-Null"
    )
    r = subprocess.run(
        ["powershell.exe", "-NoProfile", "-Command", ps],
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=15,
        creationflags=CREATE_NO_WINDOW,
    )
    return r.returncode == 0, (r.stderr or r.stdout).strip()


def uninstall_autostart() -> tuple[bool, str]:
    ps = f"Unregister-ScheduledTask -TaskName '{TASK_NAME}' -Confirm:$false -ErrorAction SilentlyContinue"
    r = subprocess.run(
        ["powershell.exe", "-NoProfile", "-Command", ps],
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=15,
        creationflags=CREATE_NO_WINDOW,
    )
    return r.returncode == 0, (r.stderr or r.stdout).strip()


def main() -> int:
    parser = argparse.ArgumentParser(description="Unified control for 6 AI remote web services")
    sub = parser.add_subparsers(dest="cmd", required=True)

    p_st = sub.add_parser("status", help="Show status of all 6 services")
    p_st.add_argument("--json", action="store_true")
    p_st.add_argument("--show-tokens", action="store_true")

    for act in ("start", "stop", "restart"):
        p = sub.add_parser(act, help=f"{act} one service or 'all'")
        p.add_argument("target", nargs="?", default="all")
        p.add_argument("--no-watchdog", action="store_true")

    sub.add_parser("repair-tailscale", help="Verify and repair all Tailscale Serve bindings")
    sub.add_parser("open-local", help="Open all 6 local URLs (with tokens for DSH & Kimi) in browser")
    sub.add_parser("install-autostart", help="Register Windows logon auto-start task")
    sub.add_parser("uninstall-autostart", help="Remove Windows logon auto-start task")

    args = parser.parse_args()

    if args.cmd == "status":
        st = collect_status(show_tokens=args.show_tokens)
        if args.json:
            print(json.dumps(st, ensure_ascii=False, indent=2))
        else:
            print_status(st)
        return 0 if all(x["healthy"] and x["tailscale_ok"] for x in st["services"]) else 1

    if args.cmd == "open-local":
        import webbrowser
        st = collect_status(show_tokens=True)
        for it in st["services"]:
            url = it.get("local_token_url") or f"http://127.0.0.1:{it['port']}/"
            webbrowser.open_new_tab(url)
            print(f"Opened {it['key']}: {url.split('token=')[0] + ('token=<hidden>' if 'token=' in url else '')}")
        return 0

    if args.cmd == "repair-tailscale":
        res = repair_tailscale()
        print(json.dumps(res, ensure_ascii=False, indent=2))
        return 0 if all(res.values()) else 1

    if args.cmd == "install-autostart":
        ok, msg = install_autostart()
        print("autostart installed" if ok else f"autostart failed: {msg}")
        return 0 if ok else 1

    if args.cmd == "uninstall-autostart":
        ok, msg = uninstall_autostart()
        print("autostart removed" if ok else f"autostart remove failed: {msg}")
        return 0 if ok else 1

    targets = list(SERVICES) if args.target == "all" else [args.target]
    for t in targets:
        if t not in SERVICES:
            print(f"Unknown service: {t}. Valid: {', '.join(SERVICES)} or all")
            return 2

    if args.cmd == "stop":
        if args.target == "all":
            k = stop_watchdog()
            update_suite_state(enable=targets, maint_keys=targets, maint_seconds=0.0)
            print(f"Stopped watchdogs: {k}")
        else:
            update_suite_state(disable=targets, maint_keys=targets, maint_seconds=0.0)
        if len(targets) > 1:
            with ThreadPoolExecutor(max_workers=len(targets)) as ex:
                futs = {t: ex.submit(stop_service, t) for t in targets}
                results = {t: futs[t].result() for t in targets}
        else:
            results = {t: stop_service(t) for t in targets}
        for t in targets:
            suffix = " (watchdog paused)" if args.target != "all" else ""
            print(f"stop {t}: {'OK' if results[t] else 'PORT STILL BUSY'}{suffix}")
        return 0

    if args.cmd == "restart":
        all_ok = True
        if args.target == "all":
            stop_watchdog()
        update_suite_state(enable=targets, maint_keys=targets, maint_seconds=60.0)
        try:
            def _do_restart(key: str) -> tuple[bool, str]:
                stop_service(key)
                return start_service(key, repair_ts=False, skip_stop=True)

            if len(targets) > 1:
                with ThreadPoolExecutor(max_workers=len(targets)) as ex:
                    futs = {t: ex.submit(_do_restart, t) for t in targets}
                    results = {t: futs[t].result() for t in targets}
            else:
                results = {t: _do_restart(t) for t in targets}

            started_keys = [t for t in targets if results[t][0]]
            if started_keys:
                repair_tailscale(started_keys)
            for t in targets:
                ok, msg = results[t]
                print(f"restart {t}: {'OK' if ok else 'FAIL'} - {msg}")
                if not ok:
                    all_ok = False
        finally:
            update_suite_state(maint_keys=targets, maint_seconds=0.0)
        if args.target == "all" and not args.no_watchdog:
            wok, wmsg = start_watchdog()
            print(f"watchdog: {'OK' if wok else 'FAIL'} - {wmsg}")
            if not wok:
                all_ok = False
        return 0 if all_ok else 1

    if args.cmd == "start":
        all_ok = True
        update_suite_state(enable=targets, maint_keys=targets, maint_seconds=60.0)
        try:
            if len(targets) > 1:
                with ThreadPoolExecutor(max_workers=len(targets)) as ex:
                    futs = {t: ex.submit(start_service, t, False) for t in targets}
                    results = {t: futs[t].result() for t in targets}
            else:
                results = {t: start_service(t, repair_ts=False) for t in targets}

            started_keys = [t for t in targets if results[t][0]]
            if started_keys:
                repair_tailscale(started_keys)
            for t in targets:
                ok, msg = results[t]
                print(f"start {t}: {'OK' if ok else 'FAIL'} - {msg}")
                if not ok:
                    all_ok = False
        finally:
            update_suite_state(maint_keys=targets, maint_seconds=0.0)
        if not args.no_watchdog:
            wok, wmsg = start_watchdog()
            print(f"watchdog: {'OK' if wok else 'FAIL'} - {wmsg}")
        return 0 if all_ok else 1

    return 0


if __name__ == "__main__":
    raise SystemExit(main())
