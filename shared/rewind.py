"""Shared safe-backup and atomic-write helpers for conversation rewind."""

from __future__ import annotations

import json
import os
import re
import secrets
import shutil
import threading
import time
from pathlib import Path
from typing import Any

BACKUP_DIR = Path(__file__).resolve().parent.parent / "data" / "rewind_backups"


def _safe_name(raw: str) -> str:
    cleaned = re.sub(r"[^A-Za-z0-9._-]+", "_", raw or "")
    return (cleaned or "session")[:64]


def _prune_backups(max_files: int = 50) -> None:
    try:
        if not BACKUP_DIR.is_dir():
            return
        files = sorted(
            (p for p in BACKUP_DIR.iterdir() if p.is_file()),
            key=lambda p: p.stat().st_mtime,
            reverse=True,
        )
        for old in files[max_files:]:
            try:
                old.unlink(missing_ok=True)
            except OSError:
                pass
    except OSError:
        pass


def backup_file(agent: str, sid: str, src: Path, label: str = "") -> Path | None:
    try:
        BACKUP_DIR.mkdir(parents=True, exist_ok=True)
        stamp = f"{int(time.time() * 1000)}_{secrets.token_hex(3)}"
        tag = _safe_name(label)
        dest = BACKUP_DIR / f"{_safe_name(agent)}_{_safe_name(sid)}_{stamp}{tag}{src.suffix or '.bak'}"
        shutil.copy2(src, dest)
        _prune_backups()
        return dest
    except OSError:
        return None


def backup_json(agent: str, sid: str, data: Any) -> Path | None:
    try:
        BACKUP_DIR.mkdir(parents=True, exist_ok=True)
        stamp = f"{int(time.time() * 1000)}_{secrets.token_hex(3)}"
        dest = BACKUP_DIR / f"{_safe_name(agent)}_{_safe_name(sid)}_{stamp}_rows.json"
        dest.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
        _prune_backups()
        return dest
    except OSError:
        return None


def atomic_write_lines(path: Path, lines: list[str]) -> None:
    tmp = path.with_name(f".{path.name}.{os.getpid()}.{threading.get_ident()}.{secrets.token_hex(4)}.tmp")
    content = "\n".join(lines) + ("\n" if lines else "")
    try:
        with tmp.open("w", encoding="utf-8", newline="\n") as f:
            f.write(content)
            f.flush()
            try:
                os.fsync(f.fileno())
            except OSError:
                pass
        os.replace(tmp, path)
    except Exception:
        try:
            tmp.unlink(missing_ok=True)
        except OSError:
            pass
        raise
