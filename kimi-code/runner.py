#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Kimi Code (kimi web) 后台守护与启动管理脚本。"""
import argparse
import csv
import io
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

APP_DIR = Path(__file__).resolve().parent
MAIN_MJS = APP_DIR / "node_modules" / "@moonshot-ai" / "kimi-code" / "dist" / "main.mjs"
PID_FILE = APP_DIR / "kimi-web.pid"
LOG_FILE = APP_DIR / "kimi-web.log"
URL_FILE = APP_DIR / "kimi-url.txt"
ENV_FILE = APP_DIR / ".env"

LOG_ROTATE_BYTES = 2 * 1024 * 1024
STARTUP_WAIT_SECONDS = 20.0
STARTUP_POLL_INTERVAL = 0.4
ALIVE_HTTP_CODES = (200, 301, 302, 303, 401, 403)

CREATE_NO_WINDOW = getattr(subprocess, "CREATE_NO_WINDOW", 0x08000000)
CREATE_NEW_PROCESS_GROUP = getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0x00000200)


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


_NO_PROXY_OPENER = urllib.request.build_opener(
    urllib.request.ProxyHandler({}),
    _NoRedirect(),
)


def _decode_env_bytes(raw: bytes) -> str:
    for enc in ("utf-8-sig", "utf-8"):
        try:
            return raw.decode(enc)
        except UnicodeDecodeError:
            continue
    return raw.decode("gbk", errors="replace")


def load_env() -> dict[str, str]:
    env = os.environ.copy()
    if ENV_FILE.is_file():
        text = _decode_env_bytes(ENV_FILE.read_bytes())
        for line in text.splitlines():
            line = line.strip()
            if not line or line.startswith("#") or "=" not in line:
                continue
            k, v = line.split("=", 1)
            k = k.strip()
            v = v.strip()
            if len(v) >= 2 and ((v[0] == v[-1] == '"') or (v[0] == v[-1] == "'")):
                v = v[1:-1]
            if k and v and k not in env:
                env[k] = v
    return env


def resolve_config(env: dict[str, str] | None = None) -> tuple[dict[str, str], int, str, str]:
    if env is None:
        env = load_env()
    port_raw = (env.get("KIMI_WEB_PORT") or "").strip()
    try:
        port = int(port_raw) if port_raw else 58627
    except ValueError:
        port = 58627
    ts_host = detect_tailscale_host() or "your-node.ts.net"
    allowed_host = (env.get("KIMI_ALLOWED_HOST") or ts_host).strip()
    public_base = (env.get("KIMI_PUBLIC_URL") or f"https://{allowed_host}:8443").strip()
    return env, port, public_base, allowed_host



def detect_tailscale_host() -> str:
    for cand in (
        shutil.which("tailscale"),
        r"C:\Program Files\Tailscale\tailscale.exe",
        r"C:\Program Files (x86)\Tailscale\tailscale.exe",
    ):
        if not cand or not Path(cand).is_file():
            continue
        try:
            r = subprocess.run(
                [cand, "status", "--json"],
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                timeout=5,
                creationflags=CREATE_NO_WINDOW,
            )
            if r.returncode == 0 and r.stdout.strip():
                dns = ((json.loads(r.stdout).get("Self") or {}).get("DNSName") or "").strip().rstrip(".")
                if dns:
                    return dns
        except Exception:
            pass
    return ""

def resolve_node() -> str:
    found = shutil.which("node")
    if found:
        return found
    fallback = Path(r"C:\Program Files\nodejs\node.exe")
    if fallback.is_file():
        return str(fallback)
    return "node"


def is_alive(pid: int, expected_image: str = "node.exe") -> bool:
    if pid <= 0:
        return False
    if os.name == "nt":
        try:
            r = subprocess.run(
                ["tasklist", "/FI", f"PID eq {pid}", "/FO", "CSV", "/NH"],
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                timeout=10,
                creationflags=CREATE_NO_WINDOW,
            )
        except Exception:
            return False
        for row in csv.reader(io.StringIO(r.stdout or "")):
            if len(row) >= 2 and row[1].strip() == str(pid):
                img = row[0].strip().lower()
                if expected_image:
                    return img == expected_image.lower()
                return True
        return False
    try:
        os.kill(pid, 0)
        return True
    except OSError:
        return False


def http_healthy(port: int) -> bool:
    try:
        req = urllib.request.Request(f"http://127.0.0.1:{port}/")
        with _NO_PROXY_OPENER.open(req, timeout=4) as resp:
            return resp.status in ALIVE_HTTP_CODES
    except urllib.error.HTTPError as exc:
        return exc.code in ALIVE_HTTP_CODES
    except Exception:
        return False


def _listening_pids_on_port(port: int) -> list[int]:
    if os.name != "nt":
        return []
    try:
        r = subprocess.run(
            ["netstat", "-ano", "-p", "TCP"],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=10,
            creationflags=CREATE_NO_WINDOW,
        )
    except Exception:
        return []
    pids: list[int] = []
    port_str = str(port)
    for line in (r.stdout or "").splitlines():
        parts = line.split()
        if len(parts) >= 5 and parts[0].upper() == "TCP" and parts[3].upper() == "LISTENING":
            local_ep = parts[1]
            if local_ep.rsplit(":", 1)[-1] == port_str:
                try:
                    pid = int(parts[4])
                    if pid > 0 and pid not in pids:
                        pids.append(pid)
                except ValueError:
                    continue
    return pids


def _get_process_info_win(pid: int) -> tuple[str, str]:
    if os.name != "nt" or pid <= 0:
        return "", ""
    ps_cmd = (
        f"$p = Get-CimInstance Win32_Process -Filter 'ProcessId = {pid}' -ErrorAction SilentlyContinue; "
        "if ($p) { [pscustomobject]@{Name=$p.Name; CommandLine=$p.CommandLine} | ConvertTo-Json -Compress }"
    )
    try:
        r = subprocess.run(
            ["powershell.exe", "-NoProfile", "-NonInteractive", "-Command", ps_cmd],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=10,
            creationflags=CREATE_NO_WINDOW,
        )
        out = (r.stdout or "").strip()
        if not out:
            return "", ""
        data = json.loads(out)
        if isinstance(data, list) and data:
            data = data[0]
        if isinstance(data, dict):
            return str(data.get("Name") or "").lower(), str(data.get("CommandLine") or "")
    except Exception:
        pass
    return "", ""


def _is_kimi_node_process(pid: int) -> bool:
    name, cmdline = _get_process_info_win(pid)
    if name != "node.exe":
        return False
    cmd_low = cmdline.lower()
    app_low = str(APP_DIR).lower()
    return ("@moonshot-ai" in cmd_low) or ("kimi-code" in cmd_low) or (app_low in cmd_low)


def _kill_pid_tree(pid: int) -> None:
    if pid <= 0:
        return
    if os.name == "nt":
        subprocess.run(
            ["taskkill", "/F", "/T", "/PID", str(pid)],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=15,
            creationflags=CREATE_NO_WINDOW,
        )
    else:
        try:
            os.kill(pid, 15)
        except OSError:
            pass


def stop_server(port: int | None = None) -> None:
    if port is None:
        _, port, _, _ = resolve_config()

    if PID_FILE.is_file():
        try:
            pid = int(PID_FILE.read_text("utf-8").strip())
            if is_alive(pid, "node.exe"):
                _kill_pid_tree(pid)
        except Exception:
            pass
        PID_FILE.unlink(missing_ok=True)

    # Clean up any orphan node.exe holding the target port (prevents EADDRINUSE crash loops)
    for orphan_pid in _listening_pids_on_port(port):
        if _is_kimi_node_process(orphan_pid):
            _kill_pid_tree(orphan_pid)

    deadline = time.monotonic() + 3.0
    while time.monotonic() < deadline:
        if not any(_is_kimi_node_process(p) for p in _listening_pids_on_port(port)):
            break
        time.sleep(0.2)


def read_persistent_token_url(env: dict[str, str], public_base: str) -> str:
    kimi_home_raw = (env.get("KIMI_CODE_HOME") or "").strip()
    kimi_home = Path(kimi_home_raw) if kimi_home_raw else (Path.home() / ".kimi-code")
    token_file = kimi_home / "server.token"
    if token_file.is_file():
        try:
            token = token_file.read_text("utf-8", errors="replace").strip()
            if token:
                return f"{public_base.rstrip('/')}/#token={token}"
        except Exception:
            pass
    return ""


def extract_token_url(public_base: str, start_offset: int = 0) -> str:
    if not LOG_FILE.is_file():
        return ""
    try:
        with open(LOG_FILE, "rb") as f:
            if start_offset > 0:
                f.seek(0, os.SEEK_END)
                if f.tell() >= start_offset:
                    f.seek(start_offset)
                else:
                    f.seek(0)
            txt = f.read().decode("utf-8", errors="replace")
    except Exception:
        return ""
    matches = re.findall(r"#token=([A-Za-z0-9_=-]+)", txt)
    if matches:
        return f"{public_base.rstrip('/')}/#token={matches[-1]}"
    return ""


def _rotate_log_if_needed() -> None:
    if LOG_FILE.is_file():
        try:
            if LOG_FILE.stat().st_size > LOG_ROTATE_BYTES:
                backup = LOG_FILE.with_name(LOG_FILE.name + ".1")
                os.replace(LOG_FILE, backup)
        except Exception:
            pass


def _backup_stale_url_file() -> None:
    if URL_FILE.is_file():
        try:
            backup = URL_FILE.with_name(URL_FILE.name + ".bak")
            os.replace(URL_FILE, backup)
        except Exception:
            URL_FILE.unlink(missing_ok=True)


def start_server() -> int:
    env, port, public_base, allowed_host = resolve_config()

    if http_healthy(port) and PID_FILE.is_file():
        try:
            pid = int(PID_FILE.read_text("utf-8").strip())
            if is_alive(pid, "node.exe"):
                if not URL_FILE.is_file():
                    url = read_persistent_token_url(env, public_base) or extract_token_url(public_base)
                    if url:
                        URL_FILE.write_text(url + "\n", encoding="utf-8")
                return pid
        except Exception:
            pass

    stop_server(port)
    _backup_stale_url_file()
    _rotate_log_if_needed()

    cmd = [
        resolve_node(),
        str(MAIN_MJS),
        "web",
        "--port", str(port),
        "--no-open",
        "--allowed-host", allowed_host,
    ]

    f_out = open(LOG_FILE, "a", encoding="utf-8", buffering=1)
    try:
        f_out.write(f"\n=== [{time.strftime('%Y-%m-%d %H:%M:%S')}] starting kimi web (127.0.0.1:{port}) ===\n")
        f_out.flush()
        log_start_offset = f_out.tell()
        kwargs = {
            "cwd": str(APP_DIR),
            "env": env,
            "stdin": subprocess.DEVNULL,
            "stdout": f_out,
            "stderr": subprocess.STDOUT,
        }
        if os.name == "nt":
            kwargs["creationflags"] = CREATE_NO_WINDOW | CREATE_NEW_PROCESS_GROUP
        else:
            kwargs["start_new_session"] = True
        proc = subprocess.Popen(cmd, **kwargs)
    finally:
        f_out.close()

    PID_FILE.write_text(str(proc.pid), encoding="utf-8")

    deadline = time.monotonic() + STARTUP_WAIT_SECONDS
    while time.monotonic() < deadline:
        time.sleep(STARTUP_POLL_INTERVAL)
        healthy = http_healthy(port)
        log_url = extract_token_url(public_base, start_offset=log_start_offset)
        url = read_persistent_token_url(env, public_base) or log_url
        if url and (healthy or log_url):
            URL_FILE.write_text(url + "\n", encoding="utf-8")
        if healthy and url:
            break
        if proc.poll() is not None:
            break

    return proc.pid


def main() -> int:
    p = argparse.ArgumentParser()
    p.add_argument("--start", action="store_true")
    p.add_argument("--stop", action="store_true")
    p.add_argument("--restart", action="store_true")
    p.add_argument("--status", action="store_true")
    p.add_argument("--print-port", action="store_true")
    args = p.parse_args()

    _, port, public_base, _ = resolve_config()

    if args.print_port:
        print(port)
        return 0
    if args.stop:
        stop_server(port)
        print("kimi web stopped")
        return 0
    if args.restart:
        stop_server(port)
        args.start = True
    if args.start:
        pid = start_server()
        healthy = http_healthy(port)
        print(f"started pid={pid} healthy={healthy} url_saved={URL_FILE.is_file()}")
        return 0 if healthy else 1
    if args.status:
        pid = PID_FILE.read_text("utf-8").strip() if PID_FILE.is_file() else ""
        alive = is_alive(int(pid), "node.exe") if pid.isdigit() else False
        print(f"pid={pid} alive={alive} healthy={http_healthy(port)} port={port} public={public_base}")
        return 0

    pid = start_server()
    healthy = http_healthy(port)
    print(f"pid={pid} healthy={healthy}")
    return 0 if healthy else 1


if __name__ == "__main__":
    sys.exit(main())
