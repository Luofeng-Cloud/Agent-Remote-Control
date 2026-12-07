# -*- coding: utf-8 -*-
"""MiMo Code 远程网站看门狗：每 30 秒探活 /api/health，服务异常退出后自动重启并守护 Tailscale 映射。"""
import ctypes
import os
import shutil
import subprocess
import sys
import time
import urllib.request
from pathlib import Path

HERE = Path(__file__).resolve().parent
CREATE_NO_WINDOW = 0x08000000
MUTEX_NAME = "Local\\MiMo_Web_Watchdog"
MASTER_MUTEX_NAME = "Local\\AIWebSuite_MasterWatchdog"
TS_PATH = "/mimo"
DEFAULT_PORT = 9221
BACKOFF_STEPS = (10, 30, 60, 180, 300)

_PROXY_FREE_OPENER = urllib.request.build_opener(urllib.request.ProxyHandler({}))
_MUTEX_HANDLE = None


def _load_env_before_port() -> None:
    env_file = HERE / ".env"
    if not env_file.is_file():
        return
    try:
        raw = env_file.read_bytes()
        try:
            content = raw.decode("utf-8-sig")
        except UnicodeDecodeError:
            try:
                content = raw.decode("utf-8")
            except UnicodeDecodeError:
                content = raw.decode("gbk", errors="replace")
        for line in content.splitlines():
            line = line.strip()
            if not line or line.startswith("#") or "=" not in line:
                continue
            k, v = line.split("=", 1)
            k = k.strip()
            v = v.strip().strip("'\"")
            if k and k not in os.environ:
                os.environ[k] = v
    except Exception:
        pass


_load_env_before_port()
PORT = int(os.environ.get("PORT", str(DEFAULT_PORT)) or str(DEFAULT_PORT))

PYE = sys.executable
if PYE.lower().endswith("python.exe"):
    pyw_cand = Path(PYE).with_name("pythonw.exe")
    PYW = str(pyw_cand) if pyw_cand.exists() else PYE
else:
    PYW = PYE

SERVER = HERE / "server.py"
LOG = HERE / "watchdog.log"
PID_FILE = HERE / "watchdog.pid"
HEALTH = f"http://127.0.0.1:{PORT}/api/health"


def log(msg: str) -> None:
    try:
        if LOG.exists() and LOG.stat().st_size > 512 * 1024:
            LOG.replace(LOG.with_suffix(".log.1"))
        with open(LOG, "a", encoding="utf-8") as f:
            f.write(time.strftime("[%Y-%m-%d %H:%M:%S] ") + msg + "\n")
    except OSError:
        pass


def _master_watchdog_running() -> bool:
    if os.name != "nt":
        return False
    try:
        k32 = ctypes.windll.kernel32
        # SYNCHRONIZE = 0x00100000
        h = k32.OpenMutexW(0x00100000, False, MASTER_MUTEX_NAME)
        if h:
            k32.CloseHandle(h)
            return True
    except Exception:
        pass
    return False


def _acquire_single_instance_mutex() -> bool:
    global _MUTEX_HANDLE
    if os.name != "nt":
        return True
    try:
        k32 = ctypes.windll.kernel32
        h = k32.CreateMutexW(None, False, MUTEX_NAME)
        err = k32.GetLastError()
        if err == 183:  # ERROR_ALREADY_EXISTS
            if h:
                k32.CloseHandle(h)
            return False
        _MUTEX_HANDLE = h
        return True
    except Exception:
        return True


def healthy() -> bool:
    try:
        with _PROXY_FREE_OPENER.open(HEALTH, timeout=5) as r:
            return r.status == 200
    except Exception:
        return False


def _find_pid_by_port(port: int):
    try:
        res = subprocess.run(["netstat", "-ano"], capture_output=True, text=True,
                             timeout=5, creationflags=CREATE_NO_WINDOW)
        needle = f":{port} "
        for line in res.stdout.splitlines():
            if needle in line and "LISTENING" in line:
                return int(line.strip().split()[-1])
    except Exception:
        pass
    return None


def _is_verified_server_pid(pid: int) -> bool:
    try:
        chk = subprocess.run(["tasklist", "/FI", f"PID eq {pid}", "/FO", "CSV", "/NH"],
                             capture_output=True, text=True, timeout=5, creationflags=CREATE_NO_WINDOW)
        if "python" not in (chk.stdout or "").lower():
            return False
        ps = subprocess.run(
            ["powershell", "-NoProfile", "-Command",
             f"(Get-CimInstance Win32_Process -Filter 'ProcessId={pid}').CommandLine"],
            capture_output=True, text=True, timeout=5, creationflags=CREATE_NO_WINDOW,
        )
        cmdline = (ps.stdout or "").strip().lower()
        if cmdline and "server.py" not in cmdline:
            return False
        return True
    except Exception:
        return False


def _stop_stale_server() -> None:
    try:
        subprocess.run(
            [PYE, str(SERVER), "--stop"],
            cwd=str(HERE), timeout=20,
            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
            creationflags=CREATE_NO_WINDOW,
        )
    except Exception as exc:
        log(f"stop 异常（忽略继续）：{exc}")
    port_pid = _find_pid_by_port(PORT)
    if port_pid and _is_verified_server_pid(port_pid):
        try:
            subprocess.run(["taskkill", "/F", "/T", "/PID", str(port_pid)],
                           capture_output=True, timeout=10, creationflags=CREATE_NO_WINDOW)
            log(f"已强杀残留服务进程树 PID {port_pid}")
        except Exception:
            pass


def _find_tailscale() -> str | None:
    w = shutil.which("tailscale")
    if w:
        return w
    for base in (os.environ.get("ProgramFiles", ""), os.environ.get("ProgramFiles(x86)", "")):
        if base:
            cand = Path(base) / "Tailscale" / "tailscale.exe"
            if cand.is_file():
                return str(cand)
    return None


def _ensure_tailscale_serve() -> None:
    ts = _find_tailscale()
    if not ts:
        return
    try:
        st = subprocess.run([ts, "serve", "status"], capture_output=True, text=True,
                            timeout=10, creationflags=CREATE_NO_WINDOW)
        out = (st.stdout or "") + "\n" + (st.stderr or "")
        target = f"127.0.0.1:{PORT}"
        if TS_PATH in out and target in out:
            return
        res = subprocess.run([ts, "serve", "--bg", "--set-path", TS_PATH, f"http://{target}"],
                             capture_output=True, text=True, timeout=15, creationflags=CREATE_NO_WINDOW)
        if res.returncode == 0:
            log(f"Tailscale Serve 自愈成功: {TS_PATH} -> {target}")
        else:
            log(f"Tailscale Serve 自愈失败 (rc={res.returncode}): {(res.stderr or res.stdout).strip()[:200]}")
    except Exception as exc:
        log(f"Tailscale 检查异常：{exc}")


def main() -> None:
    if _master_watchdog_running():
        log("检测到统一主看门狗 AIWebSuite_MasterWatchdog 运行中，本看门狗优雅退出")
        return
    if not _acquire_single_instance_mutex():
        return

    try:
        PID_FILE.write_text(str(os.getpid()), encoding="utf-8")
    except OSError:
        pass
    log(f"watchdog start port={PORT}")
    time.sleep(10)

    fail_count = 0
    cycle = 0
    while True:
        if _master_watchdog_running():
            log("检测到统一主看门狗接管，本看门狗优雅退出")
            return
        sleep_sec = 30
        try:
            if not healthy():
                time.sleep(2)
                if not healthy():
                    log(f"服务无响应，开始重启（连续失败次数={fail_count}）")
                    _stop_stale_server()
                    time.sleep(1)
                    subprocess.Popen(
                        [PYW, str(SERVER)],
                        cwd=str(HERE), close_fds=True,
                        creationflags=CREATE_NO_WINDOW,
                    )
                    for _ in range(15):
                        time.sleep(2)
                        if healthy():
                            log("重启成功")
                            fail_count = 0
                            _ensure_tailscale_serve()
                            break
                    else:
                        backoff = BACKOFF_STEPS[min(fail_count, len(BACKOFF_STEPS) - 1)]
                        fail_count += 1
                        sleep_sec = backoff
                        log(f"重启后 30 秒内仍未恢复，退避 {backoff}s 后重试")
                else:
                    fail_count = 0
            else:
                fail_count = 0
                if cycle % 10 == 0:
                    _ensure_tailscale_serve()
        except Exception as exc:
            log(f"循环异常：{exc}")
        cycle += 1
        time.sleep(sleep_sec)


if __name__ == "__main__":
    main()
