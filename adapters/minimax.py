"""MiniMax Code CLI adapter for ARC 2.1 (runtime-state.sqlite + mcode exec)."""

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

from .base import BaseAdapter, is_live_already_persisted, sqlite_sig, stat_sig
from shared.events import EVENT_BUS
from shared.files import register_allowed_files
from shared.paths import build_file_entry, extract_files_from_value, extract_paths_from_text
from shared.proc import (
    atomic_write_json,
    close_proc_pipes,
    drain_stream_bounded,
    feed_stdin_async,
    kill_proc_tree,
    parse_env_file,
    parse_extra_roots,
    parse_ts,
    popen_extra_kwargs,
    prune_jobs_dict,
    read_json_safe,
    resolve_cli_cmd,
    sqlite_ro_uri,
    validate_model_id,
)

ARC2_ROOT = Path(__file__).resolve().parent.parent
LOCAL_ENV = ARC2_ROOT / ".env"
META_FILE = ARC2_ROOT / "data" / "minimax_meta.json"

_META_LOCK = threading.Lock()
_JOBS_LOCK = threading.Lock()
_HEALTH_LOCK = threading.Lock()
_AUTH_LOCK = threading.Lock()
_HEALTH_CACHE: dict[str, Any] = {"t": 0.0, "val": None}
_AUTH_CACHE: dict[str, Any] = {"t": 0.0, "val": None}
_JOBS: dict[str, dict[str, Any]] = {}
_SESSION_JOB: dict[str, str] = {}
_LIVE_BUFFERS: dict[str, dict[str, Any]] = {}

FALLBACK_MODELS: list[tuple[str, str]] = [
    ("minimax/MiniMax-M3", "MiniMax M3"),
    ("minimax/MiniMax-M2.7", "MiniMax M2.7"),
]


def _cfg(key: str, default: str = "") -> str:
    val = parse_env_file(LOCAL_ENV).get(key)
    if val:
        return val
    return os.environ.get(key) or default


def _minimax_home() -> Path:
    custom = _cfg("MINIMAX_HOME", "").strip()
    if custom:
        return Path(custom).expanduser().resolve()
    return (Path.home() / ".minimax").resolve()


def _mcode_home() -> Path:
    return (Path.home() / ".minimax-code").resolve()


def _node_bin() -> str:
    local_app = os.environ.get("LOCALAPPDATA", "").strip()
    for cand in (
        _cfg("NODE_BIN", "").strip(),
        shutil.which("node"),
        shutil.which("node.exe"),
        str(Path(local_app) / "hermes" / "node" / "node.exe") if local_app else "",
        r"C:\Program Files\nodejs\node.exe",
        "/opt/homebrew/bin/node",
        "/usr/local/bin/node",
        "/usr/bin/node",
    ):
        if cand and Path(cand).is_file():
            return cand
    return "node"


def _wrap_mcode_path(p: Path | str) -> list[str] | None:
    path = Path(p)
    if not path.is_file():
        return None
    suffix = path.suffix.lower()
    if suffix in (".js", ".cjs", ".mjs"):
        return [_node_bin(), str(path)]
    if suffix in (".cmd", ".bat") and os.name == "nt":
        resolved = resolve_cli_cmd(str(path), _node_bin())
        if len(resolved) >= 2 or not resolved[0].lower().endswith((".cmd", ".bat")):
            return resolved
        return ["cmd", "/c", str(path)]
    return [str(path)]


def _mcode_cmd() -> list[str]:
    env_bin = _cfg("MCODE_BIN", "").strip()
    if env_bin:
        wrapped = _wrap_mcode_path(env_bin)
        if wrapped:
            return wrapped
        p = Path(env_bin)
        if p.suffix.lower() in (".js", ".cjs", ".mjs"):
            return [_node_bin(), env_bin]
        return [env_bin]

    mc_home = _mcode_home()
    cur_file = mc_home / "current"
    if cur_file.is_file():
        try:
            ver = cur_file.read_text(encoding="utf-8", errors="replace").strip()
            if ver:
                cli_js = mc_home / "releases" / ver / "node_modules" / "@minimax-ai" / "code" / "cli.js"
                if cli_js.is_file():
                    return [_node_bin(), str(cli_js)]
        except OSError:
            pass

    for cand_name in ("mcode", "mcode.exe", "mcode.cmd"):
        w = shutil.which(cand_name)
        if w:
            wrapped = _wrap_mcode_path(w)
            if wrapped:
                return wrapped
            return [w]

    appdata = os.environ.get("APPDATA", "").strip()
    cands: list[Path] = [
        mc_home / "mcode",
        mc_home / "mcode.cmd",
        Path.home() / ".npm-global" / "bin" / "mcode",
        Path.home() / ".local" / "bin" / "mcode",
        Path.home() / ".local" / "share" / "pnpm" / "mcode",
        Path.home() / ".volta" / "bin" / "mcode",
        Path("/opt/homebrew/bin/mcode"),
        Path("/usr/local/bin/mcode"),
    ]
    if appdata:
        cands.extend([
            Path(appdata) / "npm" / "node_modules" / "@minimax-ai" / "code" / "cli.js",
            Path(appdata) / "npm" / "mcode.cmd",
        ])
    for c in cands:
        wrapped = _wrap_mcode_path(c)
        if wrapped:
            return wrapped
    return ["mcode"]


def _mcode_cli_ok(cmd: list[str]) -> bool:
    if not cmd:
        return False
    head = cmd[0]
    if head.lower() == "cmd" and len(cmd) >= 3:
        return Path(cmd[2]).is_file()
    if not (Path(head).is_file() or bool(shutil.which(head))):
        return False
    if len(cmd) > 1 and cmd[0] == _node_bin():
        script = cmd[1]
        if ("/" in script or "\\" in script) and not Path(script).is_file():
            return False
    return True


def _default_cwd() -> str:
    cands = [_cfg("DEFAULT_CWD", "")]
    cands.extend(str(p) for p in parse_extra_roots(_cfg("EXTRA_ALLOWED_ROOTS", "")))
    cands.append(str(Path.home()))
    for c in cands:
        if c and os.path.isdir(c):
            return c
    return str(Path.home())


def _live_init() -> dict[str, Any]:
    return {"order": [], "types": {}, "parts": {}, "content": "", "reasoning": ""}


def _live_update(buf: dict[str, Any], item_id: str, kind: str, payload: str, mode: str = "delta") -> tuple[str, str]:
    order: list[str] = buf.setdefault("order", [])
    types: dict[str, str] = buf.setdefault("types", {})
    parts: dict[str, str] = buf.setdefault("parts", {})
    if item_id not in types:
        order.append(item_id)
        types[item_id] = kind
        parts[item_id] = payload
    elif mode == "delta":
        parts[item_id] = str(parts.get(item_id) or "") + payload
    elif mode == "set":
        parts[item_id] = payload
    else:
        prev = str(parts.get(item_id) or "")
        if not prev or payload.startswith(prev):
            parts[item_id] = payload
        else:
            parts[item_id] = prev + payload
    content = "\n\n".join(parts[p] for p in order if types.get(p) == "agent_message" and parts.get(p))
    reasoning = "\n\n".join(parts[p] for p in order if types.get(p) == "reasoning" and parts.get(p))
    buf["content"] = content
    buf["reasoning"] = reasoning
    return content, reasoning


def _extract_result_text(raw: Any) -> str:
    if raw is None:
        return ""
    obj = raw
    if isinstance(raw, str):
        s = raw.strip()
        if not s:
            return ""
        try:
            obj = json.loads(s)
        except Exception:
            return s
    if isinstance(obj, dict):
        content = obj.get("content")
        if isinstance(content, list):
            parts = [str(b.get("text") or "") for b in content if isinstance(b, dict) and b.get("type") == "text" and b.get("text")]
            if parts:
                return "\n".join(parts)
        for k in ("text", "output", "result", "message", "error"):
            v = obj.get(k)
            if isinstance(v, str) and v.strip():
                return v.strip()
            if isinstance(v, list):
                parts = [str(b.get("text") or "") for b in v if isinstance(b, dict) and b.get("text")]
                if parts:
                    return "\n".join(parts)
        return json.dumps(obj, ensure_ascii=False)
    if isinstance(obj, list):
        parts = [str(b.get("text") or "") for b in obj if isinstance(b, dict) and b.get("text")]
        if parts:
            return "\n".join(parts)
        return json.dumps(obj, ensure_ascii=False)
    return str(obj)


def _default_minimax_model() -> str:
    cfg_p = _minimax_home() / "config.yaml"
    if cfg_p.is_file():
        try:
            for ln in cfg_p.read_text(encoding="utf-8", errors="replace").splitlines():
                m = re.match(r"^defaultModel:\s*['\"]?([^\s'\"#]+)", ln)
                if m:
                    val = m.group(1).strip()
                    if val:
                        return val
        except OSError:
            pass
    return FALLBACK_MODELS[0][0]


def _model_supports_effort(model_id: str) -> bool:
    cfg_p = _minimax_home() / "config.yaml"
    if not cfg_p.is_file():
        return False
    short = model_id.split("/", 1)[1] if "/" in model_id else model_id
    try:
        lines = cfg_p.read_text(encoding="utf-8", errors="replace").splitlines()
    except OSError:
        return False
    in_models = False
    cur_model = ""
    model_indent = 0
    in_thinking = False
    thinking_indent = 0
    eff_opts: dict[str, list[str]] = {}
    for ln in lines:
        if not ln.strip() or ln.lstrip().startswith("#"):
            continue
        indent = len(ln) - len(ln.lstrip())
        stripped = ln.strip()
        if indent == 0:
            in_models = False
            cur_model = ""
            in_thinking = False
            continue
        if stripped == "models:" and indent in (4, 6):
            in_models = True
            cur_model = ""
            model_indent = indent + 2
            continue
        if not in_models:
            continue
        if indent == model_indent and stripped.endswith(":"):
            cur_model = stripped[:-1].strip()
            in_thinking = False
            eff_opts.setdefault(cur_model, [])
            continue
        if not cur_model:
            continue
        if indent > model_indent and stripped == "thinking:":
            in_thinking = True
            thinking_indent = indent
            continue
        if in_thinking:
            if indent <= thinking_indent and not stripped.startswith("-"):
                if stripped != "thinking:":
                    in_thinking = False
            if in_thinking and stripped == "effortOptions:":
                continue
            if in_thinking and stripped.startswith("- "):
                opt = stripped[2:].strip().strip("'\"")
                if opt:
                    eff_opts[cur_model].append(opt)
    opts = eff_opts.get(short) or []
    return any(o != "default" for o in opts)


def _parse_config_models() -> list[dict[str, str]]:
    cfg_p = _minimax_home() / "config.yaml"
    models: list[dict[str, str]] = []
    seen: set[str] = set()
    if cfg_p.is_file():
        try:
            lines = cfg_p.read_text(encoding="utf-8", errors="replace").splitlines()
            in_provider = False
            in_models = False
            cur_prov = ""
            for ln in lines:
                if not ln.strip() or ln.lstrip().startswith("#"):
                    continue
                indent = len(ln) - len(ln.lstrip())
                stripped = ln.strip()
                if indent == 0:
                    in_provider = stripped == "provider:"
                    in_models = False
                    cur_prov = ""
                elif in_provider and indent == 2 and stripped.endswith(":"):
                    cur_prov = stripped[:-1].strip()
                    in_models = False
                elif in_provider and cur_prov and indent == 4:
                    in_models = stripped == "models:"
                elif in_models and indent == 6 and stripped.endswith(":"):
                    mid = stripped[:-1].strip()
                    if mid:
                        full_id = f"{cur_prov}/{mid}" if "/" not in mid else mid
                        if full_id not in seen:
                            seen.add(full_id)
                            models.append({"id": full_id, "key": full_id, "model": full_id, "label": mid})
        except Exception:
            pass
    for mid, lbl in FALLBACK_MODELS:
        if mid not in seen:
            seen.add(mid)
            models.append({"id": mid, "key": mid, "model": mid, "label": lbl})
    return models


def _check_minimax_auth(ttl: float = 30.0) -> tuple[bool, str]:
    if _cfg("MINIMAX_API_KEY", "").strip():
        return True, "env_api_key"
    cfg_p = _minimax_home() / "config.yaml"
    if cfg_p.is_file():
        try:
            txt = cfg_p.read_text(encoding="utf-8", errors="replace")
            for m in re.finditer(r"^\s*apiKey:\s*['\"]?([^\s'\"]+)", txt, re.M):
                val = m.group(1).strip()
                if val and not val.startswith("sk-xxx") and "placeholder" not in val.lower():
                    return True, "config_api_key"
        except OSError:
            pass

    now = time.time()
    with _AUTH_LOCK:
        cached = _AUTH_CACHE.get("val")
        eff_ttl = ttl if (cached is not None and cached[0]) else min(ttl, 5.0)
        if cached is not None and now - float(_AUTH_CACHE.get("t") or 0.0) < eff_ttl:
            return cached

        res: tuple[bool, str] = (False, "未登录 MiniMax Code 账号（请执行 `mcode login` 或配置 MINIMAX_API_KEY）")
        auth_root = _minimax_home() / "auth"
        if auth_root.is_dir():
            for auth_file in auth_root.rglob("auth.json"):
                obj = read_json_safe(auth_file, {})
                recs = obj.get("records") if isinstance(obj, dict) else None
                if isinstance(recs, dict) and len(recs) > 0:
                    st_obj = read_json_safe(auth_file.parent / "auth-state.json", {})
                    st = str((st_obj or {}).get("status") or "").lower()
                    if st not in ("authorizing", "logged_out", "signed_out", "error"):
                        res = (True, "oauth_records")
                        break
        _AUTH_CACHE["val"] = res
        _AUTH_CACHE["t"] = time.time()
        return res


class MinimaxAdapter(BaseAdapter):
    id = "minimax"
    label = "MiniMax Code"
    short_name = "MiniMax"
    badge = "MiniMax · mcode CLI"
    accent = "#f04e6e"
    icon_path = "icons/minimax.png"

    def active_session_ids(self) -> set[str]:
        with _JOBS_LOCK:
            return set(_SESSION_JOB.keys())

    def default_cwd(self) -> str:
        return _default_cwd()

    def capabilities(self) -> dict[str, Any]:
        return {
            "models": True,
            "effort": True,
            "workspaces": True,
            "rename": True,
            "archive": True,
            "pin": True,
            "rewind": False,
            "upload_file": True,
            "upload_image": False,
        }

    def _db_path(self) -> Path:
        return _minimax_home() / "v2" / "sqlite" / "runtime-state.sqlite"

    def health_info(self) -> dict[str, Any]:
        now = time.time()
        with _HEALTH_LOCK:
            cached = _HEALTH_CACHE.get("val")
            eff_ttl = 60.0 if (isinstance(cached, dict) and cached.get("ok")) else 5.0
            if cached is not None and now - float(_HEALTH_CACHE.get("t") or 0.0) < eff_ttl:
                return cached
            cmd = _mcode_cmd()
            cli_ok = _mcode_cli_ok(cmd)
            db_ok = self._db_path().is_file()
            if not cli_ok:
                res: dict[str, Any] = {
                    "ok": False,
                    "cli": False,
                    "logged_in": False,
                    "db": db_ok,
                    "error": "未检测到 MiniMax Code CLI（请安装 @minimax-ai/code 或设置 MCODE_BIN）",
                }
            else:
                logged_in, reason = _check_minimax_auth()
                res = {"ok": logged_in, "cli": True, "logged_in": logged_in, "db": db_ok}
                if not logged_in:
                    res["error"] = reason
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
        dbp = self._db_path()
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
                        SELECT s.session_id, s.title, s.workspace_dir, s.status, s.archived,
                               s.created_at_ms, s.updated_at_ms,
                               (SELECT COUNT(*) FROM local_runtime_message_rows m WHERE m.session_id = s.session_id) AS msg_cnt
                        FROM local_runtime_sessions s
                        WHERE s.parent_session_id IS NULL OR s.parent_session_id = ''
                        ORDER BY COALESCE(s.updated_at_ms, s.created_at_ms) DESC
                        LIMIT 120
                        """
                    ).fetchall()
                for r in rows:
                    sid = str(r["session_id"])
                    ov = meta_map.get(sid) or {}
                    jid = active_jobs.get(sid)
                    ts_ms = r["updated_at_ms"] or r["created_at_ms"] or 0
                    seen[sid] = {
                        "id": sid,
                        "title": ov.get("title") or str(r["title"] or "").strip() or sid[:14],
                        "source": "minimax",
                        "cwd": ov.get("cwd") or str(r["workspace_dir"] or "") or _default_cwd(),
                        "model": ov.get("model") or _default_minimax_model(),
                        "effort": ov.get("effort") or "high",
                        "last_activity_at": max(parse_ts(ts_ms), float(ov.get("updated_at") or 0)),
                        "message_count": int(r["msg_cnt"] or 0),
                        "pinned": bool(ov.get("pinned")),
                        "archived": bool(ov.get("archived", bool(r["archived"]))),
                        "status": "running" if jid else ("error" if r["status"] == "error" else "idle"),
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
                    "source": "minimax",
                    "cwd": ov.get("cwd") or _default_cwd(),
                    "model": ov.get("model") or _default_minimax_model(),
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

    def get_session(self, sid: str) -> tuple[int, dict[str, Any]]:
        dbp = self._db_path()
        ov = self._load_meta().get(sid) or {}
        title = ov.get("title") or ""
        cwd = ov.get("cwd") or ""
        found_db = False
        db_user_total: int | None = None
        ui_msgs: list[dict[str, Any]] = []
        if dbp.is_file():
            try:
                with closing(sqlite3.connect(sqlite_ro_uri(dbp), uri=True, timeout=5.0)) as conn:
                    conn.row_factory = sqlite3.Row
                    sr = conn.execute(
                        "SELECT title, workspace_dir, error_message FROM local_runtime_sessions WHERE session_id=?",
                        (sid,),
                    ).fetchone()
                    if sr:
                        found_db = True
                        title = title or str(sr["title"] or "").strip()
                        cwd = cwd or str(sr["workspace_dir"] or "")
                    uc_row = conn.execute(
                        "SELECT COUNT(*) FROM local_runtime_message_rows WHERE session_id=? AND role='user'",
                        (sid,),
                    ).fetchone()
                    if uc_row is not None:
                        db_user_total = int(uc_row[0] or 0)
                    rows = conn.execute(
                        "SELECT id, role, created_at_ms, data_json FROM local_runtime_message_rows WHERE session_id=? ORDER BY id DESC LIMIT 500",
                        (sid,),
                    ).fetchall()
                rows.reverse()
                idx = 0
                for row in rows:
                    raw_j = row["data_json"]
                    if not raw_j:
                        continue
                    try:
                        obj = json.loads(raw_j)
                    except Exception:
                        continue
                    if not isinstance(obj, dict):
                        continue
                    raw_role = str(obj.get("role") or row["role"] or "").strip()
                    if raw_role not in ("user", "assistant", "tool"):
                        continue
                    ts = parse_ts(obj.get("timestamp") if obj.get("timestamp") not in (None, "") else row["created_at_ms"])
                    if raw_role == "tool":
                        txt = _extract_result_text(obj.get("content") or obj.get("output") or obj.get("msg_content") or "")
                        if txt:
                            idx += 1
                            ui_msgs.append({
                                "id": idx,
                                "role": "tool",
                                "tool_name": str(obj.get("tool_name") or obj.get("name") or "tool"),
                                "content": txt[:6000],
                                "is_error": bool(obj.get("is_error") or obj.get("error")),
                                "timestamp": ts or None,
                            })
                        continue

                    txt = _extract_result_text(obj.get("msg_content") or obj.get("content") or obj.get("text") or "")
                    thinking = str(
                        obj.get("reasoning_content")
                        or obj.get("thinking_content")
                        or obj.get("thinking")
                        or ""
                    ).strip()
                    found_paths: list[str] = list(extract_paths_from_text(txt)) if txt else []
                    tcs: list[dict[str, Any]] = []
                    pending_tool_msgs: list[dict[str, Any]] = []
                    raw_tcs = obj.get("tool_calls") if isinstance(obj.get("tool_calls"), list) else []
                    for tc in raw_tcs:
                        if not isinstance(tc, dict):
                            continue
                        tname = str(tc.get("tool_name") or tc.get("name") or "tool")
                        tcid = str(tc.get("tool_call_id") or tc.get("id") or "")
                        raw_args = tc.get("tool_call_args") if "tool_call_args" in tc else tc.get("arguments")
                        if isinstance(raw_args, str):
                            astr = raw_args
                            try:
                                parsed_args = json.loads(raw_args)
                            except Exception:
                                parsed_args = None
                            if parsed_args is not None:
                                for p in extract_files_from_value(parsed_args):
                                    if p and p not in found_paths:
                                        found_paths.append(p)
                        else:
                            astr = json.dumps(raw_args, ensure_ascii=False) if raw_args is not None else "{}"
                            for p in extract_files_from_value(raw_args):
                                if p and p not in found_paths:
                                    found_paths.append(p)
                        tcs.append({"id": tcid, "name": tname, "arguments": astr[:600]})
                        res_raw = tc.get("tool_call_result_data")
                        rtext = _extract_result_text(res_raw)
                        is_err = False
                        if tc.get("tool_call_status") == 3 or tc.get("error"):
                            is_err = True
                        if isinstance(res_raw, str) and res_raw.strip().startswith("{"):
                            try:
                                r_obj = json.loads(res_raw)
                                if isinstance(r_obj, dict) and (r_obj.get("is_error") or r_obj.get("error")):
                                    is_err = True
                            except Exception:
                                pass
                        if rtext or is_err:
                            pending_tool_msgs.append({
                                "role": "tool",
                                "tool_name": tname,
                                "content": (rtext or "工具执行出错")[:6000],
                                "is_error": is_err,
                                "timestamp": ts or None,
                            })

                    files = []
                    seen_fp: set[str] = set()
                    for p in found_paths:
                        e = build_file_entry(p)
                        if e and e["path"] not in seen_fp:
                            seen_fp.add(e["path"])
                            files.append(e)
                    if files:
                        register_allowed_files([f["path"] for f in files])
                    if txt or thinking or tcs or files:
                        idx += 1
                        ui_msgs.append({
                            "id": idx,
                            "role": raw_role,
                            "content": txt,
                            "reasoning": thinking or None,
                            "tool_calls": tcs or None,
                            "files": files,
                            "timestamp": ts or None,
                        })
                    for ptm in pending_tool_msgs:
                        idx += 1
                        ptm["id"] = idx
                        ui_msgs.append(ptm)
            except Exception:
                pass

        with _JOBS_LOCK:
            active_jid = _SESSION_JOB.get(sid)
        live = _LIVE_BUFFERS.get(sid)
        if not found_db and not ov and not active_jid and not live:
            return 404, {"error": "会话不存在"}

        if live and (live.get("content") or live.get("reasoning")):
            live_content = str(live.get("content") or "").strip()
            live_reason = str(live.get("reasoning") or "").strip()
            if not is_live_already_persisted(ui_msgs, live_content, live_reason):
                ui_msgs.append({
                    "id": len(ui_msgs) + 1,
                    "role": "assistant",
                    "content": live_content,
                    "reasoning": live_reason or None,
                    "streaming": True,
                    "files": [],
                })

        visible = ui_msgs[-250:]
        ui_users = sum(1 for m in ui_msgs if m.get("role") == "user")
        total_users = max(db_user_total, ui_users) if db_user_total is not None else ui_users
        visible_users = sum(1 for m in visible if m.get("role") == "user")
        user_turn_offset = max(0, total_users - visible_users)

        return 200, {
            "session": {
                "id": sid,
                "title": title or sid[:14],
                "source": "minimax",
                "cwd": cwd or _default_cwd(),
                "model": ov.get("model") or _default_minimax_model(),
                "effort": ov.get("effort") or "high",
                "message_count": len(ui_msgs),
                "user_turn_offset": user_turn_offset,
                "active_job_id": active_jid,
                "status": "running" if active_jid else "idle",
            },
            "messages": visible,
        }

    def count_user_turns(self, sid: str) -> int | None:
        dbp = self._db_path()
        if dbp.is_file():
            try:
                with closing(sqlite3.connect(sqlite_ro_uri(dbp), uri=True, timeout=4.0)) as conn:
                    row = conn.execute(
                        "SELECT COUNT(*) FROM local_runtime_message_rows WHERE session_id=? AND role='user'",
                        (sid,),
                    ).fetchone()
                if row is not None:
                    return int(row[0] or 0)
            except Exception:
                pass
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

    def _db_session_cwd(self, sid: str) -> str:
        dbp = self._db_path()
        if dbp.is_file():
            try:
                with closing(sqlite3.connect(sqlite_ro_uri(dbp), uri=True, timeout=3.0)) as conn:
                    r = conn.execute(
                        "SELECT workspace_dir FROM local_runtime_sessions WHERE session_id=?",
                        (sid,),
                    ).fetchone()
                    if r and r[0]:
                        return str(r[0]).strip()
            except Exception:
                pass
        return ""

    def _run_turn(
        self,
        session_id: str | None,
        text: str,
        job_id: str,
        is_new: bool = False,
        cwd: str | None = None,
        file_path: str = "",
        model: str | None = None,
        effort: str | None = None,
    ) -> None:
        meta = (self._load_meta().get(session_id) or {}) if session_id else {}
        db_cwd = self._db_session_cwd(session_id) if (session_id and not is_new and not cwd and not meta.get("cwd")) else ""
        run_cwd = cwd or meta.get("cwd") or db_cwd or _default_cwd()
        if not os.path.isdir(run_cwd):
            run_cwd = _default_cwd()
        run_model = (model or meta.get("model") or _default_minimax_model()).strip()
        run_effort = (effort or meta.get("effort") or "high").strip().lower()

        cmd = list(_mcode_cmd()) + [
            "exec",
            "--input",
            "-",
            "--output-format",
            "stream-json",
            "--permission",
            "full",
            "--cwd",
            run_cwd,
        ]
        if run_model:
            cmd += ["--model", run_model]
        if run_effort in ("low", "medium", "high", "xhigh", "max") and _model_supports_effort(run_model):
            cmd += ["--effort", run_effort]
        if session_id and not is_new:
            cmd += ["--session", session_id]
        if file_path and os.path.isfile(file_path):
            cmd += ["--file", file_path]

        target_sid = "" if is_new else (session_id or "")
        if target_sid:
            _LIVE_BUFFERS[target_sid] = _live_init()
            EVENT_BUS.publish("global", "session_status", {
                "agent": "minimax", "session_id": target_sid, "job_id": job_id, "status": "running",
            })
            EVENT_BUS.publish(f"session:minimax:{target_sid}", "status", {
                "status": "running", "job_id": job_id, "session_id": target_sid,
            })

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
                stdin=subprocess.PIPE,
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
            timed_out = False

            def _on_timeout() -> None:
                nonlocal timed_out
                timed_out = True
                if proc is not None:
                    kill_proc_tree(proc.pid)

            timer = threading.Timer(timeout_sec, _on_timeout)
            timer.daemon = True
            timer.start()

            err_lines, err_thread = drain_stream_bounded(proc.stderr, maxlen=60)
            stdin_thread = feed_stdin_async(proc, (text or "你好").encode("utf-8"))

            last_error_msg = ""

            def _bind_session(sid_found: str) -> None:
                nonlocal target_sid
                if not sid_found or sid_found == target_sid:
                    return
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
                    "model": run_model,
                    "effort": run_effort,
                    "updated_at": time.time(),
                }
                if is_new and text:
                    meta_kw["title"] = text.splitlines()[0][:50]
                self._update_meta(target_sid, **meta_kw)
                EVENT_BUS.publish("global", "session_status", {
                    "agent": "minimax", "session_id": target_sid, "job_id": job_id, "status": "running",
                })
                EVENT_BUS.publish(f"session:minimax:{target_sid}", "status", {
                    "status": "running", "job_id": job_id, "session_id": target_sid,
                })

            def _handle_item(item: dict[str, Any], completed: bool) -> None:
                if not target_sid or not isinstance(item, dict):
                    return
                item_id = str(item.get("id") or "")
                itype = str(item.get("type") or "")
                buf = _LIVE_BUFFERS.setdefault(target_sid, _live_init())
                if itype == "reasoning":
                    if completed:
                        full = str(item.get("content") or item.get("contentDelta") or "")
                        if full:
                            _, reasoning = _live_update(buf, item_id, "reasoning", full, mode="set")
                            EVENT_BUS.publish(f"session:minimax:{target_sid}", "reasoning_delta", {
                                "delta": "", "reasoning": reasoning,
                            })
                    else:
                        delta_val = item.get("contentDelta")
                        full_val = str(item.get("content") or "")
                        if isinstance(delta_val, str) and delta_val:
                            _, reasoning = _live_update(buf, item_id, "reasoning", delta_val, mode="delta")
                            EVENT_BUS.publish(f"session:minimax:{target_sid}", "reasoning_delta", {
                                "delta": delta_val, "reasoning": reasoning,
                            })
                        elif full_val:
                            _, reasoning = _live_update(buf, item_id, "reasoning", full_val, mode="ensure")
                            EVENT_BUS.publish(f"session:minimax:{target_sid}", "reasoning_delta", {
                                "delta": "", "reasoning": reasoning,
                            })
                elif itype == "agent_message":
                    if completed:
                        full = str(item.get("content") or item.get("contentDelta") or "")
                        if full:
                            content, _ = _live_update(buf, item_id, "agent_message", full, mode="set")
                            EVENT_BUS.publish(f"session:minimax:{target_sid}", "text_delta", {
                                "delta": "", "content": content,
                            })
                    else:
                        delta_val = item.get("contentDelta")
                        full_val = str(item.get("content") or "")
                        if isinstance(delta_val, str) and delta_val:
                            content, _ = _live_update(buf, item_id, "agent_message", delta_val, mode="delta")
                            EVENT_BUS.publish(f"session:minimax:{target_sid}", "text_delta", {
                                "delta": delta_val, "content": content,
                            })
                        elif full_val:
                            content, _ = _live_update(buf, item_id, "agent_message", full_val, mode="ensure")
                            EVENT_BUS.publish(f"session:minimax:{target_sid}", "text_delta", {
                                "delta": "", "content": content,
                            })
                elif itype == "tool_call":
                    tc_obj = item.get("toolCall") if isinstance(item.get("toolCall"), dict) else {}
                    tname = str(tc_obj.get("name") or tc_obj.get("tool_name") or item.get("name") or "tool")
                    tcid = str(tc_obj.get("id") or item_id or "")
                    if completed:
                        tstatus = tc_obj.get("status") if "status" in tc_obj else tc_obj.get("tool_call_status")
                        is_err = tstatus in (3, "failed", "error") or bool(tc_obj.get("error") or tc_obj.get("is_error"))
                        tstat_str = "error" if is_err else "completed"
                    else:
                        tstat_str = "running"
                    EVENT_BUS.publish(f"session:minimax:{target_sid}", "tool_event", {
                        "name": tname, "status": tstat_str, "call_id": tcid,
                    })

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
                    sid_found = str(ev.get("sessionId") or ev.get("session_id") or "")
                    if sid_found:
                        _bind_session(sid_found)
                    etype = str(ev.get("type") or "")
                    if etype in ("item.started", "item.updated"):
                        _handle_item(ev.get("item"), completed=False)
                    elif etype == "item.completed":
                        _handle_item(ev.get("item"), completed=True)
                    elif etype == "turn.failed":
                        eobj = ev.get("error")
                        if isinstance(eobj, dict):
                            last_error_msg = str(eobj.get("message") or eobj.get("code") or json.dumps(eobj, ensure_ascii=False)[:300])
                        else:
                            last_error_msg = str(eobj or ev.get("reason") or "MiniMax 执行失败")
                    elif etype == "exec.completed":
                        res = ev.get("result") if isinstance(ev.get("result"), dict) else {}
                        rstatus = str(res.get("status") or "")
                        if rstatus and rstatus != "succeeded" and not last_error_msg:
                            eobj = res.get("error")
                            if isinstance(eobj, dict):
                                last_error_msg = str(eobj.get("message") or eobj.get("code") or json.dumps(eobj, ensure_ascii=False)[:300])
                            else:
                                last_error_msg = str(eobj or f"MiniMax 状态异常：{rstatus}")
                        if rstatus == "succeeded" and target_sid:
                            out_val = res.get("output")
                            if isinstance(out_val, str) and out_val.strip():
                                buf = _LIVE_BUFFERS.setdefault(target_sid, _live_init())
                                if not buf.get("content"):
                                    content, _ = _live_update(buf, "__final_output__", "agent_message", out_val.strip(), mode="set")
                                    EVENT_BUS.publish(f"session:minimax:{target_sid}", "text_delta", {
                                        "delta": "", "content": content,
                                    })

            with _JOBS_LOCK:
                aborted_now = bool((_JOBS.get(job_id) or {}).get("aborted"))
            if aborted_now and proc.poll() is None:
                kill_proc_tree(proc.pid)
            rc = proc.wait()
            err_thread.join(timeout=1.0)
            stdin_thread.join(timeout=0.5)
            final_status = "done"
            final_error = None
            with _JOBS_LOCK:
                aborted = bool((_JOBS.get(job_id) or {}).get("aborted"))
                if aborted:
                    _JOBS[job_id]["status"] = "done"
                    final_status = "aborted"
                elif timed_out:
                    _JOBS[job_id]["status"] = "error"
                    final_error = f"回合超时（>{timeout_sec} 秒）"
                    _JOBS[job_id]["error"] = final_error
                    final_status = "error"
                elif rc != 0 or last_error_msg:
                    _JOBS[job_id]["status"] = "error"
                    final_error = last_error_msg or "\n".join(list(err_lines)[-10:]) or f"mcode 退出码 {rc}"
                    _JOBS[job_id]["error"] = final_error
                    final_status = "error"
                else:
                    _JOBS[job_id]["status"] = "done"
            if target_sid:
                self._update_meta(target_sid, updated_at=time.time(), model=run_model, effort=run_effort)
                _LIVE_BUFFERS.pop(target_sid, None)
                EVENT_BUS.publish(f"session:minimax:{target_sid}", "done" if final_status != "error" else "error", {
                    "status": final_status, "error": final_error, "session_id": target_sid,
                })
        except Exception as exc:
            with _JOBS_LOCK:
                _JOBS[job_id]["status"] = "error"
                _JOBS[job_id]["error"] = f"执行异常：{exc}"
            if target_sid:
                _LIVE_BUFFERS.pop(target_sid, None)
                EVENT_BUS.publish(f"session:minimax:{target_sid}", "error", {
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
            end_error = None
            with _JOBS_LOCK:
                j = _JOBS.get(job_id) or {}
                j["ended_at"] = time.time()
                j["pid"] = None
                if j.get("status") == "error":
                    end_status = "error"
                    end_error = j.get("error")
                if target_sid and _SESSION_JOB.get(target_sid) == job_id:
                    _SESSION_JOB.pop(target_sid, None)
                for bs in bound_sids:
                    if bs and _SESSION_JOB.get(bs) == job_id:
                        _SESSION_JOB.pop(bs, None)
            if target_sid:
                EVENT_BUS.publish("global", "session_status", {
                    "agent": "minimax", "session_id": target_sid, "job_id": job_id, "status": end_status,
                    **({"error": end_error} if end_status == "error" and end_error else {}),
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
        file_path = str(body.get("file") or "").strip()
        if not text and not file_path:
            return 400, {"error": "消息不能为空"}
        try:
            model = validate_model_id(str(body.get("model") or "")) or None
        except ValueError as exc:
            return 400, {"error": str(exc)}
        return self._enqueue(
            None,
            text,
            is_new=True,
            cwd=str(body.get("cwd") or "").strip() or None,
            file_path=file_path,
            model=model,
            effort=str(body.get("effort") or "").strip() or None,
        )

    def send_message(self, sid: str, body: dict[str, Any]) -> tuple[int, dict[str, Any]]:
        text = str(body.get("text") or "").strip()
        file_path = str(body.get("file") or "").strip()
        if not text and not file_path:
            return 400, {"error": "消息不能为空"}
        try:
            model = validate_model_id(str(body.get("model") or "")) or None
        except ValueError as exc:
            return 400, {"error": str(exc)}
        effort = str(body.get("effort") or "").strip() or None
        return self._enqueue(sid, text, is_new=False, file_path=file_path, model=model, effort=effort)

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

    def list_models(self) -> tuple[int, dict[str, Any]]:
        mods = _parse_config_models()
        efforts = [{"value": v, "label": l} for v, l in [("low", "Low"), ("medium", "Medium"), ("high", "High"), ("xhigh", "XHigh"), ("max", "Max")]]
        return 200, {
            "groups": [{"provider": "minimax", "name": "MiniMax Code 模型", "models": mods}],
            "default": _default_minimax_model(),
            "efforts": efforts,
            "effort_levels": efforts,
            "current_effort": "high",
        }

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
        dbp = self._db_path()
        if dbp.is_file():
            try:
                with closing(sqlite3.connect(sqlite_ro_uri(dbp), uri=True, timeout=4.0)) as conn:
                    rows = conn.execute("SELECT DISTINCT workspace_dir FROM local_runtime_sessions WHERE workspace_dir != '' LIMIT 30").fetchall()
                for (wd,) in rows:
                    _add(str(wd or ""))
            except Exception:
                pass
        for p in parse_extra_roots(_cfg("EXTRA_ALLOWED_ROOTS", "")):
            _add(str(p))
        _add(str(Path.home()))
        return 200, {"workspaces": dirs[:30], "default": _default_cwd()}

    def session_fingerprint(self, sid: str) -> Any:
        try:
            return (sqlite_sig(self._db_path()), stat_sig(META_FILE))
        except Exception:
            return None

    def sessions_fingerprint(self) -> Any:
        try:
            return (sqlite_sig(self._db_path()), stat_sig(META_FILE))
        except Exception:
            return None
