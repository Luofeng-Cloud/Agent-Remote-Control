"""Antigravity CLI adapter for ARC 2.1 (conversation_summaries.db + transcript.jsonl + agy CLI)."""

from __future__ import annotations

import json
import os
import re
import secrets
import shutil
import sqlite3
import subprocess
import threading
import time
import urllib.parse
from contextlib import closing
from datetime import datetime
from pathlib import Path
from typing import Any

from .base import BaseAdapter, sqlite_sig, stat_sig
from shared.events import EVENT_BUS
from shared.files import register_allowed_files
from shared.paths import build_file_entry, extract_files_from_value, extract_paths_from_text
from shared.proc import (
    atomic_write_json,
    close_proc_pipes,
    kill_proc_tree,
    parse_env_file,
    parse_extra_roots,
    popen_extra_kwargs,
    prune_dict_fifo,
    prune_jobs_dict,
    read_json_safe,
    sqlite_ro_uri,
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
_MODELS_CACHE: dict[str, Any] = {"t": 0.0, "val": None}
_MODELS_REFRESHING = False
_MODELS_TTL = 300.0
_JOBS: dict[str, dict[str, Any]] = {}
_SESSION_JOB: dict[str, str] = {}
_SESSION_CACHE: dict[str, tuple[tuple[int, int], list[dict[str, Any]], str]] = {}
_DB_ROW_FP_CACHE: dict[str, tuple[Any, Any]] = {}
_LIVE_BUFFERS: dict[str, dict[str, Any]] = {}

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
        return [env_bin]
    for name in ("agy", "agy.exe", "agy.cmd"):
        w = shutil.which(name)
        if w:
            return [w]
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
            return [str(c)]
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
                already_persisted = False
                for m in reversed(out_msgs):
                    if m.get("role") == "user":
                        break
                    if m.get("role") == "assistant":
                        mc = str(m.get("content") or "").strip()
                        mr = str(m.get("reasoning") or "").strip()
                        if (not live_content or live_content in mc or mc in live_content) and (
                            not live_reason or live_reason in mr or mr in live_reason
                        ):
                            already_persisted = True
                        break
                if not already_persisted:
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
        return 200, {
            "session": {
                "id": sid,
                "title": title or sid[:12],
                "source": "antigravity",
                "cwd": cwd or _default_cwd(),
                "model": ov.get("model") or det_model or _cfg("AGY_DEFAULT_MODEL", "gemini-4-neon-high"),
                "effort": ov.get("effort") or "high",
                "message_count": len(out_msgs),
                "active_job_id": active_jid,
                "status": "running" if (active_jid or ext_running) else "idle",
                "external_running": bool(ext_running and not active_jid),
            },
            "messages": out_msgs[-250:],
        }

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
        run_cwd = cwd or meta.get("cwd") or _default_cwd()
        if not os.path.isdir(run_cwd):
            run_cwd = _default_cwd()
        run_model = (model or meta.get("model") or _cfg("AGY_DEFAULT_MODEL", "gemini-4-neon-high")).strip()
        run_effort = (effort or meta.get("effort") or "high").strip().lower()

        parts = []
        if image and os.path.isfile(image):
            parts.append(f"[用户附带了图片，请查看路径: {image}]")
        if file_path and os.path.isfile(file_path):
            parts.append(f"[用户附带了文件，请阅读路径: {file_path}]")
        if text:
            parts.append(text)
        prompt = "\n\n".join(parts) or "你好"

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
        base_user_count = 0
        if session_id and not is_new:
            cur_tf = self._transcript_path(session_id)
            if cur_tf.is_file():
                cur_msgs, _ = _parse_transcript_jsonl(cur_tf)
                base_user_count = sum(1 for m in cur_msgs if m.get("role") == "user")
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

            err_lines: list[str] = []

            def _drain() -> None:
                if proc.stderr:
                    for rl in iter(proc.stderr.readline, b""):
                        err_lines.append(rl.decode("utf-8", "replace").strip())

            threading.Thread(target=_drain, daemon=True).start()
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
            final_status = "done"
            final_error = None
            with _JOBS_LOCK:
                aborted = bool((_JOBS.get(job_id) or {}).get("aborted"))
                if aborted:
                    _JOBS[job_id]["status"] = "done"
                    final_status = "aborted"
                elif rc != 0 or last_error_msg:
                    _JOBS[job_id]["status"] = "error"
                    final_error = last_error_msg or "\n".join(err_lines[-10:]) or f"agy 退出码 {rc}"
                    if "not recognized as a known model" in (final_error or "").lower():
                        final_error = "当前会话使用的是桌面端自定义模型，官方 agy CLI 暂不支持直接发送；请在输入框下方切换为官方模型后再试。"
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
        return self._enqueue(
            None,
            text,
            is_new=True,
            cwd=str(body.get("cwd") or "").strip() or None,
            image=image,
            file_path=file_path,
            model=str(body.get("model") or "").strip() or None,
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
        with _JOBS_LOCK:
            jid = _SESSION_JOB.get(sid)
            if jid and jid in _JOBS:
                _JOBS[jid]["aborted"] = True
                pid = _JOBS[jid].get("pid")
        if pid:
            kill_proc_tree(pid)
        return 200, {"ok": True, "aborted": bool(jid)}

    def abort_job(self, jid: str) -> tuple[int, dict[str, Any]]:
        pid = None
        with _JOBS_LOCK:
            job = _JOBS.get(jid)
            found = bool(job)
            if job:
                job["aborted"] = True
                pid = job.get("pid")
        if pid:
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
        model = str(body.get("model") or "").strip()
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
