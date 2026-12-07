#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Claude Code Web 远程服务 30 秒探活看门狗。"""
import argparse
import ctypes
import json
import os
import shutil
import subprocess
import sys
import time
import urllib.request
from pathlib import Path

APP_DIR = Path(__file__).resolve().parent
SERVER = APP_DIR / "server.py"
SERVER_PID = APP_DIR / "server.pid"
WD_PID = APP_DIR / "watchdog.pid"
WD_LOG = APP_DIR / "watchdog.log"
ENV_FILE = APP_DIR / ".env"

MUTEX_NAME = "Local\\Claude_Web_Watchdog"
MASTER_MUTEX_NAME = "Local\\AIWebSuite_MasterWatchdog"
SERVE_PATH = "/claude"
INTERVAL = 30
MAX_LOG_BYTES = 512 * 1024
CREATION_FLAGS = subprocess.CREATE_NO_WINDOW if os.name == "nt" else 0


def _load_env_port(default_port: int = 9223) -> int:
    if ENV_FILE.is_file():
        try:
            raw = ENV_FILE.read_bytes()
            text = None
            for enc in ("utf-8-sig", "utf-8"):
                try:
                    text = raw.decode(enc)
                    break
                except UnicodeDecodeError:
                    pass
            if text is None:
                text = raw.decode("gbk", errors="replace")
            for line in text.splitlines():
                s = line.strip()
                if not s or s.startswith("#") or "=" not in s:
                    continue
                k, v = s.split("=", 1)
                k = k.strip()
                v = v.strip().strip("'\"")
                if k == "PORT" and v:
                    return int(v)
        except Exception:
            pass
    try:
        return int(os.environ.get("PORT", str(default_port)) or str(default_port))
    except Exception:
        return default_port


PORT = _load_env_port(9223)
_NO_PROXY_OPENER = urllib.request.build_opener(urllib.request.ProxyHandler({}))
_MUTEX_HANDLE = None


def log(msg: str):
    try:
        if WD_LOG.is_file() and WD_LOG.stat().st_size >= MAX_LOG_BYTES:
            rot = WD_LOG.with_name(WD_LOG.name + ".1")
            try:
                if rot.is_file():
                    rot.unlink()
                WD_LOG.replace(rot)
            except Exception:
                pass
        with open(WD_LOG, "a", encoding="utf-8") as f:
            f.write(f"[{time.strftime('%Y-%m-%d %H:%M:%S')}] {msg}\n")
    except Exception:
        pass


def _master_watchdog_active() -> bool:
    if os.name != "nt":
        return False
    try:
        k32 = ctypes.windll.kernel32
        SYNCHRONIZE = 0x00100000
        h = k32.OpenMutexW(SYNCHRONIZE, False, MASTER_MUTEX_NAME)
        if h:
            k32.CloseHandle(h)
            return True
    except Exception:
        pass
    return False


def _acquire_mutex() -> bool:
    global _MUTEX_HANDLE
    if os.name != "nt":
        return True
    try:
        k32 = ctypes.windll.kernel32
        ERROR_ALREADY_EXISTS = 183
        h = k32.CreateMutexW(None, False, MUTEX_NAME)
        if not h:
            return False
        if k32.GetLastError() == ERROR_ALREADY_EXISTS:
            k32.CloseHandle(h)
            return False
        _MUTEX_HANDLE = h
        return True
    except Exception:
        return True


def _release_mutex() -> None:
    global _MUTEX_HANDLE
    if os.name == "nt" and _MUTEX_HANDLE:
        try:
            ctypes.windll.kernel32.CloseHandle(_MUTEX_HANDLE)
        except Exception:
            pass
        _MUTEX_HANDLE = None


def _get_proc_image_and_cmd(pid: int) -> tuple[str, str]:
    if pid <= 0 or os.name != "nt":
        return "", ""
    try:
        ps_cmd = (
            f"$p = Get-CimInstance Win32_Process -Filter 'ProcessId={pid}' -ErrorAction SilentlyContinue; "
            "if ($p) { Write-Output ($p.Name + \"`n\" + $p.CommandLine) }"
        )
        r = subprocess.run(
            ["powershell", "-NoProfile", "-Command", ps_cmd],
            capture_output=True, text=True, timeout=5,
            creationflags=CREATION_FLAGS,
        )
        lines = [x.strip() for x in (r.stdout or "").splitlines() if x.strip()]
        img = lines[0].lower() if len(lines) >= 1 else ""
        cmd = lines[1].lower() if len(lines) >= 2 else ""
        return img, cmd
    except Exception:
        return "", ""


def pid_alive(pid: int) -> bool:
    if pid <= 0:
        return False
    if os.name == "nt":
        r = subprocess.run(
            ["tasklist", "/FI", f"PID eq {pid}", "/NH"],
            capture_output=True, text=True,
            creationflags=CREATION_FLAGS,
        )
        return str(pid) in r.stdout
    try:
        os.kill(pid, 0)
        return True
    except OSError:
        return False


def _kill_verified_pid(pid: int, expected_script: str) -> None:
    if pid <= 0 or pid == os.getpid():
        return
    if os.name == "nt":
        img, cmd = _get_proc_image_and_cmd(pid)
        if img and "python" not in img:
            log(f"skip kill pid={pid}: unexpected image {img}")
            return
        if cmd and expected_script.lower() not in cmd:
            log(f"skip kill pid={pid}: cmdline mismatch")
            return
        subprocess.run(
            ["taskkill", "/F", "/T", "/PID", str(pid)],
            capture_output=True, creationflags=CREATION_FLAGS, timeout=10,
        )
    else:
        try:
            os.kill(pid, 15)
        except OSError:
            pass


def stop_watchdog():
    if WD_PID.is_file():
        try:
            pid = int(WD_PID.read_text("utf-8").strip())
            if pid_alive(pid) and pid != os.getpid():
                _kill_verified_pid(pid, "watchdog.py")
        except Exception:
            pass
        WD_PID.unlink(missing_ok=True)


def check_health() -> bool:
    try:
        req = urllib.request.Request(f"http://127.0.0.1:{PORT}/api/health")
        with _NO_PROXY_OPENER.open(req, timeout=5) as r:
            data = json.loads(r.read().decode("utf-8"))
            return bool(data.get("ok"))
    except Exception:
        return False


def check_and_heal_tailscale() -> None:
    ts = shutil.which("tailscale")
    if not ts:
        return
    target = f"http://127.0.0.1:{PORT}"
    try:
        r = subprocess.run(
            [ts, "serve", "status", "--json"],
            capture_output=True, text=True, timeout=8,
            creationflags=CREATION_FLAGS,
        )
        if r.returncode == 0:
            raw = (r.stdout or "").strip()
            if SERVE_PATH in raw and f"127.0.0.1:{PORT}" in raw:
                return
        h = subprocess.run(
            [ts, "serve", "--bg", "--set-path", SERVE_PATH, target],
            capture_output=True, text=True, timeout=15,
            creationflags=CREATION_FLAGS,
        )
        if h.returncode == 0:
            log(f"healed tailscale serve {SERVE_PATH} -> {target}")
        else:
            log(f"tailscale serve heal failed rc={h.returncode}: {(h.stderr or h.stdout).strip()[:200]}")
    except Exception as exc:
        log(f"tailscale check err: {exc}")


def restart_server() -> None:
    if SERVER_PID.is_file():
        try:
            spid = int(SERVER_PID.read_text("utf-8").strip())
            if pid_alive(spid):
                _kill_verified_pid(spid, "server.py")
        except Exception:
            pass
    subprocess.run(
        [sys.executable, str(SERVER), "--stop"],
        cwd=str(APP_DIR), capture_output=True, creationflags=CREATION_FLAGS, timeout=15,
    )
    kw = {
        "cwd": str(APP_DIR),
        "stdin": subprocess.DEVNULL,
        "stdout": subprocess.DEVNULL,
        "stderr": subprocess.DEVNULL,
    }
    if os.name == "nt":
        kw["creationflags"] = subprocess.DETACHED_PROCESS | subprocess.CREATE_NEW_PROCESS_GROUP | subprocess.CREATE_NO_WINDOW
    subprocess.Popen([sys.executable, str(SERVER)], **kw)
    log(f"restarted server.py on port={PORT}")


def main():
    p = argparse.ArgumentParser()
    p.add_argument("--stop", action="store_true")
    args = p.parse_args()
    if args.stop:
        stop_watchdog()
        return

    if _master_watchdog_active():
        log("AIWebSuite_MasterWatchdog detected; deferring gracefully")
        return

    if not _acquire_mutex():
        return

    if WD_PID.is_file():
        try:
            old = int(WD_PID.read_text("utf-8").strip())
            if old != os.getpid() and pid_alive(old):
                _release_mutex()
                return
        except Exception:
            pass

    WD_PID.write_text(str(os.getpid()), encoding="utf-8")
    log(f"claude watchdog started pid={os.getpid()} port={PORT}")
    time.sleep(10)

    fails = 0
    backoff = 5
    cycles = 0
    try:
        while True:
            if _master_watchdog_active():
                log("AIWebSuite_MasterWatchdog became active; exiting gracefully")
                break
            if check_health():
                fails = 0
                backoff = 5
            else:
                fails += 1
                log(f"health probe failed ({fails}/2)")
                if fails >= 2:
                    fails = 0
                    restart_server()
                    time.sleep(backoff)
                    backoff = min(backoff * 2, 120)
                    cycles += 1
                    continue
            cycles += 1
            if cycles % 10 == 1:
                check_and_heal_tailscale()
            time.sleep(INTERVAL)
    finally:
        try:
            if WD_PID.is_file() and WD_PID.read_text("utf-8").strip() == str(os.getpid()):
                WD_PID.unlink(missing_ok=True)
        except Exception:
            pass
        _release_mutex()


if __name__ == "__main__":
    main()
