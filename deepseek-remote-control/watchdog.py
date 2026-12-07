#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""DeepSeek Harness (dsh web) 30 秒探活与路由自愈看门狗。"""
import argparse
import csv
import ctypes
from ctypes import wintypes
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
RUNNER = APP_DIR / "runner.py"
ENV_FILE = APP_DIR / ".env"
WD_PID_FILE = APP_DIR / "watchdog.pid"
WD_LOG = APP_DIR / "watchdog.log"

CHECK_INTERVAL = 30
STARTUP_GRACE_SECONDS = 10
FAIL_THRESHOLD = 2
BACKOFF_STEPS = (10, 30, 60, 180, 300)
TAILSCALE_CHECK_INTERVAL = 120
LOG_ROTATE_BYTES = 512 * 1024

MASTER_MUTEX_NAME = "Local\\AIWebSuite_MasterWatchdog"
SERVICE_MUTEX_NAME = "Local\\DSH_Official_Watchdog"
SYNCHRONIZE = 0x00100000
ERROR_ALREADY_EXISTS = 183

ALIVE_HTTP_CODES = (200, 301, 302, 303, 401, 403)
CREATE_NO_WINDOW = getattr(subprocess, "CREATE_NO_WINDOW", 0x08000000)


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


def resolve_port(env: dict[str, str] | None = None) -> int:
    if env is None:
        env = load_env()
    port_raw = (env.get("DSH_WEB_PORT") or "").strip()
    try:
        return int(port_raw) if port_raw else 3080
    except ValueError:
        return 3080


def _rotate_log_if_needed() -> None:
    if WD_LOG.is_file():
        try:
            if WD_LOG.stat().st_size > LOG_ROTATE_BYTES:
                backup = WD_LOG.with_name(WD_LOG.name + ".1")
                os.replace(WD_LOG, backup)
        except Exception:
            pass


def _redact(text: str) -> str:
    return re.sub(r"([?#&]token=)[^\s'\"<>]+", r"\1[REDACTED]", text)


def log(msg: str) -> None:
    _rotate_log_if_needed()
    line = f"[{time.strftime('%Y-%m-%d %H:%M:%S')}] {_redact(msg)}"
    with open(WD_LOG, "a", encoding="utf-8") as f:
        f.write(line + "\n")


def pid_alive(pid: int) -> bool:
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
                return img.startswith("python") and img.endswith(".exe")
        return False
    try:
        os.kill(pid, 0)
        return True
    except OSError:
        return False


def _kill_pid_tree(pid: int) -> None:
    if pid <= 0 or pid == os.getpid():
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


def _find_matching_watchdog_pids() -> list[int]:
    if os.name != "nt":
        return []
    ps_cmd = (
        "Get-CimInstance Win32_Process -Filter \"Name LIKE 'python%'\" -ErrorAction SilentlyContinue | "
        "Select-Object ProcessId,CommandLine | ConvertTo-Json -Compress"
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
            return []
        data = json.loads(out)
        if isinstance(data, dict):
            data = [data]
        app_low = str(APP_DIR).lower()
        cur = os.getpid()
        pids: list[int] = []
        for item in data:
            if not isinstance(item, dict):
                continue
            pid = int(item.get("ProcessId") or 0)
            cmdline = str(item.get("CommandLine") or "").lower()
            if pid > 0 and pid != cur and "watchdog.py" in cmdline and app_low in cmdline:
                pids.append(pid)
        return pids
    except Exception:
        return []


def stop_watchdog() -> None:
    if WD_PID_FILE.is_file():
        try:
            pid = int(WD_PID_FILE.read_text("utf-8").strip())
            if pid != os.getpid() and pid_alive(pid):
                _kill_pid_tree(pid)
        except Exception:
            pass
        WD_PID_FILE.unlink(missing_ok=True)

    for pid in _find_matching_watchdog_pids():
        _kill_pid_tree(pid)


def check_health(port: int) -> bool:
    try:
        req = urllib.request.Request(f"http://127.0.0.1:{port}/")
        with _NO_PROXY_OPENER.open(req, timeout=5) as resp:
            return resp.status in ALIVE_HTTP_CODES
    except urllib.error.HTTPError as exc:
        return exc.code in ALIVE_HTTP_CODES
    except Exception:
        return False


def _resolve_tailscale() -> str:
    found = shutil.which("tailscale")
    if found:
        return found
    fallback = Path(r"C:\Program Files\Tailscale\tailscale.exe")
    if fallback.is_file():
        return str(fallback)
    return ""


def check_and_repair_tailscale_serve(port: int) -> None:
    ts_bin = _resolve_tailscale()
    if not ts_bin:
        return
    try:
        r = subprocess.run(
            [ts_bin, "serve", "status"],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=15,
            creationflags=CREATE_NO_WINDOW,
        )
    except Exception as exc:
        log(f"tailscale serve status error: {exc}")
        return

    if r.returncode != 0:
        err = (r.stderr or r.stdout or "").strip().splitlines()
        log(f"tailscale serve status rc={r.returncode}: {err[0] if err else 'unknown'}")
        return

    out = r.stdout or ""
    target = f"127.0.0.1:{port}"
    if "/dsh" in out and target in out:
        return

    log(f"tailscale serve route missing (/dsh -> {target}); re-applying")
    try:
        apply_r = subprocess.run(
            [ts_bin, "serve", "--bg", "--set-path", "/dsh", f"http://{target}"],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=20,
            creationflags=CREATE_NO_WINDOW,
        )
        if apply_r.returncode != 0:
            err = (apply_r.stderr or apply_r.stdout or "").strip().splitlines()
            log(f"tailscale serve --bg failed rc={apply_r.returncode}: {err[0] if err else 'unknown'}")
        else:
            log(f"tailscale serve route restored (/dsh -> {target})")
    except Exception as exc:
        log(f"tailscale serve --bg error: {exc}")


def _acquire_single_instance_mutex():
    if os.name != "nt":
        return None, True
    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel32.OpenMutexW.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.LPCWSTR]
    kernel32.OpenMutexW.restype = wintypes.HANDLE
    kernel32.CreateMutexW.argtypes = [wintypes.LPVOID, wintypes.BOOL, wintypes.LPCWSTR]
    kernel32.CreateMutexW.restype = wintypes.HANDLE
    kernel32.CloseHandle.argtypes = [wintypes.HANDLE]
    kernel32.CloseHandle.restype = wintypes.BOOL

    master = kernel32.OpenMutexW(SYNCHRONIZE, False, MASTER_MUTEX_NAME)
    if master:
        kernel32.CloseHandle(master)
        log("AIWebSuite_MasterWatchdog is active; exiting gracefully")
        return None, False

    handle = kernel32.CreateMutexW(None, False, SERVICE_MUTEX_NAME)
    last_err = ctypes.get_last_error()
    if not handle:
        log(f"CreateMutexW failed err={last_err}")
        return None, False
    if last_err == ERROR_ALREADY_EXISTS:
        kernel32.CloseHandle(handle)
        log(f"mutex {SERVICE_MUTEX_NAME} already held; exiting")
        return None, False
    return (kernel32, handle), True


def main() -> int:
    p = argparse.ArgumentParser()
    p.add_argument("--stop", action="store_true")
    args = p.parse_args()
    if args.stop:
        stop_watchdog()
        print("dsh watchdog stopped")
        return 0

    env = load_env()
    port = resolve_port(env)

    mutex_info, acquired = _acquire_single_instance_mutex()
    if not acquired:
        return 0

    if WD_PID_FILE.is_file():
        try:
            old = int(WD_PID_FILE.read_text("utf-8").strip())
            if old != os.getpid() and pid_alive(old):
                if mutex_info:
                    mutex_info[0].CloseHandle(mutex_info[1])
                return 0
        except Exception:
            pass

    WD_PID_FILE.write_text(str(os.getpid()), encoding="utf-8")
    log(f"dsh watchdog started pid={os.getpid()} port={port}")

    fails = 0
    consecutive_restarts = 0
    last_ts_check = time.monotonic()

    try:
        time.sleep(STARTUP_GRACE_SECONDS)
        while True:
            now = time.monotonic()
            if now - last_ts_check >= TAILSCALE_CHECK_INTERVAL:
                last_ts_check = now
                check_and_repair_tailscale_serve(port)

            if check_health(port):
                fails = 0
                consecutive_restarts = 0
            else:
                fails += 1
                log(f"health probe failed ({fails}/{FAIL_THRESHOLD})")
                if fails >= FAIL_THRESHOLD:
                    fails = 0
                    log("restarting dsh web via runner.py")
                    try:
                        res = subprocess.run(
                            [sys.executable, str(RUNNER), "--restart"],
                            cwd=str(APP_DIR),
                            capture_output=True,
                            text=True,
                            encoding="utf-8",
                            errors="replace",
                            timeout=45,
                            creationflags=CREATE_NO_WINDOW,
                        )
                        if res.returncode != 0:
                            err_line = (res.stderr or res.stdout or "").strip().splitlines()
                            log(f"runner.py --restart failed rc={res.returncode} detail={err_line[-1] if err_line else ''}")
                    except subprocess.TimeoutExpired:
                        log("runner.py --restart timed out after 45s")
                    except Exception as exc:
                        log(f"runner.py --restart error: {exc}")

                    cooldown = BACKOFF_STEPS[min(consecutive_restarts, len(BACKOFF_STEPS) - 1)]
                    consecutive_restarts += 1
                    log(f"restart backoff cooldown={cooldown}s (consecutive={consecutive_restarts})")
                    time.sleep(cooldown)
                    continue

            time.sleep(CHECK_INTERVAL)
    finally:
        try:
            if WD_PID_FILE.is_file() and WD_PID_FILE.read_text("utf-8").strip() == str(os.getpid()):
                WD_PID_FILE.unlink(missing_ok=True)
        except Exception:
            pass
        if mutex_info:
            try:
                mutex_info[0].CloseHandle(mutex_info[1])
            except Exception:
                pass
    return 0


if __name__ == "__main__":
    sys.exit(main())
