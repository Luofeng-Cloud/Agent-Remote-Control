"""OpenCode CLI + SQLite adapter for ARC 2.1 (opencode.db + opencode-cli run)."""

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
from contextlib import closing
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
    prune_jobs_dict,
    read_json_safe,
    sqlite_ro_uri,
)

ARC2_ROOT = Path(__file__).resolve().parent.parent
LOCAL_ENV = ARC2_ROOT / ".env"
META_FILE = ARC2_ROOT / "data" / "opencode_meta.json"

_META_LOCK = threading.Lock()
_JOBS_LOCK = threading.Lock()
_HEALTH_LOCK = threading.Lock()
_HEALTH_CACHE: dict[str, Any] = {"t": 0.0, "val": None}
_MODELS_LOCK = threading.Lock()
_MODELS_CACHE: dict[str, Any] = {"t": 0.0, "val": None}
_MODELS_REFRESHING = False
_MODELS_TTL = 300.0
_JOBS: dict[str, dict[str, Any]] = {}
_SESSION_JOB: dict[str, str] = {}
_LIVE_BUFFERS: dict[str, dict[str, Any]] = {}


def _cfg(key: str, default: str = "") -> str:
    val = parse_env_file(LOCAL_ENV).get(key)
    if val:
        return val
    return os.environ.get(key) or default


def _db_path() -> Path:
    custom = _cfg("OPENCODE_DB_PATH", "").strip()
    if custom:
        return Path(custom).expanduser()
    xdg = os.environ.get("XDG_DATA_HOME", "").strip()
    if xdg:
        p = Path(xdg) / "opencode" / "opencode.db"
        if p.is_file():
            return p.resolve()
    return (Path.home() / ".local" / "share" / "opencode" / "opencode.db").resolve()


def _read_opencode_config_models() -> dict[str, list[dict[str, str]]]:
    cands = [
        Path.home() / ".config" / "opencode" / "opencode.json",
        Path.home() / ".config" / "opencode" / "config.json",
        Path.home() / ".config" / "opencode" / "opencode.jsonc",
    ]
    out: dict[str, list[dict[str, str]]] = {}
    for p in cands:
        if not p.is_file():
            continue
        try:
            raw = p.read_text(encoding="utf-8", errors="replace")
            if p.suffix.lower() == ".jsonc":
                raw = re.sub(
                    r'"(?:\\.|[^"\\])*"|//[^\n]*|/\*[\s\S]*?\*/',
                    lambda m: m.group(0) if m.group(0).startswith('"') else "",
                    raw,
                )
            obj = json.loads(raw)
        except Exception:
            continue
        prov_obj = obj.get("provider") if isinstance(obj, dict) else None
        if not isinstance(prov_obj, dict):
            continue
        for pid, pval in prov_obj.items():
            if not isinstance(pid, str) or not isinstance(pval, dict):
                continue
            raw_models = pval.get("models")
            mlist: list[dict[str, str]] = []
            if isinstance(raw_models, dict):
                for mid, mobj in raw_models.items():
                    mid = str(mid or "").strip()
                    if not mid:
                        continue
                    full = mid if "/" in mid else f"{pid}/{mid}"
                    lbl = ""
                    if isinstance(mobj, dict):
                        lbl = str(mobj.get("name") or mobj.get("displayName") or "").strip()
                    mlist.append({"id": full, "key": full, "model": full, "label": lbl or mid})
            elif isinstance(raw_models, list):
                for item in raw_models:
                    if isinstance(item, str) and item.strip():
                        mid = item.strip()
                        full = mid if "/" in mid else f"{pid}/{mid}"
                        mlist.append({"id": full, "key": full, "model": full, "label": mid})
                    elif isinstance(item, dict):
                        mid = str(item.get("id") or item.get("model") or "").strip()
                        if mid:
                            full = mid if "/" in mid else f"{pid}/{mid}"
                            lbl = str(item.get("name") or item.get("displayName") or mid).strip()
                            mlist.append({"id": full, "key": full, "model": full, "label": lbl})
            if mlist:
                out.setdefault(pid, []).extend(mlist)
    return out


def _default_model_name() -> str:
    env_m = _cfg("OPENCODE_DEFAULT_MODEL", "").strip()
    if env_m:
        return env_m
    cached = _MODELS_CACHE.get("val")
    if isinstance(cached, dict) and cached.get("default"):
        return str(cached["default"])
    return ""


def _live_init() -> dict[str, Any]:
    return {"order": [], "kinds": {}, "parts": {}, "content": "", "reasoning": ""}


def _live_add_part(buf: dict[str, Any], pid: str, kind: str, text: str, is_delta: bool = False) -> tuple[str, str]:
    order: list[str] = buf.setdefault("order", [])
    kinds: dict[str, str] = buf.setdefault("kinds", {})
    parts: dict[str, str] = buf.setdefault("parts", {})
    if pid not in kinds:
        order.append(pid)
        kinds[pid] = kind
        parts[pid] = text
    elif is_delta:
        parts[pid] = str(parts.get(pid) or "") + text
    else:
        parts[pid] = text
    content = "\n\n".join(parts[p] for p in order if kinds.get(p) == "text" and parts.get(p))
    reasoning = "\n\n".join(parts[p] for p in order if kinds.get(p) == "reasoning" and parts.get(p))
    buf["content"] = content
    buf["reasoning"] = reasoning
    return content, reasoning


def _opencode_cmd() -> list[str]:
    env_bin = _cfg("OPENCODE_BIN", "").strip()
    if env_bin and Path(env_bin).is_file():
        return [env_bin]
    for name in ("opencode", "opencode.exe", "opencode-cli", "opencode-cli.exe"):
        w = shutil.which(name)
        if w:
            return [w]

    cands: list[Path] = []
    appdata = os.environ.get("APPDATA", "").strip()
    if appdata:
        cli_root = Path(appdata) / "ai.opencode.desktop" / "cli"
        if cli_root.is_dir():
            subs = sorted([d for d in cli_root.iterdir() if d.is_dir()], key=lambda x: x.name, reverse=True)
            for s in subs:
                exe = s / "opencode-cli.exe"
                if exe.is_file():
                    cands.append(exe)
    local_app = os.environ.get("LOCALAPPDATA", "").strip()
    if local_app:
        cands.append(Path(local_app) / "Programs" / "ai.opencode.desktop" / "resources" / "opencode-cli.exe")
    # macOS / Linux discovery
    for desktop_cli_root in (
        Path.home() / "Library" / "Application Support" / "ai.opencode.desktop" / "cli",
        Path.home() / ".local" / "share" / "ai.opencode.desktop" / "cli",
    ):
        if desktop_cli_root.is_dir():
            subs = sorted([d for d in desktop_cli_root.iterdir() if d.is_dir()], key=lambda x: x.name, reverse=True)
            for s in subs:
                exe = s / "opencode-cli"
                if exe.is_file():
                    cands.append(exe)
    cands.extend([
        Path("/Applications/OpenCode.app/Contents/Resources/opencode-cli"),
        Path.home() / ".opencode" / "bin" / ("opencode.exe" if os.name == "nt" else "opencode"),
        Path.home() / ".local" / "bin" / ("opencode.exe" if os.name == "nt" else "opencode"),
        Path("/opt/homebrew/bin/opencode"),
        Path("/usr/local/bin/opencode"),
        Path("/usr/bin/opencode"),
    ])
    for c in cands:
        if c.is_file():
            return [str(c)]
    return ["opencode"]


def _default_cwd() -> str:
    cands = [_cfg("DEFAULT_CWD", "")]
    cands.extend(str(p) for p in parse_extra_roots(_cfg("EXTRA_ALLOWED_ROOTS", "")))
    cands.append(str(Path.home()))
    for c in cands:
        if c and os.path.isdir(c):
            return c
    return str(Path.home())


def _parse_model_field(raw: Any) -> str:
    if isinstance(raw, dict):
        pid = str(raw.get("providerID") or "").strip()
        mid = str(raw.get("id") or raw.get("modelID") or "").strip()
        return f"{pid}/{mid}" if pid and mid and "/" not in mid else mid
    if isinstance(raw, str) and raw.strip():
        s = raw.strip()
        if s.startswith("{"):
            try:
                return _parse_model_field(json.loads(s))
            except Exception:
                return s
        return s
    return ""


class OpenCodeAdapter(BaseAdapter):
    id = "opencode"
    label = "OpenCode"
    short_name = "OpenCode"
    badge = "OpenCode · SQLite + CLI"
    accent = "#10b981"
    icon_path = "icons/opencode.png"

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
            "upload_image": False,
        }

    def health_info(self) -> dict[str, Any]:
        now = time.time()
        with _HEALTH_LOCK:
            cached = _HEALTH_CACHE.get("val")
            if cached is not None and now - float(_HEALTH_CACHE.get("t") or 0.0) < 60.0:
                return cached
            cmd = _opencode_cmd()
            cli_ok = Path(cmd[0]).is_file() or bool(shutil.which(cmd[0]))
            db_ok = _db_path().is_file()
            if not cli_ok:
                res: dict[str, Any] = {
                    "ok": False,
                    "cli": False,
                    "logged_in": False,
                    "db": db_ok,
                    "error": "未检测到 OpenCode CLI（请安装 OpenCode 或设置 OPENCODE_BIN）",
                }
            else:
                has_models = db_ok
                if not has_models:
                    try:
                        r = subprocess.run(
                            list(cmd) + ["models"],
                            stdin=subprocess.DEVNULL,
                            capture_output=True,
                            text=True,
                            encoding="utf-8",
                            errors="replace",
                            timeout=6.0,
                            creationflags=0x08000000 if os.name == "nt" else 0,
                        )
                        has_models = r.returncode == 0 and bool((r.stdout or "").strip())
                    except Exception:
                        has_models = False
                res = {"ok": bool(has_models), "cli": True, "logged_in": bool(has_models), "db": db_ok}
                if not has_models:
                    res["error"] = "OpenCode 暂无可用模型，请执行 `opencode auth login` 或配置 provider"
            _HEALTH_CACHE["val"] = res
            _HEALTH_CACHE["t"] = time.time()
            return res

    def extra_file_roots(self) -> list[Path]:
        roots: list[Path] = []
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

    def list_sessions(self, query: str = "", filter_key: str = "") -> tuple[int, dict[str, Any]]:
        dbp = _db_path()
        meta_map = self._load_meta()
        with _JOBS_LOCK:
            active_jobs = dict(_SESSION_JOB)
        seen: dict[str, dict[str, Any]] = {}
        if dbp.is_file():
            try:
                with closing(sqlite3.connect(sqlite_ro_uri(dbp), uri=True, timeout=5.0)) as conn:
                    conn.row_factory = sqlite3.Row
                    rows = conn.execute(
                        """
                        SELECT s.id, s.title, s.directory, s.model, s.time_created, s.time_updated, s.time_archived,
                               (SELECT COUNT(*) FROM session_message m WHERE m.session_id = s.id AND m.type IN ('user', 'assistant')) AS msg_cnt,
                               (SELECT json_extract(m2.data, '$.text') FROM session_message m2
                                WHERE m2.session_id = s.id AND m2.type = 'user'
                                ORDER BY m2.seq ASC LIMIT 1) AS first_user
                        FROM session_v2 s
                        WHERE s.parent_id IS NULL OR s.parent_id = ''
                        ORDER BY COALESCE(s.time_updated, s.time_created) DESC
                        LIMIT 150
                        """
                    ).fetchall()
                for r in rows:
                    sid = str(r["id"])
                    ov = meta_map.get(sid) or {}
                    jid = active_jobs.get(sid)
                    fu = str(r["first_user"] or "").strip()
                    fu_line = fu.splitlines()[0][:50] if fu else ""
                    ts_ms = r["time_updated"] or r["time_created"] or 0
                    seen[sid] = {
                        "id": sid,
                        "title": ov.get("title") or str(r["title"] or "").strip() or fu_line or sid[:14],
                        "source": "opencode",
                        "cwd": ov.get("cwd") or str(r["directory"] or "") or _default_cwd(),
                        "model": ov.get("model") or _parse_model_field(r["model"]) or _default_model_name(),
                        "last_activity_at": max(float(ts_ms) / 1000.0, float(ov.get("updated_at") or 0)),
                        "message_count": int(r["msg_cnt"] or 0),
                        "pinned": bool(ov.get("pinned")),
                        "archived": bool(ov.get("archived", bool(r["time_archived"]))),
                        "status": "running" if jid else "idle",
                        "active_job_id": jid,
                    }
            except Exception:
                pass

        for sid, jid in active_jobs.items():
            if sid not in seen:
                ov = meta_map.get(sid) or {}
                seen[sid] = {
                    "id": sid,
                    "title": ov.get("title") or sid[:14],
                    "source": "opencode",
                    "cwd": ov.get("cwd") or _default_cwd(),
                    "model": ov.get("model") or _default_model_name(),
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
        if ov.get("cwd"):
            return str(ov["cwd"])
        dbp = _db_path()
        if dbp.is_file():
            try:
                with closing(sqlite3.connect(sqlite_ro_uri(dbp), uri=True, timeout=5.0)) as conn:
                    row = conn.execute("SELECT directory FROM session_v2 WHERE id=?", (sid,)).fetchone()
                if row is not None:
                    return str(row[0] or "") or _default_cwd()
            except Exception:
                pass
        return _default_cwd() if ov else ""

    def get_session(self, sid: str) -> tuple[int, dict[str, Any]]:
        dbp = _db_path()
        ov = self._load_meta().get(sid) or {}
        title = ov.get("title") or ""
        cwd = ov.get("cwd") or ""
        det_model = ""
        found_db = False
        ui_msgs: list[dict[str, Any]] = []

        if dbp.is_file():
            try:
                with closing(sqlite3.connect(sqlite_ro_uri(dbp), uri=True, timeout=5.0)) as conn:
                    conn.row_factory = sqlite3.Row
                    sr = conn.execute("SELECT title, directory, model FROM session_v2 WHERE id=?", (sid,)).fetchone()
                    if sr:
                        found_db = True
                        title = title or str(sr["title"] or "").strip()
                        cwd = cwd or str(sr["directory"] or "")
                        det_model = _parse_model_field(sr["model"])
                    mrows = conn.execute(
                        "SELECT id, type, time_created, data FROM session_message WHERE session_id=? ORDER BY seq DESC, id DESC LIMIT 500",
                        (sid,),
                    ).fetchall()
                    mrows.reverse()
                    if mrows:
                        mids = [mr["id"] for mr in mrows]
                        ph = ",".join("?" for _ in mids)
                        prows = conn.execute(
                            f"SELECT message_id, ordinal, type, call_id, data FROM session_part WHERE session_id=? AND message_id IN ({ph}) ORDER BY ordinal ASC",
                            (sid, *mids),
                        ).fetchall()
                    else:
                        prows = []

                parts_by_msg: dict[str, list[dict[str, Any]]] = {}
                for pr in prows:
                    try:
                        pdata = json.loads(pr["data"])
                    except Exception:
                        continue
                    if isinstance(pdata, dict):
                        pdata.setdefault("type", pr["type"])
                        pdata.setdefault("call_id", pr["call_id"])
                        parts_by_msg.setdefault(pr["message_id"], []).append(pdata)

                idx = 0
                for mr in mrows:
                    mtype = str(mr["type"] or "")
                    if mtype not in ("user", "assistant"):
                        continue
                    try:
                        mdata = json.loads(mr["data"]) if mr["data"] else {}
                    except Exception:
                        mdata = {}
                    if not isinstance(mdata, dict):
                        mdata = {}
                    t_obj = mdata.get("time") if isinstance(mdata.get("time"), dict) else {}
                    ts = float(t_obj.get("completed") or t_obj.get("created") or mr["time_created"] or 0) / 1000.0
                    if mtype == "assistant" and mdata.get("model"):
                        det_model = _parse_model_field(mdata.get("model")) or det_model

                    texts: list[str] = []
                    thinks: list[str] = []
                    tcs: list[dict[str, Any]] = []
                    t_outs: list[dict[str, Any]] = []
                    found_paths: list[str] = []

                    def _add_p(p: str) -> None:
                        if p and p not in found_paths:
                            found_paths.append(p)

                    if mtype == "user":
                        meta_obj = mdata.get("metadata") if isinstance(mdata.get("metadata"), dict) else {}
                        utxt = str(mdata.get("text") or meta_obj.get("displayText") or "").strip()
                        if utxt:
                            texts.append(utxt)
                            for p in extract_paths_from_text(utxt):
                                _add_p(p)
                    else:
                        for part in parts_by_msg.get(mr["id"], []):
                            ptype = str(part.get("type") or "")
                            if ptype == "text":
                                pt = str(part.get("text") or "").strip()
                                if pt:
                                    texts.append(pt)
                                    for p in extract_paths_from_text(pt):
                                        _add_p(p)
                            elif ptype == "reasoning":
                                rt = str(part.get("text") or "").strip()
                                if rt:
                                    thinks.append(rt)
                            elif ptype == "tool":
                                tname = str(part.get("name") or part.get("tool") or "tool")
                                state = part.get("state") if isinstance(part.get("state"), dict) else {}
                                inp = state.get("input")
                                for p in extract_files_from_value(inp):
                                    _add_p(p)
                                astr = json.dumps(inp, ensure_ascii=False) if inp is not None else "{}"
                                tcs.append({"id": str(part.get("call_id") or part.get("id") or ""), "name": tname, "arguments": astr[:600]})
                                out = state.get("output")
                                if out is None:
                                    content_blk = state.get("content")
                                    if isinstance(content_blk, list):
                                        out = "\n".join(
                                            str(b.get("text") or "") for b in content_blk
                                            if isinstance(b, dict) and b.get("type") == "text"
                                        )
                                    elif isinstance(content_blk, str):
                                        out = content_blk
                                err = state.get("error")
                                if not err and isinstance(state.get("metadata"), dict):
                                    err = state["metadata"].get("error")
                                ostr = out if isinstance(out, str) else (json.dumps(out, ensure_ascii=False) if out is not None else "")
                                estr = err if isinstance(err, str) else (json.dumps(err, ensure_ascii=False) if err is not None else "")
                                is_err = bool(estr) or str(state.get("status") or "") == "error"
                                if ostr or estr:
                                    t_outs.append({"name": tname, "content": estr or ostr, "is_error": is_err})
                        if not texts and isinstance(mdata.get("content"), list):
                            for blk in mdata["content"]:
                                if isinstance(blk, dict) and blk.get("type") == "text" and blk.get("text"):
                                    texts.append(str(blk["text"]))
                        if mdata.get("error"):
                            err_obj = mdata["error"]
                            emsg = err_obj.get("message") if isinstance(err_obj, dict) else str(err_obj)
                            if emsg:
                                texts.append(f"⚠️ 错误：{emsg}")

                    files = []
                    seen_fp = set()
                    for p in found_paths:
                        e = build_file_entry(p)
                        if e and e["path"] not in seen_fp:
                            seen_fp.add(e["path"])
                            files.append(e)
                    if files:
                        register_allowed_files([f["path"] for f in files])

                    body_txt = "\n\n".join(x for x in texts if x.strip()).strip()
                    if mtype == "user":
                        if not title and body_txt:
                            title = body_txt.splitlines()[0][:50]
                        if body_txt or files:
                            idx += 1
                            ui_msgs.append({"id": idx, "role": "user", "content": body_txt, "files": files, "timestamp": ts or None})
                    else:
                        if body_txt or thinks or tcs or files:
                            idx += 1
                            ui_msgs.append({
                                "id": idx,
                                "role": "assistant",
                                "content": body_txt,
                                "reasoning": "\n\n".join(thinks).strip() or None,
                                "tool_calls": tcs or None,
                                "files": files,
                                "timestamp": ts or None,
                            })
                        for to in t_outs:
                            idx += 1
                            ui_msgs.append({
                                "id": idx,
                                "role": "tool",
                                "tool_name": to["name"],
                                "content": to["content"][:6000],
                                "is_error": to["is_error"],
                            })
            except Exception:
                pass

        if not found_db and not ov:
            return 404, {"error": "会话不存在"}

        live = _LIVE_BUFFERS.get(sid)
        if live and (live.get("content") or live.get("reasoning")):
            live_content = str(live.get("content") or "").strip()
            live_reason = str(live.get("reasoning") or "").strip()
            already_persisted = False
            for m in reversed(ui_msgs):
                if m.get("role") == "user":
                    break
                if m.get("role") == "assistant":
                    mc = str(m.get("content") or "").strip()
                    mr = str(m.get("reasoning") or "").strip()
                    if (not live_content or live_content in mc or mc in live_content) and (not live_reason or live_reason in mr or mr in live_reason):
                        already_persisted = True
                    break
            if not already_persisted:
                ui_msgs.append({
                    "id": len(ui_msgs) + 1,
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
                "title": title or ov.get("title") or sid[:14],
                "source": "opencode",
                "cwd": cwd or _default_cwd(),
                "model": ov.get("model") or det_model or _default_model_name(),
                "message_count": len(ui_msgs),
                "active_job_id": active_jid,
                "status": "running" if active_jid else "idle",
            },
            "messages": ui_msgs[-250:],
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
        file_path: str = "",
        model: str | None = None,
    ) -> None:
        meta = (self._load_meta().get(session_id) or {}) if session_id else {}
        run_cwd = cwd or meta.get("cwd") or _default_cwd()
        if not os.path.isdir(run_cwd):
            run_cwd = _default_cwd()
        run_model = (model or meta.get("model") or "").strip()

        cmd = list(_opencode_cmd()) + [
            "run",
            "--format",
            "json",
            "--auto",
            "--thinking",
        ]
        if session_id and not is_new:
            cmd += ["--session", session_id]
        if run_model:
            cmd += ["--model", run_model]
        if file_path and os.path.isfile(file_path):
            cmd += ["--file", file_path]
        cmd.append(text or "你好")

        target_sid = session_id or ""
        if target_sid:
            _LIVE_BUFFERS[target_sid] = _live_init()
            EVENT_BUS.publish("global", "session_status", {"agent": "opencode", "session_id": target_sid, "job_id": job_id, "status": "running"})
            EVENT_BUS.publish(f"session:opencode:{target_sid}", "status", {"status": "running", "job_id": job_id, "session_id": target_sid})

        env = os.environ.copy()
        env.update(parse_env_file(LOCAL_ENV))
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
                    sid_found = str(ev.get("sessionID") or "")
                    if sid_found and sid_found != target_sid:
                        old_sid = target_sid
                        target_sid = sid_found
                        bound_sids.add(target_sid)
                        with _JOBS_LOCK:
                            _JOBS[job_id]["session_id"] = target_sid
                            if old_sid and _SESSION_JOB.get(old_sid) == job_id:
                                _SESSION_JOB.pop(old_sid, None)
                            _SESSION_JOB[target_sid] = job_id
                        if old_sid:
                            _LIVE_BUFFERS.pop(old_sid, None)
                        _LIVE_BUFFERS.setdefault(target_sid, _live_init())
                        meta_kw: dict[str, Any] = {
                            "cwd": run_cwd,
                            "updated_at": time.time(),
                        }
                        if run_model:
                            meta_kw["model"] = run_model
                        if is_new and text:
                            meta_kw["title"] = text.splitlines()[0][:50]
                        self._update_meta(target_sid, **meta_kw)
                        EVENT_BUS.publish("global", "session_status", {"agent": "opencode", "session_id": target_sid, "job_id": job_id, "status": "running"})
                        EVENT_BUS.publish(f"session:opencode:{target_sid}", "status", {"status": "running", "job_id": job_id, "session_id": target_sid})

                    etype = str(ev.get("type") or "")
                    part = ev.get("part") if isinstance(ev.get("part"), dict) else {}
                    if etype == "error":
                        eobj = ev.get("error")
                        if isinstance(eobj, dict):
                            emsg = eobj.get("message")
                            if not emsg and isinstance(eobj.get("data"), dict):
                                emsg = eobj["data"].get("message")
                            if not emsg:
                                etype_err = str(eobj.get("type") or eobj.get("name") or "")
                                estatus = eobj.get("status")
                                emsg = f"{etype_err} ({estatus})" if etype_err and estatus else (etype_err or json.dumps(eobj, ensure_ascii=False)[:300])
                            last_error_msg = str(emsg)
                        else:
                            last_error_msg = str(eobj or "OpenCode 执行错误")
                    elif etype == "step_finish":
                        if str(part.get("reason") or "") == "error" and not last_error_msg:
                            last_error_msg = "OpenCode 步骤执行失败"
                    elif etype in ("text", "message.part.updated") or part.get("type") == "text":
                        pid = str(part.get("id") or part.get("partID") or "")
                        chunk = str(part.get("text") or ev.get("text") or "")
                        delta_val = ev.get("delta") if "delta" in ev else part.get("delta")
                        is_delta = isinstance(delta_val, str) and bool(delta_val)
                        text_val = delta_val if is_delta else chunk
                        if target_sid and text_val:
                            buf = _LIVE_BUFFERS.setdefault(target_sid, _live_init())
                            content, _ = _live_add_part(buf, pid or "__text__", "text", text_val, is_delta=is_delta)
                            EVENT_BUS.publish(f"session:opencode:{target_sid}", "text_delta", {
                                "delta": text_val, "content": content,
                            })
                    elif etype == "reasoning" or part.get("type") == "reasoning":
                        pid = str(part.get("id") or part.get("partID") or "")
                        rchunk = str(part.get("text") or ev.get("text") or "")
                        delta_val = ev.get("delta") if "delta" in ev else part.get("delta")
                        is_delta = isinstance(delta_val, str) and bool(delta_val)
                        rtext_val = delta_val if is_delta else rchunk
                        if target_sid and rtext_val:
                            buf = _LIVE_BUFFERS.setdefault(target_sid, _live_init())
                            _, reasoning = _live_add_part(buf, pid or "__reasoning__", "reasoning", rtext_val, is_delta=is_delta)
                            EVENT_BUS.publish(f"session:opencode:{target_sid}", "reasoning_delta", {
                                "delta": rtext_val, "reasoning": reasoning,
                            })
                    elif etype == "tool_use" or part.get("type") == "tool":
                        if target_sid:
                            tstate = part.get("state") if isinstance(part.get("state"), dict) else {}
                            EVENT_BUS.publish(f"session:opencode:{target_sid}", "tool_event", {
                                "name": str(part.get("tool") or part.get("name") or "tool"),
                                "status": str(tstate.get("status") or "running"),
                                "call_id": str(part.get("id") or part.get("callID") or ""),
                            })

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
                    final_error = last_error_msg or "\n".join(err_lines[-10:]) or f"opencode 退出码 {rc}"
                    _JOBS[job_id]["error"] = final_error
                    final_status = "error"
                else:
                    _JOBS[job_id]["status"] = "done"
            if target_sid:
                self._update_meta(target_sid, updated_at=time.time())
                _LIVE_BUFFERS.pop(target_sid, None)
                EVENT_BUS.publish(f"session:opencode:{target_sid}", "done" if final_status != "error" else "error", {
                    "status": final_status, "error": final_error, "session_id": target_sid,
                })
        except Exception as exc:
            with _JOBS_LOCK:
                _JOBS[job_id]["status"] = "error"
                _JOBS[job_id]["error"] = f"执行异常：{exc}"
            if target_sid:
                _LIVE_BUFFERS.pop(target_sid, None)
                EVENT_BUS.publish(f"session:opencode:{target_sid}", "error", {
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
                EVENT_BUS.publish("global", "session_status", {"agent": "opencode", "session_id": target_sid, "job_id": job_id, "status": end_status})

    def _enqueue(self, sid: str | None, text: str, is_new: bool = False, **kw: Any) -> tuple[int, dict[str, Any]]:
        with _JOBS_LOCK:
            prune_jobs_dict(_JOBS)
            if not is_new and sid and sid in _SESSION_JOB:
                return 409, {"error": "当前会话仍有任务正在运行，请稍候或先点击停止"}
            jid = secrets.token_hex(8)
            _JOBS[jid] = {
                "id": jid, "session_id": None if is_new else sid,
                "status": "running", "error": None, "started_at": time.time(),
                "ended_at": None, "pid": None, "aborted": False,
            }
            if not is_new and sid:
                _SESSION_JOB[sid] = jid
        threading.Thread(target=self._run_turn, args=(sid, text, jid), kwargs={"is_new": is_new, **kw}, daemon=True).start()
        return 200, {"job_id": jid, "session_id": None if is_new else sid}

    def new_conversation(self, body: dict[str, Any]) -> tuple[int, dict[str, Any]]:
        text = str(body.get("text") or "").strip()
        file_path = str(body.get("file") or "").strip()
        if not text and not file_path:
            return 400, {"error": "消息不能为空"}
        return self._enqueue(
            None, text, is_new=True,
            cwd=str(body.get("cwd") or "").strip() or None,
            file_path=file_path,
            model=str(body.get("model") or "").strip() or None,
        )

    def send_message(self, sid: str, body: dict[str, Any]) -> tuple[int, dict[str, Any]]:
        text = str(body.get("text") or "").strip()
        file_path = str(body.get("file") or "").strip()
        if not text and not file_path:
            return 400, {"error": "消息不能为空"}
        model = str(body.get("model") or "").strip() or None
        return self._enqueue(sid, text, is_new=False, file_path=file_path, model=model)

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

    @staticmethod
    def _build_models_payload(grouped: dict[str, list[dict[str, str]]]) -> dict[str, Any]:
        merged: dict[str, list[dict[str, str]]] = {}
        seen_ids: set[str] = set()
        for p, ms in grouped.items():
            for m in ms:
                mid = str(m.get("model") or m.get("id") or "")
                if mid and mid not in seen_ids:
                    seen_ids.add(mid)
                    merged.setdefault(p, []).append(m)
        for p, ms in _read_opencode_config_models().items():
            for m in ms:
                mid = str(m.get("model") or m.get("id") or "")
                if mid and mid not in seen_ids:
                    seen_ids.add(mid)
                    merged.setdefault(p, []).append(m)
        if not merged:
            merged = {
                "opencode": [
                    {"id": "opencode/deepseek-v4.1-flash-free", "key": "opencode/deepseek-v4.1-flash-free", "model": "opencode/deepseek-v4.1-flash-free", "label": "deepseek-v4.1-flash-free"},
                    {"id": "opencode/mimo-v2.6-flash-free", "key": "opencode/mimo-v2.6-flash-free", "model": "opencode/mimo-v2.6-flash-free", "label": "mimo-v2.6-flash-free"},
                ]
            }
        groups = [{"provider": p, "name": p.title(), "models": ms} for p, ms in merged.items() if ms]
        default_m = _cfg("OPENCODE_DEFAULT_MODEL", "").strip() or (groups[0]["models"][0]["id"] if groups and groups[0]["models"] else "")
        return {"groups": groups, "default": default_m, "efforts": [], "effort_levels": [], "current_effort": ""}

    def _refresh_models_worker(self) -> None:
        global _MODELS_REFRESHING
        try:
            grouped: dict[str, list[dict[str, str]]] = {}
            cmd = _opencode_cmd()
            if Path(cmd[0]).is_file() or shutil.which(cmd[0]):
                try:
                    r = subprocess.run(
                        list(cmd) + ["models"],
                        stdin=subprocess.DEVNULL,
                        capture_output=True,
                        text=True,
                        encoding="utf-8",
                        errors="replace",
                        timeout=12.0,
                        creationflags=0x08000000 if os.name == "nt" else 0,
                    )
                    if r.returncode == 0:
                        for ln in (r.stdout or "").splitlines():
                            mid = ln.strip()
                            if not mid or "/" not in mid:
                                continue
                            prov, name = mid.split("/", 1)
                            grouped.setdefault(prov, []).append({"id": mid, "key": mid, "model": mid, "label": name})
                except Exception:
                    pass
            with _MODELS_LOCK:
                if grouped or _MODELS_CACHE.get("val") is None:
                    _MODELS_CACHE["val"] = self._build_models_payload(grouped)
                _MODELS_CACHE["t"] = time.time()
        finally:
            with _MODELS_LOCK:
                _MODELS_REFRESHING = False

    def _start_models_refresh(self) -> None:
        global _MODELS_REFRESHING
        with _MODELS_LOCK:
            if _MODELS_REFRESHING:
                return
            _MODELS_REFRESHING = True
        threading.Thread(
            target=self._refresh_models_worker,
            daemon=True,
            name="opencode-models-refresh",
        ).start()

    def list_models(self) -> tuple[int, dict[str, Any]]:
        now = time.time()
        with _MODELS_LOCK:
            cached = _MODELS_CACHE.get("val")
            cached_t = float(_MODELS_CACHE.get("t") or 0.0)
        if cached is not None:
            if now - cached_t >= _MODELS_TTL:
                self._start_models_refresh()
            return 200, cached
        self._start_models_refresh()
        return 200, self._build_models_payload({})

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
        dbp = _db_path()
        if dbp.is_file():
            try:
                with closing(sqlite3.connect(sqlite_ro_uri(dbp), uri=True, timeout=4.0)) as conn:
                    for (wt,) in conn.execute("SELECT DISTINCT worktree FROM project WHERE worktree != '' LIMIT 30").fetchall():
                        _add(str(wt or ""))
                    for (d,) in conn.execute("SELECT DISTINCT directory FROM session_v2 WHERE directory != '' ORDER BY time_updated DESC LIMIT 30").fetchall():
                        _add(str(d or ""))
            except Exception:
                pass
        for p in parse_extra_roots(_cfg("EXTRA_ALLOWED_ROOTS", "")):
            _add(str(p))
        _add(str(Path.home()))
        return 200, {"workspaces": dirs[:30], "default": _default_cwd()}

    def session_fingerprint(self, sid: str) -> Any:
        try:
            return (sqlite_sig(_db_path()), stat_sig(META_FILE))
        except Exception:
            return None

    def sessions_fingerprint(self) -> Any:
        try:
            return (sqlite_sig(_db_path()), stat_sig(META_FILE))
        except Exception:
            return None
