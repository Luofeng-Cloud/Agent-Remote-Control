"""Hermes Agent adapter for ARC 2.1 (SQLite + Hermes CLI)."""

from __future__ import annotations

from collections import deque
from contextlib import closing
import json
import os
import re
import secrets
import shutil
import sqlite3
import struct
import subprocess
import sys
import threading
import time
import urllib.parse
from pathlib import Path
from typing import Any

from .base import BaseAdapter, is_live_already_persisted, sqlite_sig, stat_sig
from shared.events import EVENT_BUS
from shared.files import register_allowed_files
from shared.paths import build_file_entry, extract_files_from_value, extract_paths_from_text
from shared.proc import (
    close_proc_pipes,
    kill_proc_tree,
    parse_env_file,
    popen_extra_kwargs,
    prune_dict_fifo,
    prune_jobs_dict,
    sqlite_ro_uri,
    validate_model_id,
)
from shared.rewind import backup_json

ARC2_ROOT = Path(__file__).resolve().parent.parent
LOCAL_ENV = ARC2_ROOT / ".env"

MAX_JOBS = 3
_JOBS_LOCK = threading.Lock()
_JOBS: dict[str, dict[str, Any]] = {}
_SESSION_JOB: dict[str, str] = {}
_SESSION_QUEUE: dict[str, list[str]] = {}
_CLAIMED_SIDS: set[str] = set()
_LIVE_BUFFERS: dict[str, dict[str, Any]] = {}
_SESSION_EFFORT: dict[str, str] = {}
_PREFS_LOCK = threading.Lock()
_PREFS_CACHE: dict[str, Any] = {"t": 0.0, "fp": None, "data": None}
_PREFS_REFRESHING = False
_FP_LOCK = threading.Lock()
_SESSION_FP_CACHE: dict[str, tuple[Any, Any]] = {}


def _cfg(key: str, default: str = "") -> str:
    v = parse_env_file(LOCAL_ENV).get(key)
    if v:
        return v
    return os.environ.get(key) or default


def _default_effort() -> str:
    return str(_read_desktop_prefs().get("effort") or "max")


def _hermes_home() -> Path:
    local_app = os.environ.get("LOCALAPPDATA", "")
    default_home = (Path(local_app) / "hermes") if local_app else (Path.home() / ".hermes")
    return Path(_cfg("HERMES_HOME", str(default_home))).expanduser().resolve()


def _hermes_bin() -> Path:
    env_bin = _cfg("HERMES_BIN", "").strip()
    if env_bin:
        cand = Path(env_bin).expanduser()
        if cand.is_file():
            return cand
    found = shutil.which("hermes")
    if found:
        return Path(found)
    local_app = os.environ.get("LOCALAPPDATA", "")
    cands = []
    if local_app:
        cands.extend([
            Path(local_app) / "hermes" / "hermes-agent" / "venv" / "Scripts" / "hermes.exe",
            Path(local_app) / "hermes" / "bin" / "hermes.exe",
        ])
    cands.extend([
        Path.home() / ".hermes" / "venv" / "bin" / "hermes",
        Path.home() / ".local" / "bin" / "hermes",
        Path("/opt/homebrew/bin/hermes"),
        Path("/usr/local/bin/hermes"),
    ])
    for c in cands:
        if c.is_file():
            return c
    return cands[0]


def _model_display_name(model: str) -> str:
    base = model.rsplit("/", 1)[-1]
    base = re.sub(r"-\d{8}$", "", base)
    words = base.replace("-", " ").replace("_", " ").split()
    out = []
    for w in words:
        w = re.sub(r"\b(a?)(\d+(?:\.\d+)?)b\b", lambda m: m.group(1).upper() + m.group(2) + "B", w, flags=re.I)
        out.append(w[:1].upper() + w[1:] if w else w)
    titled = " ".join(out)
    return re.sub(r"\bMimo\b", "MiMo", titled) or model


# ---- Desktop Electron LevelDB preferences reader (read-only) ----

def _varint(data: bytes, i: int) -> tuple[int, int]:
    v, shift = 0, 0
    while True:
        if i >= len(data):
            raise ValueError("varint overflow")
        b = data[i]
        i += 1
        v |= (b & 0x7F) << shift
        if not (b & 0x80):
            return v, i
        shift += 7


def _snappy_dec(data: bytes) -> bytes:
    _, i = _varint(data, 0)
    out = bytearray()
    while i < len(data):
        tag = data[i]
        i += 1
        t = tag & 3
        if t == 0:
            l = tag >> 2
            if l < 60:
                ln = l + 1
            else:
                nb = l - 59
                ln = int.from_bytes(data[i:i + nb], "little") + 1
                i += nb
            out += data[i:i + ln]
            i += ln
        else:
            if t == 1:
                ln = ((tag >> 2) & 7) + 4
                off = ((tag >> 5) << 8) | data[i]
                i += 1
            elif t == 2:
                ln = (tag >> 2) + 1
                off = int.from_bytes(data[i:i + 2], "little")
                i += 2
            else:
                ln = (tag >> 2) + 1
                off = int.from_bytes(data[i:i + 4], "little")
                i += 4
            start = len(out) - off
            if start < 0:
                raise ValueError("snappy bad offset")
            for k in range(ln):
                out.append(out[start + k])
    return bytes(out)


def _ldb_entries(path: Path) -> dict[bytes, tuple[int, bytes | None]]:
    data = path.read_bytes()
    if len(data) < 48:
        return {}
    footer = data[-48:]
    try:
        _, i = _varint(footer, 0)
        _, i = _varint(footer, i)
        io, i = _varint(footer, i)
        isz, i = _varint(footer, i)
    except ValueError:
        return {}

    def read_block(off: int, size: int) -> bytes:
        seg = data[off:off + size + 5]
        body, typ = seg[:size], seg[size] if len(seg) > size else 0
        return _snappy_dec(body) if typ == 1 else body

    def parse_block(bl: bytes) -> list[tuple[bytes, bytes]]:
        if len(bl) < 4:
            return []
        n = struct.unpack("<I", bl[-4:])[0]
        roff = len(bl) - 4 - 4 * n
        out: list[tuple[bytes, bytes]] = []
        i, prev = 0, b""
        while 0 <= i < roff:
            try:
                shared, i = _varint(bl, i)
                nonshared, i = _varint(bl, i)
                vlen, i = _varint(bl, i)
            except ValueError:
                break
            key = prev[:shared] + bl[i:i + nonshared]
            i += nonshared
            val = bl[i:i + vlen]
            i += vlen
            out.append((key, val))
            prev = key
        return out

    result: dict[bytes, tuple[int, bytes | None]] = {}
    try:
        idx = read_block(io, isz)
        for _, handle in parse_block(idx):
            off, j = _varint(handle, 0)
            size, j = _varint(handle, j)
            for k, v in parse_block(read_block(off, size)):
                if len(k) < 8:
                    continue
                user, tail = k[:-8], k[-8:]
                packed = struct.unpack("<Q", tail)[0]
                seq, typ = packed >> 8, packed & 0xFF
                if typ in (0, 1):
                    old = result.get(user)
                    if old is None or seq >= old[0]:
                        result[user] = (seq, v if typ == 1 else None)
    except Exception:
        pass
    return result


def _ldb_log_entries(path: Path) -> dict[bytes, tuple[int, bytes | None]]:
    data = path.read_bytes()
    block_sz = 32768
    result: dict[bytes, tuple[int, bytes | None]] = {}
    pos, frag = 0, b""

    def eat_batch(rec: bytes) -> None:
        if len(rec) < 12:
            return
        base_seq = struct.unpack("<Q", rec[0:8])[0]
        cnt = struct.unpack("<I", rec[8:12])[0]
        i = 12
        for entry_idx in range(cnt):
            if i >= len(rec):
                return
            typ = rec[i]
            i += 1
            try:
                klen, i = _varint(rec, i)
                if i + klen > len(rec):
                    return
                key = rec[i:i + klen]
                i += klen
                val: bytes | None = None
                if typ == 1:
                    vlen, i = _varint(rec, i)
                    if i + vlen > len(rec):
                        return
                    val = rec[i:i + vlen]
                    i += vlen
                elif typ != 0:
                    return
            except ValueError:
                return
            seq = base_seq + entry_idx
            old = result.get(key)
            if old is None or seq >= old[0]:
                result[key] = (seq, val)

    while pos + 7 <= len(data):
        blk_end = (pos // block_sz + 1) * block_sz
        if pos + 7 > blk_end:
            pos = blk_end
            continue
        _, ln, typ = struct.unpack("<IHB", data[pos:pos + 7])
        if ln == 0 and typ == 0:
            pos = blk_end
            continue
        if pos + 7 + ln > min(blk_end, len(data)):
            break
        rec = data[pos + 7:pos + 7 + ln]
        pos += 7 + ln
        if typ == 1:
            eat_batch(rec)
        elif typ == 2:
            frag = rec
        elif typ == 3:
            frag += rec
        elif typ == 4:
            eat_batch(frag + rec)
            frag = b""
    return result


def _hermes_desktop_leveldb_dir() -> Path | None:
    if sys.platform == "darwin":
        return Path.home() / "Library" / "Application Support" / "Hermes" / "Local Storage" / "leveldb"
    if os.name == "nt":
        appdata = os.environ.get("APPDATA", "").strip()
        return (Path(appdata) / "Hermes" / "Local Storage" / "leveldb") if appdata else None
    xdg_cfg = os.environ.get("XDG_CONFIG_HOME", "").strip() or str(Path.home() / ".config")
    return Path(xdg_cfg) / "Hermes" / "Local Storage" / "leveldb"


def _leveldb_fingerprint(ls_dir: Path) -> tuple[tuple[str, int, int], ...]:
    items: list[tuple[str, int, int]] = []
    try:
        for f in sorted(ls_dir.iterdir()):
            if f.suffix in (".ldb", ".log"):
                try:
                    st = f.stat()
                    items.append((f.name, st.st_mtime_ns, st.st_size))
                except OSError:
                    continue
    except OSError:
        return ()
    return tuple(items)


def _parse_desktop_prefs(ls_dir: Path) -> dict[str, Any]:
    out: dict[str, Any] = {"visible": [], "effort": "", "favorites": [], "ok": False}
    entries: dict[bytes, tuple[int, bytes | None]] = {}
    try:
        for f in sorted(ls_dir.iterdir()):
            try:
                part = _ldb_entries(f) if f.suffix == ".ldb" else (_ldb_log_entries(f) if f.suffix == ".log" else {})
                for k, sv in part.items():
                    if k not in entries or sv[0] >= entries[k][0]:
                        entries[k] = sv
            except Exception:
                continue
    except OSError:
        return out
    want = {
        b"hermes.desktop.visible-models": "visible",
        b"hermes.desktop.composer.reasoning-effort": "effort",
        b"hermes.desktop.favorite-models": "favorites",
    }
    chosen: dict[str, tuple[int, bytes | None]] = {}
    for key, (seq, val) in entries.items():
        name = next((v for k, v in want.items() if key.endswith(k)), None)
        if name and (name not in chosen or seq >= chosen[name][0]):
            chosen[name] = (seq, val)
    for name, (_, val) in chosen.items():
        if val is None:
            continue
        text = val.decode("utf-8", "replace").lstrip("\x01")
        try:
            if name == "effort":
                out[name] = text.strip().lower()
            else:
                arr = json.loads(text)
                if isinstance(arr, list):
                    out[name] = [x for x in arr if isinstance(x, str)]
            out["ok"] = True
        except Exception:
            continue
    return out


def _refresh_desktop_prefs_worker(ls_dir: Path) -> None:
    global _PREFS_REFRESHING
    try:
        fp = _leveldb_fingerprint(ls_dir)
        data = _parse_desktop_prefs(ls_dir)
        with _PREFS_LOCK:
            _PREFS_CACHE["data"] = data
            _PREFS_CACHE["fp"] = fp
            _PREFS_CACHE["t"] = time.time()
    finally:
        with _PREFS_LOCK:
            _PREFS_REFRESHING = False


def _start_desktop_prefs_refresh(ls_dir: Path) -> None:
    global _PREFS_REFRESHING
    with _PREFS_LOCK:
        if _PREFS_REFRESHING:
            return
        _PREFS_REFRESHING = True
    threading.Thread(
        target=_refresh_desktop_prefs_worker,
        args=(ls_dir,),
        daemon=True,
        name="hermes-prefs-refresh",
    ).start()


def _read_desktop_prefs(ttl: float = 60.0) -> dict[str, Any]:
    out: dict[str, Any] = {"visible": [], "effort": "", "favorites": [], "ok": False}
    ls_dir = _hermes_desktop_leveldb_dir()
    if ls_dir is None or not ls_dir.is_dir():
        return out
    now = time.time()
    with _PREFS_LOCK:
        cached = _PREFS_CACHE.get("data")
        cached_t = float(_PREFS_CACHE.get("t") or 0.0)
        cached_fp = _PREFS_CACHE.get("fp")
    if cached is not None:
        if now - cached_t < ttl:
            return cached
        cur_fp = _leveldb_fingerprint(ls_dir)
        if cur_fp == cached_fp:
            with _PREFS_LOCK:
                _PREFS_CACHE["t"] = time.time()
            return cached
        _start_desktop_prefs_refresh(ls_dir)
        return cached
    _start_desktop_prefs_refresh(ls_dir)
    return out


class HermesAdapter(BaseAdapter):
    id = "hermes"
    label = "Hermes"
    short_name = "Hermes"
    badge = "Agent · SQLite"
    accent = "#4f6ef7"
    icon_path = "icons/hermes.png"

    def active_session_ids(self) -> set[str]:
        with _JOBS_LOCK:
            sids = set(_SESSION_JOB.keys())
            for qkey, q in _SESSION_QUEUE.items():
                if q and not qkey.startswith("new-"):
                    sids.add(qkey)
            return sids

    def capabilities(self) -> dict[str, Any]:
        return {
            "models": True,
            "effort": True,
            "workspaces": False,
            "rename": True,
            "archive": False,
            "pin": False,
            "rewind": True,
            "upload_file": True,
            "upload_image": True,
            "filters": [
                {"id": "chats", "label": "活跃会话"},
                {"id": "local", "label": "桌面 / 本地"},
                {"id": "archived", "label": "已归档"},
                {"id": "all", "label": "全部"},
            ],
        }

    def health_info(self) -> dict[str, Any]:
        db_ok = (_hermes_home() / "state.db").is_file()
        bin_ok = _hermes_bin().is_file()
        if not bin_ok:
            return {
                "ok": False,
                "db": db_ok,
                "bin": False,
                "error": "未检测到 Hermes CLI（请安装 Hermes Agent 或在 .env 中设置 HERMES_BIN）",
            }
        if not db_ok:
            return {
                "ok": False,
                "db": False,
                "bin": True,
                "error": "未检测到 Hermes state.db（请至少初始化一次会话或检查 HERMES_HOME）",
            }
        return {"ok": True, "db": True, "bin": True}

    def extra_file_roots(self) -> list[Path]:
        roots: list[Path] = [_hermes_home() / "media", _hermes_home() / "workspace"]
        seen = {os.path.normcase(str(r)) for r in roots}
        db_p = _hermes_home() / "state.db"
        if db_p.is_file():
            try:
                with closing(self._db_ro()) as conn:
                    rows = conn.execute("SELECT DISTINCT cwd FROM sessions WHERE cwd IS NOT NULL AND cwd != '' ORDER BY started_at DESC LIMIT 20").fetchall()
                for r in rows:
                    p = Path(r["cwd"])
                    if p.is_dir():
                        k = os.path.normcase(str(p.resolve()))
                        if k not in seen:
                            seen.add(k)
                            roots.append(p)
            except Exception:
                pass
        return roots

    def _db(self) -> sqlite3.Connection:
        db_p = _hermes_home() / "state.db"
        conn = sqlite3.connect(str(db_p), timeout=10, check_same_thread=False)
        conn.row_factory = sqlite3.Row
        return conn

    def _db_ro(self) -> sqlite3.Connection:
        db_p = _hermes_home() / "state.db"
        conn = sqlite3.connect(sqlite_ro_uri(db_p), uri=True, timeout=10, check_same_thread=False)
        conn.row_factory = sqlite3.Row
        return conn

    def _row_to_msg(self, row: sqlite3.Row) -> dict[str, Any]:
        tcs = None
        raw_tc = row["tool_calls"]
        tool_file_paths: list[str] = []
        if raw_tc:
            try:
                parsed = json.loads(raw_tc)
                tcs = []
                for tc in parsed:
                    fn = tc.get("function") or {}
                    tname = tc.get("name") or fn.get("name") or tc.get("tool_name") or "tool"
                    raw_args = fn.get("arguments") or tc.get("arguments") or tc.get("input") or ""
                    if isinstance(raw_args, str):
                        try:
                            args_obj = json.loads(raw_args)
                        except Exception:
                            args_obj = raw_args
                    else:
                        args_obj = raw_args
                    for p in extract_files_from_value(args_obj):
                        if p not in tool_file_paths:
                            tool_file_paths.append(p)
                    arg_str = raw_args if isinstance(raw_args, str) else json.dumps(raw_args, ensure_ascii=False)
                    tcs.append({"name": tname, "arguments": arg_str[:400]})
            except Exception:
                tcs = None

        role = row["role"]
        content = row["content"] or ""
        if content and role != "tool":
            for p in extract_paths_from_text(content):
                if p not in tool_file_paths:
                    tool_file_paths.append(p)

        files: list[dict[str, Any]] = []
        if role != "tool" and tool_file_paths:
            seen_fp: set[str] = set()
            for p in tool_file_paths:
                entry = build_file_entry(p)
                if entry and entry["path"] not in seen_fp:
                    seen_fp.add(entry["path"])
                    files.append(entry)
            if files:
                register_allowed_files([f["path"] for f in files])

        out = {
            "id": row["id"],
            "role": row["role"],
            "content": content,
            "reasoning": row["reasoning"],
            "tool_name": row["tool_name"],
            "tool_calls": tcs,
            "files": files,
            "timestamp": row["timestamp"],
            "display_kind": row["display_kind"] if "display_kind" in row.keys() else None,
        }
        if role == "user":
            out["rewind_token"] = f"msg:{row['id']}"
        return out

    def list_sessions(self, query: str = "", filter_key: str = "") -> tuple[int, dict[str, Any]]:
        db_p = _hermes_home() / "state.db"
        if not db_p.is_file():
            return 200, {"sessions": []}
        limit = 100
        where = ["1=1"]
        params: list[Any] = []
        fk = (filter_key or "").strip().lower()
        if fk == "archived":
            where.append("COALESCE(s.archived, 0) = 1")
        elif fk == "local":
            where.append("COALESCE(s.hidden, 0) = 0")
            where.append("COALESCE(s.archived, 0) = 0")
            where.append("s.source IN ('local', 'desktop', 'gui', 'cli', 'tui')")
        elif fk != "all":
            where.append("COALESCE(s.hidden, 0) = 0")
            where.append("COALESCE(s.archived, 0) = 0")
            where.append("s.source NOT IN ('cron', 'oneshot', 'subagent', 'kanban', 'acp', 'tool')")
        if query:
            like = f"%{query}%"
            where.append(
                "(COALESCE(s.title,'') LIKE ? OR s.id LIKE ? "
                "OR EXISTS(SELECT 1 FROM messages m WHERE m.session_id=s.id AND m.content LIKE ?))"
            )
            params += [like, like, like]
        sql = f"""
            SELECT s.id, s.source, s.model, s.title, s.started_at, s.cwd,
                   COALESCE(s.pinned, 0) AS pinned,
                   COALESCE(s.archived, 0) AS archived,
                   COALESCE(MAX(m.timestamp), s.last_activity_at, s.started_at) AS last_activity_at,
                   COALESCE(s.message_count, 0) AS message_count,
                   (SELECT SUBSTR(m2.content, 1, 140) FROM messages m2
                    WHERE m2.session_id = s.id AND m2.role = 'user'
                    ORDER BY m2.id ASC LIMIT 1) AS first_user
            FROM sessions s
            LEFT JOIN messages m ON m.session_id = s.id
            WHERE {' AND '.join(where)}
            GROUP BY s.id
            ORDER BY COALESCE(s.pinned, 0) DESC, last_activity_at DESC
            LIMIT ?
        """
        with closing(self._db_ro()) as conn:
            rows = conn.execute(sql, (*params, limit)).fetchall()
        with _JOBS_LOCK:
            active_jobs = dict(_SESSION_JOB)
            effort_snap = dict(_SESSION_EFFORT)
        default_eff = _default_effort()
        sessions = []
        for r in rows:
            fu = (r["first_user"] or "").strip()
            fu_line = fu.splitlines()[0][:45] if fu else ""
            jid = active_jobs.get(r["id"])
            sessions.append({
                "id": r["id"],
                "title": r["title"] or fu_line or r["id"][:12],
                "source": r["source"] or "local",
                "model": r["model"] or "",
                "effort": effort_snap.get(r["id"]) or default_eff,
                "cwd": r["cwd"] or str(_hermes_home()),
                "pinned": bool(r["pinned"]),
                "archived": bool(r["archived"]),
                "last_activity_at": r["last_activity_at"],
                "message_count": r["message_count"] or 0,
                "status": "running" if jid else "idle",
                "active_job_id": jid,
            })
        return 200, {"sessions": sessions}

    def get_session_cwd(self, sid: str) -> str:
        db_p = _hermes_home() / "state.db"
        if not db_p.is_file():
            return ""
        try:
            with closing(self._db_ro()) as conn:
                try:
                    row = conn.execute("SELECT cwd FROM sessions WHERE id=?", (sid,)).fetchone()
                except sqlite3.OperationalError:
                    row = conn.execute("SELECT 1 FROM sessions WHERE id=?", (sid,)).fetchone()
                    return str(_hermes_home()) if row else ""
            if not row:
                return ""
            return str(row["cwd"] or "") or str(_hermes_home())
        except Exception:
            return ""

    def get_session(self, sid: str) -> tuple[int, dict[str, Any]]:
        db_p = _hermes_home() / "state.db"
        if not db_p.is_file():
            return 404, {"error": "Hermes 数据库未就绪"}
        mrows: list[sqlite3.Row] = []
        total_user_turns = 0
        with closing(self._db_ro()) as conn:
            srow = conn.execute("SELECT * FROM sessions WHERE id=?", (sid,)).fetchone()
            if srow:
                mrows = conn.execute(
                    "SELECT id, role, content, reasoning, tool_name, tool_calls, timestamp, display_kind "
                    "FROM messages WHERE session_id=? ORDER BY id DESC LIMIT 400",
                    (sid,),
                ).fetchall()
                urow = conn.execute(
                    "SELECT COUNT(*) FROM messages WHERE session_id=? AND role='user'",
                    (sid,),
                ).fetchone()
                total_user_turns = int(urow[0] or 0) if urow else 0
        with _JOBS_LOCK:
            active_jid = _SESSION_JOB.get(sid)
            sess_eff = _SESSION_EFFORT.get(sid)
        live = _LIVE_BUFFERS.get(sid)
        if not srow and not live and not active_jid:
            return 404, {"error": "会话不存在"}
        mrows.reverse()
        msgs = [self._row_to_msg(r) for r in mrows]
        first_user_line = ""
        for m in msgs:
            if m.get("role") == "user":
                ftxt = str(m.get("content") or "").strip()
                if ftxt:
                    first_user_line = ftxt.splitlines()[0][:45]
                    break
        if not first_user_line and live:
            ftxt = str(live.get("pending_user") or "").strip()
            if ftxt:
                first_user_line = ftxt.splitlines()[0][:45]
        visible_users = sum(1 for m in msgs if m.get("role") == "user")
        if live:
            pending_u = str(live.get("pending_user") or "").strip()
            base_uc = int(live.get("base_user_count") or 0)
            if pending_u:
                if total_user_turns <= base_uc:
                    msgs.append({
                        "id": f"pending-{len(msgs) + 1}",
                        "role": "user",
                        "content": pending_u,
                        "reasoning": None,
                        "tool_name": None,
                        "tool_calls": None,
                        "files": [],
                        "timestamp": time.time(),
                        "display_kind": None,
                    })
            live_content = str(live.get("content") or "").strip()
            live_reason = str(live.get("reasoning") or "").strip()
            if (live_content or live_reason) and not is_live_already_persisted(msgs, live_content, live_reason):
                msgs.append({
                    "id": f"streaming-{len(msgs) + 1}",
                    "role": "assistant",
                    "content": live_content,
                    "reasoning": live_reason or None,
                    "tool_name": None,
                    "tool_calls": None,
                    "files": [],
                    "timestamp": time.time(),
                    "display_kind": None,
                    "streaming": True,
                })
        keys = set(srow.keys()) if srow else set()
        eff_val = sess_eff or _default_effort()
        user_turn_offset = max(0, total_user_turns - visible_users)
        return 200, {
            "session": {
                "id": srow["id"] if srow else sid,
                "title": (srow["title"] if srow else "") or first_user_line or sid[:16],
                "source": (srow["source"] if srow else "gui") or "local",
                "model": (srow["model"] if srow else "") or "",
                "effort": eff_val,
                "cwd": (srow["cwd"] if (srow and "cwd" in keys) else None) or str(_hermes_home()),
                "pinned": bool(srow["pinned"]) if (srow and "pinned" in keys) else False,
                "message_count": len(msgs),
                "user_turn_offset": user_turn_offset,
                "active_job_id": active_jid,
                "status": "running" if active_jid else "idle",
            },
            "messages": msgs,
        }

    def count_user_turns(self, sid: str) -> int | None:
        db_p = _hermes_home() / "state.db"
        if not db_p.is_file():
            return None
        try:
            with closing(self._db_ro()) as conn:
                row = conn.execute(
                    "SELECT COUNT(*) FROM messages WHERE session_id=? AND role='user'",
                    (sid,),
                ).fetchone()
            return int(row[0] or 0) if row else 0
        except Exception:
            return None

    def rewind_session(self, sid: str, body: dict[str, Any]) -> tuple[int, dict[str, Any]]:
        if sid in self.active_session_ids():
            return 409, {"error": "当前会话正在运行，请先停止后再撤回"}
        token = str(body.get("rewind_token") or "").strip()
        m = re.fullmatch(r"msg:(\d+)", token)
        if not m:
            return 400, {"error": "无效的撤回定位信息"}
        msg_id = int(m.group(1))
        db_p = _hermes_home() / "state.db"
        if not db_p.is_file():
            return 404, {"error": "Hermes 数据库未就绪"}
        with closing(self._db()) as conn:
            conn.isolation_level = None
            try:
                conn.execute("BEGIN IMMEDIATE")
                target = conn.execute(
                    "SELECT id, role, content FROM messages WHERE session_id=? AND id=?",
                    (sid, msg_id),
                ).fetchone()
                if not target:
                    conn.execute("ROLLBACK")
                    return 404, {"error": "未找到对应的用户消息"}
                if str(target["role"] or "") != "user":
                    conn.execute("ROLLBACK")
                    return 400, {"error": "目标位置不是用户消息"}
                rows = conn.execute(
                    "SELECT * FROM messages WHERE session_id=? AND id >= ? ORDER BY id ASC",
                    (sid, msg_id),
                ).fetchall()
                if backup_json("hermes", sid, [dict(r) for r in rows]) is None:
                    conn.execute("ROLLBACK")
                    return 500, {"error": "撤回前备份消息失败，已中止撤回操作"}
                conn.execute("DELETE FROM messages WHERE session_id=? AND id >= ?", (sid, msg_id))
                try:
                    rem = conn.execute("SELECT COUNT(*) FROM messages WHERE session_id=?", (sid,)).fetchone()[0]
                    last_ts = conn.execute("SELECT MAX(timestamp) FROM messages WHERE session_id=?", (sid,)).fetchone()[0]
                    conn.execute(
                        "UPDATE sessions SET message_count=?, last_activity_at=COALESCE(?, last_activity_at) WHERE id=?",
                        (rem, last_ts, sid),
                    )
                except sqlite3.OperationalError:
                    pass
                conn.execute("COMMIT")
            except Exception as exc:
                try:
                    conn.execute("ROLLBACK")
                except Exception:
                    pass
                return 500, {"error": f"撤回失败：{exc}"}
        with _FP_LOCK:
            _SESSION_FP_CACHE.pop(sid, None)
        return 200, {"ok": True, "text": str(target["content"] or ""), "removed_messages": len(rows)}

    def get_job(self, jid: str) -> tuple[int, dict[str, Any]]:
        with _JOBS_LOCK:
            job = _JOBS.get(jid)
            if not job:
                return 404, {"error": "任务不存在"}
            return 200, {
                "id": job["id"],
                "session_id": job.get("session_id"),
                "status": job["status"],
                "error": job.get("error"),
                "started_at": job.get("started_at"),
                "ended_at": job.get("ended_at"),
            }

    def _discover_new_session_id(self, before_ids: set[str], started_at: float, text: str) -> str | None:
        cutoff = started_at - 10
        snippet = (text or "").strip()[:30]
        try:
            with closing(self._db_ro()) as conn:
                rows = conn.execute(
                    "SELECT id, started_at FROM sessions WHERE started_at >= ? ORDER BY started_at DESC LIMIT 20",
                    (cutoff,),
                ).fetchall()
                for r in rows:
                    sid = r["id"]
                    with _JOBS_LOCK:
                        if sid in before_ids or sid in _CLAIMED_SIDS:
                            continue
                    if snippet:
                        hit = conn.execute(
                            "SELECT 1 FROM messages WHERE session_id=? AND role='user' AND content LIKE ? LIMIT 1",
                            (sid, f"%{snippet}%"),
                        ).fetchone()
                        if not hit:
                            continue
                    with _JOBS_LOCK:
                        if len(_CLAIMED_SIDS) > 200:
                            _CLAIMED_SIDS.clear()
                        _CLAIMED_SIDS.add(sid)
                    return sid
        except Exception:
            pass
        return None

    def _run_turn(self, session_id: str | None, text: str, job_id: str,
                  discover_new: bool = False, model: str | None = None,
                  effort: str | None = None, image: str | None = None, file_path: str | None = None) -> None:
        before_ids: set[str] = set()
        t0 = time.time()
        db_p = _hermes_home() / "state.db"
        if discover_new and db_p.is_file():
            try:
                with closing(self._db_ro()) as conn:
                    before_ids = {r[0] for r in conn.execute("SELECT id FROM sessions")}
            except Exception:
                pass
        body_txt = (text or "").strip()
        file_ref = f"@file:`{file_path}`" if file_path and os.path.isfile(file_path) else ""
        if file_ref and body_txt:
            query_text = f"{file_ref}\n\n{body_txt}"
        elif file_ref:
            query_text = f"{file_ref}\n\n{'请结合此文件和图片进行分析' if image else '请阅读并分析此文件'}"
        elif image and not body_txt:
            query_text = "请分析这张图片"
        else:
            query_text = body_txt or "你好"

        cmd = [str(_hermes_bin()), "chat", f"--query={query_text}", "--format", "stream-json"]
        if image and os.path.isfile(image):
            cmd += ["--image", str(image)]
        if session_id:
            cmd += ["--resume", session_id]
        else:
            cmd += ["--source", "gui"]
            if model:
                cmd += ["-m", model]
            if effort:
                cmd += ["--reasoning", effort]
        env = dict(os.environ)
        hhome = _hermes_home()
        env["HERMES_HOME"] = str(hhome)
        env["PYTHONIOENCODING"] = "utf-8"
        timeout_sec = int(_cfg("ARC2_JOB_TIMEOUT", "900") or "900")

        proc = None
        init_db_cnt = 0
        base_user_count = 0
        if session_id and db_p.is_file():
            try:
                with closing(self._db_ro()) as conn:
                    r = conn.execute(
                        "SELECT COUNT(*), COALESCE(SUM(CASE WHEN role='user' THEN 1 ELSE 0 END), 0) FROM messages WHERE session_id=?",
                        (session_id,),
                    ).fetchone()
                    if r:
                        init_db_cnt = int(r[0] or 0)
                        base_user_count = int(r[1] or 0)
            except Exception:
                pass
        cur_sid = session_id or ""
        if cur_sid:
            if effort:
                with _JOBS_LOCK:
                    _SESSION_EFFORT[cur_sid] = effort.strip().lower()
                    prune_dict_fifo(_SESSION_EFFORT, max_size=200)
            _LIVE_BUFFERS[cur_sid] = {
                "content": "",
                "reasoning": "",
                "pending_user": body_txt,
                "base_user_count": base_user_count,
            }
        if session_id:
            EVENT_BUS.publish("global", "session_status", {
                "agent": "hermes", "session_id": session_id, "job_id": job_id, "status": "running",
            })
            EVENT_BUS.publish(f"session:hermes:{session_id}", "status", {
                "status": "running", "job_id": job_id, "session_id": session_id,
            })

        def _bind_sid(new_sid: str) -> None:
            nonlocal cur_sid
            new_sid = (new_sid or "").strip()
            if not new_sid:
                return
            with _JOBS_LOCK:
                if cur_sid == new_sid:
                    return
                old_sid = cur_sid
                cur_sid = new_sid
                if discover_new:
                    if len(_CLAIMED_SIDS) > 200:
                        _CLAIMED_SIDS.clear()
                    _CLAIMED_SIDS.add(new_sid)
                if effort:
                    _SESSION_EFFORT[new_sid] = effort.strip().lower()
                    prune_dict_fifo(_SESSION_EFFORT, max_size=200)
                if job_id in _JOBS:
                    _JOBS[job_id]["session_id"] = new_sid
                if old_sid and _SESSION_JOB.get(old_sid) == job_id:
                    _SESSION_JOB.pop(old_sid, None)
                _SESSION_JOB.setdefault(new_sid, job_id)
            if old_sid:
                _LIVE_BUFFERS.pop(old_sid, None)
            _LIVE_BUFFERS.setdefault(new_sid, {
                "content": "",
                "reasoning": "",
                "pending_user": body_txt,
                "base_user_count": 0,
            })
            EVENT_BUS.publish("global", "session_status", {
                "agent": "hermes", "session_id": new_sid, "job_id": job_id, "status": "running",
            })
            EVENT_BUS.publish(f"session:hermes:{new_sid}", "status", {
                "status": "running", "job_id": job_id, "session_id": new_sid,
            })

        timer = None
        timed_out = False
        try:
            with _JOBS_LOCK:
                if (_JOBS.get(job_id) or {}).get("aborted"):
                    _JOBS[job_id]["status"] = "done"
                    return
            proc = subprocess.Popen(
                cmd, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                env=env, cwd=str(hhome), **popen_extra_kwargs(),
                text=True, encoding="utf-8", errors="replace",
            )
            with _JOBS_LOCK:
                if job_id in _JOBS:
                    _JOBS[job_id]["proc"] = proc
                    _JOBS[job_id]["pid"] = proc.pid
                    early_abort = bool(_JOBS[job_id].get("aborted"))
                else:
                    early_abort = False
            if early_abort:
                kill_proc_tree(proc.pid)
                proc.wait()
                with _JOBS_LOCK:
                    if job_id in _JOBS:
                        _JOBS[job_id]["status"] = "done"
                        _JOBS[job_id]["proc"] = None
                return

            def _on_timeout() -> None:
                nonlocal timed_out
                timed_out = True
                if proc is not None:
                    kill_proc_tree(proc.pid)

            timer = threading.Timer(timeout_sec, _on_timeout)
            timer.daemon = True
            timer.start()

            err_lines: deque[str] = deque(maxlen=60)

            def _drain_err() -> None:
                if proc and proc.stderr:
                    for line in proc.stderr:
                        s = line.strip()
                        if s:
                            err_lines.append(s)
                        m = re.search(r"Session:\s*(\S+)", s)
                        if m:
                            _bind_sid(m.group(1))

            err_thread = threading.Thread(target=_drain_err, daemon=True)
            err_thread.start()

            def _watch() -> None:
                last_cnt = init_db_cnt
                while proc.poll() is None:
                    with _JOBS_LOCK:
                        cur = _JOBS.get(job_id)
                        if not cur or cur.get("aborted"):
                            break
                        watch_sid = cur.get("session_id") or cur_sid
                    if discover_new and not watch_sid and time.time() - t0 > 0.6:
                        sid = self._discover_new_session_id(before_ids, t0, query_text)
                        if sid:
                            _bind_sid(sid)
                            watch_sid = sid
                    if watch_sid and db_p.is_file():
                        try:
                            with closing(self._db_ro()) as conn:
                                row = conn.execute("SELECT COUNT(*) FROM messages WHERE session_id=?", (watch_sid,)).fetchone()
                                cnt = int(row[0]) if row else 0
                            if cnt != last_cnt:
                                last_cnt = cnt
                                EVENT_BUS.publish(f"session:hermes:{watch_sid}", "session_updated", {"session_id": watch_sid})
                        except Exception:
                            pass
                    time.sleep(0.8)

            threading.Thread(target=_watch, daemon=True).start()

            stream_err = ""
            out_lines: deque[str] = deque(maxlen=60)
            if proc.stdout:
                for raw_l in proc.stdout:
                    with _JOBS_LOCK:
                        if (_JOBS.get(job_id) or {}).get("aborted"):
                            break
                    s = raw_l.strip()
                    if not s:
                        continue
                    out_lines.append(s)
                    if not s.startswith("{"):
                        m = re.match(r"^session_id:\s*(\S+)", s)
                        if m:
                            _bind_sid(m.group(1))
                        continue
                    try:
                        ev = json.loads(s)
                    except Exception:
                        continue
                    if not isinstance(ev, dict):
                        continue
                    if ev.get("session_id"):
                        _bind_sid(str(ev["session_id"]))
                    etype = str(ev.get("type") or "").lower()
                    if etype in ("text_delta", "delta", "assistant_delta", "text"):
                        chunk = str(ev.get("delta") or ev.get("text") or "")
                        if cur_sid and chunk:
                            buf = _LIVE_BUFFERS.setdefault(cur_sid, {"content": "", "reasoning": "", "pending_user": "", "base_user_count": 0})
                            if etype == "text":
                                if not buf["content"]:
                                    buf["content"] = chunk
                                elif chunk not in buf["content"]:
                                    sep = "" if buf["content"].endswith("\n") else "\n\n"
                                    buf["content"] += sep + chunk
                            else:
                                buf["content"] += chunk
                            EVENT_BUS.publish(f"session:hermes:{cur_sid}", "text_delta", {
                                "delta": chunk, "content": buf["content"],
                            })
                    elif etype in ("thinking", "reasoning", "thinking_delta", "reasoning_delta"):
                        rchunk = str(ev.get("delta") or ev.get("thinking") or ev.get("reasoning") or ev.get("text") or "")
                        if cur_sid and rchunk:
                            buf = _LIVE_BUFFERS.setdefault(cur_sid, {"content": "", "reasoning": "", "pending_user": "", "base_user_count": 0})
                            buf["reasoning"] += rchunk
                            EVENT_BUS.publish(f"session:hermes:{cur_sid}", "reasoning_delta", {
                                "delta": rchunk, "reasoning": buf["reasoning"],
                            })
                    elif etype in ("tool_call", "tool_use", "tool_start", "tool_result"):
                        if cur_sid:
                            EVENT_BUS.publish(f"session:hermes:{cur_sid}", "tool_event", {
                                "name": str(ev.get("name") or ev.get("tool") or "tool"),
                                "status": "done" if etype == "tool_result" else "running",
                            })
                    elif etype == "error" or (etype == "result" and ev.get("exit_code") not in (None, 0)):
                        stream_err = str(ev.get("error") or ev.get("message") or ev.get("text") or "").strip()

            with _JOBS_LOCK:
                aborted_now = bool((_JOBS.get(job_id) or {}).get("aborted"))
            if aborted_now and proc.poll() is None:
                kill_proc_tree(proc.pid)
            rc = proc.wait()
            err_thread.join(timeout=1.0)
            if timer:
                timer.cancel()
            if timed_out:
                with _JOBS_LOCK:
                    if job_id in _JOBS:
                        _JOBS[job_id]["status"] = "error"
                        _JOBS[job_id]["error"] = f"回合超时（>{timeout_sec} 秒）"
                return

            with _JOBS_LOCK:
                aborted = bool((_JOBS.get(job_id) or {}).get("aborted"))
            if aborted:
                with _JOBS_LOCK:
                    if job_id in _JOBS:
                        _JOBS[job_id]["status"] = "done"
                return

            all_lines = list(err_lines) + list(out_lines)
            combined = "\n".join(x for x in all_lines if x).strip()
            has_err = bool(stream_err) or any(
                l.startswith("Error:") or l.startswith("hermes: error:") for l in all_lines
            )
            if rc != 0 or has_err:
                with _JOBS_LOCK:
                    if job_id in _JOBS:
                        _JOBS[job_id]["status"] = "error"
                        _JOBS[job_id]["error"] = stream_err or combined[-1500:] or "hermes 退出码非 0"
            else:
                final_sid = cur_sid or session_id
                if discover_new and not final_sid:
                    final_sid = self._discover_new_session_id(before_ids, t0, query_text)
                with _JOBS_LOCK:
                    if job_id in _JOBS:
                        _JOBS[job_id]["status"] = "done"
                        if final_sid:
                            _JOBS[job_id]["session_id"] = final_sid
                            _SESSION_JOB.setdefault(final_sid, job_id)
                        else:
                            _JOBS[job_id]["status"] = "done"
        except Exception as exc:
            with _JOBS_LOCK:
                if job_id in _JOBS:
                    _JOBS[job_id]["status"] = "error"
                    _JOBS[job_id]["error"] = f"执行失败：{exc}"
        finally:
            if timer:
                timer.cancel()
            close_proc_pipes(proc)
            if cur_sid:
                _LIVE_BUFFERS.pop(cur_sid, None)
            if session_id and session_id != cur_sid:
                _LIVE_BUFFERS.pop(session_id, None)
            to_start: list[dict[str, Any]] = []
            final_key = session_id
            final_st = "done"
            final_err = None
            with _JOBS_LOCK:
                j = _JOBS.get(job_id)
                if j:
                    j["ended_at"] = time.time()
                    j["proc"] = None
                    if j["status"] == "running":
                        j["status"] = "done"
                    final_st = j["status"]
                    final_err = j.get("error")
                key = ((j or {}).get("session_id") or session_id)
                final_key = key
                if key and _SESSION_JOB.get(key) == job_id:
                    _SESSION_JOB.pop(key, None)
                running = sum(1 for x in _JOBS.values() if x["status"] == "running")
                for qkey in list(_SESSION_QUEUE.keys()):
                    if running >= MAX_JOBS:
                        break
                    sid_k = None if qkey.startswith("new-") else qkey
                    if sid_k and sid_k in _SESSION_JOB:
                        continue
                    q = _SESSION_QUEUE.get(qkey) or []
                    while q:
                        njid = q.pop(0)
                        nj = _JOBS.get(njid)
                        if nj and nj["status"] == "queued" and not nj.get("aborted"):
                            nj["status"] = "running"
                            if sid_k:
                                _SESSION_JOB[sid_k] = njid
                            running += 1
                            to_start.append(nj)
                            break
                    if not q:
                        _SESSION_QUEUE.pop(qkey, None)
            restarting_same_sid = bool(
                final_key and any(nj.get("session_id") == final_key for nj in to_start)
            )
            if final_key:
                EVENT_BUS.publish(f"session:hermes:{final_key}", "error" if final_st == "error" else "done", {
                    "status": final_st, "error": final_err, "session_id": final_key,
                })
                if final_st == "error" or not restarting_same_sid:
                    EVENT_BUS.publish("global", "session_status", {
                        "agent": "hermes", "session_id": final_key, "job_id": job_id,
                        "status": "error" if final_st == "error" else "idle",
                        **({"error": final_err} if final_st == "error" and final_err else {}),
                    })
            for nj in to_start:
                p = nj["params"]
                threading.Thread(
                    target=self._run_turn,
                    args=(nj["session_id"], p["text"], nj["id"], p["discover_new"], p["model"], p["effort"], p["image"], p["file"]),
                    daemon=True,
                ).start()

    def _start_job(self, session_id: str | None, text: str, discover_new: bool = False,
                   model: str | None = None, effort: str | None = None,
                   image: str | None = None, file_path: str | None = None) -> dict[str, Any]:
        params = {
            "text": text, "discover_new": discover_new, "model": model,
            "effort": effort, "image": image, "file": file_path,
        }
        with _JOBS_LOCK:
            prune_jobs_dict(_JOBS)
            running = sum(1 for j in _JOBS.values() if j["status"] == "running")
            busy = bool(session_id and session_id in _SESSION_JOB)
            jid = secrets.token_hex(8)
            queued = busy or running >= MAX_JOBS
            job = {
                "id": jid, "session_id": session_id,
                "status": "queued" if queued else "running",
                "started_at": time.time(), "ended_at": None, "error": None,
                "aborted": False, "proc": None, "params": params,
            }
            _JOBS[jid] = job
            if queued:
                qkey = session_id or ("new-" + jid)
                _SESSION_QUEUE.setdefault(qkey, []).append(jid)
                return {"job_id": jid, "session_id": session_id, "queued": True}
            if session_id:
                _SESSION_JOB[session_id] = jid
        threading.Thread(
            target=self._run_turn,
            args=(session_id, text, jid, discover_new, model, effort, image, file_path),
            daemon=True,
        ).start()
        return {"job_id": jid, "session_id": session_id}

    def new_conversation(self, body: dict[str, Any]) -> tuple[int, dict[str, Any]]:
        text = str(body.get("text") or "").strip()
        image = str(body.get("image") or "").strip() or None
        file_path = str(body.get("file") or "").strip() or None
        try:
            model = validate_model_id(str(body.get("model") or "")) or None
        except ValueError as exc:
            return 400, {"error": str(exc)}
        effort = str(body.get("effort") or "").strip().lower() or None
        if not text and not image and not file_path:
            return 400, {"error": "消息、图片或文件不能全部为空"}
        if image and not os.path.isfile(image):
            return 400, {"error": "图片文件不存在"}
        if file_path and not os.path.isfile(file_path):
            return 400, {"error": "上传文件不存在"}
        return 200, self._start_job(None, text, discover_new=True, model=model, effort=effort, image=image, file_path=file_path)

    def send_message(self, sid: str, body: dict[str, Any]) -> tuple[int, dict[str, Any]]:
        text = str(body.get("text") or "").strip()
        image = str(body.get("image") or "").strip() or None
        file_path = str(body.get("file") or "").strip() or None
        if not text and not image and not file_path:
            return 400, {"error": "消息、图片或文件不能全部为空"}
        if image and not os.path.isfile(image):
            return 400, {"error": "图片文件不存在"}
        if file_path and not os.path.isfile(file_path):
            return 400, {"error": "上传文件不存在"}
        db_p = _hermes_home() / "state.db"
        if not db_p.is_file():
            return 404, {"error": "Hermes 数据库未就绪"}
        try:
            with closing(self._db_ro()) as conn:
                exists = conn.execute("SELECT 1 FROM sessions WHERE id=?", (sid,)).fetchone()
        except sqlite3.OperationalError as exc:
            return 503, {"error": f"Hermes 数据库暂不可读：{exc}"}
        if not exists:
            return 404, {"error": "会话不存在"}
        return 200, self._start_job(sid, text, discover_new=False, image=image, file_path=file_path)

    def abort_session(self, sid: str) -> tuple[int, dict[str, Any]]:
        proc = None
        killed = False
        found = False
        with _JOBS_LOCK:
            jid = _SESSION_JOB.get(sid)
            if jid and jid in _JOBS:
                found = True
                _JOBS[jid]["aborted"] = True
                proc = _JOBS[jid].get("proc")
            for qjid in _SESSION_QUEUE.pop(sid, None) or []:
                if qjid in _JOBS:
                    _JOBS[qjid]["aborted"] = True
                    _JOBS[qjid]["status"] = "done"
                    _JOBS[qjid]["ended_at"] = time.time()
        if proc is not None and proc.poll() is None:
            kill_proc_tree(proc.pid)
            killed = True
        return 200, {"ok": True, "aborted": found, "killed": killed}

    def abort_job(self, jid: str) -> tuple[int, dict[str, Any]]:
        proc = None
        killed = False
        with _JOBS_LOCK:
            job = _JOBS.get(jid)
            found = bool(job)
            if job:
                job["aborted"] = True
                proc = job.get("proc")
                qkey = job.get("session_id") or f"new-{jid}"
                if job.get("status") == "queued":
                    job["status"] = "done"
                    job["ended_at"] = time.time()
                q = _SESSION_QUEUE.get(qkey)
                if q and jid in q:
                    q[:] = [x for x in q if x != jid]
                    if not q:
                        _SESSION_QUEUE.pop(qkey, None)
        if proc is not None and proc.poll() is None:
            kill_proc_tree(proc.pid)
            killed = True
        return 200, {"ok": True, "aborted": found, "killed": killed}

    def rename_session(self, sid: str, body: dict[str, Any]) -> tuple[int, dict[str, Any]]:
        title = str(body.get("title") or "").strip()[:80]
        if not title:
            return 400, {"error": "标题为空"}
        db_p = _hermes_home() / "state.db"
        if not db_p.is_file():
            return 404, {"error": "Hermes 数据库未就绪"}
        try:
            with closing(self._db_ro()) as conn:
                exists = conn.execute("SELECT 1 FROM sessions WHERE id=?", (sid,)).fetchone()
        except sqlite3.OperationalError as exc:
            return 503, {"error": f"Hermes 数据库暂不可读：{exc}"}
        if not exists:
            return 404, {"error": "会话不存在"}
        try:
            r = subprocess.run(
                [str(_hermes_bin()), "sessions", "rename", sid, title],
                stdin=subprocess.DEVNULL,
                capture_output=True, text=True, encoding="utf-8", errors="replace",
                timeout=60, creationflags=0x08000000 if os.name == "nt" else 0,
                env={**os.environ, "HERMES_HOME": str(_hermes_home())},
            )
        except FileNotFoundError:
            return 500, {"error": "未检测到 Hermes CLI"}
        except subprocess.TimeoutExpired:
            return 504, {"error": "重命名超时"}
        except OSError as exc:
            return 500, {"error": f"重命名执行失败：{exc}"}
        if r.returncode != 0:
            return 500, {"error": (r.stderr or r.stdout or "重命名失败")[-400:]}
        return 200, {"ok": True, "title": title}

    def switch_model(self, sid: str, body: dict[str, Any]) -> tuple[int, dict[str, Any]]:
        try:
            model = validate_model_id(str(body.get("model") or ""))
        except ValueError as exc:
            return 400, {"error": str(exc)}
        if not model:
            return 400, {"error": "模型名不合法"}
        return 200, self._start_job(sid, f"/model {model}")

    def switch_effort(self, sid: str, body: dict[str, Any]) -> tuple[int, dict[str, Any]]:
        level = str(body.get("effort") or "").strip().lower()
        if level not in ("none", "minimal", "low", "medium", "high", "xhigh", "max", "ultra"):
            return 400, {"error": "强度档位不合法"}
        with _JOBS_LOCK:
            _SESSION_EFFORT[sid] = level
        return 200, self._start_job(sid, f"/reasoning {level}")

    def list_models(self) -> tuple[int, dict[str, Any]]:
        prefs = _read_desktop_prefs()
        hhome = _hermes_home()
        cfg_yaml = hhome / "config.yaml"
        out: dict[str, Any] = {
            "current_model": "",
            "current_provider": "",
            "current_effort": prefs.get("effort") or "max",
            "effort_levels": [
                {"value": v, "label": l}
                for v, l in [
                    ("none", "None"), ("minimal", "Minimal"), ("low", "Low"),
                    ("medium", "Medium"), ("high", "High"), ("xhigh", "Extra High"),
                    ("max", "Max"), ("ultra", "Ultra"),
                ]
            ],
            "groups": [],
        }
        try:
            text = cfg_yaml.read_text(encoding="utf-8")
        except OSError:
            text = ""
        m = re.search(r"^model:\s*\n((?:[ ]{2,}\S.*\n)*)", text, re.M)
        if m:
            block = m.group(1)
            dm = re.search(r"^[ ]{2}default:\s*(\S+)", block, re.M)
            pm = re.search(r"^[ ]{2}provider:\s*(\S+)", block, re.M)
            if dm:
                out["current_model"] = dm.group(1).strip("'\"")
            if pm:
                out["current_provider"] = pm.group(1).strip("'\"")

        groups: dict[str, dict[str, Any]] = {}

        def _grp(slug: str) -> dict[str, Any]:
            return groups.setdefault(slug, {"provider": slug, "name": slug, "models": [], "_seen": set()})

        def _add(slug: str, model: str) -> None:
            g = _grp(slug)
            if model and model not in g["_seen"]:
                g["_seen"].add(model)
                g["models"].append(model)

        visible = [k for k in prefs.get("visible", []) if k and not k.endswith("::")]
        if visible:
            for key in visible:
                prov, _, model = key.rpartition("::")
                _add(prov, model)
        else:
            try:
                cache = json.loads((hhome / "provider_models_cache.json").read_text(encoding="utf-8"))
                for slug, data in cache.items():
                    for model in (data.get("models") or []):
                        _add(slug, model)
            except Exception:
                pass
            if out["current_model"]:
                _add(out["current_provider"] or "default", out["current_model"])

        builtin = {
            "xiaomi": "Xiaomi MiMo", "alibaba": "Alibaba", "copilot": "GitHub Copilot",
            "openai": "OpenAI", "openai-api": "OpenAI API", "custom": "自定义",
        }
        out["groups"] = [
            {
                "provider": slug,
                "name": builtin.get(slug, slug),
                "models": [
                    {"id": f"{slug}::{md}", "key": f"{slug}::{md}", "model": md, "label": _model_display_name(md)}
                    for md in g["models"]
                ],
            }
            for slug, g in groups.items() if g["models"]
        ]
        out["default"] = out["current_model"]
        out["efforts"] = out["effort_levels"]
        out["default_effort"] = out["current_effort"]
        return 200, out

    def sessions_fingerprint(self) -> Any:
        try:
            return sqlite_sig(_hermes_home() / "state.db")
        except Exception:
            return None

    def session_fingerprint(self, sid: str) -> Any:
        try:
            dbp = _hermes_home() / "state.db"
            if not dbp.is_file():
                return None
            db_sig = sqlite_sig(dbp)
            with _FP_LOCK:
                cached = _SESSION_FP_CACHE.get(sid)
                if cached is not None and cached[0] == db_sig:
                    return cached[1]
            row_sig: Any = None
            try:
                with closing(sqlite3.connect(sqlite_ro_uri(dbp), uri=True, timeout=2.0)) as conn:
                    s = conn.execute(
                        "SELECT title, message_count, model FROM sessions WHERE id=?", (sid,)
                    ).fetchone()
                    m = conn.execute(
                        "SELECT COUNT(*), MAX(id), MAX(timestamp) FROM messages WHERE session_id=?", (sid,)
                    ).fetchone()
                row_sig = (tuple(s) if s else None, tuple(m) if m else None)
            except Exception:
                row_sig = None
            with _FP_LOCK:
                _SESSION_FP_CACHE[sid] = (db_sig, row_sig)
                if len(_SESSION_FP_CACHE) > 200:
                    for k in list(_SESSION_FP_CACHE.keys())[:50]:
                        _SESSION_FP_CACHE.pop(k, None)
            return row_sig
        except Exception:
            return None
