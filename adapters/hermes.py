"""Hermes Agent adapter for ARC 2.1 (SQLite + Hermes CLI)."""

from __future__ import annotations

from contextlib import closing
import json
import os
import re
import secrets
import shutil
import sqlite3
import struct
import sys
import threading
import time
import urllib.parse
from pathlib import Path
from typing import Any

from .base import BaseAdapter
from shared.events import EVENT_BUS
from shared.files import register_allowed_files
from shared.paths import build_file_entry, extract_files_from_value, extract_paths_from_text
from shared.proc import kill_proc_tree, parse_env_file

ARC2_ROOT = Path(__file__).resolve().parent.parent
LOCAL_ENV = ARC2_ROOT / ".env"

MAX_JOBS = 3
_JOBS_LOCK = threading.Lock()
_JOBS: dict[str, dict[str, Any]] = {}
_SESSION_JOB: dict[str, str] = {}
_SESSION_QUEUE: dict[str, list[str]] = {}
_CLAIMED_SIDS: set[str] = set()
_PREFS_LOCK = threading.Lock()
_PREFS_CACHE: dict[str, Any] = {"t": 0.0, "data": None}


def _cfg(key: str, default: str = "") -> str:
    v = parse_env_file(LOCAL_ENV).get(key)
    if v:
        return v
    return os.environ.get(key) or default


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


def _ldb_entries(path: Path) -> dict[bytes, tuple[int, bytes]]:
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

    result: dict[bytes, tuple[int, bytes]] = {}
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
                if typ == 1:
                    old = result.get(user)
                    if old is None or seq >= old[0]:
                        result[user] = (seq, v)
    except Exception:
        pass
    return result


def _ldb_log_entries(path: Path) -> dict[bytes, tuple[int, bytes]]:
    data = path.read_bytes()
    block_sz = 32768
    result: dict[bytes, tuple[int, bytes]] = {}
    pos, frag = 0, b""

    def eat_batch(rec: bytes) -> None:
        if len(rec) < 12:
            return
        cnt = struct.unpack("<I", rec[8:12])[0]
        i = 12
        for _ in range(cnt):
            if i >= len(rec):
                return
            typ = rec[i]
            i += 1
            try:
                klen, i = _varint(rec, i)
                key = rec[i:i + klen]
                i += klen
                vlen, i = _varint(rec, i)
                val = rec[i:i + vlen]
                i += vlen
            except ValueError:
                return
            if typ == 1 and len(key) >= 8:
                user = key[:-8]
                s = struct.unpack("<Q", key[-8:])[0] >> 8
                old = result.get(user)
                if old is None or s >= old[0]:
                    result[user] = (s, val)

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


def _read_desktop_prefs(ttl: float = 60.0) -> dict[str, Any]:
    out: dict[str, Any] = {"visible": [], "effort": "", "favorites": [], "ok": False}
    ls_dir = _hermes_desktop_leveldb_dir()
    if ls_dir is None or not ls_dir.is_dir():
        return out
    now = time.time()
    if _PREFS_CACHE["data"] is not None and now - _PREFS_CACHE["t"] < ttl:
        return _PREFS_CACHE["data"]
    with _PREFS_LOCK:
        if _PREFS_CACHE["data"] is not None and time.time() - _PREFS_CACHE["t"] < ttl:
            return _PREFS_CACHE["data"]
        entries: dict[bytes, tuple[int, bytes]] = {}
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
        chosen: dict[str, tuple[int, bytes]] = {}
        for key, (seq, val) in entries.items():
            name = next((v for k, v in want.items() if key.endswith(k)), None)
            if name and (name not in chosen or seq >= chosen[name][0]):
                chosen[name] = (seq, val)
        for name, (_, val) in chosen.items():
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
        _PREFS_CACHE["data"] = out
        _PREFS_CACHE["t"] = time.time()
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
            return set(_SESSION_JOB.keys())

    def capabilities(self) -> dict[str, Any]:
        return {
            "models": True,
            "effort": True,
            "workspaces": False,
            "rename": True,
            "archive": False,
            "pin": False,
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
        db_p = _hermes_home() / "state.db"
        return {"ok": db_p.is_file(), "db": db_p.is_file(), "bin": _hermes_bin().is_file()}

    def extra_file_roots(self) -> list[Path]:
        roots: list[Path] = [_hermes_home() / "media", _hermes_home() / "workspace"]
        seen = {os.path.normcase(str(r)) for r in roots}
        db_p = _hermes_home() / "state.db"
        if db_p.is_file():
            try:
                with closing(self._db()) as conn:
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

        content = row["content"] or ""
        if content:
            for p in extract_paths_from_text(content):
                if p not in tool_file_paths:
                    tool_file_paths.append(p)

        files: list[dict[str, Any]] = []
        seen_fp: set[str] = set()
        for p in tool_file_paths:
            entry = build_file_entry(p)
            if entry and entry["path"] not in seen_fp:
                seen_fp.add(entry["path"])
                files.append(entry)
        if files:
            register_allowed_files([f["path"] for f in files])

        return {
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
        with closing(self._db()) as conn:
            rows = conn.execute(sql, (*params, limit)).fetchall()
        with _JOBS_LOCK:
            active_jobs = dict(_SESSION_JOB)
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
                "effort": "max",
                "cwd": r["cwd"] or str(_hermes_home()),
                "pinned": bool(r["pinned"]),
                "archived": bool(r["archived"]),
                "last_activity_at": r["last_activity_at"],
                "message_count": r["message_count"] or 0,
                "status": "running" if jid else "idle",
                "active_job_id": jid,
            })
        return 200, {"sessions": sessions}

    def get_session(self, sid: str) -> tuple[int, dict[str, Any]]:
        db_p = _hermes_home() / "state.db"
        if not db_p.is_file():
            return 404, {"error": "Hermes 数据库未就绪"}
        with closing(self._db()) as conn:
            srow = conn.execute("SELECT * FROM sessions WHERE id=?", (sid,)).fetchone()
            if not srow:
                return 404, {"error": "会话不存在"}
            mrows = conn.execute(
                "SELECT id, role, content, reasoning, tool_name, tool_calls, timestamp, display_kind "
                "FROM messages WHERE session_id=? ORDER BY id DESC LIMIT 400",
                (sid,),
            ).fetchall()
        mrows.reverse()
        msgs = [self._row_to_msg(r) for r in mrows]
        with _JOBS_LOCK:
            active_jid = _SESSION_JOB.get(sid)
        keys = set(srow.keys())
        return 200, {
            "session": {
                "id": srow["id"],
                "title": srow["title"] or srow["id"][:16],
                "source": srow["source"] or "local",
                "model": srow["model"] or "",
                "effort": "max",
                "cwd": (srow["cwd"] if "cwd" in keys else None) or str(_hermes_home()),
                "pinned": bool(srow["pinned"]) if "pinned" in keys else False,
                "message_count": len(msgs),
                "active_job_id": active_jid,
                "status": "running" if active_jid else "idle",
            },
            "messages": msgs,
        }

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
            with closing(self._db()) as conn:
                rows = conn.execute(
                    "SELECT id, started_at FROM sessions WHERE started_at >= ? ORDER BY started_at DESC LIMIT 20",
                    (cutoff,),
                ).fetchall()
                for r in rows:
                    sid = r["id"]
                    if sid in before_ids or sid in _CLAIMED_SIDS:
                        continue
                    if snippet:
                        hit = conn.execute(
                            "SELECT 1 FROM messages WHERE session_id=? AND role='user' AND content LIKE ? LIMIT 1",
                            (sid, f"%{snippet}%"),
                        ).fetchone()
                        if not hit:
                            continue
                    _CLAIMED_SIDS.add(sid)
                    return sid
        except Exception:
            pass
        return None

    def _run_turn(self, session_id: str | None, text: str, job_id: str,
                  discover_new: bool = False, model: str | None = None,
                  effort: str | None = None, image: str | None = None, file_path: str | None = None) -> None:
        import subprocess
        before_ids: set[str] = set()
        t0 = time.time()
        if discover_new:
            try:
                with closing(self._db()) as conn:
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

        cmd = [str(_hermes_bin()), "chat", "-q", query_text]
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
        if session_id:
            EVENT_BUS.publish("global", "session_status", {
                "agent": "hermes", "session_id": session_id, "job_id": job_id, "status": "running",
            })
            EVENT_BUS.publish(f"session:hermes:{session_id}", "status", {
                "status": "running", "job_id": job_id, "session_id": session_id,
            })
        try:
            with _JOBS_LOCK:
                if (_JOBS.get(job_id) or {}).get("aborted"):
                    _JOBS[job_id]["status"] = "done"
                    return
            proc = subprocess.Popen(
                cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                env=env, cwd=str(hhome), creationflags=0x08000000 if os.name == "nt" else 0,
                text=True, encoding="utf-8", errors="replace",
            )
            with _JOBS_LOCK:
                if job_id in _JOBS:
                    _JOBS[job_id]["proc"] = proc

            def _watch() -> None:
                last_cnt = -1
                while proc.poll() is None:
                    with _JOBS_LOCK:
                        cur = _JOBS.get(job_id)
                        if not cur or cur.get("aborted"):
                            break
                        cur_sid = cur.get("session_id")
                    if discover_new and not cur_sid and time.time() - t0 > 0.6:
                        sid = self._discover_new_session_id(before_ids, t0, query_text)
                        if sid:
                            with _JOBS_LOCK:
                                if job_id in _JOBS:
                                    _JOBS[job_id]["session_id"] = sid
                                _SESSION_JOB.setdefault(sid, job_id)
                            cur_sid = sid
                            EVENT_BUS.publish("global", "session_status", {
                                "agent": "hermes", "session_id": sid, "job_id": job_id, "status": "running",
                            })
                            EVENT_BUS.publish(f"session:hermes:{sid}", "status", {
                                "status": "running", "job_id": job_id, "session_id": sid,
                            })
                    if cur_sid:
                        try:
                            with closing(self._db()) as conn:
                                row = conn.execute("SELECT COUNT(*) FROM messages WHERE session_id=?", (cur_sid,)).fetchone()
                                cnt = int(row[0]) if row else 0
                            if cnt != last_cnt:
                                last_cnt = cnt
                                EVENT_BUS.publish(f"session:hermes:{cur_sid}", "session_updated", {"session_id": cur_sid})
                        except Exception:
                            pass
                    time.sleep(0.8)

            threading.Thread(target=_watch, daemon=True).start()
            try:
                out, err = proc.communicate(timeout=timeout_sec)
            except subprocess.TimeoutExpired:
                kill_proc_tree(proc.pid)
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

            combined = ((err or "") + "\n" + (out or "")).strip()
            has_err = any(l.startswith("Error:") or l.startswith("hermes: error:") for l in combined.splitlines())
            if proc.returncode != 0 or has_err:
                with _JOBS_LOCK:
                    if job_id in _JOBS:
                        _JOBS[job_id]["status"] = "error"
                        _JOBS[job_id]["error"] = combined[-1500:] or "hermes 退出码非 0"
            else:
                final_sid = session_id
                if discover_new:
                    with _JOBS_LOCK:
                        final_sid = (_JOBS.get(job_id) or {}).get("session_id")
                    if not final_sid:
                        final_sid = self._discover_new_session_id(before_ids, t0, query_text)
                with _JOBS_LOCK:
                    if job_id in _JOBS:
                        _JOBS[job_id]["status"] = "done"
                        if final_sid:
                            _JOBS[job_id]["session_id"] = final_sid
                            _SESSION_JOB.setdefault(final_sid, job_id)
        except Exception as exc:
            with _JOBS_LOCK:
                if job_id in _JOBS:
                    _JOBS[job_id]["status"] = "error"
                    _JOBS[job_id]["error"] = f"执行失败：{exc}"
        finally:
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
            if final_key:
                EVENT_BUS.publish(f"session:hermes:{final_key}", "error" if final_st == "error" else "done", {
                    "status": final_st, "error": final_err, "session_id": final_key,
                })
                EVENT_BUS.publish("global", "session_status", {
                    "agent": "hermes", "session_id": final_key, "job_id": job_id,
                    "status": "error" if final_st == "error" else "idle",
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
        model = str(body.get("model") or "").strip() or None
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
        with closing(self._db()) as conn:
            exists = conn.execute("SELECT 1 FROM sessions WHERE id=?", (sid,)).fetchone()
        if not exists:
            return 404, {"error": "会话不存在"}
        return 200, self._start_job(sid, text, discover_new=False, image=image, file_path=file_path)

    def abort_session(self, sid: str) -> tuple[int, dict[str, Any]]:
        proc = None
        killed = False
        with _JOBS_LOCK:
            jid = _SESSION_JOB.get(sid)
            if jid and jid in _JOBS:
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
        return 200, {"ok": True, "aborted": True, "killed": killed}

    def rename_session(self, sid: str, body: dict[str, Any]) -> tuple[int, dict[str, Any]]:
        import subprocess
        title = str(body.get("title") or "").strip()[:80]
        if not title:
            return 400, {"error": "标题为空"}
        with closing(self._db()) as conn:
            exists = conn.execute("SELECT 1 FROM sessions WHERE id=?", (sid,)).fetchone()
        if not exists:
            return 404, {"error": "会话不存在"}
        r = subprocess.run(
            [str(_hermes_bin()), "sessions", "rename", sid, title],
            capture_output=True, text=True, encoding="utf-8", errors="replace",
            timeout=60, creationflags=0x08000000 if os.name == "nt" else 0,
            env={**os.environ, "HERMES_HOME": str(_hermes_home())},
        )
        if r.returncode != 0:
            return 500, {"error": (r.stderr or r.stdout or "重命名失败")[-400:]}
        return 200, {"ok": True, "title": title}

    def switch_model(self, sid: str, body: dict[str, Any]) -> tuple[int, dict[str, Any]]:
        model = str(body.get("model") or "").strip()
        if not re.fullmatch(r"[A-Za-z0-9._:/-]{1,100}", model):
            return 400, {"error": "模型名不合法"}
        return 200, self._start_job(sid, f"/model {model}")

    def switch_effort(self, sid: str, body: dict[str, Any]) -> tuple[int, dict[str, Any]]:
        level = str(body.get("effort") or "").strip().lower()
        if level not in ("none", "minimal", "low", "medium", "high", "xhigh", "max", "ultra"):
            return 400, {"error": "强度档位不合法"}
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
