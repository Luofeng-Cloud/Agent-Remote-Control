"""Xiaomi MiMo Desktop (OpenCode + SQLite) adapter for ARC 2.1."""

from __future__ import annotations

import json
import os
import re
import secrets
import sqlite3
import sys
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
import uuid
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
    parse_env_file,
    parse_extra_roots,
    prune_jobs_dict,
    read_json_safe,
    sqlite_ro_uri,
)

ARC2_ROOT = Path(__file__).resolve().parent.parent
LOCAL_ENV = ARC2_ROOT / ".env"
META_FILE = ARC2_ROOT / "data" / "mimo_meta.json"

NO_PROXY = urllib.request.build_opener(urllib.request.ProxyHandler({}))
MAX_JOBS = 3

_JOBS_LOCK = threading.Lock()
_JOBS: dict[str, dict[str, Any]] = {}
_SESSION_JOB: dict[str, str] = {}
_SESSION_QUEUE: dict[str, list[str]] = {}
_PENDING_USERS: dict[str, tuple[str, int]] = {}
_META_LOCK = threading.Lock()
_HEALTH_LOCK = threading.Lock()
_HEALTH_CACHE: dict[str, Any] = {"t": 0.0, "val": None}

OFFICIAL_MODELS_FALLBACK = [
    ("mimo-v2.6-pro", "MiMo V2.6 Pro"),
    ("mimo-v2.6-flash", "MiMo V2.6 Flash"),
    ("deepseek-v4-pro", "DeepSeek V4 Pro"),
    ("deepseek-v4.1-flash", "DeepSeek V4.1 Flash"),
    ("glm-5.4", "GLM 5.4"),
    ("kimi-k3.1-pro", "Kimi K3.1 Pro"),
    ("qwen4-max", "Qwen4 Max"),
]


def _cfg(key: str, default: str = "") -> str:
    val = parse_env_file(LOCAL_ENV).get(key)
    if val:
        return val
    return os.environ.get(key) or default


def _desktop_data_dir() -> Path:
    custom = _cfg("MIMO_DESKTOP_DATA_DIR", "").strip()
    if custom:
        return Path(custom).expanduser().resolve()
    if sys.platform == "darwin":
        return (Path.home() / "Library" / "Application Support" / "Xiaomi MiMo").resolve()
    if os.name == "nt":
        appdata = os.environ.get("APPDATA") or str(Path.home() / "AppData" / "Roaming")
        return (Path(appdata) / "Xiaomi MiMo").resolve()
    xdg_cfg = os.environ.get("XDG_CONFIG_HOME") or str(Path.home() / ".config")
    return (Path(xdg_cfg) / "Xiaomi MiMo").resolve()


def _db_path() -> Path:
    custom = _cfg("MIMOCODE_DB_PATH", "").strip()
    if custom:
        return Path(custom).expanduser()
    return Path.home() / ".local" / "share" / "mimocode" / "mimocode.db"


_JSONC_RE = re.compile(r'"(?:\\.|[^"\\])*"|//[^\n]*|/\*[\s\S]*?\*/')


def _strip_jsonc(text: str) -> str:
    def _repl(m: re.Match[str]) -> str:
        s = m.group(0)
        return s if s.startswith('"') else ""
    out = _JSONC_RE.sub(_repl, text)
    return re.sub(r",(\s*[}\]])", r"\1", out)


def _read_mimocode_jsonc_models() -> dict[str, tuple[str, list[dict[str, str]]]]:
    """Read custom provider/models from ~/.config/mimocode/mimocode.jsonc (never exposes keys)."""
    custom_cfg = _cfg("MIMOCODE_CONFIG", "").strip()
    cands = [
        Path(custom_cfg).expanduser() if custom_cfg else None,
        Path.home() / ".config" / "mimocode" / "mimocode.jsonc",
        Path.home() / ".config" / "mimocode" / "mimocode.json",
    ]
    for p in cands:
        if p is None or not p.is_file():
            continue
        try:
            raw = p.read_text(encoding="utf-8", errors="replace")
            obj = json.loads(_strip_jsonc(raw))
        except Exception:
            continue
        prov_obj = obj.get("provider") if isinstance(obj, dict) else None
        if not isinstance(prov_obj, dict):
            continue
        out: dict[str, tuple[str, list[dict[str, str]]]] = {}
        for pid, pval in prov_obj.items():
            if not isinstance(pid, str) or not isinstance(pval, dict):
                continue
            raw_models = pval.get("models")
            if not isinstance(raw_models, dict):
                continue
            pname = str(pval.get("name") or pid).strip() or pid
            mlist: list[dict[str, str]] = []
            for mid, mobj in raw_models.items():
                mid = str(mid or "").strip()
                if not mid:
                    continue
                full = mid if "/" in mid else f"{pid}/{mid}"
                lbl = ""
                if isinstance(mobj, dict):
                    lbl = str(mobj.get("name") or mobj.get("displayName") or "").strip()
                mlist.append({"id": full, "key": full, "model": full, "label": lbl or mid})
            if mlist:
                out[pid] = (pname, mlist)
        if out:
            return out
    return {}


def _default_cwd() -> str:
    cands = [_cfg("DEFAULT_CWD", "")]
    cands.extend(str(p) for p in parse_extra_roots(_cfg("EXTRA_ALLOWED_ROOTS", "")))
    cands.append(str(Path.home()))
    for cand in cands:
        if cand and os.path.isdir(cand):
            return cand
    return str(Path.home())


def _parse_ts(val: Any) -> float:
    if isinstance(val, (int, float)):
        return float(val) / 1000.0 if val > 1e12 else float(val)
    if not isinstance(val, str) or not val:
        return 0.0
    try:
        return datetime.fromisoformat(val.replace("Z", "+00:00")).timestamp()
    except Exception:
        return 0.0


def _desktop_request(method: str, path: str, body: dict | None = None, v2: bool = False, timeout: float = 8.0):
    creds_file = _desktop_data_dir() / "desktop-api.json"
    if not creds_file.is_file():
        return 0, {"code": "desktop-offline", "message": "未检测到 Xiaomi MiMo Desktop 运行状态"}
    try:
        cfg = json.loads(creds_file.read_text(encoding="utf-8"))
        port = int(cfg.get("port") or 0)
        token = str(cfg.get("token") or "").strip()
    except Exception:
        return 0, {"code": "desktop-offline", "message": "desktop-api.json 无效"}
    if not port or not token:
        return 0, {"code": "desktop-offline", "message": "桌面端未就绪"}

    url = f"http://127.0.0.1:{port}{path}"
    data = json.dumps(body, ensure_ascii=False).encode("utf-8") if body is not None else None
    req = urllib.request.Request(url, data=data, method=method)
    req.add_header("Host", f"127.0.0.1:{port}")
    req.add_header("Authorization", f"Bearer {token}")
    if body is not None:
        req.add_header("Content-Type", "application/json")
    if v2:
        req.add_header("x-mimo-host-principal", _cfg("MIMO_DESKTOP_PRINCIPAL", "mimocode-web-remote"))
    try:
        with NO_PROXY.open(req, timeout=timeout) as resp:
            payload = resp.read()
            try:
                return resp.status, json.loads(payload.decode("utf-8"))
            except Exception:
                return resp.status, {"raw": payload.decode("utf-8", "replace")}
    except urllib.error.HTTPError as exc:
        err_raw = exc.read().decode("utf-8", "replace")
        try:
            return exc.code, json.loads(err_raw)
        except Exception:
            return exc.code, {"code": f"http-{exc.code}", "message": err_raw}
    except Exception as exc:
        return 0, {"code": "connect-error", "message": str(exc)}


def _extract_error_text(err_obj: Any) -> str:
    if not isinstance(err_obj, dict):
        return str(err_obj or "")
    data = err_obj.get("data")
    if isinstance(data, dict):
        msg = data.get("message")
        if msg:
            return str(msg)
    return str(err_obj.get("message") or err_obj.get("name") or "")


def _assistant_turn_finished(msg: dict[str, Any]) -> tuple[bool, str]:
    info = msg.get("info") if isinstance(msg.get("info"), dict) else {}
    if info.get("role") != "assistant":
        return False, ""
    if info.get("error"):
        return True, _extract_error_text(info["error"]) or "桌面端执行出错"
    time_obj = info.get("time") if isinstance(info.get("time"), dict) else {}
    if time_obj.get("completed"):
        finish = str(info.get("finish") or "").lower()
        if finish == "tool-calls":
            return False, ""
        return True, ""
    return False, ""


def _opencode_messages_to_ui(raw_messages: list[dict[str, Any]], active_job: bool = False) -> tuple[list[dict[str, Any]], str]:
    ui_msgs: list[dict[str, Any]] = []
    idx = 0
    detected_model = ""
    raw_list = [x for x in (raw_messages or []) if isinstance(x, dict)]
    last_idx = len(raw_list) - 1

    for pos, item in enumerate(raw_list):
        info = item.get("info") if isinstance(item.get("info"), dict) else {}
        parts = item.get("parts") if isinstance(item.get("parts"), list) else []
        role = str(info.get("role") or "assistant")
        msg_uid = str(info.get("id") or "")
        time_obj = info.get("time") if isinstance(info.get("time"), dict) else {}
        ts = _parse_ts(time_obj.get("completed") or time_obj.get("created") or info.get("time_created"))

        model_id = str(info.get("modelID") or "")
        provider_id = str(info.get("providerID") or "")
        if role == "assistant" and model_id:
            detected_model = f"{provider_id}/{model_id}" if (provider_id == "xiaomi" and "/" not in model_id) else model_id

        texts, thinkings, tool_calls, tool_outputs = [], [], [], []
        found_paths: list[str] = []

        def _add_p(p: str) -> None:
            if p and p not in found_paths:
                found_paths.append(p)

        for p in parts:
            if not isinstance(p, dict) or p.get("synthetic") or p.get("ignored"):
                continue
            ptype = str(p.get("type") or "")
            if ptype == "text":
                t = str(p.get("text") or "")
                if not t or (t.lstrip().startswith("<system-reminder>") and t.rstrip().endswith("</system-reminder>")):
                    continue
                texts.append(t)
                for fp in extract_paths_from_text(t):
                    _add_p(fp)
            elif ptype == "reasoning":
                th = str(p.get("text") or "")
                if th:
                    thinkings.append(th)
            elif ptype == "tool":
                tname = str(p.get("tool") or "tool")
                call_id = str(p.get("callID") or p.get("id") or "")
                state = p.get("state") if isinstance(p.get("state"), dict) else {}
                inp = state.get("input")
                for fp in extract_files_from_value(inp):
                    _add_p(fp)
                try:
                    arg_str = json.dumps(inp, ensure_ascii=False) if inp is not None else "{}"
                except Exception:
                    arg_str = str(inp)
                tool_calls.append({"id": call_id, "name": tname, "arguments": arg_str[:600]})
                out = state.get("output")
                err = state.get("error")
                out_str = out if isinstance(out, str) else (json.dumps(out, ensure_ascii=False) if out is not None else "")
                err_str = err if isinstance(err, str) else (json.dumps(err, ensure_ascii=False) if err is not None else "")
                if err_str or out_str:
                    if out_str:
                        for fp in extract_paths_from_text(out_str):
                            _add_p(fp)
                    tool_outputs.append({
                        "call_id": call_id, "name": tname,
                        "is_error": bool(err_str or state.get("status") == "error"),
                        "content": err_str or out_str,
                    })
            elif ptype == "file":
                url = str(p.get("url") or "")
                if url:
                    _add_p(url)
            elif ptype == "patch":
                for fx in (p.get("files") or [])[:20]:
                    if isinstance(fx, str):
                        _add_p(fx)

        files: list[dict[str, Any]] = []
        seen_fp: set[str] = set()
        for fp in found_paths:
            entry = build_file_entry(fp)
            if entry and entry["path"] not in seen_fp:
                seen_fp.add(entry["path"])
                files.append(entry)
        if files:
            register_allowed_files([f["path"] for f in files])

        body_text = "\n\n".join(x for x in texts if x.strip()).strip()
        if role == "user":
            if not body_text and not files:
                continue
            idx += 1
            ui_msgs.append({
                "id": idx, "uid": msg_uid or f"u-{idx}", "role": "user",
                "content": body_text, "files": files, "timestamp": ts or None,
            })
        else:
            err_obj = info.get("error")
            is_completed = bool(time_obj.get("completed") or err_obj)
            is_streaming = (not is_completed) and active_job and pos == last_idx
            if err_obj:
                msg_err = _extract_error_text(err_obj)
                body_text = f"{body_text}\n\n⚠️ 错误：{msg_err}".strip() if body_text else f"⚠️ 请求出错：{msg_err}"
            if body_text or thinkings or tool_calls or files or is_streaming:
                idx += 1
                ui_msgs.append({
                    "id": idx, "uid": msg_uid or f"a-{idx}", "role": "assistant",
                    "content": body_text, "reasoning": "\n\n".join(thinkings).strip() or None,
                    "tool_calls": tool_calls or None, "files": files,
                    "streaming": is_streaming, "timestamp": ts or None,
                })
            for to in tool_outputs:
                idx += 1
                ui_msgs.append({
                    "id": idx, "role": "tool", "tool_name": to["name"],
                    "content": to["content"][:6000], "is_error": to["is_error"],
                })
    return ui_msgs, detected_model


def _mimo_msgs_sig(msgs: list[dict[str, Any]]) -> str:
    if not msgs:
        return "0"
    last = msgs[-1] if isinstance(msgs[-1], dict) else {}
    info = last.get("info") if isinstance(last.get("info"), dict) else {}
    parts = last.get("parts") if isinstance(last.get("parts"), list) else []
    text_len = 0
    for p in parts:
        if isinstance(p, dict):
            text_len += len(str(p.get("text") or ""))
            st = p.get("state")
            if isinstance(st, dict):
                text_len += len(str(st.get("output") or "")) + len(str(st.get("error") or ""))
    t_obj = info.get("time") if isinstance(info.get("time"), dict) else {}
    return f"{len(msgs)}:{info.get('id') or ''}:{len(parts)}:{text_len}:{bool(t_obj.get('completed'))}"


class MimoAdapter(BaseAdapter):
    id = "mimo"
    label = "Xiaomi MiMo"
    short_name = "MiMo"
    badge = "Xiaomi MiMo · OpenCode"
    accent = "#e86314"
    icon_path = "icons/mimo.png"

    def default_cwd(self) -> str:
        return _default_cwd()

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
            "workspaces": True,
            "rename": True,
            "archive": True,
            "pin": False,
            "rewind": False,
            "upload_file": True,
            "upload_image": True,
        }

    def health_info(self) -> dict[str, Any]:
        now = time.time()
        with _HEALTH_LOCK:
            cached = _HEALTH_CACHE.get("val")
            if cached is not None and now - float(_HEALTH_CACHE.get("t") or 0.0) < 15.0:
                return cached
            code, res = _desktop_request("GET", "/v1/health", timeout=2.0)
            connected = code == 200 and isinstance(res, dict) and bool(res.get("ok"))
            db_ok = _db_path().is_file()
            out = {"ok": connected or db_ok, "desktop_connected": connected, "db": db_ok}
            _HEALTH_CACHE["val"] = out
            _HEALTH_CACHE["t"] = time.time()
            return out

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
            data = read_json_safe(META_FILE, {})
            return data if isinstance(data, dict) else {}

    def _update_meta(self, sid: str, **updates: Any) -> None:
        with _META_LOCK:
            data = read_json_safe(META_FILE, {})
            if not isinstance(data, dict):
                data = {}
            entry = data.setdefault(sid, {})
            for k, v in updates.items():
                if v is None:
                    entry.pop(k, None)
                else:
                    entry[k] = v
            atomic_write_json(META_FILE, data)

    def _db_list(self) -> list[dict[str, Any]]:
        dbp = _db_path()
        if not dbp.is_file():
            return []
        try:
            with closing(sqlite3.connect(sqlite_ro_uri(dbp), uri=True, timeout=5.0)) as conn:
                conn.row_factory = sqlite3.Row
                rows = conn.execute(
                    """
                    SELECT s.id, s.title, s.directory, s.time_created, s.time_updated, s.time_archived,
                           (SELECT COUNT(*) FROM message m WHERE m.session_id = s.id) AS msg_cnt
                    FROM session s
                    WHERE s.parent_id IS NULL OR s.parent_id = ''
                    ORDER BY COALESCE(s.time_updated, s.time_created) DESC
                    LIMIT 200
                    """
                ).fetchall()
            return [dict(r) for r in rows]
        except Exception:
            return []

    def _raw_messages(self, sid: str, cwd: str = "") -> list[dict[str, Any]]:
        qs = f"?dir={urllib.parse.quote(cwd)}" if cwd else ""
        code, res = _desktop_request("GET", f"/v1/sessions/{urllib.parse.quote(sid)}/messages{qs}", timeout=6.0)
        if code == 200 and isinstance(res, list):
            return res
        dbp = _db_path()
        if not dbp.is_file():
            return []
        try:
            with closing(sqlite3.connect(sqlite_ro_uri(dbp), uri=True, timeout=5.0)) as conn:
                conn.row_factory = sqlite3.Row
                mrows = conn.execute(
                    "SELECT id, time_created, data FROM message WHERE session_id = ? ORDER BY time_created ASC, id ASC",
                    (sid,),
                ).fetchall()
                prows = conn.execute(
                    "SELECT id, message_id, time_created, data FROM part WHERE session_id = ? ORDER BY time_created ASC, id ASC",
                    (sid,),
                ).fetchall()
            parts_by_msg: dict[str, list[dict[str, Any]]] = {}
            for pr in prows:
                try:
                    pdata = json.loads(pr["data"])
                except Exception:
                    continue
                if isinstance(pdata, dict):
                    pdata.setdefault("id", pr["id"])
                    parts_by_msg.setdefault(pr["message_id"], []).append(pdata)
            out = []
            for mr in mrows:
                try:
                    mdata = json.loads(mr["data"])
                except Exception:
                    continue
                if isinstance(mdata, dict):
                    mdata.setdefault("id", mr["id"])
                    out.append({"info": mdata, "parts": parts_by_msg.get(mr["id"], [])})
            return out
        except Exception:
            return []

    def list_sessions(self, query: str = "", filter_key: str = "") -> tuple[int, dict[str, Any]]:
        meta = self._load_meta()
        with _JOBS_LOCK:
            active_jobs = dict(_SESSION_JOB)
        seen: dict[str, dict[str, Any]] = {}
        code, res = _desktop_request("GET", "/v1/sessions?limit=200", timeout=5.0)
        if code == 200 and isinstance(res, list):
            for s in res:
                if not isinstance(s, dict) or not s.get("id"):
                    continue
                sid = str(s["id"])
                t_obj = s.get("time") if isinstance(s.get("time"), dict) else {}
                m_entry = meta.get(sid) or {}
                jid = active_jobs.get(sid)
                seen[sid] = {
                    "id": sid,
                    "title": m_entry.get("title") or s.get("title") or "(新对话)",
                    "source": "mimocode",
                    "cwd": m_entry.get("cwd") or s.get("directory") or _default_cwd(),
                    "model": m_entry.get("model") or "",
                    "effort": m_entry.get("effort") or "high",
                    "last_activity_at": _parse_ts(t_obj.get("updated") or t_obj.get("created")),
                    "message_count": 0,
                    "archived": bool(m_entry.get("archived", False)),
                    "status": "running" if jid else "idle",
                    "active_job_id": jid,
                }
        for row in self._db_list():
            sid = row["id"]
            if sid in seen:
                seen[sid]["message_count"] = row["msg_cnt"]
                continue
            m_entry = meta.get(sid) or {}
            jid = active_jobs.get(sid)
            seen[sid] = {
                "id": sid,
                "title": m_entry.get("title") or row["title"] or "(新对话)",
                "source": "mimocode",
                "cwd": m_entry.get("cwd") or row["directory"] or _default_cwd(),
                "model": m_entry.get("model") or "",
                "effort": m_entry.get("effort") or "high",
                "last_activity_at": _parse_ts(row["time_updated"] or row["time_created"]),
                "message_count": row["msg_cnt"],
                "archived": bool(m_entry.get("archived", bool(row.get("time_archived")))),
                "status": "running" if jid else "idle",
                "active_job_id": jid,
            }
        items = list(seen.values())
        if filter_key != "archived":
            items = [x for x in items if not x.get("archived")]
        else:
            items = [x for x in items if x.get("archived")]
        if query:
            ql = query.lower()
            items = [x for x in items if ql in (x["title"] or "").lower() or ql in x["id"].lower() or ql in (x["cwd"] or "").lower()]
        items.sort(key=lambda x: x["last_activity_at"], reverse=True)
        return 200, {"sessions": items[:80]}

    def get_session(self, sid: str) -> tuple[int, dict[str, Any]]:
        meta = self._load_meta().get(sid) or {}
        cwd = meta.get("cwd") or ""
        title = meta.get("title") or ""
        dbp = _db_path()
        if dbp.is_file() and (not cwd or not title):
            try:
                with closing(sqlite3.connect(sqlite_ro_uri(dbp), uri=True, timeout=4.0)) as conn:
                    conn.row_factory = sqlite3.Row
                    r = conn.execute("SELECT title, directory FROM session WHERE id=?", (sid,)).fetchone()
                if r:
                    title = title or r["title"] or "(新对话)"
                    cwd = cwd or r["directory"] or _default_cwd()
            except Exception:
                pass
        with _JOBS_LOCK:
            active_jid = _SESSION_JOB.get(sid)
        raw = self._raw_messages(sid, cwd)
        if not raw and not title:
            if active_jid:
                title = title or "(新对话)"
                cwd = cwd or _default_cwd()
            else:
                # verify if session exists on desktop
                code, res = _desktop_request("GET", "/v1/sessions?limit=200", timeout=4.0)
                if code == 200 and isinstance(res, list):
                    hit = next((x for x in res if isinstance(x, dict) and x.get("id") == sid), None)
                    if not hit:
                        return 404, {"error": "会话不存在"}
                    title = hit.get("title") or "(新对话)"
                    cwd = hit.get("directory") or _default_cwd()
                elif code == 0:
                    return 404, {"error": "会话不存在"}
        ui_msgs, det_model = _opencode_messages_to_ui(raw, active_job=bool(active_jid))
        if active_jid:
            pending = _PENDING_USERS.get(sid)
            if pending:
                pend_text, base_uc = pending
                cur_uc = sum(1 for m in ui_msgs if m.get("role") == "user")
                if pend_text and cur_uc <= base_uc:
                    ui_msgs.append({
                        "id": len(ui_msgs) + 1,
                        "role": "user",
                        "content": pend_text,
                        "files": [],
                        "timestamp": None,
                    })
            if not title:
                title = "(新对话)"
            if not cwd:
                cwd = _default_cwd()
        return 200, {
            "session": {
                "id": sid,
                "title": title or sid[:12],
                "source": "mimocode",
                "cwd": cwd or _default_cwd(),
                "model": meta.get("model") or det_model or "xiaomi/mimo-v2.6-pro",
                "effort": meta.get("effort") or "high",
                "message_count": len(ui_msgs),
                "user_turn_offset": 0,
                "active_job_id": active_jid,
                "status": "running" if active_jid else "idle",
            },
            "messages": ui_msgs,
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

    def _run_turn(self, session_id: str | None, text: str, job_id: str,
                  is_new: bool = False, model: str | None = None,
                  effort: str | None = None, cwd: str | None = None,
                  image: str | None = None, file_path: str | None = None) -> None:
        run_cwd = cwd or _default_cwd()
        run_model = model or "xiaomi/mimo-v2.6-pro"
        if "/" not in run_model and run_model.startswith("mimo-"):
            run_model = f"xiaomi/{run_model}"
        run_effort = effort or "high"
        attach_files: list[str] = []
        if image and os.path.isfile(image):
            attach_files.append(image)
        if file_path and os.path.isfile(file_path):
            attach_files.append(file_path)

        prompt = (text or "").strip()
        if attach_files and not prompt:
            prompt = "请分析并处理我附带的文件。"

        target_sid = session_id
        try:
            if is_new:
                _, wres = self.list_workspaces()
                projects = wres.get("workspaces") or []
                run_cwd_norm = run_cwd.replace("\\", "/").lower()
                chosen = next((p["path"] for p in projects if p["path"].replace("\\", "/").lower() == run_cwd_norm), None)
                if not chosen and projects:
                    chosen = projects[0]["path"]
                if not chosen:
                    with _JOBS_LOCK:
                        _JOBS[job_id]["status"] = "error"
                        _JOBS[job_id]["error"] = "Xiaomi MiMo Desktop 尚未打开任何工作区目录，请先在桌面端打开一个文件夹。"
                    return
                run_cwd = chosen
                c_code, c_res = _desktop_request(
                    "POST",
                    "/v2/tasks",
                    body={
                        "createCommandId": str(uuid.uuid4()),
                        "projectId": chosen,
                        "title": (text.splitlines()[0][:40] if text else "远程新对话"),
                    },
                    v2=True,
                    timeout=10.0,
                )
                if c_code not in (200, 201) or not isinstance(c_res, dict) or not c_res.get("taskId"):
                    err_m = (c_res or {}).get("message") or f"HTTP {c_code}"
                    with _JOBS_LOCK:
                        _JOBS[job_id]["status"] = "error"
                        _JOBS[job_id]["error"] = f"创建任务失败：{err_m}"
                    return
                target_sid = str(c_res["taskId"])
                with _JOBS_LOCK:
                    _JOBS[job_id]["session_id"] = target_sid
                    _SESSION_JOB[target_sid] = job_id
                self._update_meta(
                    target_sid,
                    cwd=run_cwd,
                    model=run_model,
                    effort=run_effort,
                    title=(text.splitlines()[0][:40] if text else "远程新对话"),
                )

            if not target_sid:
                with _JOBS_LOCK:
                    _JOBS[job_id]["status"] = "error"
                    _JOBS[job_id]["error"] = "无效的会话 ID"
                return

            EVENT_BUS.publish("global", "session_status", {
                "agent": "mimo", "session_id": target_sid, "job_id": job_id, "status": "running",
                "title": (text.splitlines()[0][:40] if is_new and text else None),
            })
            EVENT_BUS.publish(f"session:mimo:{target_sid}", "status", {
                "status": "running", "job_id": job_id, "session_id": target_sid,
            })

            before_msgs = self._raw_messages(target_sid, run_cwd)
            prev_len = len(before_msgs)
            last_id_before = ((before_msgs[-1].get("info") or {}).get("id") if before_msgs else "") or ""
            base_user_count = sum(
                1 for m in before_msgs if (m.get("info") or {}).get("role") == "user"
            )
            _PENDING_USERS[target_sid] = (prompt, base_user_count)

            used_v2_turn = False
            cmd_id = ""
            if is_new:
                cmd_id = str(uuid.uuid4())
                v2_code, v2_res = _desktop_request(
                    "POST",
                    "/v2/turns",
                    body={
                        "clientCommandId": cmd_id,
                        "conversationId": target_sid,
                        "message": prompt,
                    },
                    v2=True,
                    timeout=15.0,
                )
                if v2_code in (200, 202):
                    used_v2_turn = True
                    with _JOBS_LOCK:
                        _JOBS[job_id]["client_command_id"] = cmd_id
                    if (
                        v2_code == 200
                        and isinstance(v2_res, dict)
                        and str(v2_res.get("status") or "").lower() == "completed"
                    ):
                        EVENT_BUS.publish(f"session:mimo:{target_sid}", "session_updated", {"session_id": target_sid})
                        with _JOBS_LOCK:
                            _JOBS[job_id]["status"] = "done"
                        return
                elif v2_code != 501:
                    err_code = str((v2_res or {}).get("errorCode") or (v2_res or {}).get("code") or "").strip()
                    err_m = (v2_res or {}).get("message") or err_code or f"HTTP {v2_code}"
                    with _JOBS_LOCK:
                        _JOBS[job_id]["status"] = "error"
                        if err_code == "identity-unbound" or "identity-unbound" in err_m:
                            _JOBS[job_id]["error"] = (
                                "MiMo 桌面端已创建新任务，但当前桌面端 API 暂不支持直接向未激活的新任务发送首条消息；"
                                "请在左侧选择已有 MiMo 会话继续对话，或先在 MiMo 桌面端发一条消息激活。"
                            )
                        else:
                            _JOBS[job_id]["error"] = f"桌面端拒绝发送回合：{err_m}"
                    return
            if not used_v2_turn:
                payload: dict[str, Any] = {
                    "message": prompt,
                    "model": run_model,
                    "origin": target_sid,
                    "perm": "full-access",
                    "effort": run_effort,
                }
                if os.path.isdir(run_cwd):
                    payload["dir"] = run_cwd
                if attach_files:
                    payload["files"] = attach_files

                tcode, tres = _desktop_request("POST", f"/v1/sessions/{urllib.parse.quote(target_sid)}/turns", body=payload, timeout=15.0)
                if tcode not in (200, 202):
                    err_m = (tres or {}).get("message") or f"HTTP {tcode}"
                    with _JOBS_LOCK:
                        _JOBS[job_id]["status"] = "error"
                        _JOBS[job_id]["error"] = f"桌面端拒绝发送回合：{err_m}"
                    return

            timeout_sec = int(_cfg("ARC2_JOB_TIMEOUT", "900") or "900")
            deadline = time.time() + timeout_sec
            last_snap_sig = ""
            while time.time() < deadline:
                with _JOBS_LOCK:
                    if (_JOBS.get(job_id) or {}).get("aborted"):
                        _JOBS[job_id]["status"] = "done"
                        return
                time.sleep(0.8)
                if used_v2_turn and cmd_id:
                    q_code, q_res = _desktop_request(
                        "GET",
                        f"/v2/turns?clientCommandId={urllib.parse.quote(cmd_id)}",
                        v2=True,
                        timeout=5.0,
                    )
                    if q_code == 200 and isinstance(q_res, dict):
                        st = str(q_res.get("status") or "").lower()
                        exec_obj = q_res.get("execution") if isinstance(q_res.get("execution"), dict) else {}
                        ex_state = str(exec_obj.get("state") or "").lower()
                        ex_outcome = str(exec_obj.get("outcome") or "").lower()
                        if st in ("failed", "rejected", "cancelled", "stopped", "indeterminate") or ex_outcome in ("failed", "cancelled", "stopped"):
                            err_m = q_res.get("message") or q_res.get("errorCode") or f"桌面端执行失败 ({st or ex_outcome})"
                            EVENT_BUS.publish(f"session:mimo:{target_sid}", "session_updated", {"session_id": target_sid})
                            with _JOBS_LOCK:
                                _JOBS[job_id]["status"] = "error"
                                _JOBS[job_id]["error"] = err_m
                            return
                        if st == "completed" or (ex_state == "ended" and ex_outcome == "completed"):
                            EVENT_BUS.publish(f"session:mimo:{target_sid}", "session_updated", {"session_id": target_sid})
                            with _JOBS_LOCK:
                                _JOBS[job_id]["status"] = "done"
                            return
                now_msgs = self._raw_messages(target_sid, run_cwd)
                snap_sig = _mimo_msgs_sig(now_msgs)
                if snap_sig != last_snap_sig:
                    last_snap_sig = snap_sig
                    EVENT_BUS.publish(f"session:mimo:{target_sid}", "session_updated", {"session_id": target_sid})
                if len(now_msgs) > prev_len or (now_msgs and ((now_msgs[-1].get("info") or {}).get("id") != last_id_before)):
                    tail_slice = now_msgs[prev_len:] if len(now_msgs) > prev_len else now_msgs[-2:]
                    for m in reversed(tail_slice):
                        done, err_text = _assistant_turn_finished(m)
                        if done:
                            with _JOBS_LOCK:
                                if err_text:
                                    _JOBS[job_id]["status"] = "error"
                                    _JOBS[job_id]["error"] = err_text[-1500:]
                                else:
                                    _JOBS[job_id]["status"] = "done"
                            return
            with _JOBS_LOCK:
                _JOBS[job_id]["status"] = "error"
                _JOBS[job_id]["error"] = f"等待桌面端响应超时（>{timeout_sec} 秒）"
        except Exception as exc:
            with _JOBS_LOCK:
                _JOBS[job_id]["status"] = "error"
                _JOBS[job_id]["error"] = f"执行异常：{exc}"
        finally:
            if target_sid:
                _PENDING_USERS.pop(target_sid, None)
            if session_id and session_id != target_sid:
                _PENDING_USERS.pop(session_id, None)
            to_start: list[dict[str, Any]] = []
            final_key = target_sid or session_id
            final_st = "done"
            final_err = None
            with _JOBS_LOCK:
                j = _JOBS.get(job_id)
                if j:
                    j["ended_at"] = time.time()
                    if j["status"] == "running":
                        j["status"] = "done"
                    final_st = j["status"]
                    final_err = j.get("error")
                key = (j or {}).get("session_id") or session_id
                final_key = key or final_key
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
                EVENT_BUS.publish(f"session:mimo:{final_key}", "error" if final_st == "error" else "done", {
                    "status": final_st, "error": final_err, "session_id": final_key,
                })
                same_sid_next = any(nj.get("session_id") == final_key for nj in to_start)
                if not same_sid_next:
                    EVENT_BUS.publish("global", "session_status", {
                        "agent": "mimo", "session_id": final_key, "job_id": job_id,
                        "status": "error" if final_st == "error" else "idle",
                    })
            for nj in to_start:
                p = nj["params"]
                threading.Thread(
                    target=self._run_turn,
                    args=(nj["session_id"], p["text"], nj["id"], p["is_new"], p["model"], p["effort"], p["cwd"], p["image"], p["file"]),
                    daemon=True,
                ).start()

    def _start_job(self, sid: str | None, text: str, is_new: bool = False,
                   model: str | None = None, effort: str | None = None,
                   cwd: str | None = None, image: str | None = None, file_path: str | None = None) -> dict[str, Any]:
        params = {"text": text, "is_new": is_new, "model": model, "effort": effort, "cwd": cwd, "image": image, "file": file_path}
        with _JOBS_LOCK:
            prune_jobs_dict(_JOBS)
            running = sum(1 for j in _JOBS.values() if j["status"] == "running")
            busy = bool(sid and sid in _SESSION_JOB)
            jid = secrets.token_hex(8)
            queued = busy or running >= MAX_JOBS
            _JOBS[jid] = {
                "id": jid, "session_id": sid, "status": "queued" if queued else "running",
                "started_at": time.time(), "ended_at": None, "error": None, "aborted": False,
                "client_command_id": None, "params": params,
            }
            if queued:
                _SESSION_QUEUE.setdefault(sid or f"new-{jid}", []).append(jid)
                return {"job_id": jid, "session_id": sid, "queued": True}
            if sid:
                _SESSION_JOB[sid] = jid
        threading.Thread(
            target=self._run_turn,
            args=(sid, text, jid, is_new, model, effort, cwd, image, file_path),
            daemon=True,
        ).start()
        return {"job_id": jid, "session_id": sid}

    def new_conversation(self, body: dict[str, Any]) -> tuple[int, dict[str, Any]]:
        text = str(body.get("text") or "").strip()
        image = str(body.get("image") or "").strip() or None
        file_path = str(body.get("file") or "").strip() or None
        model = str(body.get("model") or "").strip() or None
        effort = str(body.get("effort") or "").strip().lower() or None
        cwd = str(body.get("cwd") or "").strip() or _default_cwd()
        if not text and not image and not file_path:
            return 400, {"error": "消息、图片或文件不能全部为空"}
        return 200, self._start_job(None, text, is_new=True, model=model, effort=effort, cwd=cwd, image=image, file_path=file_path)

    def send_message(self, sid: str, body: dict[str, Any]) -> tuple[int, dict[str, Any]]:
        text = str(body.get("text") or "").strip()
        image = str(body.get("image") or "").strip() or None
        file_path = str(body.get("file") or "").strip() or None
        if not text and not image and not file_path:
            return 400, {"error": "消息、图片或文件不能全部为空"}
        code, sres = self.get_session(sid)
        if code != 200:
            return code, sres
        sess = sres["session"]
        return 200, self._start_job(
            sid, text, is_new=False, cwd=sess.get("cwd"),
            model=sess.get("model"), effort=sess.get("effort"),
            image=image, file_path=file_path,
        )

    def abort_session(self, sid: str) -> tuple[int, dict[str, Any]]:
        cmd_id = ""
        local_aborted = False
        with _JOBS_LOCK:
            jid = _SESSION_JOB.get(sid)
            if jid and jid in _JOBS:
                _JOBS[jid]["aborted"] = True
                cmd_id = str(_JOBS[jid].get("client_command_id") or "")
                local_aborted = True
            for qjid in _SESSION_QUEUE.pop(sid, None) or []:
                if qjid in _JOBS:
                    _JOBS[qjid]["aborted"] = True
                    _JOBS[qjid]["status"] = "done"
                    _JOBS[qjid]["ended_at"] = time.time()
                    local_aborted = True
        if cmd_id:
            _desktop_request(
                "POST",
                "/v2/turns/stop",
                body={"clientCommandId": cmd_id, "conversationId": sid},
                v2=True,
                timeout=5.0,
            )
        code, _ = _desktop_request("POST", f"/v1/sessions/{urllib.parse.quote(sid)}/abort", body={}, timeout=5.0)
        return 200, {"ok": True, "aborted": bool(local_aborted or code in (200, 202, 204)), "desktop_code": code}

    def abort_job(self, jid: str) -> tuple[int, dict[str, Any]]:
        cmd_id = ""
        sid = ""
        found = False
        was_queued = False
        still_active_for_sid = False
        with _JOBS_LOCK:
            job = _JOBS.get(jid)
            if job:
                found = True
                job["aborted"] = True
                cmd_id = str(job.get("client_command_id") or "")
                sid = str(job.get("session_id") or "")
                if job.get("status") == "queued":
                    was_queued = True
                    job["status"] = "done"
                    job["ended_at"] = time.time()
                qkey = sid or f"new-{jid}"
                q = _SESSION_QUEUE.get(qkey)
                if q and jid in q:
                    q[:] = [x for x in q if x != jid]
                    if not q:
                        _SESSION_QUEUE.pop(qkey, None)
                if sid:
                    still_active_for_sid = (sid in _SESSION_JOB) or bool(_SESSION_QUEUE.get(sid))
        code = 0
        if was_queued:
            if sid:
                EVENT_BUS.publish(f"session:mimo:{sid}", "done", {
                    "status": "aborted", "error": None, "session_id": sid,
                })
                if not still_active_for_sid:
                    EVENT_BUS.publish("global", "session_status", {
                        "agent": "mimo", "session_id": sid, "job_id": jid, "status": "idle",
                    })
            return 200, {"ok": True, "aborted": True, "desktop_code": 0}
        if cmd_id:
            _desktop_request(
                "POST",
                "/v2/turns/stop",
                body={"clientCommandId": cmd_id, "conversationId": sid},
                v2=True,
                timeout=5.0,
            )
        if sid:
            code, _ = _desktop_request("POST", f"/v1/sessions/{urllib.parse.quote(sid)}/abort", body={}, timeout=5.0)
        return 200, {"ok": True, "aborted": bool(found or code in (200, 202, 204)), "desktop_code": code}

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

    def switch_model(self, sid: str, body: dict[str, Any]) -> tuple[int, dict[str, Any]]:
        model = str(body.get("model") or "").strip()
        if not re.fullmatch(r"[A-Za-z0-9._:/-]{1,100}", model):
            return 400, {"error": "模型名不合法"}
        self._update_meta(sid, model=model)
        return 200, {"ok": True, "model": model}

    def switch_effort(self, sid: str, body: dict[str, Any]) -> tuple[int, dict[str, Any]]:
        level = str(body.get("effort") or "").strip().lower()
        if level not in ("low", "medium", "high", "max"):
            return 400, {"error": "强度档位不合法"}
        self._update_meta(sid, effort=level)
        return 200, {"ok": True, "effort": level}

    def list_models(self) -> tuple[int, dict[str, Any]]:
        groups: list[dict[str, Any]] = []
        seen: set[str] = set()

        def _add_model(pid: str, pname: str, full_id: str, label: str) -> None:
            full_id = (full_id or "").strip()
            if not full_id or full_id in seen:
                return
            seen.add(full_id)
            for g in groups:
                if g["provider"] == pid:
                    g["models"].append({"id": full_id, "key": full_id, "model": full_id, "label": (label or full_id).strip()})
                    return
            groups.append({
                "provider": pid,
                "name": pname or pid,
                "models": [{"id": full_id, "key": full_id, "model": full_id, "label": (label or full_id).strip()}],
            })

        # 1. Primary live source: MiMo Desktop v2 /v2/models
        v2_code, v2_res = _desktop_request("GET", "/v2/models", v2=True, timeout=3.0)
        if v2_code == 200 and isinstance(v2_res, dict) and isinstance(v2_res.get("items"), list):
            for item in v2_res["items"]:
                if not isinstance(item, dict):
                    continue
                mid = str(item.get("id") or item.get("model") or "").strip()
                if not mid:
                    continue
                lbl = str(item.get("displayName") or item.get("name") or mid).strip()
                full = mid if "/" in mid else f"xiaomi/{mid}"
                _add_model("xiaomi", "Xiaomi MiMo Official", full, lbl)

        # 2. Fallback for older MiMo Desktop builds (/v1/providers)
        if not groups:
            code, res = _desktop_request("GET", "/v1/providers", timeout=3.0)
            if code == 200 and isinstance(res, dict):
                all_p = res.get("all") or res.get("providers") or []
                connected = set(res.get("connected") or [])
                for p in all_p:
                    if not isinstance(p, dict):
                        continue
                    pid = str(p.get("id") or "").strip()
                    if not pid or (connected and pid not in connected):
                        continue
                    raw_m = p.get("models")
                    if isinstance(raw_m, dict):
                        for mid, mobj in raw_m.items():
                            name = (mobj.get("name") if isinstance(mobj, dict) else None) or str(mid)
                            full = str(mid) if "/" in str(mid) else f"{pid}/{mid}"
                            _add_model(pid, str(p.get("name") or pid), full, str(name))

        # 3. Merge custom providers/models from ~/.config/mimocode/mimocode.jsonc
        for pid, (pname, mlist) in _read_mimocode_jsonc_models().items():
            for m in mlist:
                _add_model(pid, pname, m["model"], m["label"])

        # 4. Merge distinct recent models from local mimocode.db message history
        dbp = _db_path()
        if dbp.is_file():
            try:
                with closing(sqlite3.connect(sqlite_ro_uri(dbp), uri=True, timeout=2.0)) as conn:
                    rows = conn.execute("SELECT data FROM message ORDER BY time_created DESC LIMIT 50").fetchall()
                for (raw,) in rows:
                    if not raw:
                        continue
                    try:
                        obj = json.loads(raw)
                    except Exception:
                        continue
                    if not isinstance(obj, dict):
                        continue
                    p_raw = obj.get("providerID")
                    m_raw = obj.get("modelID") or obj.get("model")
                    pid = p_raw.strip() if isinstance(p_raw, str) and p_raw.strip() else ""
                    if isinstance(m_raw, dict):
                        pid = pid or str(m_raw.get("providerID") or "").strip()
                        mid = str(m_raw.get("modelID") or m_raw.get("model") or "").strip()
                    else:
                        mid = str(m_raw or "").strip()
                    if not mid or len(mid) > 120 or not re.fullmatch(r"[A-Za-z0-9._:/@+-]+", mid):
                        continue
                    if "/" in mid:
                        full = mid
                        parts = mid.split("/", 1)
                        pid = pid or parts[0]
                        lbl = parts[1]
                    else:
                        pid = pid or "xiaomi"
                        full = f"{pid}/{mid}"
                        lbl = mid
                    _add_model(pid, pid, full, lbl)
            except Exception:
                pass

        # 5. Last-resort fallback
        if not groups:
            groups = [{
                "provider": "xiaomi",
                "name": "Xiaomi MiMo Official",
                "models": [
                    {"id": f"xiaomi/{mid}", "key": f"xiaomi/{mid}", "model": f"xiaomi/{mid}", "label": lbl}
                    for mid, lbl in OFFICIAL_MODELS_FALLBACK
                ],
            }]
        efforts = [
            {"value": "low", "label": "Low"},
            {"value": "medium", "label": "Medium"},
            {"value": "high", "label": "High"},
            {"value": "max", "label": "Max"},
        ]
        return 200, {
            "groups": groups,
            "default": groups[0]["models"][0]["model"] if groups and groups[0]["models"] else "xiaomi/mimo-v2.6-pro",
            "effort_levels": efforts,
            "efforts": efforts,
            "current_effort": "high",
        }

    def list_workspaces(self) -> tuple[int, dict[str, Any]]:
        out: list[dict[str, str]] = []
        seen: set[str] = set()
        code, res = _desktop_request("GET", "/v2/projects", v2=True, timeout=4.0)
        if code == 200:
            proj_items = res if isinstance(res, list) else (
                (res.get("projects") or res.get("items") or []) if isinstance(res, dict) else []
            )
            for p in proj_items:
                if isinstance(p, dict) and p.get("id") and p.get("available") is not False:
                    path_str = str(p["id"])
                    k = os.path.normcase(path_str.replace("\\", "/"))
                    if k not in seen:
                        seen.add(k)
                        out.append({"path": path_str, "label": p.get("name") or Path(path_str).name or path_str})
        if out:
            return 200, {"workspaces": out, "default": out[0]["path"]}
        cands = [_default_cwd()]
        cands.extend(str(p) for p in parse_extra_roots(_cfg("EXTRA_ALLOWED_ROOTS", "")))
        cands.append(str(Path.home()))
        for cand in cands:
            if cand and os.path.isdir(cand):
                k = os.path.normcase(cand)
                if k not in seen:
                    seen.add(k)
                    out.append({"path": cand, "label": Path(cand).name or cand})
        return 200, {"workspaces": out, "default": out[0]["path"] if out else _default_cwd()}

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
