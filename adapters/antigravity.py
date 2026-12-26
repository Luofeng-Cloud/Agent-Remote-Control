"""Antigravity CLI adapter for ARC 2.1 (conversation_summaries.db + transcript.jsonl + agy CLI)."""

from __future__ import annotations

import atexit
import json
import os
import queue
import re
import secrets
import shutil
import sqlite3
import subprocess
import threading
import time
import urllib.parse
from collections import deque
from contextlib import closing
from datetime import datetime
from pathlib import Path
from typing import Any, Callable

from .base import BaseAdapter, is_live_already_persisted, sqlite_sig, stat_sig
from shared.events import EVENT_BUS
from shared.files import register_allowed_files
from shared.paths import build_file_entry, extract_files_from_value, extract_paths_from_text
from shared.proc import (
    atomic_write_json,
    close_proc_pipes,
    drain_stream_bounded,
    kill_proc_tree,
    parse_env_file,
    parse_extra_roots,
    popen_extra_kwargs,
    prune_dict_fifo,
    prune_jobs_dict,
    read_json_safe,
    resolve_cli_cmd,
    sqlite_ro_uri,
    validate_model_id,
)

ARC2_ROOT = Path(__file__).resolve().parent.parent
LOCAL_ENV = ARC2_ROOT / ".env"
META_FILE = ARC2_ROOT / "data" / "antigravity_meta.json"
MAX_JOBS = 3

_META_LOCK = threading.Lock()
_JOBS_LOCK = threading.Lock()
_CACHE_LOCK = threading.Lock()
_AUTH_LOCK = threading.Lock()
_AUTH_CACHE: dict[str, Any] = {"t": 0.0, "val": None}
_AUTH_REFRESHING = False
_MODELS_LOCK = threading.Lock()
_MODELS_CACHE: dict[str, Any] = {"t": 0.0, "val": None, "fetched": False}
_MODELS_REFRESHING = False
_MODELS_TTL = 300.0
_JOBS: dict[str, dict[str, Any]] = {}
_SESSION_JOB: dict[str, str] = {}
_SESSION_CACHE: dict[str, tuple[tuple[int, int], list[dict[str, Any]], str]] = {}
_DB_ROW_FP_CACHE: dict[str, tuple[Any, Any]] = {}
_LIVE_BUFFERS: dict[str, dict[str, Any]] = {}
_ACP_WORKERS_LOCK = threading.Lock()
_ACP_WORKERS: dict[str, "_AcpWorker"] = {}
_ACP_IDLE_TTL_DEFAULT = 600.0

FALLBACK_MODELS: list[tuple[str, str, str]] = [
    ("gemini", "gemini-4-neon-high", "Gemini Neon (High)"),
    ("gemini", "gemini-4-neon-medium", "Gemini Neon (Medium)"),
    ("gemini", "gemini-4-carbon-high", "Gemini Carbon (High)"),
    ("gemini", "gemini-4-hydrogen-high", "Gemini Hydrogen (High)"),
    ("gemini", "gemini-4-hydrogen-low", "Gemini Hydrogen (Low)"),
    ("orchestrator", "gemini-pro-orchestrator-neon", "Orchestrator (Neon)"),
    ("claude", "claude-sonnet-5-5-high", "Claude Sonnet 5.5 (High)"),
    ("claude", "claude-opus-5-5-high", "Claude Opus 5.5 (High)"),
]


def _cfg(key: str, default: str = "") -> str:
    val = parse_env_file(LOCAL_ENV).get(key)
    if val:
        return val
    return os.environ.get(key) or default


def _agy_home() -> Path:
    custom = _cfg("ANTIGRAVITY_HOME", "").strip()
    if custom:
        return Path(custom).expanduser().resolve()
    return (Path.home() / ".gemini" / "antigravity").resolve()


def _agy_homes(preferred_dir: str = "") -> list[Path]:
    primary = _agy_home()
    homes: list[Path] = []

    def _add(p: Path) -> None:
        try:
            rp = p.expanduser().resolve()
        except OSError:
            return
        if rp.is_dir() and all(os.path.normcase(str(rp)) != os.path.normcase(str(x)) for x in homes):
            homes.append(rp)

    pref = (preferred_dir or "").strip()
    if pref and "/" not in pref and "\\" not in pref and ".." not in pref:
        _add(primary.parent / pref)
    _add(primary)
    sib = "antigravity" if primary.name == "antigravity-cli" else "antigravity-cli"
    _add(primary.parent / sib)
    return homes or [primary]


def _agy_cmd() -> list[str]:
    env_bin = _cfg("AGY_BIN", "").strip()
    if env_bin and Path(env_bin).is_file():
        return resolve_cli_cmd(env_bin)
    names = ("agy.exe", "agy", "agy.cmd") if os.name == "nt" else ("agy", "agy.exe", "agy.cmd")
    for name in names:
        w = shutil.which(name)
        if w:
            return resolve_cli_cmd(w)
    local_app = os.environ.get("LOCALAPPDATA", "").strip()
    cands = []
    if local_app:
        cands.append(Path(local_app) / "agy" / "bin" / "agy.exe")
    cands.extend([
        Path.home() / ".local" / "bin" / ("agy.exe" if os.name == "nt" else "agy"),
        Path("/opt/homebrew/bin/agy"),
        Path("/usr/local/bin/agy"),
    ])
    for c in cands:
        if c.is_file():
            return resolve_cli_cmd(str(c))
    return ["agy"]


def _default_cwd() -> str:
    cands = [_cfg("DEFAULT_CWD", "")]
    cands.extend(str(p) for p in parse_extra_roots(_cfg("EXTRA_ALLOWED_ROOTS", "")))
    cands.append(str(Path.home()))
    for c in cands:
        if c and os.path.isdir(c):
            return c
    return str(Path.home())


def _parse_ts(val: Any) -> float:
    if isinstance(val, (int, float)):
        return float(val) / 1000.0 if val > 1e12 else float(val)
    if not isinstance(val, str) or not val:
        return 0.0
    s = val.strip().replace("Z", "+00:00")
    s = re.sub(r"\.(\d{6})\d+", r".\1", s)
    try:
        return datetime.fromisoformat(s).timestamp()
    except Exception:
        return 0.0


def _decode_workspace_uris(raw: str) -> str:
    if not raw:
        return ""
    items: list[str] = []
    s = raw.strip()
    if s.startswith("["):
        try:
            arr = json.loads(s)
            if isinstance(arr, list):
                items = [str(x) for x in arr if x]
        except Exception:
            items = [s]
    else:
        items = [x.strip() for x in re.split(r"[\s,;]+", s) if x.strip()]
    for uri in items:
        if uri.startswith("file:///"):
            p = urllib.parse.unquote(uri[7:])
            if os.name == "nt" and re.match(r"^/[A-Za-z]:", p):
                p = p[1:]
            p = p.replace("/", os.sep)
            if os.path.isdir(p):
                return p
            return p
        if os.path.isdir(uri):
            return uri
    return ""


def _clean_user_request(raw: str) -> str:
    if not raw:
        return ""
    s = raw.strip()
    m = re.search(r"<USER_REQUEST>\s*([\s\S]*?)\s*</USER_REQUEST>", s)
    if m:
        s = m.group(1).strip()
    s = re.sub(r"<ADDITIONAL_METADATA>[\s\S]*?</ADDITIONAL_METADATA>", "", s)
    return s.strip()


def _model_supports_effort(model: str) -> bool:
    m = (model or "").strip().lower()
    if not m:
        return False
    if "orchestrator" in m:
        return False
    if re.search(r"-(none|low|medium|high|xhigh|max)$", m):
        return False
    return True


def _log_error(msg: str) -> None:
    line = f"[{time.strftime('%Y-%m-%d %H:%M:%S')}] [antigravity] {msg}\n"
    try:
        with (ARC2_ROOT / "arc2.log").open("a", encoding="utf-8", errors="replace") as f:
            f.write(line)
    except OSError:
        pass


def _acp_idle_ttl() -> float:
    raw = _cfg("ARC2_AGY_ACP_IDLE_TTL", "").strip()
    if raw:
        try:
            v = float(raw)
            if v >= 30.0:
                return v
        except ValueError:
            pass
    return _ACP_IDLE_TTL_DEFAULT


def _rpc_error_text(resp: dict[str, Any]) -> str:
    err = resp.get("error")
    if isinstance(err, dict):
        msg = str(err.get("message") or "").strip()
        data = err.get("data")
        if data and isinstance(data, str) and data not in msg:
            return f"{msg}: {data}" if msg else data
        return msg or json.dumps(err, ensure_ascii=False)
    return str(err or "")


class _AcpWorker:
    """Persistent multiplexed ``agy acp --stdio`` worker with idle auto-reap."""

    def __init__(self, app_data_dir: str) -> None:
        self.app_data_dir = app_data_dir
        self._start_lock = threading.Lock()
        self._state_lock = threading.Lock()
        self._write_lock = threading.Lock()
        self._proc: subprocess.Popen[bytes] | None = None
        self._initialized = False
        self._req_seq = 0
        self._pending: dict[int, queue.Queue[dict[str, Any] | None]] = {}
        self._handlers: dict[str, Callable[[dict[str, Any]], None]] = {}
        self._err_tail: deque[str] = deque(maxlen=40)
        self._active_turns = 0
        self._last_used = time.monotonic()
        self._idle_timer: threading.Timer | None = None

    def _is_alive(self) -> bool:
        p = self._proc
        return p is not None and p.poll() is None and self._initialized

    def is_alive(self) -> bool:
        with self._state_lock:
            return self._is_alive()

    def active_turns(self) -> int:
        with self._state_lock:
            return self._active_turns

    def enter_turn(self) -> None:
        with self._state_lock:
            self._active_turns += 1
            self._last_used = time.monotonic()
            if self._idle_timer is not None:
                self._idle_timer.cancel()
                self._idle_timer = None

    def leave_turn(self) -> None:
        with self._state_lock:
            self._active_turns = max(0, self._active_turns - 1)
            self._last_used = time.monotonic()
            if self._active_turns == 0 and self._proc is not None:
                self._schedule_idle_reap_locked()

    def _schedule_idle_reap_locked(self) -> None:
        if self._idle_timer is not None:
            self._idle_timer.cancel()
        ttl = _acp_idle_ttl()
        t = threading.Timer(ttl, self._reap_if_idle)
        t.daemon = True
        self._idle_timer = t
        t.start()

    def _reap_if_idle(self) -> None:
        ttl = _acp_idle_ttl()
        with self._start_lock:
            with self._state_lock:
                if self._active_turns > 0 or self._proc is None:
                    return
                if (time.monotonic() - self._last_used) < (ttl - 1.0):
                    self._schedule_idle_reap_locked()
                    return
            self._close_current_proc(only_if_idle=True)

    def register_session_handler(self, sid: str, cb: Callable[[dict[str, Any]], None]) -> None:
        with self._state_lock:
            self._handlers[sid] = cb

    def unregister_session_handler(self, sid: str, cb: Callable[[dict[str, Any]], None] | None = None) -> None:
        with self._state_lock:
            if cb is None or self._handlers.get(sid) is cb:
                self._handlers.pop(sid, None)

    def _next_id(self) -> int:
        with self._state_lock:
            self._req_seq += 1
            return self._req_seq

    def _write_json(self, obj: dict[str, Any]) -> subprocess.Popen[bytes]:
        payload = (json.dumps(obj, ensure_ascii=False) + "\n").encode("utf-8")
        with self._write_lock:
            with self._state_lock:
                p = self._proc
            if p is None or p.stdin is None or p.poll() is not None:
                raise BrokenPipeError("ACP 进程未运行")
            try:
                p.stdin.write(payload)
                p.stdin.flush()
            except (OSError, ValueError) as exc:
                raise BrokenPipeError(str(exc) or "ACP 写入失败") from exc
            return p

    def _handle_server_request(self, msg: dict[str, Any]) -> None:
        rid = msg.get("id")
        method = str(msg.get("method") or "")
        params = msg.get("params") if isinstance(msg.get("params"), dict) else {}
        if method == "session/request_permission":
            opts = params.get("options") if isinstance(params.get("options"), list) else []
            chosen = ""
            for pref in ("allow_always", "allow_once", "allow"):
                for opt in opts:
                    if isinstance(opt, dict) and str(opt.get("kind") or "").lower() == pref:
                        chosen = str(opt.get("optionId") or "")
                        break
                if chosen:
                    break
            if not chosen and opts and isinstance(opts[0], dict):
                chosen = str(opts[0].get("optionId") or "")
            result_obj: dict[str, Any] = (
                {"outcome": {"outcome": "selected", "optionId": chosen}}
                if chosen
                else {"outcome": {"outcome": "cancelled"}}
            )
            try:
                self._write_json({"jsonrpc": "2.0", "id": rid, "result": result_obj})
            except Exception:
                pass
        else:
            try:
                self._write_json({
                    "jsonrpc": "2.0",
                    "id": rid,
                    "error": {"code": -32601, "message": f"Method not supported: {method}"},
                })
            except Exception:
                pass

    def _reader_loop(self, proc: subprocess.Popen[bytes]) -> None:
        try:
            if proc.stdout:
                for rl in iter(proc.stdout.readline, b""):
                    s = rl.decode("utf-8", "replace").strip()
                    if not s or not s.startswith("{"):
                        continue
                    try:
                        msg = json.loads(s)
                    except Exception:
                        continue
                    if not isinstance(msg, dict):
                        continue
                    if "id" in msg and "method" not in msg:
                        rid = msg.get("id")
                        with self._state_lock:
                            pq = self._pending.pop(rid, None) if isinstance(rid, int) else None
                        if pq is not None:
                            pq.put(msg)
                    elif "id" in msg and "method" in msg:
                        threading.Thread(
                            target=self._handle_server_request,
                            args=(msg,),
                            daemon=True,
                        ).start()
                    elif msg.get("method") == "session/update":
                        params = msg.get("params") if isinstance(msg.get("params"), dict) else {}
                        sid = str(params.get("sessionId") or "")
                        if not sid:
                            continue
                        with self._state_lock:
                            cb = self._handlers.get(sid)
                        if cb is not None:
                            try:
                                cb(params)
                            except Exception:
                                pass
        finally:
            waiters: list[queue.Queue[dict[str, Any] | None]] = []
            with self._state_lock:
                if self._proc is proc:
                    self._initialized = False
                    self._proc = None
                    waiters = list(self._pending.values())
                    self._pending.clear()
            for pq in waiters:
                try:
                    pq.put(None)
                except Exception:
                    pass

    def _stderr_loop(self, proc: subprocess.Popen[bytes]) -> None:
        try:
            if proc.stderr:
                for rl in iter(proc.stderr.readline, b""):
                    line = rl.decode("utf-8", "replace").strip()
                    if line:
                        self._err_tail.append(line)
        except Exception:
            pass

    def ensure_started(self, cwd: str) -> None:
        with self._state_lock:
            if self._is_alive():
                return
        with self._start_lock:
            with self._state_lock:
                if self._is_alive():
                    return
            self._close_current_proc()

            cmd = list(_agy_cmd()) + [
                "acp",
                "--app-data-dir",
                self.app_data_dir,
                "--dangerously-skip-permissions",
                "--stdio",
            ]
            gemini_parent = _agy_home().parent.name
            if gemini_parent and gemini_parent != ".gemini":
                cmd += ["--gemini-dir", gemini_parent]

            env = os.environ.copy()
            env.update(parse_env_file(LOCAL_ENV))
            env.setdefault("PYTHONUTF8", "1")
            run_cwd = cwd if (cwd and os.path.isdir(cwd)) else _default_cwd()

            self._err_tail.clear()
            proc = subprocess.Popen(
                cmd,
                cwd=run_cwd,
                env=env,
                stdin=subprocess.PIPE,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                **popen_extra_kwargs(),
            )
            with self._state_lock:
                self._proc = proc
                self._initialized = False
                self._last_used = time.monotonic()

            threading.Thread(
                target=self._stderr_loop,
                args=(proc,),
                daemon=True,
                name=f"arc-agy-acp-err-{self.app_data_dir}",
            ).start()
            threading.Thread(
                target=self._reader_loop,
                args=(proc,),
                daemon=True,
                name=f"arc-agy-acp-out-{self.app_data_dir}",
            ).start()

            try:
                resp = self._call_raw(
                    "initialize",
                    {
                        "protocolVersion": 1,
                        "clientCapabilities": {},
                        "clientInfo": {"name": "agent-remote-control", "version": "2.1"},
                    },
                    timeout=35.0,
                )
                if "error" in resp:
                    raise RuntimeError(f"ACP 初始化失败：{_rpc_error_text(resp)}")
                with self._state_lock:
                    if self._proc is proc:
                        self._initialized = True
                        self._last_used = time.monotonic()
            except Exception:
                self._close_current_proc()
                raise

    def _call_raw(
        self,
        method: str,
        params: dict[str, Any],
        timeout: float,
        *,
        is_aborted: Callable[[], bool] | None = None,
        cancel_sid: str = "",
        used_proc_out: list[subprocess.Popen[bytes] | None] | None = None,
    ) -> dict[str, Any]:
        rid = self._next_id()
        pq: queue.Queue[dict[str, Any] | None] = queue.Queue()
        with self._state_lock:
            self._pending[rid] = pq
        try:
            used_proc = self._write_json({"jsonrpc": "2.0", "id": rid, "method": method, "params": params})
            if used_proc_out is not None:
                used_proc_out.append(used_proc)
        except Exception:
            with self._state_lock:
                self._pending.pop(rid, None)
            raise

        deadline = time.monotonic() + timeout
        cancel_sent = False
        cancel_deadline: float | None = None
        try:
            while True:
                if is_aborted is not None and is_aborted():
                    if not cancel_sent:
                        cancel_sent = True
                        if cancel_sid:
                            self.cancel_session(cancel_sid)
                            cancel_deadline = time.monotonic() + 5.0
                        else:
                            raise InterruptedError("aborted")
                    elif cancel_deadline is not None and time.monotonic() >= cancel_deadline:
                        if self.active_turns() <= 1:
                            self.shutdown()
                        raise InterruptedError("aborted")
                now = time.monotonic()
                eff_deadline = min(deadline, cancel_deadline) if cancel_deadline is not None else deadline
                left = eff_deadline - now
                if left <= 0:
                    if cancel_sent:
                        if self.active_turns() <= 1:
                            self.shutdown()
                        raise InterruptedError("aborted")
                    if cancel_sid:
                        self.cancel_session(cancel_sid)
                        try:
                            pq.get(timeout=1.5)
                        except queue.Empty:
                            pass
                    raise TimeoutError(f"等待 Antigravity ACP 响应超时 ({method})")
                try:
                    msg = pq.get(timeout=min(0.25, left))
                except queue.Empty:
                    continue
                if msg is None:
                    if cancel_sent or (is_aborted is not None and is_aborted()):
                        raise InterruptedError("aborted")
                    tail = "\n".join(list(self._err_tail)[-8:]).strip()
                    raise BrokenPipeError(tail or "Antigravity ACP 服务已退出")
                if cancel_sent:
                    raise InterruptedError("aborted")
                return msg
        finally:
            with self._state_lock:
                self._pending.pop(rid, None)

    def call(
        self,
        method: str,
        params: dict[str, Any],
        *,
        cwd: str,
        timeout: float,
        retry_on_disconnect: bool = False,
        is_aborted: Callable[[], bool] | None = None,
        cancel_sid: str = "",
    ) -> dict[str, Any]:
        self.ensure_started(cwd)
        used_proc_holder: list[subprocess.Popen[bytes] | None] = []
        try:
            return self._call_raw(
                method,
                params,
                timeout,
                is_aborted=is_aborted,
                cancel_sid=cancel_sid,
                used_proc_out=used_proc_holder,
            )
        except BrokenPipeError:
            if not retry_on_disconnect or (is_aborted is not None and is_aborted()):
                raise
            failed_proc = used_proc_holder[-1] if used_proc_holder else None
            if failed_proc is not None:
                self._close_current_proc(expected_proc=failed_proc)
            else:
                with self._state_lock:
                    cur = self._proc
                if cur is not None and cur.poll() is not None:
                    self._close_current_proc(expected_proc=cur)
            self.ensure_started(cwd)
            return self._call_raw(
                method,
                params,
                timeout,
                is_aborted=is_aborted,
                cancel_sid=cancel_sid,
            )

    def cancel_session(self, sid: str) -> None:
        if not sid:
            return
        try:
            self._write_json({
                "jsonrpc": "2.0",
                "method": "session/cancel",
                "params": {"sessionId": sid},
            })
        except Exception:
            pass

    def close_session(self, sid: str) -> None:
        if not sid or not self.is_alive():
            return
        try:
            self._call_raw("session/close", {"sessionId": sid}, timeout=5.0)
        except Exception:
            pass

    def _close_current_proc(
        self,
        *,
        expected_proc: subprocess.Popen[bytes] | None = None,
        only_if_idle: bool = False,
    ) -> None:
        with self._state_lock:
            if only_if_idle and self._active_turns > 0:
                return
            if expected_proc is not None and self._proc is not expected_proc:
                return
            p = self._proc
            self._proc = None
            self._initialized = False
            if self._idle_timer is not None:
                self._idle_timer.cancel()
                self._idle_timer = None
            waiters = list(self._pending.values())
            self._pending.clear()
        for pq in waiters:
            try:
                pq.put(None)
            except Exception:
                pass
        if p is not None:
            with self._write_lock:
                try:
                    if p.stdin:
                        p.stdin.close()
                except Exception:
                    pass
            try:
                if p.poll() is None:
                    p.wait(timeout=1.5)
            except Exception:
                kill_proc_tree(p.pid)
                try:
                    p.wait(timeout=3.0)
                except Exception:
                    pass
            close_proc_pipes(p)

    def shutdown(self) -> None:
        self._close_current_proc()


def _get_acp_worker(app_data_dir: str) -> _AcpWorker:
    key = (app_data_dir or _agy_home().name or "antigravity").strip()
    with _ACP_WORKERS_LOCK:
        w = _ACP_WORKERS.get(key)
        if w is None:
            w = _AcpWorker(key)
            _ACP_WORKERS[key] = w
        return w


def _shutdown_all_acp_workers() -> None:
    with _ACP_WORKERS_LOCK:
        workers = list(_ACP_WORKERS.values())
        _ACP_WORKERS.clear()
    for w in workers:
        try:
            w.shutdown()
        except Exception:
            pass


atexit.register(_shutdown_all_acp_workers)


def _local_agy_auth_fallback() -> tuple[bool, str]:
    if (_agy_home() / "installation_id").is_file() and (_agy_home() / "conversation_summaries.db").is_file():
        return True, "local_installation"
    return False, "未登录 Antigravity 账号（请执行 `agy login`）"


def _refresh_agy_auth_worker(cmd: list[str]) -> None:
    global _AUTH_REFRESHING
    res: tuple[bool, str] = _local_agy_auth_fallback()
    try:
        r = subprocess.run(
            list(cmd) + ["usage"],
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=20.0,
            creationflags=0x08000000 if os.name == "nt" else 0,
        )
        combined = ((r.stdout or "") + "\n" + (r.stderr or "")).strip()
        low = combined.lower()
        if r.returncode == 0 and any(k in low for k in ("limit", "remaining", "gemini", "claude", "%")):
            res = (True, "agy_usage")
        elif any(k in low for k in ("not logged in", "sign in", "login required", "unauthenticated")):
            res = (False, "未登录 Antigravity 账号（请执行 `agy login`）")
    except Exception:
        pass
    finally:
        with _AUTH_LOCK:
            _AUTH_CACHE["val"] = res
            _AUTH_CACHE["t"] = time.time()
            _AUTH_REFRESHING = False


def _start_agy_auth_refresh(cmd: list[str]) -> None:
    global _AUTH_REFRESHING
    with _AUTH_LOCK:
        if _AUTH_REFRESHING:
            return
        _AUTH_REFRESHING = True
    threading.Thread(
        target=_refresh_agy_auth_worker,
        args=(list(cmd),),
        daemon=True,
        name="arc-agy-auth-refresh",
    ).start()


def _check_agy_auth(cmd: list[str], ttl: float = 60.0) -> tuple[bool, str]:
    now = time.time()
    should_refresh = False
    with _AUTH_LOCK:
        cached = _AUTH_CACHE.get("val")
        age = now - float(_AUTH_CACHE.get("t") or 0.0)
        if cached is not None:
            eff_ttl = ttl if cached[0] else min(ttl, 8.0)
            if age < eff_ttl:
                return cached
            result = cached
            should_refresh = True
        else:
            result = _local_agy_auth_fallback()
            _AUTH_CACHE["val"] = result
            _AUTH_CACHE["t"] = now
            should_refresh = True
    if should_refresh:
        _start_agy_auth_refresh(cmd)
    return result


def _parse_transcript_jsonl(path: Path) -> tuple[list[dict[str, Any]], str]:
    try:
        st = path.stat()
    except OSError:
        return [], ""
    sig = (st.st_mtime_ns, st.st_size)
    key = str(path)
    with _CACHE_LOCK:
        cached = _SESSION_CACHE.get(key)
        if cached and cached[0] == sig:
            return cached[1], cached[2]

    msgs: list[dict[str, Any]] = []
    det_model = ""
    idx = 0
    try:
        lines = path.read_text(encoding="utf-8", errors="replace").splitlines()
    except OSError:
        return [], ""

    for line in lines:
        line = line.strip()
        if not line:
            continue
        try:
            obj = json.loads(line)
        except Exception:
            continue
        if not isinstance(obj, dict):
            continue
        otype = str(obj.get("type") or "")
        ts = _parse_ts(obj.get("created_at"))
        found_paths: list[str] = []

        def _add_p(p: str) -> None:
            if p and p not in found_paths:
                found_paths.append(p)

        if otype == "USER_INPUT":
            txt = _clean_user_request(str(obj.get("content") or ""))
            for p in extract_paths_from_text(txt):
                _add_p(p)
            files = []
            seen_fp = set()
            for p in found_paths:
                e = build_file_entry(p)
                if e and e["path"] not in seen_fp:
                    seen_fp.add(e["path"])
                    files.append(e)
            if files:
                register_allowed_files([f["path"] for f in files])
            if txt or files:
                idx += 1
                msgs.append({"id": idx, "role": "user", "content": txt, "files": files, "timestamp": ts or None})
        elif otype == "PLANNER_RESPONSE":
            if obj.get("model"):
                det_model = str(obj["model"])
            content = str(obj.get("content") or "").strip()
            thinking = str(obj.get("thinking") or "").strip()
            tcs_raw = obj.get("tool_calls") or []
            tcs = []
            if isinstance(tcs_raw, list):
                for tc in tcs_raw:
                    if not isinstance(tc, dict):
                        continue
                    tname = str(tc.get("name") or tc.get("tool_name") or "tool")
                    args = tc.get("arguments") or tc.get("input") or {}
                    for p in extract_files_from_value(args):
                        _add_p(p)
                    astr = args if isinstance(args, str) else json.dumps(args, ensure_ascii=False)
                    tcs.append({"id": str(tc.get("id") or ""), "name": tname, "arguments": astr[:600]})
            for p in extract_paths_from_text(content):
                _add_p(p)
            files = []
            seen_fp = set()
            for p in found_paths:
                e = build_file_entry(p)
                if e and e["path"] not in seen_fp:
                    seen_fp.add(e["path"])
                    files.append(e)
            if files:
                register_allowed_files([f["path"] for f in files])
            if content or thinking or tcs or files:
                idx += 1
                msgs.append({
                    "id": idx,
                    "role": "assistant",
                    "content": content,
                    "reasoning": thinking or None,
                    "tool_calls": tcs or None,
                    "files": files,
                    "timestamp": ts or None,
                })
        elif otype == "GENERIC":
            txt = str(obj.get("content") or "").strip()
            if txt:
                idx += 1
                is_err = obj.get("exit_code") not in (None, 0)
                msgs.append({
                    "id": idx,
                    "role": "tool",
                    "tool_name": str(obj.get("tool_name") or "command"),
                    "content": txt[:6000],
                    "is_error": is_err,
                    "timestamp": ts or None,
                })
        elif otype == "ERROR_MESSAGE":
            err = str(obj.get("error") or "").strip()
            if err:
                idx += 1
                msgs.append({
                    "id": idx,
                    "role": "assistant",
                    "content": f"⚠️ 错误：{err}",
                    "is_error": True,
                    "files": [],
                    "timestamp": ts or None,
                })

    with _CACHE_LOCK:
        _SESSION_CACHE[key] = (sig, msgs, det_model)
        prune_dict_fifo(_SESSION_CACHE, max_size=100)
    return msgs, det_model


class AntigravityAdapter(BaseAdapter):
    id = "antigravity"
    label = "Antigravity"
    short_name = "Antigravity"
    badge = "Google · agy CLI"
    accent = "#3b82f6"
    icon_path = "icons/antigravity.png"

    def default_cwd(self) -> str:
        return _default_cwd()

    def active_session_ids(self) -> set[str]:
        with _JOBS_LOCK:
            return set(_SESSION_JOB.keys())

    def capabilities(self) -> dict[str, Any]:
        return {
            "models": True,
            "effort": False,
            "workspaces": True,
            "rename": True,
            "archive": True,
            "pin": True,
            "rewind": False,
            "upload_file": True,
            "upload_image": True,
        }

    def health_info(self) -> dict[str, Any]:
        cmd = _agy_cmd()
        cli_ok = Path(cmd[0]).is_file() or bool(shutil.which(cmd[0]))
        db_ok = (_agy_home() / "conversation_summaries.db").is_file()
        if not cli_ok:
            return {
                "ok": False,
                "cli": False,
                "logged_in": False,
                "db": db_ok,
                "error": "未检测到 Antigravity CLI（请安装 agy 或在 .env 中设置 AGY_BIN）",
            }
        logged_in, reason = _check_agy_auth(cmd)
        out: dict[str, Any] = {"ok": logged_in, "cli": True, "logged_in": logged_in, "db": db_ok}
        if not logged_in:
            out["error"] = reason
        return out

    def extra_file_roots(self) -> list[Path]:
        roots: list[Path] = []
        seen_roots: set[str] = set()
        for h in _agy_homes():
            brain = h / "brain"
            if brain.is_dir():
                k = os.path.normcase(str(brain))
                if k not in seen_roots:
                    seen_roots.add(k)
                    roots.append(brain)
        _, wp = self.list_workspaces()
        for w in wp.get("workspaces") or []:
            p = Path(w["path"])
            if p.is_dir():
                roots.append(p)
        return roots

    def _load_meta(self) -> dict[str, Any]:
        with _META_LOCK:
            d = read_json_safe(META_FILE, {})
            return d if isinstance(d, dict) else {}

    def _update_meta(self, sid: str, **updates: Any) -> None:
        with _META_LOCK:
            d = read_json_safe(META_FILE, {})
            if not isinstance(d, dict):
                d = {}
            entry = d.setdefault(sid, {})
            for k, v in updates.items():
                if v is None:
                    entry.pop(k, None)
                else:
                    entry[k] = v
            atomic_write_json(META_FILE, d)

    def _db_path(self) -> Path:
        return _agy_home() / "conversation_summaries.db"

    def _transcript_path(self, sid: str, app_data_dir: str = "") -> Path:
        candidates: list[tuple[int, Path]] = []
        for h in _agy_homes(app_data_dir):
            logs = h / "brain" / sid / ".system_generated" / "logs"
            full_p = logs / "transcript_full.jsonl"
            plain_p = logs / "transcript.jsonl"
            cand: Path | None = full_p if full_p.is_file() else (plain_p if plain_p.is_file() else None)
            if cand is None:
                continue
            try:
                candidates.append((cand.stat().st_mtime_ns, cand))
            except OSError:
                pass
        if candidates:
            candidates.sort(key=lambda x: x[0], reverse=True)
            return candidates[0][1]
        return _agy_home() / "brain" / sid / ".system_generated" / "logs" / "transcript.jsonl"

    def list_sessions(self, query: str = "", filter_key: str = "") -> tuple[int, dict[str, Any]]:
        meta_map = self._load_meta()
        with _JOBS_LOCK:
            active_jobs = dict(_SESSION_JOB)
        seen: dict[str, dict[str, Any]] = {}
        for h in _agy_homes():
            dbp = h / "conversation_summaries.db"
            if not dbp.is_file():
                continue
            try:
                with closing(sqlite3.connect(sqlite_ro_uri(dbp), uri=True, timeout=5.0)) as conn:
                    conn.row_factory = sqlite3.Row
                    rows = conn.execute(
                        """
                        SELECT conversation_id, title, preview, step_count, last_modified_time, workspace_uris, status
                        FROM conversation_summaries
                        WHERE COALESCE(nesting_depth, 0) = 0 AND COALESCE(parent_conversation_id, '') = ''
                        ORDER BY last_modified_time DESC
                        LIMIT 150
                        """
                    ).fetchall()
                for r in rows:
                    sid = str(r["conversation_id"])
                    ov = meta_map.get(sid) or {}
                    jid = active_jobs.get(sid)
                    cwd = ov.get("cwd") or _decode_workspace_uris(str(r["workspace_uris"] or "")) or _default_cwd()
                    act_ts = max(_parse_ts(r["last_modified_time"]), float(ov.get("updated_at") or 0))
                    steps = int(r["step_count"] or 0)
                    prev = seen.get(sid)
                    if prev is not None and (
                        act_ts < prev["last_activity_at"]
                        or (act_ts == prev["last_activity_at"] and steps <= prev["message_count"])
                    ):
                        continue
                    seen[sid] = {
                        "id": sid,
                        "title": ov.get("title") or str(r["title"] or "").strip() or str(r["preview"] or "").splitlines()[0][:50] or sid[:12],
                        "source": "antigravity",
                        "cwd": cwd,
                        "model": ov.get("model") or _cfg("AGY_DEFAULT_MODEL", "gemini-4-neon-high"),
                        "effort": ov.get("effort") or "high",
                        "last_activity_at": act_ts,
                        "message_count": steps,
                        "pinned": bool(ov.get("pinned")),
                        "archived": bool(ov.get("archived")),
                        "status": "running" if (jid or r["status"] == "CASCADE_RUN_STATUS_RUNNING") else "idle",
                        "active_job_id": jid,
                    }
            except Exception:
                pass

        for sid, jid in active_jobs.items():
            if sid not in seen:
                ov = meta_map.get(sid) or {}
                seen[sid] = {
                    "id": sid,
                    "title": ov.get("title") or sid[:12],
                    "source": "antigravity",
                    "cwd": ov.get("cwd") or _default_cwd(),
                    "model": ov.get("model") or _cfg("AGY_DEFAULT_MODEL", "gemini-4-neon-high"),
                    "effort": ov.get("effort") or "high",
                    "last_activity_at": float(ov.get("updated_at") or time.time()),
                    "message_count": 0,
                    "pinned": bool(ov.get("pinned")),
                    "archived": bool(ov.get("archived")),
                    "status": "running",
                    "active_job_id": jid,
                }

        items = list(seen.values())
        if filter_key == "archived":
            items = [x for x in items if x.get("archived")]
        else:
            items = [x for x in items if not x.get("archived")]
        if query:
            ql = query.lower()
            items = [x for x in items if ql in (x["title"] or "").lower() or ql in x["id"].lower() or ql in (x["cwd"] or "").lower()]
        items.sort(key=lambda x: (1 if x.get("pinned") else 0, x["last_activity_at"]), reverse=True)
        return 200, {"sessions": items[:100]}

    def get_session_cwd(self, sid: str) -> str:
        ov = self._load_meta().get(sid) or {}
        cwd = str(ov.get("cwd") or "").strip()
        if cwd:
            return cwd
        for h in _agy_homes():
            dbp = h / "conversation_summaries.db"
            if not dbp.is_file():
                continue
            try:
                with closing(sqlite3.connect(sqlite_ro_uri(dbp), uri=True, timeout=4.0)) as conn:
                    conn.row_factory = sqlite3.Row
                    r = conn.execute(
                        "SELECT workspace_uris FROM conversation_summaries WHERE conversation_id=?",
                        (sid,),
                    ).fetchone()
                    if r:
                        cwd = _decode_workspace_uris(str(r["workspace_uris"] or ""))
                        if cwd:
                            return cwd
            except Exception:
                pass
        return _default_cwd()

    def get_session(self, sid: str) -> tuple[int, dict[str, Any]]:
        ov = self._load_meta().get(sid) or {}
        title = ov.get("title") or ""
        cwd = ov.get("cwd") or ""
        found_db = False
        ext_running = False
        app_data_dir = ""
        best_key: tuple[int, float] | None = None
        for h in _agy_homes():
            dbp = h / "conversation_summaries.db"
            if not dbp.is_file():
                continue
            try:
                with closing(sqlite3.connect(sqlite_ro_uri(dbp), uri=True, timeout=4.0)) as conn:
                    conn.row_factory = sqlite3.Row
                    r = conn.execute(
                        "SELECT title, preview, workspace_uris, status, app_data_dir, step_count, last_modified_time FROM conversation_summaries WHERE conversation_id=?",
                        (sid,),
                    ).fetchone()
                    if r:
                        row_key = (int(r["step_count"] or 0), _parse_ts(r["last_modified_time"]))
                        if best_key is None or row_key > best_key:
                            best_key = row_key
                            found_db = True
                            title = title or str(r["title"] or "").strip() or str(r["preview"] or "").splitlines()[0][:50]
                            cwd = cwd or _decode_workspace_uris(str(r["workspace_uris"] or ""))
                            ext_running = str(r["status"] or "") == "CASCADE_RUN_STATUS_RUNNING"
                            app_data_dir = str(r["app_data_dir"] or "")
            except Exception:
                pass

        tf = self._transcript_path(sid, app_data_dir=app_data_dir)
        msgs, det_model = _parse_transcript_jsonl(tf) if tf.is_file() else ([], "")
        if not found_db and not tf.is_file() and not ov:
            return 404, {"error": "会话不存在"}

        out_msgs = list(msgs)
        live = _LIVE_BUFFERS.get(sid)
        if live:
            pending_u = str(live.get("pending_user") or "").strip()
            base_uc = int(live.get("base_user_count") or 0)
            if pending_u:
                cur_uc = sum(1 for m in out_msgs if m.get("role") == "user")
                if cur_uc <= base_uc:
                    out_msgs.append({
                        "id": len(out_msgs) + 1,
                        "role": "user",
                        "content": pending_u,
                        "files": [],
                    })
            live_content = str(live.get("content") or "").strip()
            live_reason = str(live.get("reasoning") or "").strip()
            if live_content or live_reason:
                if not is_live_already_persisted(out_msgs, live_content, live_reason):
                    out_msgs.append({
                        "id": len(out_msgs) + 1,
                        "role": "assistant",
                        "content": live_content,
                        "reasoning": live_reason or None,
                        "streaming": True,
                        "files": [],
                    })
        with _JOBS_LOCK:
            active_jid = _SESSION_JOB.get(sid)
        visible = out_msgs[-250:]
        total_users = sum(1 for m in out_msgs if m.get("role") == "user")
        visible_users = sum(1 for m in visible if m.get("role") == "user")
        user_turn_offset = max(0, total_users - visible_users)
        return 200, {
            "session": {
                "id": sid,
                "title": title or sid[:12],
                "source": "antigravity",
                "cwd": cwd or _default_cwd(),
                "model": ov.get("model") or det_model or _cfg("AGY_DEFAULT_MODEL", "gemini-4-neon-high"),
                "effort": ov.get("effort") or "high",
                "message_count": len(out_msgs),
                "user_turn_offset": user_turn_offset,
                "active_job_id": active_jid,
                "status": "running" if (active_jid or ext_running) else "idle",
                "external_running": bool(ext_running and not active_jid),
            },
            "messages": visible,
        }

    def count_user_turns(self, sid: str) -> int | None:
        tf = self._transcript_path(sid)
        if tf.is_file():
            msgs, _ = _parse_transcript_jsonl(tf)
            return sum(1 for m in msgs if m.get("role") == "user")
        return super().count_user_turns(sid)

    def get_job(self, jid: str) -> tuple[int, dict[str, Any]]:
        with _JOBS_LOCK:
            j = _JOBS.get(jid)
            if not j:
                return 404, {"error": "任务不存在"}
            return 200, {
                "id": j["id"],
                "session_id": j.get("session_id"),
                "status": j["status"],
                "error": j.get("error"),
                "started_at": j.get("started_at"),
                "ended_at": j.get("ended_at"),
            }

    def _is_cli_supported_model(self, model_id: str) -> bool:
        m = (model_id or "").strip()
        if not m:
            return False
        low = m.lower()
        if low.startswith("custom-") or "-tiered-" in low:
            return False
        with _MODELS_LOCK:
            fetched = bool(_MODELS_CACHE.get("fetched"))
            val = _MODELS_CACHE.get("val")
        if fetched and isinstance(val, dict):
            ids = {
                str(item.get("model") or item.get("id") or "")
                for grp in (val.get("groups") or [])
                if isinstance(grp, dict)
                for item in (grp.get("models") or [])
                if isinstance(item, dict)
            }
            if ids:
                return m in ids
        return low.startswith(("gemini-", "claude-"))

    def _resolve_session_app_data_dir(self, sid: str) -> str:
        """Detect which ~/.gemini/<app_data_dir> owns the trajectory for ``sid``."""
        default_dir = _agy_home().name or "antigravity"
        if not sid:
            return default_dir
        primary = _agy_home()
        cli_home = primary.parent / "antigravity-cli"
        for ext in (".db", ".pb"):
            if (primary / "conversations" / f"{sid}{ext}").is_file():
                return primary.name
        for ext in (".db", ".pb"):
            if (cli_home / "conversations" / f"{sid}{ext}").is_file():
                return "antigravity-cli"
        for h in _agy_homes():
            for ext in (".db", ".pb"):
                if (h / "conversations" / f"{sid}{ext}").is_file():
                    return h.name
        for h in _agy_homes():
            dbp = h / "conversation_summaries.db"
            if not dbp.is_file():
                continue
            try:
                with closing(sqlite3.connect(sqlite_ro_uri(dbp), uri=True, timeout=3.0)) as conn:
                    r = conn.execute(
                        "SELECT app_data_dir FROM conversation_summaries WHERE conversation_id=?",
                        (sid,),
                    ).fetchone()
                    if r and str(r[0] or "").strip():
                        return str(r[0]).strip()
            except Exception:
                pass
        return default_dir

    def _run_turn_acp(
        self,
        session_id: str | None,
        text: str,
        prompt: str,
        base_user_count: int,
        job_id: str,
        is_new: bool,
        run_cwd: str,
        run_model: str,
        run_effort: str,
        app_data_dir: str,
    ) -> None:
        """Run a new or resumed Antigravity turn via persistent ``agy acp`` worker."""
        worker = _get_acp_worker(app_data_dir)
        timeout_sec = int(_cfg("ARC2_JOB_TIMEOUT", "900") or "900")
        pending_user_text = text.strip() if text else ""
        target_sid = "" if is_new else (session_id or "")
        session_opened = False
        update_cb: Callable[[dict[str, Any]], None] | None = None

        def _is_aborted() -> bool:
            with _JOBS_LOCK:
                return bool((_JOBS.get(job_id) or {}).get("aborted"))

        def _bind_cancel_fn(sid_to_cancel: str) -> None:
            with _JOBS_LOCK:
                if job_id in _JOBS:
                    _JOBS[job_id]["cancel_fn"] = lambda s=sid_to_cancel: worker.cancel_session(s)

        if target_sid:
            _LIVE_BUFFERS[target_sid] = {
                "content": "",
                "reasoning": "",
                "pending_user": pending_user_text,
                "base_user_count": base_user_count,
            }
            _bind_cancel_fn(target_sid)
            EVENT_BUS.publish("global", "session_status", {
                "agent": "antigravity",
                "session_id": target_sid,
                "job_id": job_id,
                "status": "running",
            })
            EVENT_BUS.publish(f"session:antigravity:{target_sid}", "status", {
                "status": "running",
                "job_id": job_id,
                "session_id": target_sid,
            })

        worker.enter_turn()
        try:
            if _is_aborted():
                raise InterruptedError("aborted")

            # 1. Open or create session on persistent warm ACP worker
            if is_new:
                r_open = worker.call(
                    "session/new",
                    {"cwd": run_cwd, "mcpServers": []},
                    cwd=run_cwd,
                    timeout=45.0,
                    retry_on_disconnect=True,
                )
                if "error" in r_open:
                    if _is_aborted():
                        raise InterruptedError("aborted")
                    raise RuntimeError(_rpc_error_text(r_open))
                open_res = r_open.get("result") if isinstance(r_open.get("result"), dict) else {}
                new_sid = str(open_res.get("sessionId") or "").strip()
                if not new_sid:
                    if _is_aborted():
                        raise InterruptedError("aborted")
                    raise RuntimeError("ACP session/new 未返回 sessionId")
                target_sid = new_sid
                session_opened = True
                if _is_aborted():
                    raise InterruptedError("aborted")
                with _JOBS_LOCK:
                    if job_id in _JOBS:
                        _JOBS[job_id]["session_id"] = target_sid
                    _SESSION_JOB[target_sid] = job_id
                _bind_cancel_fn(target_sid)
                _LIVE_BUFFERS[target_sid] = {
                    "content": "",
                    "reasoning": "",
                    "pending_user": pending_user_text,
                    "base_user_count": 0,
                }
                meta_kw: dict[str, Any] = {
                    "cwd": run_cwd,
                    "model": run_model,
                    "effort": run_effort,
                    "updated_at": time.time(),
                }
                if text:
                    meta_kw["title"] = text.splitlines()[0][:50]
                self._update_meta(target_sid, **meta_kw)
                EVENT_BUS.publish("global", "session_status", {
                    "agent": "antigravity",
                    "session_id": target_sid,
                    "job_id": job_id,
                    "status": "running",
                    "title": (text.splitlines()[0][:50] if text else None),
                })
                EVENT_BUS.publish(f"session:antigravity:{target_sid}", "status", {
                    "status": "running",
                    "job_id": job_id,
                    "session_id": target_sid,
                })
            else:
                # Prefer fast session/resume (0.02s, no history replay); fall back to session/load
                r_open = worker.call(
                    "session/resume",
                    {"sessionId": target_sid, "cwd": run_cwd, "mcpServers": []},
                    cwd=run_cwd,
                    timeout=45.0,
                    retry_on_disconnect=True,
                    is_aborted=_is_aborted,
                )
                if "error" in r_open:
                    err_low = _rpc_error_text(r_open).lower()
                    if "not found" not in err_low and "trajectory" not in err_low:
                        r_open = worker.call(
                            "session/load",
                            {"sessionId": target_sid, "cwd": run_cwd, "mcpServers": []},
                            cwd=run_cwd,
                            timeout=45.0,
                            retry_on_disconnect=True,
                            is_aborted=_is_aborted,
                        )
                if "error" in r_open:
                    raise RuntimeError(_rpc_error_text(r_open))
                open_res = r_open.get("result") if isinstance(r_open.get("result"), dict) else {}
                session_opened = True

            if _is_aborted():
                raise InterruptedError("aborted")

            # 2. Switch model when specified and supported by ACP catalog
            models_obj = open_res.get("models") if isinstance(open_res.get("models"), dict) else {}
            avail_ids = {
                str(m.get("modelId") or "")
                for m in (models_obj.get("availableModels") or [])
                if isinstance(m, dict) and m.get("modelId")
            }
            cur_model = str(models_obj.get("currentModelId") or "")
            if run_model and run_model != cur_model and (not avail_ids or run_model in avail_ids):
                r_mod = worker.call(
                    "session/set_model",
                    {"sessionId": target_sid, "modelId": run_model},
                    cwd=run_cwd,
                    timeout=20.0,
                    is_aborted=_is_aborted,
                )
                if "error" in r_mod:
                    _log_error(f"acp set_model warning sid={target_sid} model={run_model}: {_rpc_error_text(r_mod)}")

            if _is_aborted():
                raise InterruptedError("aborted")

            # 3. Register per-session stream callback and send prompt
            def _on_update(params: dict[str, Any]) -> None:
                upd = params.get("update") if isinstance(params.get("update"), dict) else {}
                utype = str(upd.get("sessionUpdate") or "")
                if utype == "agent_message_chunk":
                    cobj = upd.get("content") if isinstance(upd.get("content"), dict) else {}
                    chunk = str(cobj.get("text") or "")
                    if chunk and target_sid in _LIVE_BUFFERS:
                        _LIVE_BUFFERS[target_sid]["content"] += chunk
                        EVENT_BUS.publish(f"session:antigravity:{target_sid}", "text_delta", {
                            "delta": chunk,
                            "content": _LIVE_BUFFERS[target_sid]["content"],
                        })
                elif utype == "agent_thought_chunk":
                    cobj = upd.get("content") if isinstance(upd.get("content"), dict) else {}
                    chunk = str(cobj.get("text") or "")
                    if chunk and target_sid in _LIVE_BUFFERS:
                        _LIVE_BUFFERS[target_sid]["reasoning"] += chunk
                        EVENT_BUS.publish(f"session:antigravity:{target_sid}", "reasoning_delta", {
                            "delta": chunk,
                            "reasoning": _LIVE_BUFFERS[target_sid]["reasoning"],
                        })
                elif utype in ("tool_call", "tool_call_update"):
                    tname = str(upd.get("title") or upd.get("kind") or upd.get("toolCallId") or "tool")
                    tstatus = str(upd.get("status") or "running").lower()
                    EVENT_BUS.publish(f"session:antigravity:{target_sid}", "tool_event", {
                        "name": tname,
                        "status": tstatus,
                    })

            update_cb = _on_update
            worker.register_session_handler(target_sid, update_cb)

            r_prompt = worker.call(
                "session/prompt",
                {
                    "sessionId": target_sid,
                    "prompt": [{"type": "text", "text": prompt}],
                },
                cwd=run_cwd,
                timeout=float(timeout_sec),
                retry_on_disconnect=False,
                is_aborted=_is_aborted,
                cancel_sid=target_sid,
            )
            if "error" in r_prompt:
                raise RuntimeError(_rpc_error_text(r_prompt))

            with _JOBS_LOCK:
                _JOBS[job_id]["status"] = "done"
            self._update_meta(target_sid, updated_at=time.time())
            EVENT_BUS.publish(f"session:antigravity:{target_sid}", "done", {
                "status": "done",
                "error": None,
                "session_id": target_sid,
            })
        except InterruptedError:
            with _JOBS_LOCK:
                _JOBS[job_id]["status"] = "done"
            if target_sid:
                EVENT_BUS.publish(f"session:antigravity:{target_sid}", "done", {
                    "status": "aborted",
                    "error": None,
                    "session_id": target_sid,
                })
        except Exception as exc:
            err_text = str(exc)
            if "trajectory not found" in err_text.lower():
                err_text = f"未找到该会话轨迹（可能已被删除或尚未落盘）：{err_text}"
            elif "not recognized as a known model" in err_text.lower():
                err_text = "当前会话使用的是桌面端自定义模型，官方 agy CLI 暂不支持直接发送；请在输入框下方切换为官方模型后再试。"
            _log_error(f"acp job={job_id} sid={target_sid or '-'} dir={app_data_dir} model={run_model} err={err_text}")
            with _JOBS_LOCK:
                _JOBS[job_id]["status"] = "error"
                _JOBS[job_id]["error"] = err_text
            if target_sid:
                EVENT_BUS.publish(f"session:antigravity:{target_sid}", "error", {
                    "status": "error",
                    "error": err_text,
                    "session_id": target_sid,
                })
        finally:
            if target_sid and update_cb is not None:
                worker.unregister_session_handler(target_sid, update_cb)
            if target_sid and session_opened:
                worker.close_session(target_sid)
            worker.leave_turn()
            if target_sid:
                _LIVE_BUFFERS.pop(target_sid, None)
            end_status = "idle"
            with _JOBS_LOCK:
                j = _JOBS.get(job_id) or {}
                j["ended_at"] = time.time()
                j["pid"] = None
                j["cancel_fn"] = None
                if j.get("status") == "error":
                    end_status = "error"
                if target_sid and _SESSION_JOB.get(target_sid) == job_id:
                    _SESSION_JOB.pop(target_sid, None)
            if target_sid:
                EVENT_BUS.publish("global", "session_status", {
                    "agent": "antigravity",
                    "session_id": target_sid,
                    "job_id": job_id,
                    "status": end_status,
                })

    def _run_turn(
        self,
        session_id: str | None,
        text: str,
        job_id: str,
        is_new: bool = False,
        cwd: str | None = None,
        image: str = "",
        file_path: str = "",
        model: str | None = None,
        effort: str | None = None,
    ) -> None:
        meta = (self._load_meta().get(session_id) or {}) if session_id else {}
        sess_cwd = self.get_session_cwd(session_id) if (session_id and not is_new and not cwd and not meta.get("cwd")) else ""
        run_cwd = cwd or meta.get("cwd") or sess_cwd or _default_cwd()
        if not os.path.isdir(run_cwd):
            run_cwd = _default_cwd()
        base_user_count = 0
        det_model = ""
        if session_id and not is_new:
            cur_tf = self._transcript_path(session_id)
            if cur_tf.is_file():
                cur_msgs, det_model = _parse_transcript_jsonl(cur_tf)
                base_user_count = sum(1 for m in cur_msgs if m.get("role") == "user")
        sess_model = det_model if self._is_cli_supported_model(det_model) else ""
        run_model = (model or meta.get("model") or sess_model or _cfg("AGY_DEFAULT_MODEL", "gemini-4-neon-high")).strip()
        run_effort = (effort or meta.get("effort") or "high").strip().lower()

        parts = []
        if image and os.path.isfile(image):
            parts.append(f"[用户附带了图片，请查看路径: {image}]")
        if file_path and os.path.isfile(file_path):
            parts.append(f"[用户附带了文件，请阅读路径: {file_path}]")
        if text:
            parts.append(text)
        prompt = "\n\n".join(parts) or "你好"

        force_cli = _cfg("ARC2_AGY_FORCE_CLI", "").strip().lower() in ("1", "true", "yes")
        if not force_cli:
            target_app_dir = (
                (_agy_home().name or "antigravity")
                if is_new
                else self._resolve_session_app_data_dir(session_id or "")
            )
            self._run_turn_acp(
                session_id=session_id,
                text=text,
                prompt=prompt,
                base_user_count=base_user_count,
                job_id=job_id,
                is_new=is_new,
                run_cwd=run_cwd,
                run_model=run_model,
                run_effort=run_effort,
                app_data_dir=target_app_dir,
            )
            return

        cmd = list(_agy_cmd()) + [
            "-p",
            prompt,
            "--output-format",
            "stream-json",
            "--dangerously-skip-permissions",
        ]
        if run_model:
            cmd += ["--model", run_model]
        if run_effort in ("none", "low", "medium", "high", "xhigh", "max") and _model_supports_effort(run_model):
            cmd += ["--effort", run_effort]
        if session_id and not is_new:
            cmd += ["--conversation", session_id]

        target_sid = session_id or ""
        pending_user_text = text.strip() if text else ""
        if target_sid:
            _LIVE_BUFFERS[target_sid] = {
                "content": "",
                "reasoning": "",
                "pending_user": pending_user_text,
                "base_user_count": base_user_count,
            }
            EVENT_BUS.publish("global", "session_status", {"agent": "antigravity", "session_id": target_sid, "job_id": job_id, "status": "running"})
            EVENT_BUS.publish(f"session:antigravity:{target_sid}", "status", {"status": "running", "job_id": job_id, "session_id": target_sid})

        env = os.environ.copy()
        env.update(parse_env_file(LOCAL_ENV))
        env.setdefault("PYTHONUTF8", "1")
        timeout_sec = int(_cfg("ARC2_JOB_TIMEOUT", "900") or "900")
        timer = None
        proc = None
        bound_sids: set[str] = {target_sid} if target_sid else set()
        try:
            with _JOBS_LOCK:
                if (_JOBS.get(job_id) or {}).get("aborted"):
                    _JOBS[job_id]["status"] = "done"
                    if target_sid:
                        _LIVE_BUFFERS.pop(target_sid, None)
                    return
            proc = subprocess.Popen(
                cmd,
                cwd=run_cwd,
                env=env,
                stdin=subprocess.DEVNULL,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                **popen_extra_kwargs(),
            )
            with _JOBS_LOCK:
                _JOBS[job_id]["pid"] = proc.pid
                early_abort = bool((_JOBS.get(job_id) or {}).get("aborted"))
            if early_abort:
                kill_proc_tree(proc.pid)
                proc.wait()
                with _JOBS_LOCK:
                    _JOBS[job_id]["status"] = "done"
                return

            timer = threading.Timer(timeout_sec, lambda: kill_proc_tree(proc.pid))
            timer.daemon = True
            timer.start()

            err_lines, err_thread = drain_stream_bounded(proc.stderr)
            last_error_msg = ""

            if proc.stdout:
                for raw_l in iter(proc.stdout.readline, b""):
                    with _JOBS_LOCK:
                        if (_JOBS.get(job_id) or {}).get("aborted"):
                            break
                    s = raw_l.decode("utf-8", "replace").strip()
                    if not s or not s.startswith("{"):
                        continue
                    try:
                        ev = json.loads(s)
                    except Exception:
                        continue
                    if not isinstance(ev, dict):
                        continue

                    cid = str(ev.get("conversation_id") or "")
                    if not cid and isinstance(ev.get("step_update"), dict):
                        cid = str(ev["step_update"].get("conversation_id") or "")
                    if not cid and isinstance(ev.get("result"), dict):
                        cid = str(ev["result"].get("conversation_id") or "")

                    if cid and cid != target_sid:
                        old_sid = target_sid
                        target_sid = cid
                        bound_sids.add(target_sid)
                        with _JOBS_LOCK:
                            _JOBS[job_id]["session_id"] = target_sid
                            if old_sid and _SESSION_JOB.get(old_sid) == job_id:
                                _SESSION_JOB.pop(old_sid, None)
                            _SESSION_JOB[target_sid] = job_id
                        if old_sid:
                            _LIVE_BUFFERS.pop(old_sid, None)
                        _LIVE_BUFFERS.setdefault(target_sid, {
                            "content": "",
                            "reasoning": "",
                            "pending_user": pending_user_text,
                            "base_user_count": base_user_count,
                        })
                        meta_kw: dict[str, Any] = {
                            "cwd": run_cwd,
                            "model": run_model,
                            "effort": run_effort,
                            "updated_at": time.time(),
                        }
                        if is_new and text:
                            meta_kw["title"] = text.splitlines()[0][:50]
                        self._update_meta(target_sid, **meta_kw)
                        EVENT_BUS.publish("global", "session_status", {
                            "agent": "antigravity",
                            "session_id": target_sid,
                            "job_id": job_id,
                            "status": "running",
                            "title": (text.splitlines()[0][:50] if is_new and text else None),
                        })
                        EVENT_BUS.publish(f"session:antigravity:{target_sid}", "status", {
                            "status": "running", "job_id": job_id, "session_id": target_sid,
                        })

                    etype = str(ev.get("event") or "")
                    if etype == "step_update":
                        su = ev.get("step_update") or {}
                        stype = str(su.get("step_type") or "")
                        tdelta = str(su.get("text_delta") or "")
                        thdelta = str(su.get("thinking_delta") or "")
                        if target_sid and thdelta:
                            _LIVE_BUFFERS[target_sid]["reasoning"] += thdelta
                            EVENT_BUS.publish(f"session:antigravity:{target_sid}", "reasoning_delta", {
                                "delta": thdelta, "reasoning": _LIVE_BUFFERS[target_sid]["reasoning"],
                            })
                        if target_sid and tdelta:
                            _LIVE_BUFFERS[target_sid]["content"] += tdelta
                            EVENT_BUS.publish(f"session:antigravity:{target_sid}", "text_delta", {
                                "delta": tdelta, "content": _LIVE_BUFFERS[target_sid]["content"],
                            })
                        if target_sid and stype not in ("", "user_input", "agent_response"):
                            EVENT_BUS.publish(f"session:antigravity:{target_sid}", "tool_event", {
                                "name": stype, "status": str(su.get("state") or "running").lower(),
                            })
                    elif etype == "result":
                        res_obj = ev.get("result") or {}
                        st_str = str(res_obj.get("status") or "").upper()
                        if st_str and st_str != "SUCCESS":
                            last_error_msg = str(res_obj.get("error") or res_obj.get("response") or st_str)

            with _JOBS_LOCK:
                aborted_now = bool((_JOBS.get(job_id) or {}).get("aborted"))
            if aborted_now and proc.poll() is None:
                kill_proc_tree(proc.pid)
            rc = proc.wait()
            err_thread.join(timeout=1.0)
            final_status = "done"
            final_error = None
            with _JOBS_LOCK:
                aborted = bool((_JOBS.get(job_id) or {}).get("aborted"))
                if aborted:
                    _JOBS[job_id]["status"] = "done"
                    final_status = "aborted"
                elif rc != 0 or last_error_msg:
                    _JOBS[job_id]["status"] = "error"
                    final_error = last_error_msg or "\n".join(list(err_lines)[-10:]) or f"agy 退出码 {rc}"
                    if "not recognized as a known model" in (final_error or "").lower():
                        final_error = "当前会话使用的是桌面端自定义模型，官方 agy CLI 暂不支持直接发送；请在输入框下方切换为官方模型后再试。"
                    elif "trajectory not found" in (final_error or "").lower():
                        final_error = f"未找到该会话轨迹（可能已被删除或所在目录未同步）：{final_error}"
                    _JOBS[job_id]["error"] = final_error
                    final_status = "error"
                    _log_error(f"job={job_id} sid={target_sid or '-'} model={run_model} rc={rc} err={final_error}")
                else:
                    _JOBS[job_id]["status"] = "done"
            if target_sid:
                self._update_meta(target_sid, updated_at=time.time())
                EVENT_BUS.publish(f"session:antigravity:{target_sid}", "done" if final_status != "error" else "error", {
                    "status": final_status, "error": final_error, "session_id": target_sid,
                })
        except Exception as exc:
            _log_error(f"job={job_id} exception: {exc}")
            with _JOBS_LOCK:
                _JOBS[job_id]["status"] = "error"
                _JOBS[job_id]["error"] = f"执行异常：{exc}"
            if target_sid:
                EVENT_BUS.publish(f"session:antigravity:{target_sid}", "error", {
                    "status": "error", "error": f"执行异常：{exc}", "session_id": target_sid,
                })
        finally:
            if timer:
                timer.cancel()
            close_proc_pipes(proc)
            if target_sid:
                _LIVE_BUFFERS.pop(target_sid, None)
            for bs in bound_sids:
                if bs:
                    _LIVE_BUFFERS.pop(bs, None)
            end_status = "idle"
            with _JOBS_LOCK:
                j = _JOBS.get(job_id) or {}
                j["ended_at"] = time.time()
                j["pid"] = None
                if j.get("status") == "error":
                    end_status = "error"
                if target_sid and _SESSION_JOB.get(target_sid) == job_id:
                    _SESSION_JOB.pop(target_sid, None)
                for bs in bound_sids:
                    if bs and _SESSION_JOB.get(bs) == job_id:
                        _SESSION_JOB.pop(bs, None)
            if target_sid:
                EVENT_BUS.publish("global", "session_status", {
                    "agent": "antigravity", "session_id": target_sid, "job_id": job_id, "status": end_status,
                })

    def _enqueue(self, sid: str | None, text: str, is_new: bool = False, **kw: Any) -> tuple[int, dict[str, Any]]:
        with _JOBS_LOCK:
            prune_jobs_dict(_JOBS)
            if not is_new and sid and sid in _SESSION_JOB:
                return 409, {"error": "当前会话仍有任务正在运行，请稍候或先点击停止"}
            jid = secrets.token_hex(8)
            _JOBS[jid] = {
                "id": jid,
                "session_id": None if is_new else sid,
                "status": "running",
                "error": None,
                "started_at": time.time(),
                "ended_at": None,
                "pid": None,
                "aborted": False,
            }
            if not is_new and sid:
                _SESSION_JOB[sid] = jid
        threading.Thread(
            target=self._run_turn,
            args=(sid, text, jid),
            kwargs={"is_new": is_new, **kw},
            daemon=True,
        ).start()
        return 200, {"job_id": jid, "session_id": None if is_new else sid}

    def new_conversation(self, body: dict[str, Any]) -> tuple[int, dict[str, Any]]:
        text = str(body.get("text") or "").strip()
        image = str(body.get("image") or "").strip()
        file_path = str(body.get("file") or "").strip()
        if not text and not image and not file_path:
            return 400, {"error": "消息不能为空"}
        try:
            model_arg = validate_model_id(str(body.get("model") or "")) or None
        except ValueError as exc:
            return 400, {"error": str(exc)}
        return self._enqueue(
            None,
            text,
            is_new=True,
            cwd=str(body.get("cwd") or "").strip() or None,
            image=image,
            file_path=file_path,
            model=model_arg,
            effort=str(body.get("effort") or "").strip() or None,
        )

    def send_message(self, sid: str, body: dict[str, Any]) -> tuple[int, dict[str, Any]]:
        text = str(body.get("text") or "").strip()
        image = str(body.get("image") or "").strip()
        file_path = str(body.get("file") or "").strip()
        if not text and not image and not file_path:
            return 400, {"error": "消息不能为空"}
        return self._enqueue(sid, text, is_new=False, image=image, file_path=file_path)

    def abort_session(self, sid: str) -> tuple[int, dict[str, Any]]:
        pid = None
        cancel_fn = None
        with _JOBS_LOCK:
            jid = _SESSION_JOB.get(sid)
            if jid and jid in _JOBS:
                _JOBS[jid]["aborted"] = True
                cancel_fn = _JOBS[jid].get("cancel_fn")
                pid = _JOBS[jid].get("pid")
        if callable(cancel_fn):
            try:
                cancel_fn()
            except Exception:
                pass
        elif pid:
            kill_proc_tree(pid)
        return 200, {"ok": True, "aborted": bool(jid)}

    def abort_job(self, jid: str) -> tuple[int, dict[str, Any]]:
        pid = None
        cancel_fn = None
        with _JOBS_LOCK:
            job = _JOBS.get(jid)
            found = bool(job)
            if job:
                job["aborted"] = True
                cancel_fn = job.get("cancel_fn")
                pid = job.get("pid")
        if callable(cancel_fn):
            try:
                cancel_fn()
            except Exception:
                pass
        elif pid:
            kill_proc_tree(pid)
        return 200, {"ok": True, "aborted": found}

    def rename_session(self, sid: str, body: dict[str, Any]) -> tuple[int, dict[str, Any]]:
        title = str(body.get("title") or "").strip()[:80]
        if not title:
            return 400, {"error": "标题为空"}
        self._update_meta(sid, title=title)
        return 200, {"ok": True, "title": title}

    def archive_session(self, sid: str, body: dict[str, Any]) -> tuple[int, dict[str, Any]]:
        arch = bool(body.get("archived", True))
        self._update_meta(sid, archived=arch)
        return 200, {"ok": True, "archived": arch}

    def pin_session(self, sid: str, body: dict[str, Any]) -> tuple[int, dict[str, Any]]:
        pinned = bool(body.get("pinned", True))
        self._update_meta(sid, pinned=pinned)
        return 200, {"ok": True, "pinned": pinned}

    def switch_model(self, sid: str, body: dict[str, Any]) -> tuple[int, dict[str, Any]]:
        try:
            model = validate_model_id(str(body.get("model") or ""))
        except ValueError as exc:
            return 400, {"error": str(exc)}
        if not model:
            return 400, {"error": "模型不能为空"}
        self._update_meta(sid, model=model)
        return 200, {"ok": True, "model": model}

    def switch_effort(self, sid: str, body: dict[str, Any]) -> tuple[int, dict[str, Any]]:
        eff = str(body.get("effort") or "").strip().lower()
        if eff:
            self._update_meta(sid, effort=eff)
        return 200, {"ok": True, "effort": eff}

    @staticmethod
    def _build_models_payload(grouped: dict[str, list[dict[str, str]]]) -> dict[str, Any]:
        if not grouped:
            for prov, mid, lbl in FALLBACK_MODELS:
                grouped.setdefault(prov, []).append({"id": mid, "key": mid, "model": mid, "label": lbl})

        prov_names = {
            "gemini": "Google Gemini",
            "orchestrator": "Orchestrator",
            "claude": "Claude (via Antigravity)",
        }
        groups = [
            {"provider": p, "name": prov_names.get(p, p.title()), "models": grouped[p]}
            for p in ("gemini", "orchestrator", "claude")
            if grouped.get(p)
        ]
        default_m = _cfg("AGY_DEFAULT_MODEL", "").strip() or (groups[0]["models"][0]["id"] if groups else "gemini-4-neon-high")
        return {
            "groups": groups,
            "default": default_m,
            "efforts": [],
            "effort_levels": [],
            "current_effort": "",
        }

    @classmethod
    def _refresh_models_worker(cls, cmd: list[str]) -> None:
        global _MODELS_REFRESHING
        grouped: dict[str, list[dict[str, str]]] = {}
        fetched = False
        if cmd and (Path(cmd[0]).is_file() or shutil.which(cmd[0])):
            try:
                r = subprocess.run(
                    list(cmd) + ["models"],
                    stdin=subprocess.DEVNULL,
                    capture_output=True,
                    text=True,
                    encoding="utf-8",
                    errors="replace",
                    timeout=15.0,
                    creationflags=0x08000000 if os.name == "nt" else 0,
                )
                if r.returncode == 0:
                    for ln in (r.stdout or "").splitlines():
                        ln = ln.strip()
                        if not ln or "\t" not in ln:
                            continue
                        mid, lbl = ln.split("\t", 1)
                        mid, lbl = mid.strip(), lbl.strip()
                        if not mid:
                            continue
                        prov = "claude" if mid.startswith("claude") else ("orchestrator" if "orchestrator" in mid else "gemini")
                        grouped.setdefault(prov, []).append({"id": mid, "key": mid, "model": mid, "label": lbl or mid})
                    fetched = bool(grouped)
            except Exception:
                pass
        with _MODELS_LOCK:
            if fetched:
                _MODELS_CACHE["val"] = cls._build_models_payload(grouped)
                _MODELS_CACHE["t"] = time.time()
                _MODELS_CACHE["fetched"] = True
            else:
                if _MODELS_CACHE.get("val") is None:
                    _MODELS_CACHE["val"] = cls._build_models_payload({})
                # Retry sooner (60s) on failure instead of hammering every request
                _MODELS_CACHE["t"] = time.time() - max(0.0, _MODELS_TTL - 60.0)
            _MODELS_REFRESHING = False

    @classmethod
    def _start_models_refresh(cls, cmd: list[str]) -> None:
        global _MODELS_REFRESHING
        with _MODELS_LOCK:
            if _MODELS_REFRESHING:
                return
            _MODELS_REFRESHING = True
        threading.Thread(
            target=cls._refresh_models_worker,
            args=(list(cmd),),
            daemon=True,
            name="arc-agy-models-refresh",
        ).start()

    def list_models(self) -> tuple[int, dict[str, Any]]:
        now = time.time()
        should_refresh = False
        with _MODELS_LOCK:
            cached = _MODELS_CACHE.get("val")
            age = now - float(_MODELS_CACHE.get("t") or 0.0)
            if cached is not None:
                if age < _MODELS_TTL:
                    return 200, cached
                result = cached
                should_refresh = True
            else:
                result = self._build_models_payload({})
                _MODELS_CACHE["val"] = result
                _MODELS_CACHE["t"] = now
                should_refresh = True
        if should_refresh:
            self._start_models_refresh(_agy_cmd())
        return 200, result

    def list_workspaces(self) -> tuple[int, dict[str, Any]]:
        dirs: list[dict[str, str]] = []
        seen: set[str] = set()

        def _add(p: str) -> None:
            p = (p or "").strip()
            if p and os.path.isdir(p):
                k = os.path.normcase(os.path.abspath(p))
                if k not in seen:
                    seen.add(k)
                    dirs.append({"path": p, "label": Path(p).name or p})

        _add(_default_cwd())
        for h in _agy_homes():
            dbp = h / "conversation_summaries.db"
            if not dbp.is_file():
                continue
            try:
                with closing(sqlite3.connect(sqlite_ro_uri(dbp), uri=True, timeout=4.0)) as conn:
                    rows = conn.execute(
                        "SELECT DISTINCT workspace_uris FROM conversation_summaries WHERE workspace_uris != '' ORDER BY last_modified_time DESC LIMIT 40"
                    ).fetchall()
                for (wu,) in rows:
                    p = _decode_workspace_uris(str(wu or ""))
                    if p:
                        _add(p)
            except Exception:
                pass
        for p in parse_extra_roots(_cfg("EXTRA_ALLOWED_ROOTS", "")):
            _add(str(p))
        _add(str(Path.home()))
        return 200, {"workspaces": dirs[:30], "default": _default_cwd()}

    def session_fingerprint(self, sid: str) -> Any:
        try:
            homes = _agy_homes()
            tf_sig = tuple(
                (
                    stat_sig(h / "brain" / sid / ".system_generated" / "logs" / "transcript_full.jsonl"),
                    stat_sig(h / "brain" / sid / ".system_generated" / "logs" / "transcript.jsonl"),
                )
                for h in homes
            )
            meta_sig = stat_sig(META_FILE)
            db_sigs = tuple(sqlite_sig(h / "conversation_summaries.db") for h in homes)
            row_sig: Any = None
            with _CACHE_LOCK:
                cached = _DB_ROW_FP_CACHE.get(sid)
                if cached is not None and cached[0] == db_sigs:
                    row_sig = cached[1]
                else:
                    cached = None
            if cached is None:
                best_row: Any = None
                best_key: tuple[int, float] | None = None
                for h in homes:
                    dbp = h / "conversation_summaries.db"
                    if not dbp.is_file():
                        continue
                    try:
                        with closing(sqlite3.connect(sqlite_ro_uri(dbp), uri=True, timeout=2.0)) as conn:
                            r = conn.execute(
                                "SELECT status, step_count, last_modified_time, title FROM conversation_summaries WHERE conversation_id=?",
                                (sid,),
                            ).fetchone()
                        if r:
                            rk = (int(r[1] or 0), _parse_ts(r[2]))
                            if best_key is None or rk > best_key:
                                best_key = rk
                                best_row = tuple(r)
                    except Exception:
                        pass
                row_sig = best_row
                with _CACHE_LOCK:
                    _DB_ROW_FP_CACHE[sid] = (db_sigs, row_sig)
                    prune_dict_fifo(_DB_ROW_FP_CACHE, max_size=200)
            return (tf_sig, meta_sig, row_sig)
        except Exception:
            return None

    def sessions_fingerprint(self) -> Any:
        try:
            db_sigs = tuple(sqlite_sig(h / "conversation_summaries.db") for h in _agy_homes())
            return (db_sigs, stat_sig(META_FILE))
        except Exception:
            return None
