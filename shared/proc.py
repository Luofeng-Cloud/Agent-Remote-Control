"""Process and .env utility helpers shared across Agent Remote Control."""

from __future__ import annotations

import collections
import datetime
import json
import os
import re
import secrets
import shutil
import signal
import socket
import subprocess
import threading
import time
from pathlib import Path
from typing import Any

CREATE_NO_WINDOW = getattr(subprocess, "CREATE_NO_WINDOW", 0x08000000)


def popen_extra_kwargs() -> dict[str, Any]:
    """Return platform-safe Popen kwargs so CLI children never share (or kill) gateway's process group."""
    if os.name == "nt":
        return {"creationflags": CREATE_NO_WINDOW}
    return {"start_new_session": True}


def close_proc_pipes(proc: Any) -> None:
    """Close stdin/stdout/stderr pipes if open, ignoring OSError."""
    if proc is None:
        return
    for name in ("stdin", "stdout", "stderr"):
        stream = getattr(proc, name, None)
        if stream is not None:
            try:
                stream.close()
            except OSError:
                pass


def sqlite_ro_uri(db_path: Path) -> str:
    """Build a properly percent-encoded read-only SQLite URI (safe for #, ?, % in paths)."""
    return f"{db_path.resolve().as_uri()}?mode=ro"


def _unique_tmp_path(path: Path) -> Path:
    return path.parent / f".{path.name}.{os.getpid()}.{threading.get_ident()}.{secrets.token_hex(4)}.tmp"


def decode_text(raw: bytes) -> str:
    for enc in ("utf-8-sig", "utf-8"):
        try:
            return raw.decode(enc)
        except UnicodeDecodeError:
            continue
    return raw.decode("gbk", errors="replace")


def parse_env_file(path: Path) -> dict[str, str]:
    out: dict[str, str] = {}
    if not path.is_file():
        return out
    try:
        text = decode_text(path.read_bytes())
    except OSError:
        return out
    for line in text.splitlines():
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        k, v = line.split("=", 1)
        k = k.strip()
        v = v.strip()
        if len(v) >= 2 and ((v[0] == v[-1] == '"') or (v[0] == v[-1] == "'")):
            v = v[1:-1]
        if k:
            out[k] = v
    return out


def kill_proc_tree(pid: int) -> bool:
    if pid <= 0:
        return False
    if os.name == "nt":
        try:
            r = subprocess.run(
                ["taskkill", "/F", "/T", "/PID", str(pid)],
                capture_output=True,
                timeout=10,
                creationflags=CREATE_NO_WINDOW,
            )
            return r.returncode == 0
        except Exception:
            return False
    try:
        try:
            pgid = os.getpgid(pid)
            if pgid != os.getpgrp():
                os.killpg(pgid, signal.SIGKILL)
            else:
                os.kill(pid, signal.SIGKILL)
        except Exception:
            os.kill(pid, signal.SIGKILL)
        return True
    except OSError:
        return False


def pid_alive(pid: int) -> bool:
    if pid <= 0:
        return False
    if os.name == "nt":
        try:
            r = subprocess.run(
                ["tasklist", "/FI", f"PID eq {pid}", "/NH"],
                capture_output=True,
                timeout=8,
                creationflags=CREATE_NO_WINDOW,
            )
            out = decode_text(r.stdout or b"")
            pat = re.compile(rf"(?<!\d){pid}(?!\d)")
            for line in out.splitlines():
                s = line.strip()
                if not s or s.startswith("INFO:") or s.startswith("信息:"):
                    continue
                if pat.search(s):
                    return True
            return False
        except Exception:
            return False
    try:
        os.kill(pid, 0)
        return True
    except OSError:
        return False


def atomic_write_json(path: Path, data: Any) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = _unique_tmp_path(path)
    try:
        tmp.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
        tmp.replace(path)
    except Exception:
        try:
            tmp.unlink(missing_ok=True)
        except OSError:
            pass
        raise


def read_json_safe(path: Path, default: Any = None) -> Any:
    if not path.is_file():
        return default
    try:
        return json.loads(decode_text(path.read_bytes()))
    except Exception:
        return default


def now_ts() -> float:
    return time.time()


def upsert_env_kv(env_path: Path, updates: dict[str, str]) -> None:
    """Atomically update or append key=value entries in a .env file, preserving comments."""
    if not updates:
        return
    clean_updates = {str(k).strip(): str(v).replace("\r", "").replace("\n", "") for k, v in updates.items() if str(k).strip()}
    if not clean_updates:
        return
    env_path.parent.mkdir(parents=True, exist_ok=True)
    lines: list[str] = []
    if env_path.is_file():
        lines = decode_text(env_path.read_bytes()).splitlines()

    seen: set[str] = set()
    new_lines: list[str] = []
    for line in lines:
        matched_key = None
        for k in clean_updates:
            if re.match(rf"^\s*{re.escape(k)}\s*=", line):
                matched_key = k
                break
        if matched_key is not None:
            if matched_key not in seen:
                new_lines.append(f"{matched_key}={clean_updates[matched_key]}")
                seen.add(matched_key)
        else:
            new_lines.append(line)

    for k, v in clean_updates.items():
        if k not in seen:
            new_lines.append(f"{k}={v}")

    tmp = _unique_tmp_path(env_path)
    try:
        tmp.write_text("\n".join(new_lines) + "\n", encoding="utf-8")
        tmp.replace(env_path)
    except Exception:
        try:
            tmp.unlink(missing_ok=True)
        except OSError:
            pass
        raise


def tcp_port_open(host: str, port: int, timeout: float = 0.25) -> bool:
    """Return True if a TCP port on host accepts connections within timeout."""
    try:
        with socket.create_connection((host, port), timeout=timeout):
            return True
    except OSError:
        return False


def find_tailscale_bin() -> str | None:
    """Find Tailscale CLI binary across Windows, macOS, and Linux."""
    found = shutil.which("tailscale")
    if found:
        return found
    cands = [
        Path(r"C:\Program Files\Tailscale\tailscale.exe"),
        Path(r"C:\Program Files (x86)\Tailscale\tailscale.exe"),
        Path("/Applications/Tailscale.app/Contents/MacOS/Tailscale"),
        Path("/opt/homebrew/bin/tailscale"),
        Path("/usr/local/bin/tailscale"),
        Path("/usr/bin/tailscale"),
    ]
    for c in cands:
        try:
            if c.is_file():
                return str(c)
        except OSError:
            continue
    return None


def detect_tailscale_status(timeout: float = 3.5) -> dict[str, Any]:
    """Inspect Tailscale CLI availability, login state, and Self.DNSName."""
    ts_bin = find_tailscale_bin()
    info: dict[str, Any] = {
        "installed": bool(ts_bin),
        "bin": ts_bin or "",
        "logged_in": False,
        "backend_state": "",
        "host": "",
        "login_name": "",
    }
    if not ts_bin:
        return info
    try:
        kw: dict[str, Any] = {
            "capture_output": True,
            "text": True,
            "encoding": "utf-8",
            "errors": "replace",
            "timeout": timeout,
        }
        if os.name == "nt":
            kw["creationflags"] = CREATE_NO_WINDOW
        r = subprocess.run([ts_bin, "status", "--json"], **kw)
        if r.returncode != 0 or not r.stdout:
            return info
        data = json.loads(r.stdout)
        backend_state = str(data.get("BackendState") or "")
        self_obj = data.get("Self") if isinstance(data.get("Self"), dict) else {}
        dns = str(self_obj.get("DNSName") or "").strip().rstrip(".")
        uid = str(self_obj.get("UserID") or "")
        users_map = data.get("User") if isinstance(data.get("User"), dict) else {}
        user_obj = users_map.get(uid) if (uid and isinstance(users_map.get(uid), dict)) else {}
        info["backend_state"] = backend_state
        info["host"] = dns
        info["login_name"] = str(user_obj.get("LoginName") or "").strip()
        info["logged_in"] = (backend_state == "Running") and bool(dns)
        return info
    except Exception:
        return info


def detect_tailscale_host(timeout: float = 3.5) -> str:
    """Query `tailscale status --json` and return Self.DNSName (without trailing dot), or ''."""
    return str(detect_tailscale_status(timeout=timeout).get("host") or "")


def parse_extra_roots(raw: str) -> list[Path]:
    """Parse EXTRA_ALLOWED_ROOTS separated by ';', ',', or os.pathsep into existing directories."""
    if not raw:
        return []
    parts = [p.strip() for p in re.split(r"[;,\r\n]+", raw) if p.strip()]
    if os.pathsep not in (";", ",") and os.pathsep in raw and len(parts) == 1:
        parts = [p.strip() for p in raw.split(os.pathsep) if p.strip()]
    out: list[Path] = []
    seen: set[str] = set()
    for part in parts:
        try:
            rp = Path(part).expanduser().resolve()
            if rp.is_dir():
                k = os.path.normcase(str(rp))
                if k not in seen:
                    seen.add(k)
                    out.append(rp)
        except OSError:
            continue
    return out


def prune_dict_fifo(cache: dict[Any, Any], max_size: int = 100) -> None:
    """Evict oldest entries (insertion order) when a bounded cache exceeds max_size."""
    while len(cache) > max_size:
        try:
            cache.pop(next(iter(cache)))
        except StopIteration:
            break


def prune_jobs_dict(
    jobs: dict[str, dict[str, Any]],
    max_age: float = 3600.0,
    max_size: int = 100,
) -> None:
    """Evict completed/errored jobs older than max_age or beyond max_size (caller holds lock)."""
    now = time.time()
    active_states = ("running", "queued")
    stale = [
        jid
        for jid, j in jobs.items()
        if j.get("status") not in active_states
        and now - float(
            j.get("ended_at")
            or j.get("finished_at")
            or j.get("started_at")
            or j.get("created_at")
            or 0.0
        ) > max_age
    ]
    for jid in stale:
        jobs.pop(jid, None)
    if len(jobs) > max_size:
        for jid in list(jobs.keys()):
            if len(jobs) <= max_size:
                break
            if jobs[jid].get("status") not in active_states:
                jobs.pop(jid, None)


_CMD_JS_SHIM_RE = re.compile(
    r"""(?i)["']?(?:%~dp0|%dp0%)\\?([^\r\n"'&|<>]+?\.(?:m?c?js))["']?"""
)
_MODEL_FORBIDDEN_CHARS = set('&|<> ;$`"\'%^!\r\n\t\0')


def resolve_cli_cmd(bin_path: str, node_bin: str = "") -> list[str]:
    """Conservatively resolve a Windows npm/pnpm/yarn `.cmd`/`.bat` shim to `[node, script.js]`.

    Falls back cleanly to `[bin_path]` if the platform is not Windows, the suffix is
    not `.cmd`/`.bat`, no local JS entry is detected, or neither the JS file nor `node`
    exists.
    """
    if not bin_path:
        return [bin_path]
    if os.name != "nt":
        return [bin_path]
    try:
        p = Path(bin_path)
        if p.suffix.lower() not in (".cmd", ".bat") or not p.is_file():
            return [bin_path]
        if p.stat().st_size > 8192:
            return [bin_path]
        text = decode_text(p.read_bytes())
    except OSError:
        return [bin_path]

    cmd_dir = p.resolve().parent
    js_path: Path | None = None
    for m in _CMD_JS_SHIM_RE.finditer(text):
        rel = m.group(1).strip().replace("/", "\\").lstrip("\\")
        if not rel or "%" in rel:
            continue
        cand = (cmd_dir / rel).resolve()
        try:
            if cand.is_file():
                js_path = cand
                break
        except OSError:
            continue
    if js_path is None:
        return [bin_path]

    node_exe = ""
    candidates: list[str] = []
    if node_bin:
        candidates.append(node_bin)
    sibling_node = cmd_dir / "node.exe"
    if sibling_node.is_file():
        candidates.append(str(sibling_node))
    which_node = shutil.which("node")
    if which_node:
        candidates.append(which_node)
    for c in candidates:
        try:
            cp = Path(c)
            if cp.is_file():
                node_exe = str(cp)
                break
        except OSError:
            continue
    if not node_exe:
        return [bin_path]
    return [node_exe, str(js_path)]


def validate_model_id(model: str) -> str:
    """Validate a model identifier before passing it to CLI flags or persistence."""
    s = str(model or "").strip()
    if not s:
        return ""
    if len(s) > 200 or s.startswith("-"):
        raise ValueError("无效的模型名称")
    for ch in s:
        o = ord(ch)
        if o < 32 or o == 127 or ch.isspace() or ch in _MODEL_FORBIDDEN_CHARS:
            raise ValueError("无效的模型名称")
    return s


def feed_stdin_async(proc: Any, payload: bytes) -> threading.Thread:
    """Write `payload` to `proc.stdin` on a daemon thread and close stdin cleanly."""
    def _writer() -> None:
        stream = getattr(proc, "stdin", None)
        if stream is None:
            return
        try:
            if payload:
                stream.write(payload)
                stream.flush()
        except (BrokenPipeError, OSError, ValueError):
            pass
        finally:
            try:
                stream.close()
            except (BrokenPipeError, OSError, ValueError):
                pass

    t = threading.Thread(target=_writer, daemon=True)
    t.start()
    return t


def drain_stream_bounded(
    stream: Any,
    maxlen: int = 60,
) -> tuple[collections.deque[str], threading.Thread]:
    """Drain non-empty stripped lines from a text/binary stream into a bounded deque."""
    buf: collections.deque[str] = collections.deque(maxlen=max(1, int(maxlen)))

    def _drain() -> None:
        if stream is None:
            return
        try:
            for raw in stream:
                if isinstance(raw, (bytes, bytearray)):
                    line = decode_text(bytes(raw)).strip()
                else:
                    line = str(raw).strip()
                if line:
                    buf.append(line)
        except Exception:
            pass

    t = threading.Thread(target=_drain, daemon=True)
    t.start()
    return buf, t


def parse_ts(val: Any) -> float:
    """Safely parse epoch seconds/milliseconds, numeric strings, or ISO-8601 timestamps."""
    if val is None or val == "" or isinstance(val, bool):
        return 0.0
    if isinstance(val, (int, float)):
        num = float(val)
        if num != num or num in (float("inf"), float("-inf")):
            return 0.0
        return num / 1000.0 if abs(num) > 1e12 else num
    if isinstance(val, str):
        s = val.strip()
        if not s:
            return 0.0
        try:
            num = float(s)
            if num != num or num in (float("inf"), float("-inf")):
                return 0.0
            return num / 1000.0 if abs(num) > 1e12 else num
        except ValueError:
            pass
        try:
            iso = s[:-1] + "+00:00" if s.endswith(("Z", "z")) else s
            dt = datetime.datetime.fromisoformat(iso)
            if dt.tzinfo is None:
                dt = dt.replace(tzinfo=datetime.timezone.utc)
            return dt.timestamp()
        except ValueError:
            return 0.0
    return 0.0
