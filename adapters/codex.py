"""OpenAI Codex CLI adapter for ARC 2.1 (~/.codex/sessions + codex exec)."""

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
from datetime import datetime
from pathlib import Path
from typing import Any

try:
    import tomllib  # Python 3.11+
except ImportError:
    tomllib = None  # type: ignore[assignment]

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
    popen_extra_kwargs,
    prune_dict_fifo,
    prune_jobs_dict,
    read_json_safe,
    resolve_cli_cmd,
    sqlite_ro_uri,
    validate_model_id,
)
from shared.rewind import atomic_write_lines, backup_file

ARC2_ROOT = Path(__file__).resolve().parent.parent
LOCAL_ENV = ARC2_ROOT / ".env"
META_FILE = ARC2_ROOT / "data" / "codex_meta.json"


def _cfg(key: str, default: str = "") -> str:
    val = parse_env_file(LOCAL_ENV).get(key)
    if val:
        return val
    return os.environ.get(key) or default


CODEX_DIR = Path(_cfg("CODEX_HOME") or (Path.home() / ".codex"))
SESSIONS_DIR = CODEX_DIR / "sessions"
STATE_DB = CODEX_DIR / "state_5.sqlite"

_META_LOCK = threading.Lock()
_JOBS_LOCK = threading.Lock()
_CACHE_LOCK = threading.Lock()
_AUTH_LOCK = threading.Lock()
_AUTH_CACHE: dict[str, Any] = {"t": 0.0, "val": None}
_JOBS: dict[str, dict[str, Any]] = {}
_SESSION_JOB: dict[str, str] = {}
_ROLLOUT_CACHE: dict[str, tuple[int, int, dict[str, Any], list[dict[str, Any]]]] = {}
_LIVE_BUFFERS: dict[str, dict[str, Any]] = {}
_SID_PATH_CACHE: dict[str, Path] = {}


def _default_cwd() -> str:
    cands = [_cfg("DEFAULT_CWD", "")]
    cands.extend(str(p) for p in parse_extra_roots(_cfg("EXTRA_ALLOWED_ROOTS", "")))
    cands.append(str(Path.home()))
    for c in cands:
        if c and os.path.isdir(c):
            return c
    return str(Path.home())


def _codex_cmd() -> list[str]:
    env_bin = _cfg("CODEX_BIN", "").strip()
    if env_bin and Path(env_bin).is_file():
        p = Path(env_bin)
        if p.suffix.lower() in (".js", ".cjs", ".mjs"):
            return [shutil.which("node") or "node", str(p)]
        return resolve_cli_cmd(str(p))
    w = shutil.which("codex") or shutil.which("codex.cmd")
    if w:
        return resolve_cli_cmd(w)
    appdata = os.environ.get("APPDATA", "")
    cands = [
        Path.home() / ".local" / "bin" / ("codex.exe" if os.name == "nt" else "codex"),
        Path("/opt/homebrew/bin/codex"),
        Path("/usr/local/bin/codex"),
    ]
    if appdata:
        cands.extend([
            Path(appdata) / "npm" / "node_modules" / "@openai" / "codex" / "bin" / "codex.js",
            Path(appdata) / "npm" / "node_modules" / "@openai" / "codex-win32-x64" / "vendor" / "x86_64-pc-windows-msvc" / "bin" / "codex.exe",
            Path(appdata) / "npm" / "codex.cmd",
        ])
    for c in cands:
        if c.is_file():
            if c.suffix.lower() in (".js", ".cjs", ".mjs"):
                return [shutil.which("node") or "node", str(c)]
            return resolve_cli_cmd(str(c))
    return ["codex"]


def _read_codex_config() -> dict[str, Any]:
    cfg_p = CODEX_DIR / "config.toml"
    if not cfg_p.is_file():
        return {}
    try:
        raw_text = cfg_p.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return {}
    if tomllib is not None:
        try:
            data = tomllib.loads(raw_text)
            return data if isinstance(data, dict) else {}
        except Exception:
            pass
    out: dict[str, Any] = {}
    for k in ("model", "model_reasoning_effort", "model_catalog_json"):
        m = re.search(rf'^\s*{k}\s*=\s*["\']([^"\']+)["\']', raw_text, re.M)
        if m:
            out[k] = m.group(1).strip()
    return out


def _check_codex_auth(cmd: list[str], ttl: float = 30.0) -> tuple[bool, str]:
    if _cfg("OPENAI_API_KEY", "").strip() or _cfg("CODEX_API_KEY", "").strip():
        return True, "env_api_key"
    auth_obj = read_json_safe(CODEX_DIR / "auth.json", {})
    if isinstance(auth_obj, dict):
        if str(auth_obj.get("OPENAI_API_KEY") or "").strip():
            return True, "auth.json"
        toks = auth_obj.get("tokens")
        if isinstance(toks, dict) and any(str(toks.get(k) or "").strip() for k in ("access_token", "refresh_token", "id_token")):
            return True, "auth.json"
    now = time.time()
    with _AUTH_LOCK:
        cached = _AUTH_CACHE.get("val")
        eff_ttl = ttl if (cached is not None and cached[0]) else min(ttl, 5.0)
        if cached is not None and now - float(_AUTH_CACHE.get("t") or 0.0) < eff_ttl:
            return cached
        env = os.environ.copy()
        env.update(parse_env_file(LOCAL_ENV))
        res: tuple[bool, str] = (False, "未登录 Codex 账号（请执行 `codex login` 或配置 OPENAI_API_KEY）")
        try:
            r = subprocess.run(
                list(cmd) + ["login", "status"],
                env=env,
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                timeout=4.0,
                creationflags=0x08000000 if os.name == "nt" else 0,
            )
            combined = f"{r.stdout or ''}\n{r.stderr or ''}".strip().lower()
            if r.returncode == 0 and "not logged in" not in combined:
                res = (True, "cli_login")
        except Exception:
            pass
        _AUTH_CACHE["val"] = res
        _AUTH_CACHE["t"] = time.time()
        return res


def _parse_ts(val: Any) -> float:
    if isinstance(val, (int, float)):
        return float(val) / 1000.0 if val > 1e12 else float(val)
    if not isinstance(val, str) or not val:
        return 0.0
    try:
        return datetime.fromisoformat(val.replace("Z", "+00:00")).timestamp()
    except Exception:
        return 0.0


def _clean_codex_user_text(raw: str) -> str:
    if not raw:
        return ""
    # Skip boilerplate environment/AGENTS context blocks injected by Codex CLI
    stripped = raw.strip()
    if stripped.startswith("# AGENTS.md") or stripped.startswith("<environment_context>"):
        return ""
    if "## My request for Codex:" in stripped:
        stripped = stripped.split("## My request for Codex:", 1)[1].strip()
    return stripped


def _extract_codex_text(content_list: Any) -> str:
    if isinstance(content_list, str):
        return content_list
    if not isinstance(content_list, list):
        return ""
    out = []
    for item in content_list:
        if isinstance(item, dict) and item.get("type") in ("input_text", "output_text", "text"):
            out.append(str(item.get("text") or ""))
    return "\n".join(x for x in out if x).strip()


def _parse_rollout(path: Path) -> tuple[dict[str, Any], list[dict[str, Any]]]:
    try:
        st = path.stat()
    except OSError:
        return {}, []
    sig = (st.st_mtime_ns, st.st_size)
    key = str(path)
    with _CACHE_LOCK:
        cached = _ROLLOUT_CACHE.get(key)
        if cached and cached[0] == sig[0] and cached[1] == sig[1]:
            return cached[2], cached[3]

    sid = ""
    cwd = ""
    model = ""
    first_user = ""
    updated_at = st.st_mtime
    msgs: list[dict[str, Any]] = []
    idx = 0
    pending_files: list[str] = []

    try:
        lines = path.read_text(encoding="utf-8", errors="replace").splitlines()
    except OSError:
        return {}, []

    for line_idx, line in enumerate(lines):
        line = line.strip()
        if not line:
            continue
        try:
            obj = json.loads(line)
        except Exception:
            continue
        if not isinstance(obj, dict):
            continue
        ts = _parse_ts(obj.get("timestamp"))
        if ts:
            updated_at = max(updated_at, ts)
        et = obj.get("type")
        pl = obj.get("payload") if isinstance(obj.get("payload"), dict) else {}

        if et == "session_meta":
            sid = str(pl.get("id") or sid)
            cwd = str(pl.get("cwd") or cwd)
        elif et == "turn_context":
            if isinstance(pl.get("model"), str):
                model = pl["model"]
            if not cwd and isinstance(pl.get("cwd"), str):
                cwd = pl["cwd"]
        elif et == "response_item":
            ptype = pl.get("type")
            if ptype == "message":
                role = str(pl.get("role") or "")
                txt = _extract_codex_text(pl.get("content"))
                if role == "user":
                    txt = _clean_codex_user_text(txt)
                    if not txt:
                        continue
                    if not first_user:
                        first_user = txt.splitlines()[0][:60]
                    paths = extract_paths_from_text(txt)
                    files = [f for f in (build_file_entry(p) for p in paths) if f]
                    if files:
                        register_allowed_files([f["path"] for f in files])
                    idx += 1
                    msgs.append({"id": idx, "role": "user", "content": txt, "files": files, "timestamp": ts or None, "rewind_token": f"line:{line_idx}"})
                elif role == "assistant":
                    paths = list(pending_files)
                    pending_files.clear()
                    for p in extract_paths_from_text(txt):
                        if p not in paths:
                            paths.append(p)
                    files = []
                    seen_fp = set()
                    for p in paths:
                        f = build_file_entry(p)
                        if f and f["path"] not in seen_fp:
                            seen_fp.add(f["path"])
                            files.append(f)
                    if files:
                        register_allowed_files([f["path"] for f in files])
                    if txt or files:
                        idx += 1
                        msgs.append({"id": idx, "role": "assistant", "content": txt, "files": files, "timestamp": ts or None})
            elif ptype in ("function_call", "custom_tool_call"):
                tname = str(pl.get("name") or "tool")
                raw_args = pl.get("arguments") or pl.get("input") or ""
                for p in extract_files_from_value(raw_args):
                    if p not in pending_files:
                        pending_files.append(p)
                astr = raw_args if isinstance(raw_args, str) else json.dumps(raw_args, ensure_ascii=False)
                idx += 1
                msgs.append({
                    "id": idx, "role": "assistant", "content": "",
                    "tool_calls": [{"name": tname, "arguments": astr[:600]}],
                    "files": [], "timestamp": ts or None,
                })
            elif ptype in ("function_call_output", "custom_tool_call_output"):
                out_s = str(pl.get("output") or "")
                if out_s:
                    idx += 1
                    msgs.append({"id": idx, "role": "tool", "tool_name": "tool", "content": out_s[:4000]})
            elif ptype == "reasoning":
                sm = pl.get("summary")
                if isinstance(sm, list):
                    rt = "\n".join(str(x.get("text") or "") for x in sm if isinstance(x, dict)).strip()
                    if rt:
                        idx += 1
                        msgs.append({"id": idx, "role": "assistant", "content": "", "reasoning": rt, "files": []})

    if not sid:
        m = re.search(r"([0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12})\.jsonl$", path.name, re.I)
        sid = m.group(1) if m else path.stem

    meta_out = {
        "id": sid, "path": str(path), "cwd": cwd or _default_cwd(),
        "model": model or "gpt-5.4", "title": first_user or sid[:12],
        "last_activity_at": updated_at, "message_count": len(msgs),
    }
    with _CACHE_LOCK:
        if len(_ROLLOUT_CACHE) > 300:
            _ROLLOUT_CACHE.clear()
        _ROLLOUT_CACHE[key] = (sig[0], sig[1], meta_out, msgs)
    return meta_out, msgs


class CodexAdapter(BaseAdapter):
    id = "codex"
    label = "Codex"
    short_name = "Codex"
    badge = "OpenAI · CLI"
    accent = "#139b73"
    icon_path = "icons/codex.png"

    def default_cwd(self) -> str:
        return _default_cwd()

    def active_session_ids(self) -> set[str]:
        with _JOBS_LOCK:
            return set(_SESSION_JOB.keys())

    def capabilities(self) -> dict[str, Any]:
        return {
            "models": True,
            "effort": True,
            "workspaces": True,
            "rename": True,
            "archive": True,
            "pin": True,
            "rewind": True,
            "upload_file": True,
            "upload_image": True,
            "permission_modes": ["bypassPermissions", "workspace-write", "read-only"],
        }

    def health_info(self) -> dict[str, Any]:
        cmd = _codex_cmd()
        cmd0 = cmd[0]
        cli_ok = Path(cmd0).is_file() or bool(shutil.which(cmd0))
        sess_ok = SESSIONS_DIR.is_dir()
        if not cli_ok:
            return {"ok": False, "cli": False, "logged_in": False, "sessions_dir": sess_ok, "error": "未检测到 Codex CLI"}
        logged_in, reason = _check_codex_auth(cmd)
        out: dict[str, Any] = {"ok": logged_in, "cli": True, "logged_in": logged_in, "sessions_dir": sess_ok}
        if not logged_in:
            out["error"] = reason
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

    def _db_titles(self) -> dict[str, dict[str, Any]]:
        if not STATE_DB.is_file():
            return {}
        try:
            with closing(sqlite3.connect(sqlite_ro_uri(STATE_DB), uri=True, timeout=3.0)) as conn:
                conn.row_factory = sqlite3.Row
                rows = conn.execute("SELECT id, title, cwd, updated_at FROM threads").fetchall()
            return {r["id"]: dict(r) for r in rows}
        except Exception:
            return {}

    def _iter_rollouts(self) -> list[Path]:
        if not SESSIONS_DIR.is_dir():
            return []
        files = list(SESSIONS_DIR.rglob("rollout-*.jsonl"))
        files.sort(key=lambda x: x.stat().st_mtime if x.exists() else 0, reverse=True)
        return files[:220]

    def _find_rollout(self, sid: str) -> Path | None:
        if not SESSIONS_DIR.is_dir() or not sid:
            return None
        sid_low = sid.lower()
        exact: list[Path] = []
        for p in SESSIONS_DIR.rglob("rollout-*.jsonl"):
            name_low = p.name.lower()
            if name_low == f"{sid_low}.jsonl" or name_low.endswith(f"-{sid_low}.jsonl"):
                exact.append(p)
        if exact:
            exact.sort(key=lambda x: x.stat().st_mtime if x.exists() else 0, reverse=True)
            return exact[0]
        candidates: list[Path] = []
        try:
            for p in SESSIONS_DIR.rglob("rollout-*.jsonl"):
                candidates.append(p)
            candidates.sort(key=lambda x: x.stat().st_mtime if x.exists() else 0, reverse=True)
            for p in candidates[:40]:
                try:
                    with p.open("r", encoding="utf-8", errors="replace") as f:
                        for _ in range(5):
                            ln = f.readline()
                            if not ln:
                                break
                            obj = json.loads(ln)
                            pl = obj.get("payload") if isinstance(obj, dict) and isinstance(obj.get("payload"), dict) else {}
                            if pl.get("id") == sid or pl.get("session_id") == sid:
                                return p
                except Exception:
                    continue
        except OSError:
            pass
        return None

    def list_sessions(self, query: str = "", filter_key: str = "") -> tuple[int, dict[str, Any]]:
        meta_map = self._load_meta()
        db_map = self._db_titles()
        with _JOBS_LOCK:
            active_jobs = dict(_SESSION_JOB)
        items: list[dict[str, Any]] = []
        for fp in self._iter_rollouts():
            m_info, _ = _parse_rollout(fp)
            if not m_info:
                continue
            sid = m_info["id"]
            ov = meta_map.get(sid) or {}
            db_r = db_map.get(sid) or {}
            jid = active_jobs.get(sid)
            items.append({
                "id": sid,
                "title": ov.get("title") or db_r.get("title") or m_info["title"],
                "source": "codex",
                "cwd": ov.get("cwd") or db_r.get("cwd") or m_info["cwd"],
                "model": ov.get("model") or m_info["model"],
                "effort": ov.get("effort") or "high",
                "last_activity_at": max(m_info["last_activity_at"], float(ov.get("updated_at") or 0)),
                "message_count": m_info["message_count"],
                "pinned": bool(ov.get("pinned")),
                "archived": bool(ov.get("archived")),
                "status": "running" if jid else "idle",
                "active_job_id": jid,
            })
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
        ov = self._load_meta().get(sid) or {}
        fp = self._find_rollout(sid)
        live = _LIVE_BUFFERS.get(sid)
        if fp:
            m_info, msgs = _parse_rollout(fp)
        elif ov or live:
            m_info, msgs = {
                "id": sid,
                "cwd": ov.get("cwd") or _default_cwd(),
                "model": ov.get("model") or "gpt-5.4",
                "title": ov.get("title") or sid[:12],
            }, []
        else:
            return 404, {"error": "会话不存在"}
        out_msgs = list(msgs)
        live = _LIVE_BUFFERS.get(sid)
        if live and (live.get("content") or live.get("reasoning")):
            live_content = str(live.get("content") or "").strip()
            live_reason = str(live.get("reasoning") or "").strip()
            if live_content or live_reason:
                if not is_live_already_persisted(out_msgs, live_content, live_reason):
                    out_msgs.append({
                        "id": len(out_msgs) + 1,
                        "role": "assistant",
                        "content": live.get("content") or "",
                        "reasoning": live.get("reasoning") or None,
                        "streaming": True,
                        "files": [],
                    })
        sliced_msgs = out_msgs[-250:]
        total_user_turns = sum(1 for m in msgs if m.get("role") == "user")
        visible_users = sum(1 for m in sliced_msgs if m.get("role") == "user")
        user_turn_offset = max(0, total_user_turns - visible_users)
        with _JOBS_LOCK:
            active_jid = _SESSION_JOB.get(sid)
        return 200, {
            "session": {
                "id": sid,
                "title": ov.get("title") or m_info.get("title") or sid[:12],
                "source": "codex",
                "cwd": ov.get("cwd") or m_info.get("cwd") or _default_cwd(),
                "model": ov.get("model") or m_info.get("model") or "gpt-5.4",
                "effort": ov.get("effort") or "high",
                "permission_mode": ov.get("permission_mode") or _cfg("CODEX_PERMISSION_MODE", "bypassPermissions"),
                "message_count": len(out_msgs),
                "user_turn_offset": user_turn_offset,
                "active_job_id": active_jid,
                "status": "running" if active_jid else "idle",
            },
            "messages": sliced_msgs,
        }

    def count_user_turns(self, sid: str) -> int | None:
        fp = self._find_rollout(sid)
        if not fp:
            ov = self._load_meta().get(sid)
            return 0 if ov else None
        m_info, msgs = _parse_rollout(fp)
        if not m_info:
            return None
        return sum(1 for m in msgs if m.get("role") == "user")

    def rewind_session(self, sid: str, body: dict[str, Any]) -> tuple[int, dict[str, Any]]:
        if sid in self.active_session_ids():
            return 409, {"error": "当前会话正在运行，请先停止后再撤回"}
        fp = self._find_rollout(sid)
        if not fp or not fp.is_file():
            return 404, {"error": "会话记录文件不存在"}
        token = str(body.get("rewind_token") or "").strip()
        m = re.fullmatch(r"line:(\d+)", token)
        if not m:
            return 400, {"error": "无效的撤回定位信息"}
        cut_idx = int(m.group(1))
        try:
            lines = fp.read_text(encoding="utf-8", errors="replace").splitlines()
        except OSError as exc:
            return 500, {"error": f"读取会话文件失败：{exc}"}
        if cut_idx < 0 or cut_idx >= len(lines):
            return 400, {"error": "撤回位置超出会话记录范围"}
        try:
            obj = json.loads(lines[cut_idx].strip())
        except Exception:
            return 400, {"error": "目标消息记录损坏，无法撤回"}
        pl = obj.get("payload") if isinstance(obj, dict) and isinstance(obj.get("payload"), dict) else {}
        if not isinstance(obj, dict) or obj.get("type") != "response_item" or pl.get("type") != "message" or pl.get("role") != "user":
            return 400, {"error": "目标位置不是用户消息"}
        restored_text = _clean_codex_user_text(_extract_codex_text(pl.get("content")))
        if not restored_text:
            restored_text = str(body.get("fallback_text") or "")
        if cut_idx > 0:
            try:
                prev = json.loads(lines[cut_idx - 1].strip())
            except Exception:
                prev = None
            prev_pl = prev.get("payload") if isinstance(prev, dict) and isinstance(prev.get("payload"), dict) else {}
            if isinstance(prev, dict) and prev.get("type") == "event_msg" and prev_pl.get("type") == "user_message":
                cut_idx -= 1
        if backup_file("codex", sid, fp) is None:
            return 500, {"error": "撤回前备份会话文件失败，已中止撤回操作"}
        try:
            atomic_write_lines(fp, lines[:cut_idx])
        except OSError as exc:
            return 500, {"error": f"写回会话文件失败：{exc}"}
        with _CACHE_LOCK:
            _ROLLOUT_CACHE.pop(str(fp), None)
        self._update_meta(sid, updated_at=time.time())
        return 200, {"ok": True, "text": restored_text, "removed_lines": len(lines) - cut_idx}

    def get_job(self, jid: str) -> tuple[int, dict[str, Any]]:
        with _JOBS_LOCK:
            j = _JOBS.get(jid)
            if not j:
                return 404, {"error": "任务不存在"}
            return 200, {
                "id": j["id"], "session_id": j.get("session_id"),
                "status": j["status"], "error": j.get("error"),
                "started_at": j.get("started_at"), "ended_at": j.get("ended_at"),
            }

    def _run_turn(self, session_id: str, text: str, job_id: str, is_new: bool = False,
                  cwd: str | None = None, image: str = "", file_path: str = "",
                  model: str | None = None, effort: str | None = None,
                  perm_mode: str = "") -> None:
        meta = self._load_meta().get(session_id) or {}
        sess_info: dict[str, Any] = {}
        if not is_new and session_id and (not meta.get("cwd") or not meta.get("model")):
            fp_sess = self._find_rollout(session_id)
            if fp_sess is not None:
                sess_info, _ = _parse_rollout(fp_sess)
        run_cwd = cwd or meta.get("cwd") or sess_info.get("cwd") or _default_cwd()
        if not os.path.isdir(run_cwd):
            run_cwd = _default_cwd()
        cfg_model = str(_read_codex_config().get("model") or "").strip()
        run_model = (
            model
            or meta.get("model")
            or sess_info.get("model")
            or _cfg("CODEX_DEFAULT_MODEL", "")
            or cfg_model
            or "gpt-5.4"
        ).strip()
        run_effort = (effort or meta.get("effort") or _cfg("CODEX_DEFAULT_EFFORT", "high")).strip()
        run_perm = (perm_mode or meta.get("permission_mode") or _cfg("CODEX_PERMISSION_MODE", "bypassPermissions")).strip()

        parts = []
        if file_path and os.path.isfile(file_path):
            parts.append(f"[用户附带了文件，请先读取该路径分析: {file_path}]")
        if text:
            parts.append(text)
        prompt = "\n\n".join(parts) or "你好"

        env = os.environ.copy()
        env.update(parse_env_file(LOCAL_ENV))
        env.setdefault("PYTHONUTF8", "1")

        cmd = list(_codex_cmd())
        if is_new:
            cmd += ["exec", "--json", "--skip-git-repo-check"]
            if run_perm == "workspace-write":
                cmd += ["-s", "workspace-write", "-c", 'approval_policy="never"']
            elif run_perm == "read-only":
                cmd += ["-s", "read-only", "-c", 'approval_policy="never"']
            else:
                cmd += ["--dangerously-bypass-approvals-and-sandbox"]
            cmd += ["-C", run_cwd]
        else:
            cmd += ["exec", "resume", "--json", "--skip-git-repo-check"]
            if run_perm == "workspace-write":
                cmd += ["-c", 'sandbox_mode="workspace-write"', "-c", 'approval_policy="never"']
            elif run_perm == "read-only":
                cmd += ["-c", 'sandbox_mode="read-only"', "-c", 'approval_policy="never"']
            else:
                cmd += ["--dangerously-bypass-approvals-and-sandbox"]
            cmd += ["--all"]
        if run_model:
            cmd += ["-m", run_model]
        if run_effort in ("low", "medium", "high", "xhigh"):
            cmd += ["-c", f'model_reasoning_effort="{run_effort}"']
        if image and os.path.isfile(image):
            cmd += ["-i", image]
        if not is_new:
            cmd.append(session_id)
        cmd.append("-")

        target_sid = session_id
        if not is_new:
            _LIVE_BUFFERS[target_sid] = {"content": "", "reasoning": ""}
            with _JOBS_LOCK:
                _JOBS[job_id]["session_id"] = target_sid
                _SESSION_JOB[target_sid] = job_id
            EVENT_BUS.publish("global", "session_status", {
                "agent": "codex", "session_id": target_sid, "job_id": job_id, "status": "running",
            })
            EVENT_BUS.publish(f"session:codex:{target_sid}", "status", {
                "status": "running", "job_id": job_id, "session_id": target_sid,
            })

        proc = None
        timeout_sec = int(_cfg("ARC2_JOB_TIMEOUT", "900") or "900")
        timer = None
        bound_sids: set[str] = {target_sid} if target_sid else set()
        try:
            with _JOBS_LOCK:
                if (_JOBS.get(job_id) or {}).get("aborted"):
                    _JOBS[job_id]["status"] = "done"
                    if target_sid:
                        _LIVE_BUFFERS.pop(target_sid, None)
                    return
            proc = subprocess.Popen(
                cmd, cwd=run_cwd, env=env, stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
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
            feed_stdin_async(proc, prompt.encode("utf-8"))
            if proc.stdout:
                for raw_l in iter(proc.stdout.readline, b""):
                    with _JOBS_LOCK:
                        if (_JOBS.get(job_id) or {}).get("aborted"):
                            break
                    s = raw_l.decode("utf-8", "replace").strip()
                    if not s:
                        continue
                    try:
                        ev = json.loads(s)
                    except Exception:
                        continue
                    if not isinstance(ev, dict):
                        continue
                    et = ev.get("type")
                    if et == "thread.started" and ev.get("thread_id"):
                        old_sid = target_sid
                        real_sid = str(ev["thread_id"]).strip()
                        target_sid = real_sid
                        bound_sids.add(real_sid)
                        if old_sid:
                            _LIVE_BUFFERS.pop(old_sid, None)
                        _LIVE_BUFFERS.setdefault(real_sid, {"content": "", "reasoning": ""})
                        with _JOBS_LOCK:
                            _JOBS[job_id]["session_id"] = real_sid
                            if old_sid and _SESSION_JOB.get(old_sid) == job_id:
                                _SESSION_JOB.pop(old_sid, None)
                            _SESSION_JOB[real_sid] = job_id
                        if is_new:
                            self._update_meta(real_sid, cwd=run_cwd, model=run_model, effort=run_effort, permission_mode=run_perm, updated_at=time.time(), title=(text.splitlines()[0][:50] if text else "Codex 新对话"))
                        EVENT_BUS.publish("global", "session_status", {
                            "agent": "codex", "session_id": real_sid, "job_id": job_id, "status": "running",
                            "title": (text.splitlines()[0][:50] if is_new and text else None),
                        })
                        EVENT_BUS.publish(f"session:codex:{real_sid}", "status", {
                            "status": "running", "job_id": job_id, "session_id": real_sid,
                        })
                    elif et in ("item.started", "item.updated", "item.completed"):
                        item = ev.get("item") if isinstance(ev.get("item"), dict) else {}
                        itype = item.get("type")
                        sess_chan = f"session:codex:{target_sid}"
                        if itype == "agent_message" and isinstance(item.get("text"), str):
                            _LIVE_BUFFERS.setdefault(target_sid, {"content": "", "reasoning": ""})["content"] = item["text"]
                            EVENT_BUS.publish(sess_chan, "text_delta", {"content": item["text"]})
                        elif itype == "reasoning" and isinstance(item.get("text"), str):
                            _LIVE_BUFFERS.setdefault(target_sid, {"content": "", "reasoning": ""})["reasoning"] = item["text"]
                            EVENT_BUS.publish(sess_chan, "reasoning_delta", {"reasoning": item["text"]})
                        elif itype in ("command_execution", "file_change", "mcp_tool_call", "web_search"):
                            EVENT_BUS.publish(sess_chan, "tool_event", {"name": itype, "status": et.split(".")[-1]})
                            if et == "item.completed":
                                EVENT_BUS.publish(sess_chan, "session_updated", {"session_id": target_sid})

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
                elif rc != 0:
                    _JOBS[job_id]["status"] = "error"
                    final_error = "\n".join(list(err_lines)[-10:]) or f"Codex 退出码 {rc}"
                    _JOBS[job_id]["error"] = final_error
                    final_status = "error"
                else:
                    _JOBS[job_id]["status"] = "done"
            if target_sid and not target_sid.startswith("pending_"):
                self._update_meta(target_sid, updated_at=time.time())
                EVENT_BUS.publish(f"session:codex:{target_sid}", "done" if final_status != "error" else "error", {
                    "status": final_status, "error": final_error, "session_id": target_sid,
                })
        except Exception as exc:
            with _JOBS_LOCK:
                _JOBS[job_id]["status"] = "error"
                _JOBS[job_id]["error"] = f"执行异常：{exc}"
            if target_sid and not target_sid.startswith("pending_"):
                EVENT_BUS.publish(f"session:codex:{target_sid}", "error", {
                    "status": "error", "error": f"执行异常：{exc}", "session_id": target_sid,
                })
        finally:
            if timer:
                timer.cancel()
            close_proc_pipes(proc)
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
                if _SESSION_JOB.get(target_sid) == job_id:
                    _SESSION_JOB.pop(target_sid, None)
                if _SESSION_JOB.get(session_id) == job_id:
                    _SESSION_JOB.pop(session_id, None)
                for bs in bound_sids:
                    if bs and _SESSION_JOB.get(bs) == job_id:
                        _SESSION_JOB.pop(bs, None)
            if target_sid and not target_sid.startswith("pending_"):
                EVENT_BUS.publish("global", "session_status", {
                    "agent": "codex", "session_id": target_sid, "job_id": job_id, "status": end_status,
                })

    def _enqueue(self, sid: str, text: str, is_new: bool = False, **kw: Any) -> tuple[int, dict[str, Any]]:
        with _JOBS_LOCK:
            prune_jobs_dict(_JOBS)
            if not is_new and sid in _SESSION_JOB:
                return 409, {"error": "当前会话仍有任务正在运行，请稍候或先点击停止"}
            jid = secrets.token_hex(8)
            _JOBS[jid] = {
                "id": jid, "session_id": None if is_new else sid,
                "status": "running", "error": None, "started_at": time.time(),
                "ended_at": None, "pid": None, "aborted": False,
            }
            if not is_new:
                _SESSION_JOB[sid] = jid
        threading.Thread(target=self._run_turn, args=(sid, text, jid), kwargs={"is_new": is_new, **kw}, daemon=True).start()
        return 200, {"job_id": jid}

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
            f"pending_{secrets.token_hex(6)}", text, is_new=True,
            cwd=str(body.get("cwd") or "").strip() or None,
            image=image, file_path=file_path,
            model=model_arg,
            effort=str(body.get("effort") or "").strip() or None,
            perm_mode=str(body.get("permission_mode") or "").strip(),
        )

    def send_message(self, sid: str, body: dict[str, Any]) -> tuple[int, dict[str, Any]]:
        text = str(body.get("text") or "").strip()
        image = str(body.get("image") or "").strip()
        file_path = str(body.get("file") or "").strip()
        if not text and not image and not file_path:
            return 400, {"error": "消息不能为空"}
        return self._enqueue(
            sid, text, is_new=False, image=image, file_path=file_path,
            perm_mode=str(body.get("permission_mode") or "").strip(),
        )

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
        eff = str(body.get("effort") or "").strip()
        if eff:
            self._update_meta(sid, effort=eff)
        perm = str(body.get("permission_mode") or "").strip()
        if perm:
            self._update_meta(sid, permission_mode=perm)
        return 200, {"ok": True, "effort": eff, "permission_mode": perm}

    def list_models(self) -> tuple[int, dict[str, Any]]:
        cfg_data = _read_codex_config()
        cfg_model = str(cfg_data.get("model") or "").strip()
        cfg_effort = str(cfg_data.get("model_reasoning_effort") or "").strip().lower()
        catalog_raw = str(cfg_data.get("model_catalog_json") or "").strip()

        cache_candidates: list[Path] = []
        if catalog_raw:
            cache_candidates.append(Path(catalog_raw).expanduser())
        cache_candidates.append(CODEX_DIR / "models_cache.json")

        seen: set[str] = set()
        synced_models: list[dict[str, str]] = []
        effort_order = ["none", "minimal", "low", "medium", "high", "xhigh", "max"]
        effort_labels = {
            "none": "None",
            "minimal": "Minimal",
            "low": "Low",
            "medium": "Medium",
            "high": "High",
            "xhigh": "XHigh",
            "max": "Max",
        }
        discovered_efforts: list[str] = []
        cache_default_effort = ""

        for cp in cache_candidates:
            if not cp.is_file():
                continue
            cache_obj = read_json_safe(cp, {})
            raw_list = cache_obj.get("models") if isinstance(cache_obj, dict) else (cache_obj if isinstance(cache_obj, list) else None)
            if not isinstance(raw_list, list):
                continue
            for item in raw_list:
                if not isinstance(item, dict):
                    continue
                if str(item.get("visibility") or "").lower() == "hide":
                    continue
                slug = str(item.get("slug") or item.get("id") or item.get("model") or "").strip()
                if not slug:
                    continue
                if slug not in seen:
                    seen.add(slug)
                    disp = str(item.get("display_name") or item.get("name") or slug).strip()
                    synced_models.append({"id": slug, "key": slug, "model": slug, "label": disp})
                if not cache_default_effort and isinstance(item.get("default_reasoning_level"), str):
                    cache_default_effort = item["default_reasoning_level"].strip().lower()
                srl = item.get("supported_reasoning_levels")
                if isinstance(srl, list):
                    for lv in srl:
                        ev = lv.get("effort") if isinstance(lv, dict) else (lv if isinstance(lv, str) else "")
                        ev = str(ev or "").strip().lower()
                        if ev and ev not in discovered_efforts:
                            discovered_efforts.append(ev)
            if synced_models:
                break

        groups: list[dict[str, Any]] = []
        if synced_models:
            groups.append({"provider": "openai", "name": "OpenAI Codex 模型（自动同步）", "models": synced_models})
        else:
            fallback = [
                ("gpt-5.4", "GPT-5.4"),
                ("gpt-5.3-codex", "GPT-5.3-Codex"),
                ("gpt-5.2-codex", "GPT-5.2-Codex"),
                ("gpt-5.1-codex-max", "GPT-5.1-Codex-Max"),
                ("o3", "o3"),
                ("o4-mini", "o4-mini"),
            ]
            for mid, lbl in fallback:
                seen.add(mid)
            groups.append({
                "provider": "openai",
                "name": "OpenAI Codex 官方模型",
                "models": [{"id": mid, "key": mid, "model": mid, "label": lbl} for mid, lbl in fallback],
            })

        local_models: list[dict[str, str]] = []

        def _add_local(mid: str) -> None:
            mid = (mid or "").strip()
            if mid and mid not in seen:
                seen.add(mid)
                local_models.append({"id": mid, "key": mid, "model": mid, "label": mid})

        if cfg_model:
            _add_local(cfg_model)
        profiles = cfg_data.get("profiles")
        if isinstance(profiles, dict):
            for pv in profiles.values():
                if isinstance(pv, dict) and isinstance(pv.get("model"), str):
                    _add_local(pv["model"])
        for fp in self._iter_rollouts()[:30]:
            m_info, _ = _parse_rollout(fp)
            if m_info and m_info.get("model"):
                _add_local(str(m_info["model"]))
        if local_models:
            groups.append({"provider": "codex-local", "name": "本地配置与近期会话模型", "models": local_models})

        custom = _cfg("CODEX_CUSTOM_MODELS", "").strip()
        if custom:
            cmods = [
                {"id": x.strip(), "key": x.strip(), "model": x.strip(), "label": x.strip()}
                for x in custom.split(",")
                if x.strip() and x.strip() not in seen
            ]
            if cmods:
                groups.append({"provider": "custom", "name": "自定义模型", "models": cmods})

        if discovered_efforts:
            ordered = [e for e in effort_order if e in discovered_efforts] + [e for e in discovered_efforts if e not in effort_order]
            efforts = [{"value": e, "label": effort_labels.get(e, e.title())} for e in ordered]
        else:
            efforts = [{"value": v, "label": l} for v, l in [("low", "Low"), ("medium", "Medium"), ("high", "High"), ("xhigh", "XHigh")]]

        eff_default = _cfg("CODEX_DEFAULT_MODEL", "").strip() or cfg_model or (groups[0]["models"][0]["model"] if groups and groups[0]["models"] else "gpt-5.4")
        eff_effort = _cfg("CODEX_DEFAULT_EFFORT", "").strip().lower() or cfg_effort or cache_default_effort or "high"
        return 200, {
            "groups": groups,
            "default": eff_default,
            "efforts": efforts,
            "effort_levels": efforts,
            "current_effort": eff_effort,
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
        for r in self._db_titles().values():
            _add(r.get("cwd") or "")
        for p in parse_extra_roots(_cfg("EXTRA_ALLOWED_ROOTS", "")):
            _add(str(p))
        _add(str(Path.home()))
        return 200, {"workspaces": dirs[:30], "default": _default_cwd()}

    def session_fingerprint(self, sid: str) -> Any:
        try:
            with _CACHE_LOCK:
                fp = _SID_PATH_CACHE.get(sid)
            if fp is None or not fp.is_file():
                fp = self._find_rollout(sid)
                if fp is not None:
                    with _CACHE_LOCK:
                        _SID_PATH_CACHE[sid] = fp
                        prune_dict_fifo(_SID_PATH_CACHE, max_size=200)
            return (stat_sig(fp), sqlite_sig(STATE_DB), stat_sig(META_FILE))
        except Exception:
            return None

    def sessions_fingerprint(self) -> Any:
        try:
            count = 0
            max_mtime = 0
            total_size = 0
            if SESSIONS_DIR.is_dir():
                for p in SESSIONS_DIR.rglob("rollout-*.jsonl"):
                    sig = stat_sig(p)
                    if sig is not None:
                        count += 1
                        if sig[0] > max_mtime:
                            max_mtime = sig[0]
                        total_size += sig[1]
            return (sqlite_sig(STATE_DB), stat_sig(META_FILE), (count, max_mtime, total_size))
        except Exception:
            return None
