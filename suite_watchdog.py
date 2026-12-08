"""Single-instance unified watchdog for all 6 AI remote web services."""

from __future__ import annotations

import atexit
import ctypes
import logging
import os
import signal
import sys
import time
from logging.handlers import RotatingFileHandler
from pathlib import Path

SUITE_DIR = Path(__file__).resolve().parent
sys.path.insert(0, str(SUITE_DIR))

import suite_ctl  # noqa: E402

PID_FILE = SUITE_DIR / "suite_watchdog.pid"
LOG_FILE = SUITE_DIR / "suite_watchdog.log"
PROBE_INTERVAL = 30
FAIL_THRESHOLD = 2
TAILSCALE_CHECK_EVERY = 4  # every ~120s
BACKOFF_STEPS = (10, 30, 60, 180, 300)

_RUNNING = True
_MUTEX_HANDLE = None


def setup_logger() -> logging.Logger:
    logger = logging.getLogger("ai_web_suite_watchdog")
    logger.setLevel(logging.INFO)
    logger.handlers.clear()
    handler = RotatingFileHandler(
        LOG_FILE,
        maxBytes=1024 * 1024,
        backupCount=2,
        encoding="utf-8",
    )
    handler.setFormatter(logging.Formatter("[%(asctime)s] %(levelname)s %(message)s", "%Y-%m-%d %H:%M:%S"))
    logger.addHandler(handler)
    return logger


def acquire_mutex() -> bool:
    global _MUTEX_HANDLE
    kernel32 = ctypes.windll.kernel32
    handle = kernel32.CreateMutexW(None, True, suite_ctl.MASTER_MUTEX_NAME)
    if not handle:
        return False
    err = kernel32.GetLastError()
    if err == 183:  # ERROR_ALREADY_EXISTS
        kernel32.CloseHandle(handle)
        return False
    _MUTEX_HANDLE = handle
    return True


def cleanup() -> None:
    try:
        if PID_FILE.is_file() and PID_FILE.read_text(encoding="utf-8").strip() == str(os.getpid()):
            PID_FILE.unlink()
    except OSError:
        pass
    if _MUTEX_HANDLE:
        try:
            ctypes.windll.kernel32.ReleaseMutex(_MUTEX_HANDLE)
            ctypes.windll.kernel32.CloseHandle(_MUTEX_HANDLE)
        except Exception:
            pass


def _handle_sig(_signum, _frame) -> None:
    global _RUNNING
    _RUNNING = False


def main() -> int:
    if not acquire_mutex():
        return 0

    atexit.register(cleanup)
    signal.signal(signal.SIGTERM, _handle_sig)
    signal.signal(signal.SIGINT, _handle_sig)

    logger = setup_logger()
    PID_FILE.write_text(str(os.getpid()), encoding="utf-8")
    killed_dups = suite_ctl.stop_per_project_watchdogs()
    logger.info("Master watchdog started pid=%d (stopped redundant per-service watchdogs=%d)", os.getpid(), killed_dups)

    # Initial grace period so freshly launched Node/Python servers can bind cleanly
    for _ in range(10):
        if not _RUNNING:
            return 0
        time.sleep(1)

    fail_counts = {k: 0 for k in suite_ctl.SERVICES}
    restart_streaks = {k: 0 for k in suite_ctl.SERVICES}
    next_retry_at = {k: 0.0 for k in suite_ctl.SERVICES}
    tick = 0

    while _RUNNING:
        now = time.time()
        for key in suite_ctl.SERVICES:
            if not _RUNNING:
                break
            suppressed, _reason = suite_ctl.is_service_watchdog_suppressed(key, now)
            if suppressed:
                fail_counts[key] = 0
                restart_streaks[key] = 0
                next_retry_at[key] = 0.0
                continue
            ok, code, _ = suite_ctl.probe_service(key, timeout=3.0)
            if ok:
                if fail_counts[key] > 0 or restart_streaks[key] > 0:
                    logger.info("Service %s recovered healthy (HTTP %s)", key, code)
                fail_counts[key] = 0
                restart_streaks[key] = 0
                next_retry_at[key] = 0.0
                continue

            fail_counts[key] += 1
            logger.warning("Service %s probe failed (%d/%d, code=%s)", key, fail_counts[key], FAIL_THRESHOLD, code)
            if fail_counts[key] < FAIL_THRESHOLD:
                continue
            if now < next_retry_at[key]:
                continue

            idx = min(restart_streaks[key], len(BACKOFF_STEPS) - 1)
            backoff = BACKOFF_STEPS[idx]
            logger.warning("Restarting unhealthy service %s (attempt=%d, next_backoff=%ds)", key, restart_streaks[key] + 1, backoff)
            try:
                suite_ctl.stop_service(key)
                ok_start, msg = suite_ctl.start_service(key, repair_ts=True, skip_stop=True)
                logger.info("Restart result for %s: ok=%s msg=%s", key, ok_start, msg)
                if ok_start:
                    fail_counts[key] = 0
                    restart_streaks[key] = 0
                    next_retry_at[key] = 0.0
                else:
                    restart_streaks[key] += 1
                    next_retry_at[key] = time.time() + backoff
            except Exception as exc:
                logger.exception("Exception restarting %s: %s", key, exc)
                restart_streaks[key] += 1
                next_retry_at[key] = time.time() + backoff

        tick += 1
        if tick % TAILSCALE_CHECK_EVERY == 0 and _RUNNING:
            try:
                host = suite_ctl.get_tailscale_host()
                serve_text = suite_ctl.read_tailscale_serve_status()
                missing = [k for k in suite_ctl.SERVICES if not suite_ctl.check_tailscale_route(k, serve_text, host)]
                if missing:
                    logger.warning("Tailscale serve missing routes for %s; repairing...", missing)
                    res = suite_ctl.repair_tailscale(missing)
                    logger.info("Tailscale repair results: %s", res)
            except Exception as exc:
                logger.exception("Tailscale route check failed: %s", exc)

        for _ in range(PROBE_INTERVAL):
            if not _RUNNING:
                break
            time.sleep(1)

    logger.info("Master watchdog exiting cleanly")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
