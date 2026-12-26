"""Claude Code CLI adapter for ARC 2.1 (~/.claude/projects + stream-json)."""

from __future__ import annotations

import json
import os
import re
import secrets
import shutil
import subprocess
import threading
import time
import uuid
from datetime import datetime
from pathlib import Path
from typing import Any

from .base import BaseAdapter, is_live_already_persisted, stat_sig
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
    validate_model_id,
)
from shared.rewind import atomic_write_lines, backup_file

ARC2_ROOT = Path(__file__).resolve().parent.parent
LOCAL_ENV = ARC2_ROOT / ".env"
META_FILE = ARC2_ROOT / "data" / "claude_meta.json"


def _cfg(key: str, default: str = "") -> str:
    val = parse_env_file(LOCAL_ENV).get(key)
    if val:
        return val
    return os.environ.get(key) or default


CLAUDE_DIR = Path(_cfg("CLAUDE_CONFIG_DIR") or (Path.home() / ".claude"))
PROJECTS_DIR = CLAUDE_DIR / "projects"
MAX_JOBS = 3

_META_LOCK = threading.Lock()
_JOBS_LOCK = threading.Lock()
_CACHE_LOCK = threading.Lock()
_AUTH_LOCK = threading.Lock()
_AUTH_CACHE: dict[str, Any] = {"t": 0.0, "val": None}
_JOBS: dict[str, dict[str, Any]] = {}
_SESSION_JOB: dict[str, str] = {}
_QUEUED: list[dict[str, Any]] = []
_SESSION_CACHE: dict[str, tuple[int, int, dict[str, Any], list[dict[str, Any]]]] = {}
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


def _claude_cmd() -> list[str]:
    env_bin = _cfg("CLAUDE_BIN", "").strip()
    if env_bin and Path(env_bin).is_file():
        p = Path(env_bin)
        if p.suffix.lower() in (".js", ".cjs", ".mjs"):
            return [shutil.which("node") or "node", str(p)]
        return resolve_cli_cmd(str(p))
    w = shutil.which("claude") or shutil.which("claude.cmd")
    if w:
        return resolve_cli_cmd(w)
    appdata = os.environ.get("APPDATA", "")
    local_app = os.environ.get("LOCALAPPDATA", "")
    cands = [
        Path.home() / ".local" / "bin" / ("claude.exe" if os.name == "nt" else "claude"),
        Path.home() / ".claude" / "local" / ("claude.exe" if os.name == "nt" else "claude"),
        Path("/opt/homebrew/bin/claude"),
        Path("/usr/local/bin/claude"),
    ]
    if appdata:
        cands.extend([
            Path(appdata) / "npm" / "node_modules" / "@anthropic-ai" / "claude-code" / "cli.js",
            Path(appdata) / "npm" / "node_modules" / "@anthropic-ai" / "claude-code" / "bin" / "claude.exe",
            Path(appdata) / "npm" / "claude.cmd",
        ])
    if local_app:
        cands.append(Path(local_app) / "Programs" / "claude" / "claude.exe")
    for c in cands:
        if c.is_file():
            if c.suffix.lower() in (".js", ".cjs", ".mjs"):
                return [shutil.which("node") or "node", str(c)]
            return resolve_cli_cmd(str(c))
    return ["claude"]


def _read_claude_settings() -> dict[str, Any]:
    merged: dict[str, Any] = {}
    merged_env: dict[str, Any] = {}
    for fname in ("settings.json", "settings.local.json"):
        obj = read_json_safe(CLAUDE_DIR / fname, {})
        if not isinstance(obj, dict):
            continue
        if isinstance(obj.get("env"), dict):
            merged_env.update(obj["env"])
        merged.update(obj)
    if merged_env:
        merged["env"] = merged_env
    return merged


def _check_claude_auth(cmd: list[str], ttl: float = 30.0) -> tuple[bool, str]:
    settings = _read_claude_settings()
    s_env = settings.get("env") if isinstance(settings.get("env"), dict) else {}
    for k in ("ANTHROPIC_API_KEY", "ANTHROPIC_AUTH_TOKEN", "CLAUDE_CODE_USE_BEDROCK", "CLAUDE_CODE_USE_VERTEX", "CLAUDE_CODE_USE_FOUNDRY"):
        if str(_cfg(k, "") or s_env.get(k) or "").strip():
            return True, "env_or_settings"

    creds = read_json_safe(CLAUDE_DIR / ".credentials.json", {})
    if isinstance(creds, dict):
        oauth = creds.get("claudeAiOauth")
        if isinstance(oauth, dict) and (oauth.get("accessToken") or oauth.get("refreshToken")):
            return True, "credentials.json"
        if isinstance(creds.get("oauthAccount"), dict) and creds["oauthAccount"]:
            return True, "credentials.json"

    now = time.time()
    with _AUTH_LOCK:
        cached = _AUTH_CACHE.get("val")
        eff_ttl = ttl if (cached is not None and cached[0]) else min(ttl, 5.0)
        if cached is not None and now - float(_AUTH_CACHE.get("t") or 0.0) < eff_ttl:
            return cached
        env = os.environ.copy()
        env.update(parse_env_file(LOCAL_ENV))
        env.pop("CLAUDECODE", None)
        env.pop("CLAUDE_CODE_ENTRYPOINT", None)
        res: tuple[bool, str] = (False, "未登录 Claude Code 账号（请执行 `claude auth login` 或配置 ANTHROPIC_API_KEY）")
        try:
            r = subprocess.run(
                list(cmd) + ["auth", "status"],
                env=env,
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                timeout=4.0,
                creationflags=0x08000000 if os.name == "nt" else 0,
            )
            out_txt = (r.stdout or "").strip()
            try:
                st_obj = json.loads(out_txt)
            except Exception:
                st_obj = None
            if isinstance(st_obj, dict) and "loggedIn" in st_obj:
                if st_obj.get("loggedIn") is True:
                    res = (True, str(st_obj.get("authMethod") or "cli_auth"))
            elif r.returncode == 0:
                res = (True, "cli_auth")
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


def _clean_user_prompt(raw: str) -> str:
    if not raw:
        return ""
    s = re.sub(r"<system-reminder>[\s\S]*?</system-reminder>", "", raw)
    s = re.sub(r"<ide_[^>]*>[\s\S]*?</ide_[^>]*>", "", s)
    return s.strip()


def _parse_session_jsonl(path: Path) -> tuple[dict[str, Any], list[dict[str, Any]]]:
    try:
        st = path.stat()
    except OSError:
        return {}, []
    sig = (st.st_mtime_ns, st.st_size)
    key = str(path)
    with _CACHE_LOCK:
        cached = _SESSION_CACHE.get(key)
        if cached and cached[0] == sig[0] and cached[1] == sig[1]:
            return cached[2], cached[3]

    sid = path.stem
    cwd = ""
    model = ""
    git_branch = ""
    created_at = st.st_ctime
    updated_at = st.st_mtime
    first_user = ""
    custom_title = ""

    raw_msgs: list[dict[str, Any]] = []
    idx = 0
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
        if obj.get("isSidechain"):
            continue
        if not cwd and isinstance(obj.get("cwd"), str):
            cwd = obj["cwd"]
        if not git_branch and isinstance(obj.get("gitBranch"), str):
            git_branch = obj["gitBranch"]
        ts = _parse_ts(obj.get("timestamp"))
        if ts:
            updated_at = max(updated_at, ts)
            created_at = min(created_at, ts) if created_at else ts

        otype = obj.get("type")
        if otype == "custom-title" and isinstance(obj.get("customTitle"), str):
            custom_title = obj["customTitle"].strip()
            continue
        if otype not in ("user", "assistant"):
            continue

        message = obj.get("message") if isinstance(obj.get("message"), dict) else {}
        role = message.get("role") or otype
        if role == "assistant" and isinstance(message.get("model"), str):
            model = message["model"]
        content_raw = message.get("content")
        texts, thinks, tcs, t_outs = [], [], [], []
        found_paths: list[str] = []
        tool_paths: list[str] = []

        def _add_p(p: str) -> None:
            if p and p not in found_paths:
                found_paths.append(p)

        def _add_tool_p(p: str) -> None:
            if p and p not in tool_paths:
                tool_paths.append(p)

        if isinstance(content_raw, str):
            txt = _clean_user_prompt(content_raw) if role == "user" else content_raw
            if txt:
                texts.append(txt)
                for p in extract_paths_from_text(txt):
                    _add_p(p)
        elif isinstance(content_raw, list):
            for blk in content_raw:
                if not isinstance(blk, dict):
                    continue
                btype = blk.get("type")
                if btype == "text":
                    t = str(blk.get("text") or "")
                    if role == "user":
                        t = _clean_user_prompt(t)
                    if t:
                        texts.append(t)
                        for p in extract_paths_from_text(t):
                            _add_p(p)
                elif btype == "thinking":
                    th = str(blk.get("thinking") or blk.get("text") or "")
                    if th:
                        thinks.append(th)
                elif btype == "tool_use":
                    tname = str(blk.get("name") or "tool")
                    inp = blk.get("input")
                    for p in extract_files_from_value(inp):
                        _add_p(p)
                    try:
                        astr = json.dumps(inp, ensure_ascii=False) if inp is not None else "{}"
                    except Exception:
                        astr = str(inp)
                    tcs.append({"id": blk.get("id") or "", "name": tname, "arguments": astr[:600]})
                elif btype == "tool_result":
                    rc = blk.get("content")
                    rstr = rc if isinstance(rc, str) else json.dumps(rc, ensure_ascii=False) if rc is not None else ""
                    if rstr:
                        t_outs.append({"content": rstr, "is_error": bool(blk.get("is_error"))})
                        for p in extract_paths_from_text(rstr):
                            _add_tool_p(p)

        if tool_paths:
            tool_allowed: list[str] = []
            for p in tool_paths:
                entry = build_file_entry(p)
                if entry:
                    tool_allowed.append(entry["path"])
            if tool_allowed:
                register_allowed_files(tool_allowed)

        files: list[dict[str, Any]] = []
        seen_fp: set[str] = set()
        for p in found_paths:
            entry = build_file_entry(p)
            if entry and entry["path"] not in seen_fp:
                seen_fp.add(entry["path"])
                files.append(entry)
        if files:
            register_allowed_files([f["path"] for f in files])

        body_txt = "\n\n".join(x for x in texts if x.strip()).strip()
        if role == "user":
            if body_txt and not first_user:
                first_user = body_txt.splitlines()[0][:60]
            if body_txt or files:
                idx += 1
                raw_msgs.append({"id": idx, "role": "user", "content": body_txt, "files": files, "timestamp": ts or None, "rewind_token": f"line:{line_idx}"})
            for to in t_outs:
                idx += 1
                raw_msgs.append({"id": idx, "role": "tool", "tool_name": "tool_result", "content": to["content"][:5000], "is_error": to["is_error"]})
        else:
            if body_txt or thinks or tcs or files:
                idx += 1
                raw_msgs.append({
                    "id": idx, "role": "assistant", "content": body_txt,
                    "reasoning": "\n\n".join(thinks).strip() or None,
                    "tool_calls": tcs or None, "files": files, "timestamp": ts or None,
                })

    meta_out = {
        "id": sid, "path": str(path), "cwd": cwd or _default_cwd(),
        "model": model or "sonnet", "git_branch": git_branch,
        "title": custom_title or first_user or sid[:12],
        "last_activity_at": updated_at, "message_count": len(raw_msgs),
    }
    with _CACHE_LOCK:
        _SESSION_CACHE[key] = (sig[0], sig[1], meta_out, raw_msgs)
        prune_dict_fifo(_SESSION_CACHE, max_size=100)
    return meta_out, raw_msgs


class ClaudeAdapter(BaseAdapter):
    id = "claude"
    label = "Claude Code"
    short_name = "Claude"
    badge = "Anthropic · CLI"
    accent = "#c96442"
    icon_path = "icons/claude.png"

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
            "permission_modes": ["bypassPermissions", "acceptEdits", "default", "plan"],
        }

    def health_info(self) -> dict[str, Any]:
        cmd = _claude_cmd()
        cmd0 = cmd[0]
        cli_ok = Path(cmd0).is_file() or bool(shutil.which(cmd0))
        proj_ok = PROJECTS_DIR.is_dir()
        if not cli_ok:
            return {"ok": False, "cli": False, "logged_in": False, "projects_dir": proj_ok, "error": "未检测到 Claude Code CLI"}
        logged_in, reason = _check_claude_auth(cmd)
        out: dict[str, Any] = {"ok": logged_in, "cli": True, "logged_in": logged_in, "projects_dir": proj_ok}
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

    def _iter_jsonl_files(self) -> list[Path]:
        if not PROJECTS_DIR.is_dir():
            return []
        files: list[Path] = []
        for p in PROJECTS_DIR.rglob("*.jsonl"):
            if "subagents" in p.parts:
                continue
            files.append(p)
        files.sort(key=lambda x: x.stat().st_mtime if x.exists() else 0, reverse=True)
        return files[:220]

    def _find_session_file(self, sid: str) -> Path | None:
        if not PROJECTS_DIR.is_dir():
            return None
        for p in PROJECTS_DIR.rglob(f"{sid}.jsonl"):
            if "subagents" not in p.parts:
                return p
        return None

    def list_sessions(self, query: str = "", filter_key: str = "") -> tuple[int, dict[str, Any]]:
        meta_map = self._load_meta()
        with _JOBS_LOCK:
            active_jobs = dict(_SESSION_JOB)
        seen: dict[str, dict[str, Any]] = {}
        for fp in self._iter_jsonl_files():
            m_info, _ = _parse_session_jsonl(fp)
            if not m_info:
                continue
            sid = m_info["id"]
            ov = meta_map.get(sid) or {}
            jid = active_jobs.get(sid)
            seen[sid] = {
                "id": sid,
                "title": ov.get("title") or m_info["title"],
                "source": "claude",
                "cwd": ov.get("cwd") or m_info["cwd"],
                "model": ov.get("model") or m_info["model"],
                "effort": ov.get("effort") or "high",
                "git_branch": m_info.get("git_branch") or "",
                "last_activity_at": max(m_info["last_activity_at"], float(ov.get("updated_at") or 0)),
                "message_count": m_info["message_count"],
                "pinned": bool(ov.get("pinned")),
                "archived": bool(ov.get("archived")),
                "status": "running" if jid else "idle",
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
        ov = self._load_meta().get(sid) or {}
        fp = self._find_session_file(sid)
        with _JOBS_LOCK:
            active_jid = _SESSION_JOB.get(sid)
        if fp:
            m_info, msgs = _parse_session_jsonl(fp)
        elif ov or active_jid:
            m_info, msgs = {"id": sid, "cwd": ov.get("cwd") or _default_cwd(), "model": ov.get("model") or "sonnet", "title": ov.get("title") or sid[:12]}, []
        else:
            return 404, {"error": "会话不存在"}

        out_msgs = list(msgs)
        total_user_turns = sum(1 for m in msgs if m.get("role") == "user")
        live = _LIVE_BUFFERS.get(sid)
        if live and (live.get("content") or live.get("reasoning")):
            live_content = str(live.get("content") or "").strip()
            live_reason = str(live.get("reasoning") or "").strip()
            if not is_live_already_persisted(out_msgs, live_content, live_reason):
                out_msgs.append({
                    "id": len(out_msgs) + 1,
                    "role": "assistant",
                    "content": live_content,
                    "reasoning": live_reason or None,
                    "streaming": True,
                    "files": [],
                })
        sliced_msgs = out_msgs[-250:]
        visible_users = sum(1 for m in sliced_msgs if m.get("role") == "user")
        user_turn_offset = max(0, total_user_turns - visible_users)
        with _JOBS_LOCK:
            active_jid = _SESSION_JOB.get(sid)
        return 200, {
            "session": {
                "id": sid,
                "title": ov.get("title") or m_info.get("title") or sid[:12],
                "source": "claude",
                "cwd": ov.get("cwd") or m_info.get("cwd") or _default_cwd(),
                "model": ov.get("model") or m_info.get("model") or "sonnet",
                "effort": ov.get("effort") or "high",
                "git_branch": m_info.get("git_branch") or "",
                "permission_mode": ov.get("permission_mode") or _cfg("CLAUDE_PERMISSION_MODE", "bypassPermissions"),
                "message_count": len(out_msgs),
                "user_turn_offset": user_turn_offset,
                "active_job_id": active_jid,
                "status": "running" if active_jid else "idle",
            },
            "messages": sliced_msgs,
        }

    def count_user_turns(self, sid: str) -> int | None:
        fp = self._find_session_file(sid)
        if not fp:
            ov = self._load_meta().get(sid)
            return 0 if ov else None
        m_info, msgs = _parse_session_jsonl(fp)
        if not m_info:
            return None
        return sum(1 for m in msgs if m.get("role") == "user")

    def rewind_session(self, sid: str, body: dict[str, Any]) -> tuple[int, dict[str, Any]]:
        if sid in self.active_session_ids():
            return 409, {"error": "当前会话正在运行，请先停止后再撤回"}
        fp = self._find_session_file(sid)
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
        if not isinstance(obj, dict) or (
            obj.get("type") != "user"
            and not (isinstance(obj.get("message"), dict) and obj["message"].get("role") == "user")
        ):
            return 400, {"error": "目标位置不是用户消息"}
        restored_text = ""
        message = obj.get("message") if isinstance(obj.get("message"), dict) else {}
        content_raw = message.get("content")
        if isinstance(content_raw, str):
            restored_text = _clean_user_prompt(content_raw)
        elif isinstance(content_raw, list):
            parts = []
            for blk in content_raw:
                if isinstance(blk, dict) and blk.get("type") == "text":
                    t = _clean_user_prompt(str(blk.get("text") or ""))
                    if t:
                        parts.append(t)
            restored_text = "\n\n".join(parts).strip()
        if not restored_text:
            restored_text = str(body.get("fallback_text") or "")
        if backup_file("claude", sid, fp) is None:
            return 500, {"error": "撤回前备份会话文件失败，已中止撤回操作"}
        try:
            atomic_write_lines(fp, lines[:cut_idx])
        except OSError as exc:
            return 500, {"error": f"写回会话文件失败：{exc}"}
        with _CACHE_LOCK:
            _SESSION_CACHE.pop(str(fp), None)
            _SID_PATH_CACHE.pop(sid, None)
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
                  model: str | None = None, effort: str | None = None, perm_mode: str = "") -> None:
        meta = self._load_meta().get(session_id) or {}
        sess_info: dict[str, Any] = {}
        if not is_new and (not meta.get("cwd") or not meta.get("model")):
            fp_sess = self._find_session_file(session_id)
            if fp_sess is not None:
                sess_info, _ = _parse_session_jsonl(fp_sess)
        run_cwd = cwd or meta.get("cwd") or sess_info.get("cwd") or _default_cwd()
        if not os.path.isdir(run_cwd):
            run_cwd = _default_cwd()
        settings_model = str(_read_claude_settings().get("model") or "").strip()
        run_model = (
            model
            or meta.get("model")
            or sess_info.get("model")
            or _cfg("CLAUDE_DEFAULT_MODEL", "")
            or settings_model
            or "sonnet"
        ).strip()
        run_effort = (effort or meta.get("effort") or _cfg("CLAUDE_DEFAULT_EFFORT", "high")).strip()
        run_perm = (perm_mode or meta.get("permission_mode") or _cfg("CLAUDE_PERMISSION_MODE", "bypassPermissions")).strip()

        target_sid = session_id if (not is_new or (session_id and not session_id.startswith("pending_"))) else str(uuid.uuid4())
        with _JOBS_LOCK:
            _JOBS[job_id]["session_id"] = target_sid
            _SESSION_JOB[target_sid] = job_id
        if is_new:
            self._update_meta(target_sid, cwd=run_cwd, model=run_model, effort=run_effort, permission_mode=run_perm, updated_at=time.time(), title=(text.splitlines()[0][:50] if text else "Claude 新对话"))

        sess_chan = f"session:claude:{target_sid}"
        EVENT_BUS.publish("global", "session_status", {
            "agent": "claude", "session_id": target_sid, "job_id": job_id, "status": "running",
            "title": (text.splitlines()[0][:50] if is_new and text else None),
        })
        EVENT_BUS.publish(sess_chan, "status", {"status": "running", "job_id": job_id, "session_id": target_sid})

        parts = []
        if image and os.path.isfile(image):
            parts.append(f"[用户附带了图片文件，请结合查看: {image}]")
        if file_path and os.path.isfile(file_path):
            parts.append(f"[用户附带了文件，请先读取该路径分析: {file_path}]")
        if text:
            parts.append(text)
        prompt = "\n\n".join(parts) or "你好"

        env = os.environ.copy()
        env.update(parse_env_file(LOCAL_ENV))
        env.setdefault("PYTHONUTF8", "1")
        env.pop("CLAUDECODE", None)
        env.pop("CLAUDE_CODE_ENTRYPOINT", None)

        cmd = list(_claude_cmd()) + [
            "-p", "--output-format", "stream-json", "--verbose",
            "--include-partial-messages", "--permission-mode", run_perm,
            "--session-id" if is_new else "--resume", target_sid,
        ]
        if run_model:
            cmd += ["--model", run_model]
        if run_effort in ("low", "medium", "high", "xhigh", "max"):
            cmd += ["--effort", run_effort]

        _LIVE_BUFFERS[target_sid] = {"content": "", "reasoning": ""}
        proc = None
        timeout_sec = int(_cfg("ARC2_JOB_TIMEOUT", "900") or "900")
        timer = None
        try:
            with _JOBS_LOCK:
                if (_JOBS.get(job_id) or {}).get("aborted"):
                    _JOBS[job_id]["status"] = "done"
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
                    if et == "stream_event":
                        inner = ev.get("event") or {}
                        itype = inner.get("type")
                        if itype == "content_block_delta":
                            delta = inner.get("delta") or {}
                            if delta.get("type") == "text_delta":
                                chunk = str(delta.get("text") or "")
                                if chunk:
                                    _LIVE_BUFFERS[target_sid]["content"] += chunk
                                    EVENT_BUS.publish(sess_chan, "text_delta", {"delta": chunk, "content": _LIVE_BUFFERS[target_sid]["content"]})
                            elif delta.get("type") == "thinking_delta":
                                chunk = str(delta.get("thinking") or "")
                                if chunk:
                                    _LIVE_BUFFERS[target_sid]["reasoning"] += chunk
                                    EVENT_BUS.publish(sess_chan, "reasoning_delta", {"delta": chunk, "reasoning": _LIVE_BUFFERS[target_sid]["reasoning"]})
                        elif itype == "content_block_start":
                            cb = inner.get("content_block") or {}
                            if cb.get("type") == "tool_use":
                                EVENT_BUS.publish(sess_chan, "tool_event", {"name": str(cb.get("name") or "tool"), "status": "running"})
                    elif et == "assistant":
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
                    final_error = "\n".join(list(err_lines)[-10:]) or f"Claude 退出码 {rc}"
                    _JOBS[job_id]["error"] = final_error
                    final_status = "error"
                else:
                    _JOBS[job_id]["status"] = "done"
            self._update_meta(target_sid, updated_at=time.time())
            EVENT_BUS.publish(sess_chan, "done" if final_status != "error" else "error", {
                "status": final_status, "error": final_error, "session_id": target_sid,
            })
        except Exception as exc:
            with _JOBS_LOCK:
                _JOBS[job_id]["status"] = "error"
                _JOBS[job_id]["error"] = f"执行异常：{exc}"
            EVENT_BUS.publish(sess_chan, "error", {"status": "error", "error": f"执行异常：{exc}", "session_id": target_sid})
        finally:
            if timer:
                timer.cancel()
            close_proc_pipes(proc)
            _LIVE_BUFFERS.pop(target_sid, None)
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
            EVENT_BUS.publish("global", "session_status", {
                "agent": "claude", "session_id": target_sid, "job_id": job_id, "status": end_status,
            })

    def _enqueue(self, sid: str, text: str, is_new: bool = False, **kw: Any) -> tuple[int, dict[str, Any]]:
        real_sid = sid if (sid and not sid.startswith("pending_")) else None
        with _JOBS_LOCK:
            prune_jobs_dict(_JOBS)
            if not is_new and sid in _SESSION_JOB:
                return 409, {"error": "当前会话仍有任务正在运行，请稍候或先点击停止"}
            jid = secrets.token_hex(8)
            _JOBS[jid] = {
                "id": jid, "session_id": real_sid,
                "status": "running", "error": None, "started_at": time.time(),
                "ended_at": None, "pid": None, "aborted": False,
            }
            if real_sid:
                _SESSION_JOB[real_sid] = jid
        threading.Thread(target=self._run_turn, args=(sid, text, jid), kwargs={"is_new": is_new, **kw}, daemon=True).start()
        return 200, {"job_id": jid, "session_id": real_sid}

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
        new_sid = str(uuid.uuid4())
        return self._enqueue(
            new_sid, text, is_new=True,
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
        settings = _read_claude_settings()
        s_env = settings.get("env") if isinstance(settings.get("env"), dict) else {}
        settings_model = str(settings.get("model") or "").strip()
        settings_effort = str(settings.get("effortLevel") or "").strip().lower()

        seen: set[str] = set()
        alias_specs = [
            ("sonnet", "Sonnet (主力推荐)"),
            ("opus", "Opus (深度推理)"),
            ("haiku", "Haiku (极速响应)"),
        ]
        alias_models: list[dict[str, str]] = []
        for mid, lbl in alias_specs:
            seen.add(mid)
            alias_models.append({"id": mid, "key": mid, "model": mid, "label": lbl})
        groups: list[dict[str, Any]] = [
            {"provider": "anthropic", "name": "Claude Code 官方别名", "models": alias_models},
        ]

        local_models: list[dict[str, str]] = []

        def _add_local(mid: str) -> None:
            mid = (mid or "").strip()
            if mid and mid not in seen:
                seen.add(mid)
                local_models.append({"id": mid, "key": mid, "model": mid, "label": mid})

        if settings_model:
            _add_local(settings_model)
        avail = settings.get("availableModels")
        if isinstance(avail, list):
            for m in avail:
                if isinstance(m, str):
                    _add_local(m)
        for ek in (
            "ANTHROPIC_MODEL",
            "ANTHROPIC_DEFAULT_SONNET_MODEL",
            "ANTHROPIC_DEFAULT_OPUS_MODEL",
            "ANTHROPIC_DEFAULT_HAIKU_MODEL",
            "CLAUDE_CODE_SUBAGENT_MODEL",
        ):
            ev = str(_cfg(ek, "") or s_env.get(ek) or "").strip()
            if ev:
                _add_local(ev)
        for fp in self._iter_jsonl_files()[:30]:
            m_info, _ = _parse_session_jsonl(fp)
            if m_info and m_info.get("model"):
                _add_local(str(m_info["model"]))

        if local_models:
            groups.append({"provider": "claude-local", "name": "本地配置与近期模型（自动同步）", "models": local_models})

        explicit_fallbacks = ["claude-sonnet-4-6", "claude-opus-4-6", "claude-haiku-4-5"]
        fb_models: list[dict[str, str]] = []
        for mid in explicit_fallbacks:
            if mid not in seen:
                seen.add(mid)
                fb_models.append({"id": mid, "key": mid, "model": mid, "label": mid})
        if fb_models:
            groups.append({"provider": "anthropic-id", "name": "指定完整模型 ID", "models": fb_models})

        custom = _cfg("CLAUDE_CUSTOM_MODELS", "").strip()
        if custom:
            cmods = [
                {"id": x.strip(), "key": x.strip(), "model": x.strip(), "label": x.strip()}
                for x in custom.split(",")
                if x.strip() and x.strip() not in seen
            ]
            if cmods:
                groups.append({"provider": "custom", "name": "自定义反代模型", "models": cmods})

        efforts = [{"value": v, "label": l} for v, l in [("low", "Low"), ("medium", "Medium"), ("high", "High"), ("xhigh", "XHigh"), ("max", "Max")]]
        valid_efforts = {"low", "medium", "high", "xhigh", "max"}
        eff_default = _cfg("CLAUDE_DEFAULT_MODEL", "").strip() or settings_model or "sonnet"
        eff_effort = _cfg("CLAUDE_DEFAULT_EFFORT", "").strip().lower() or (settings_effort if settings_effort in valid_efforts else "") or "high"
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
        cj = read_json_safe(Path.home() / ".claude.json", {})
        if isinstance(cj, dict) and isinstance(cj.get("projects"), dict):
            for k in cj["projects"].keys():
                _add(k)
        for p in parse_extra_roots(_cfg("EXTRA_ALLOWED_ROOTS", "")):
            _add(str(p))
        _add(str(Path.home()))
        return 200, {"workspaces": dirs[:30], "default": _default_cwd()}

    def session_fingerprint(self, sid: str) -> Any:
        try:
            with _CACHE_LOCK:
                fp = _SID_PATH_CACHE.get(sid)
            if fp is None or not fp.is_file():
                fp = self._find_session_file(sid)
                if fp is not None:
                    with _CACHE_LOCK:
                        _SID_PATH_CACHE[sid] = fp
                        prune_dict_fifo(_SID_PATH_CACHE, max_size=200)
            return (stat_sig(fp), stat_sig(META_FILE))
        except Exception:
            return None

    def sessions_fingerprint(self) -> Any:
        try:
            if not PROJECTS_DIR.is_dir():
                return (0, 0, 0, stat_sig(META_FILE))
            count = 0
            max_mtime = 0
            total_size = 0
            with os.scandir(PROJECTS_DIR) as it:
                for entry in it:
                    if entry.is_dir():
                        try:
                            with os.scandir(entry.path) as sub:
                                for f in sub:
                                    if f.name.endswith(".jsonl") and f.is_file():
                                        try:
                                            st = f.stat()
                                            count += 1
                                            if st.st_mtime_ns > max_mtime:
                                                max_mtime = st.st_mtime_ns
                                            total_size += st.st_size
                                        except OSError:
                                            pass
                        except OSError:
                            pass
            return (count, max_mtime, total_size, stat_sig(META_FILE))
        except Exception:
            return None
