"""Process and .env utility helpers shared across Agent Remote Control."""

from __future__ import annotations

import json
import os
import re
import shutil
import signal
import socket
import subprocess
import time
from pathlib import Path
from typing import Any

CREATE_NO_WINDOW = getattr(subprocess, "CREATE_NO_WINDOW", 0x08000000)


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
                text=True,
                encoding="utf-8",
                errors="replace",
                timeout=10,
                creationflags=CREATE_NO_WINDOW,
            )
            return r.returncode == 0
        except Exception:
            return False
    try:
        try:
            pgid = os.getpgid(pid)
            os.killpg(pgid, signal.SIGKILL)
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
                text=True,
                encoding="utf-8",
                errors="replace",
                timeout=8,
                creationflags=CREATE_NO_WINDOW,
            )
            return str(pid) in (r.stdout or "")
        except Exception:
            return False
    try:
        os.kill(pid, 0)
        return True
    except OSError:
        return False


def atomic_write_json(path: Path, data: Any) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(path.suffix + ".tmp")
    tmp.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
    tmp.replace(path)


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

    tmp = env_path.with_suffix(".env.tmp")
    tmp.write_text("\n".join(new_lines) + "\n", encoding="utf-8")
    tmp.replace(env_path)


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
        dns = ((data.get("Self") or {}).get("DNSName") or "").strip().rstrip(".")
        info["backend_state"] = backend_state
        info["host"] = dns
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
