"""WorkBuddy (Tencent CodeBuddy CLI + workbuddy.db + jsonl) adapter for ARC 2.1."""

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
    kill_proc_tree,
    parse_env_file,
    parse_extra_roots,
    parse_ts,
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
META_FILE = ARC2_ROOT / "data" / "workbuddy_meta.json"

_META_LOCK = threading.Lock()
_JOBS_LOCK = threading.Lock()
_CACHE_LOCK = threading.Lock()
_AUTH_LOCK = threading.Lock()
_AUTH_CACHE: dict[str, Any] = {"t": 0.0, "val": None}
_JOBS: dict[str, dict[str, Any]] = {}
_SESSION_JOB: dict[str, str] = {}
_SESSION_CACHE: dict[str, tuple[tuple[int, int], list[dict[str, Any]], str]] = {}
_LIVE_BUFFERS: dict[str, dict[str, Any]] = {}
_SID_PATH_CACHE: dict[str, Path] = {}

BUILTIN_MODELS: list[tuple[str, str]] = [
    ("auto", "Auto (默认)"),
    ("hy4flash-free", "Hy4 Flash (Free)"),
    ("minimax-m4", "MiniMax M4"),
    ("minimax-m2.7", "MiniMax M2.7"),
    ("glm-5.1", "GLM 5.1"),
    ("glm-5.0-turbo", "GLM 5.0 Turbo"),
    ("glm-5v-turbo", "GLM 5V Turbo"),
    ("kimi-k2.5", "Kimi K2.5"),
    ("deepseek-v3-2-volc", "DeepSeek V3.2"),
]


def _cfg(key: str, default: str = "") -> str:
    val = parse_env_file(LOCAL_ENV).get(key)
    if val:
        return val
    return os.environ.get(key) or default


def _workbuddy_home() -> Path:
    custom = _cfg("WORKBUDDY_HOME", "").strip() or _cfg("WORKBUDDY_CONFIG_DIR", "").strip()
    if custom:
        return Path(custom).expanduser().resolve()
    return (Path.home() / ".workbuddy").resolve()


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
    wb_node_root = _workbuddy_home() / "binaries" / "node" / "versions"
    if wb_node_root.is_dir():
        for d in sorted(wb_node_root.iterdir(), key=lambda x: x.name, reverse=True):
            exe = d / ("node.exe" if os.name == "nt" else "node")
            if exe.is_file():
                return str(exe)
    return "node"


def _wrap_wb_path(p: Path | str) -> list[str] | None:
    path = Path(p)
    if not path.is_file():
        return None
    suffix = path.suffix.lower()
    if suffix in (".js", ".cjs", ".mjs"):
        return [_node_bin(), str(path)]
    if suffix == "":
        try:
            with path.open("rb") as fh:
                head = fh.readline(120)
        except OSError:
            head = b""
        if b"node" in head.lower() or path.name.lower() in ("codebuddy", "cbc", "codebuddy-code"):
            return [_node_bin(), str(path)]
    if suffix in (".cmd", ".bat") and os.name == "nt":
        resolved = resolve_cli_cmd(str(path), _node_bin())
        if len(resolved) >= 2 or not resolved[0].lower().endswith((".cmd", ".bat")):
            return resolved
        return ["cmd", "/c", str(path)]
    return [str(path)]


def _workbuddy_cmd() -> list[str]:
    env_bin = (_cfg("WORKBUDDY_CLI", "") or _cfg("CODEBUDDY_BIN", "")).strip()
    if env_bin:
        wrapped = _wrap_wb_path(env_bin)
        if wrapped:
            return wrapped
        p = Path(env_bin)
        if p.suffix.lower() in (".js", ".cjs", ".mjs"):
            return [_node_bin(), env_bin]
        return [env_bin]

    for name in ("codebuddy", "cbc", "codebuddy.exe", "codebuddy.cmd"):
        w = shutil.which(name)
        if w:
            wrapped = _wrap_wb_path(w)
            if wrapped:
                return wrapped
            return [w]

    appdata = os.environ.get("APPDATA", "").strip()
    local_app = os.environ.get("LOCALAPPDATA", "").strip()
    standalone_cands = [
        Path.home() / "CodeBuddyCLI" / "node_modules" / "@tencent-ai" / "codebuddy-code" / "bin" / "codebuddy",
    ]
    if appdata:
        standalone_cands.append(Path(appdata) / "npm" / "node_modules" / "@tencent-ai" / "codebuddy-code" / "bin" / "codebuddy")
    for sc in standalone_cands:
        wrapped = _wrap_wb_path(sc)
        if wrapped:
            return wrapped

    roots: list[Path] = []
    if local_app:
        roots.append(Path(local_app) / "Programs" / "WorkBuddy" / "versions")
    roots.extend([
        Path(r"C:\Program Files\WorkBuddy\versions"),
        Path.home() / "WorkBuddy" / "versions",
    ])
    for root in roots:
        if not root.is_dir():
            continue
        vers = sorted([d for d in root.iterdir() if d.is_dir()], key=lambda x: x.name, reverse=True)
        for vdir in vers:
            mjs = vdir / "resources" / "app.asar.unpacked" / "cli" / "dist" / "codebuddy-lite-wb.mjs"
            if mjs.is_file():
                return [_node_bin(), str(mjs)]

    direct = [
        Path("/Applications/WorkBuddy.app/Contents/Resources/app.asar.unpacked/cli/dist/codebuddy-lite-wb.mjs"),
        Path.home() / "Applications" / "WorkBuddy.app" / "Contents" / "Resources" / "app.asar.unpacked" / "cli" / "dist" / "codebuddy-lite-wb.mjs",
        Path.home() / ".local" / "bin" / "codebuddy",
        Path("/usr/local/bin/codebuddy"),
        Path("/opt/homebrew/bin/codebuddy"),
    ]
    for c in direct:
        wrapped = _wrap_wb_path(c)
        if wrapped:
            return wrapped
    return ["codebuddy"]


def _wb_cli_ok(cmd: list[str]) -> bool:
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


def _clean_user_text(raw: str) -> str:
    if not raw:
        return ""
    s = re.sub(r"<system-reminder>[\s\S]*?</system-reminder>", "", raw)
    return s.strip()


def _has_plain_cli_token(obj: Any) -> bool:
    if not isinstance(obj, dict):
        return False
    if obj.get("$wbEncrypted"):
        return False
    for k in ("accessToken", "access_token", "token", "apiKey", "refreshToken", "refresh_token"):
        v = obj.get(k)
        if isinstance(v, str) and v.strip():
            return True
    for sub_k in ("session", "account", "credential", "credentials", "oauth", "auth", "user"):
        sub = obj.get(sub_k)
        if isinstance(sub, dict) and not sub.get("$wbEncrypted"):
            for k in ("accessToken", "access_token", "token", "apiKey", "refreshToken", "refresh_token"):
                v = sub.get(k)
                if isinstance(v, str) and v.strip():
                    return True
    return False


def _check_workbuddy_auth(ttl: float = 30.0) -> tuple[bool, str]:
    if _cfg("CODEBUDDY_API_KEY", "").strip() or _cfg("CODEBUDDY_AUTH_TOKEN", "").strip():
        return True, "env_api_key"
    now = time.time()
    with _AUTH_LOCK:
        cached = _AUTH_CACHE.get("val")
        eff_ttl = ttl if (cached is not None and cached[0]) else min(ttl, 5.0)
        if cached is not None and now - float(_AUTH_CACHE.get("t") or 0.0) < eff_ttl:
            return cached

        res: tuple[bool, str] = (
            False,
            "WorkBuddy 无头 CLI 尚未登录（桌面端凭据已加密隔离，请运行独立 CLI 登录或在 .env 配置 CODEBUDDY_API_KEY / CODEBUDDY_AUTH_TOKEN）",
        )
        cands: list[Path] = []
        env_auth = _cfg("CODEBUDDY_AUTH_FILE_PATH", "").strip()
        if env_auth:
            cands.append(Path(env_auth).expanduser())
        cands.extend([
            Path.home() / ".codebuddy" / "auth.json",
            _workbuddy_home() / "auth" / "auth.json",
            Path.home() / ".codebuddy" / ".credentials.json",
            _workbuddy_home() / ".credentials.json",
        ])
        auth_dirs: list[Path] = [
            Path.home() / ".codebuddy" / "auth",
            _workbuddy_home() / "auth",
        ]
        local_app = os.environ.get("LOCALAPPDATA", "").strip()
        if local_app:
            auth_dirs.append(Path(local_app) / "CodeBuddyExtension" / "Data" / "Public" / "auth")
        auth_dirs.append(Path.home() / "Library" / "Application Support" / "CodeBuddyExtension" / "Data" / "Public" / "auth")
        xdg_data = os.environ.get("XDG_DATA_HOME", "").strip()
        auth_dirs.append(Path(xdg_data) / "CodeBuddyExtension" / "Data" / "Public" / "auth" if xdg_data else (Path.home() / ".local" / "share" / "CodeBuddyExtension" / "Data" / "Public" / "auth"))
        for auth_dir in auth_dirs:
            if auth_dir.is_dir():
                cands.extend(auth_dir.glob("*.info"))
                cands.extend(auth_dir.glob("*.json"))
                cands.extend(auth_dir.glob("credentials*.json"))

        for cand in cands:
            if not cand.is_file():
                continue
            try:
                raw = cand.read_text(encoding="utf-8", errors="replace")
            except OSError:
                continue
            if "$wbEncrypted" in raw:
                # Desktop-encrypted credential blob; never try to bypass.
                continue
            try:
                obj = json.loads(raw)
            except Exception:
                continue
            if _has_plain_cli_token(obj):
                res = (True, "cli_auth_file")
                break
        _AUTH_CACHE["val"] = res
        _AUTH_CACHE["t"] = time.time()
        return res


def _parse_wb_jsonl(path: Path) -> tuple[list[dict[str, Any]], str]:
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
        otype = str(obj.get("type") or "")
        ts = parse_ts(obj.get("timestamp"))
        found_paths: list[str] = []

        def _add_p(p: str) -> None:
            if p and p not in found_paths:
                found_paths.append(p)

        if otype == "message":
            role = str(obj.get("role") or "")
            if role not in ("user", "assistant"):
                continue
            pd = obj.get("providerData") if isinstance(obj.get("providerData"), dict) else {}
            if role == "assistant" and pd.get("model"):
                det_model = str(pd["model"])
            texts: list[str] = []
            c_raw = obj.get("content")
            if isinstance(c_raw, str):
                t = _clean_user_text(c_raw) if role == "user" else c_raw.strip()
                if t:
                    texts.append(t)
            elif isinstance(c_raw, list):
                for blk in c_raw:
                    if not isinstance(blk, dict):
                        continue
                    t = str(blk.get("text") or "")
                    if role == "user":
                        t = _clean_user_text(t)
                    if t.strip():
                        texts.append(t.strip())
            body_txt = "\n\n".join(texts).strip()
            for p in extract_paths_from_text(body_txt):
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
            if body_txt or files:
                idx += 1
                msgs.append({"id": idx, "role": role, "content": body_txt, "files": files, "timestamp": ts or None, **({"rewind_token": f"line:{line_idx}"} if role == "user" else {})})
        elif otype == "reasoning":
            pd = obj.get("providerData") if isinstance(obj.get("providerData"), dict) else {}
            if not det_model and pd.get("model"):
                det_model = str(pd["model"])
            rt = ""
            raw_c = obj.get("rawContent")
            if isinstance(raw_c, list):
                parts = []
                for blk in raw_c:
                    if isinstance(blk, dict) and blk.get("type") in ("reasoning_text", "text", "thinking") and blk.get("text"):
                        parts.append(str(blk["text"]))
                if parts:
                    rt = "\n".join(parts)
            if not rt:
                c_obj = obj.get("content")
                if isinstance(c_obj, list):
                    parts = [str(b.get("text") or "") for b in c_obj if isinstance(b, dict) and b.get("text")]
                    rt = "\n".join(parts)
                elif isinstance(c_obj, str):
                    rt = c_obj
            if not rt and isinstance(raw_c, str):
                rt = raw_c
            rt = rt.strip()
            if rt:
                idx += 1
                msgs.append({"id": idx, "role": "assistant", "content": "", "reasoning": rt, "files": [], "timestamp": ts or None})
        elif otype == "function_call":
            tname = str(obj.get("name") or "tool")
            args = obj.get("arguments")
            for p in extract_files_from_value(args):
                _add_p(p)
            astr = args if isinstance(args, str) else json.dumps(args, ensure_ascii=False)
            idx += 1
            msgs.append({
                "id": idx,
                "role": "assistant",
                "content": "",
                "tool_calls": [{"id": str(obj.get("callId") or ""), "name": tname, "arguments": astr[:600]}],
                "files": [],
                "timestamp": ts or None,
            })
        elif otype == "function_call_result":
            out = obj.get("output")
            ostr = ""
            if isinstance(out, str):
                ostr = out
            elif isinstance(out, dict):
                if isinstance(out.get("text"), str):
                    ostr = out["text"]
                elif isinstance(out.get("content"), list):
                    parts = [str(b.get("text") or "") for b in out["content"] if isinstance(b, dict) and b.get("text")]
                    ostr = "\n".join(parts) if parts else json.dumps(out, ensure_ascii=False)
                else:
                    ostr = json.dumps(out, ensure_ascii=False)
            elif isinstance(out, list):
                parts = [str(b.get("text") or "") for b in out if isinstance(b, dict) and b.get("text")]
                ostr = "\n".join(parts) if parts else json.dumps(out, ensure_ascii=False)
            elif out is not None:
                ostr = str(out)
            is_err = (
                str(obj.get("status") or "").lower() in ("error", "failed")
                or bool(obj.get("is_error") or obj.get("error"))
            )
            if ostr or is_err:
                idx += 1
                msgs.append({
                    "id": idx,
                    "role": "tool",
                    "tool_name": str(obj.get("name") or "tool"),
                    "content": (ostr or "工具执行出错")[:6000],
                    "is_error": is_err,
                    "timestamp": ts or None,
                })

    with _CACHE_LOCK:
        _SESSION_CACHE[key] = (sig, msgs, det_model)
        prune_dict_fifo(_SESSION_CACHE, max_size=100)
    return msgs, det_model


def _project_roots() -> list[Path]:
    out: list[Path] = []
    seen: set[str] = set()
    for p in (_workbuddy_home() / "projects", Path.home() / ".codebuddy" / "projects"):
        try:
            if p.is_dir():
                k = os.path.normcase(str(p.resolve()))
                if k not in seen:
                    seen.add(k)
                    out.append(p)
        except OSError:
            pass
    return out


def _extract_jsonl_cwd(path: Path) -> str:
    try:
        for i, raw in enumerate(path.read_text(encoding="utf-8", errors="replace").splitlines()):
            if i >= 40:
                break
            if not raw.strip().startswith("{"):
                continue
            try:
                obj = json.loads(raw)
            except Exception:
                continue
            if isinstance(obj, dict):
                cwd = str(obj.get("cwd") or "").strip()
                if cwd:
                    return cwd
    except OSError:
        pass
    return ""


class WorkBuddyAdapter(BaseAdapter):
    id = "workbuddy"
    label = "WorkBuddy"
    short_name = "WorkBuddy"
    badge = "Tencent · WorkBuddy CLI"
    accent = "#0ea5e9"
    icon_path = "icons/workbuddy.png"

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
            "rewind": True,
            "upload_file": True,
            "upload_image": False,
        }

    def _db_path(self) -> Path:
        return _workbuddy_home() / "workbuddy.db"

    def health_info(self) -> dict[str, Any]:
        cmd = _workbuddy_cmd()
        cli_ok = _wb_cli_ok(cmd)
        db_ok = self._db_path().is_file()
        if not cli_ok:
            return {
                "ok": False,
                "cli": False,
                "logged_in": False,
                "db": db_ok,
                "error": "未检测到 WorkBuddy CLI（请安装 WorkBuddy 或设置 WORKBUDDY_CLI）",
            }
        logged_in, reason = _check_workbuddy_auth()
        out: dict[str, Any] = {"ok": logged_in, "cli": True, "logged_in": logged_in, "db": db_ok}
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

    def _find_session_jsonl(self, sid: str) -> Path | None:
        for proj_dir in _project_roots():
            for p in proj_dir.rglob(f"{sid}.jsonl"):
                return p
        return None

    def _db_session_cwd(self, sid: str) -> str:
        dbp = self._db_path()
        if dbp.is_file():
            try:
                with closing(sqlite3.connect(sqlite_ro_uri(dbp), uri=True, timeout=3.0)) as conn:
                    r = conn.execute("SELECT cwd FROM sessions WHERE id=?", (sid,)).fetchone()
                    if r and r[0]:
                        return str(r[0]).strip()
            except Exception:
                pass
        return ""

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
                        SELECT id, cwd, title, custom_title, status, model, thought_level, created_at, updated_at, last_activity_at
                        FROM sessions
                        WHERE deleted_at IS NULL
                        ORDER BY COALESCE(last_activity_at, updated_at, created_at) DESC
                        LIMIT 120
                        """
                    ).fetchall()
                for r in rows:
                    sid = str(r["id"])
                    ov = meta_map.get(sid) or {}
                    jid = active_jobs.get(sid)
                    ts_ms = r["last_activity_at"] or r["updated_at"] or r["created_at"] or 0
                    seen[sid] = {
                        "id": sid,
                        "title": ov.get("title") or str(r["custom_title"] or r["title"] or "").strip() or sid[:14],
                        "source": "workbuddy",
                        "cwd": ov.get("cwd") or str(r["cwd"] or "") or _default_cwd(),
                        "model": ov.get("model") or str(r["model"] or "hy4flash-free"),
                        "effort": ov.get("effort") or str(r["thought_level"] or "high"),
                        "last_activity_at": max(parse_ts(ts_ms), float(ov.get("updated_at") or 0)),
                        "message_count": 0,
                        "pinned": bool(ov.get("pinned")),
                        "archived": bool(ov.get("archived")),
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
                    "source": "workbuddy",
                    "cwd": ov.get("cwd") or _default_cwd(),
                    "model": ov.get("model") or "hy4flash-free",
                    "effort": ov.get("effort") or "high",
                    "last_activity_at": float(ov.get("updated_at") or time.time()),
                    "message_count": 0,
                    "pinned": bool(ov.get("pinned")),
                    "archived": bool(ov.get("archived")),
                    "status": "running",
                    "active_job_id": jid,
                }

        # Also scan standalone ~/.codebuddy/projects/*.jsonl sessions not in workbuddy.db
        cb_proj = Path.home() / ".codebuddy" / "projects"
        if cb_proj.is_dir():
            try:
                jfiles = sorted(cb_proj.rglob("*.jsonl"), key=lambda p: p.stat().st_mtime, reverse=True)[:80]
            except OSError:
                jfiles = []
            for jf in jfiles:
                sid = jf.stem
                if sid in seen:
                    continue
                msgs, det_model = _parse_wb_jsonl(jf)
                if not msgs:
                    continue
                ov = meta_map.get(sid) or {}
                first_user = ""
                for m in msgs:
                    if m.get("role") == "user" and (m.get("content") or "").strip():
                        first_user = str(m["content"]).strip().splitlines()[0][:60]
                        break
                try:
                    mt = jf.stat().st_mtime
                except OSError:
                    mt = time.time()
                seen[sid] = {
                    "id": sid,
                    "title": ov.get("title") or first_user or sid[:14],
                    "source": "workbuddy",
                    "cwd": ov.get("cwd") or _extract_jsonl_cwd(jf) or _default_cwd(),
                    "model": ov.get("model") or det_model or "hy4flash-free",
                    "effort": ov.get("effort") or "high",
                    "last_activity_at": max(mt, float(ov.get("updated_at") or 0)),
                    "message_count": len(msgs),
                    "pinned": bool(ov.get("pinned")),
                    "archived": bool(ov.get("archived")),
                    "status": "running" if active_jobs.get(sid) else "idle",
                    "active_job_id": active_jobs.get(sid),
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
        title = ov.get("title") or ""
        cwd = ov.get("cwd") or ""
        model = ov.get("model") or ""
        effort = ov.get("effort") or ""
        found_db = False
        dbp = self._db_path()
        if dbp.is_file():
            try:
                with closing(sqlite3.connect(sqlite_ro_uri(dbp), uri=True, timeout=4.0)) as conn:
                    conn.row_factory = sqlite3.Row
                    r = conn.execute("SELECT cwd, title, custom_title, model, thought_level FROM sessions WHERE id=? AND deleted_at IS NULL", (sid,)).fetchone()
                    if r:
                        found_db = True
                        title = title or str(r["custom_title"] or r["title"] or "").strip()
                        cwd = cwd or str(r["cwd"] or "")
                        model = model or str(r["model"] or "")
                        effort = effort or str(r["thought_level"] or "")
            except Exception:
                pass

        fp = self._find_session_jsonl(sid)
        msgs, det_model = _parse_wb_jsonl(fp) if fp else ([], "")
        if fp and not cwd:
            cwd = _extract_jsonl_cwd(fp)
        if not cwd and not found_db:
            cwd = self._db_session_cwd(sid)
        with _JOBS_LOCK:
            active_jid = _SESSION_JOB.get(sid)
        live = _LIVE_BUFFERS.get(sid)
        if not found_db and not fp and not ov and not active_jid and not live:
            return 404, {"error": "会话不存在"}

        out_msgs = list(msgs)
        total_user_turns = sum(1 for m in msgs if m.get("role") == "user")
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
        return 200, {
            "session": {
                "id": sid,
                "title": title or sid[:14],
                "source": "workbuddy",
                "cwd": cwd or _default_cwd(),
                "model": model or det_model or "hy4flash-free",
                "effort": effort or "high",
                "message_count": len(out_msgs),
                "user_turn_offset": user_turn_offset,
                "active_job_id": active_jid,
                "status": "running" if active_jid else "idle",
            },
            "messages": sliced_msgs,
        }

    def count_user_turns(self, sid: str) -> int | None:
        fp = self._find_session_jsonl(sid)
        if not fp:
            ov = self._load_meta().get(sid)
            return 0 if ov else None
        msgs, _ = _parse_wb_jsonl(fp)
        return sum(1 for m in msgs if m.get("role") == "user")

    def rewind_session(self, sid: str, body: dict[str, Any]) -> tuple[int, dict[str, Any]]:
        if sid in self.active_session_ids():
            return 409, {"error": "当前会话正在运行，请先停止后再撤回"}
        fp = self._find_session_jsonl(sid)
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
        if not isinstance(obj, dict) or str(obj.get("type") or "") != "message" or str(obj.get("role") or "") != "user":
            return 400, {"error": "目标位置不是用户消息"}
        restored_text = ""
        c_raw = obj.get("content")
        if isinstance(c_raw, str):
            restored_text = _clean_user_text(c_raw)
        elif isinstance(c_raw, list):
            parts = []
            for blk in c_raw:
                if isinstance(blk, dict):
                    t = _clean_user_text(str(blk.get("text") or ""))
                    if t:
                        parts.append(t)
            restored_text = "\n\n".join(parts).strip()
        if not restored_text:
            restored_text = str(body.get("fallback_text") or "")
        if backup_file("workbuddy", sid, fp) is None:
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
        db_model = ""
        db_effort = ""
        run_cwd = cwd or meta.get("cwd") or ""
        if not is_new and session_id:
            if not run_cwd or not (model or meta.get("model")) or not (effort or meta.get("effort")):
                dbp = self._db_path()
                if dbp.is_file():
                    try:
                        with closing(sqlite3.connect(sqlite_ro_uri(dbp), uri=True, timeout=3.0)) as conn:
                            r = conn.execute(
                                "SELECT cwd, model, thought_level FROM sessions WHERE id=? AND deleted_at IS NULL",
                                (session_id,),
                            ).fetchone()
                            if r:
                                if not run_cwd and r[0]:
                                    run_cwd = str(r[0]).strip()
                                if r[1]:
                                    db_model = str(r[1]).strip()
                                if r[2]:
                                    db_effort = str(r[2]).strip()
                    except Exception:
                        pass
            if not run_cwd or not (model or meta.get("model") or db_model):
                fp = self._find_session_jsonl(session_id)
                if fp:
                    if not run_cwd:
                        run_cwd = _extract_jsonl_cwd(fp)
                    if not (model or meta.get("model") or db_model):
                        _, det_m = _parse_wb_jsonl(fp)
                        if det_m:
                            db_model = det_m
        if not run_cwd or not os.path.isdir(run_cwd):
            run_cwd = _default_cwd()
        run_model = (model or meta.get("model") or db_model or "hy4flash-free").strip()
        run_effort = (effort or meta.get("effort") or db_effort or "high").strip().lower()

        prompt = f"[附带文件: {file_path}]\n\n{text}".strip() if (file_path and os.path.isfile(file_path)) else (text or "你好")
        wb_cmd = list(_workbuddy_cmd())
        cmd = wb_cmd + [
            "-p",
            prompt,
            "--output-format",
            "stream-json",
            "--include-partial-messages",
            "--verbose",
            "-y",
        ]
        if run_model:
            cmd += ["--model", run_model]
        if run_effort in ("minimal", "low", "medium", "high", "xhigh", "max"):
            cmd += ["--effort", run_effort]
        if session_id and not is_new:
            cmd += ["-r", session_id]

        target_sid = session_id or ""
        if target_sid:
            _LIVE_BUFFERS[target_sid] = {"content": "", "reasoning": ""}
            EVENT_BUS.publish("global", "session_status", {"agent": "workbuddy", "session_id": target_sid, "job_id": job_id, "status": "running"})
            EVENT_BUS.publish(f"session:workbuddy:{target_sid}", "status", {"status": "running", "job_id": job_id, "session_id": target_sid})

        env = os.environ.copy()
        env.update(parse_env_file(LOCAL_ENV))
        node_bin = _node_bin()
        if Path(node_bin).is_file():
            node_dir = str(Path(node_bin).parent)
            env["PATH"] = node_dir + os.pathsep + env.get("PATH", "")
        if any(str(x).lower().endswith("codebuddy-lite-wb.mjs") for x in wb_cmd):
            env.setdefault("WORKBUDDY_CONFIG_DIR", str(_workbuddy_home()))
            env.setdefault("CODEBUDDY_CONFIG_DIR", str(_workbuddy_home()))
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
                    sid_found = str(ev.get("session_id") or "")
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
                        _LIVE_BUFFERS.setdefault(target_sid, {"content": "", "reasoning": ""})
                        meta_upd: dict[str, Any] = {"cwd": run_cwd, "model": run_model, "effort": run_effort, "updated_at": time.time()}
                        if is_new and text:
                            meta_upd["title"] = text.splitlines()[0][:60]
                        self._update_meta(target_sid, **meta_upd)
                        EVENT_BUS.publish("global", "session_status", {"agent": "workbuddy", "session_id": target_sid, "job_id": job_id, "status": "running"})
                        EVENT_BUS.publish(f"session:workbuddy:{target_sid}", "status", {"status": "running", "job_id": job_id, "session_id": target_sid})

                    etype = str(ev.get("type") or "")
                    if etype == "result" and ev.get("is_error"):
                        errs = ev.get("errors") or []
                        last_error_msg = "; ".join(str(x) for x in errs) or str(ev.get("result") or "WorkBuddy 执行失败")
                    elif etype == "stream_event":
                        inner = ev.get("event") if isinstance(ev.get("event"), dict) else {}
                        if str(inner.get("type") or "") == "content_block_delta":
                            dobj = inner.get("delta") if isinstance(inner.get("delta"), dict) else {}
                            dtype = str(dobj.get("type") or "")
                            if target_sid:
                                buf = _LIVE_BUFFERS.setdefault(target_sid, {"content": "", "reasoning": ""})
                                if dtype == "text_delta":
                                    txt = str(dobj.get("text") or "")
                                    if txt:
                                        buf["content"] = str(buf.get("content") or "") + txt
                                        EVENT_BUS.publish(f"session:workbuddy:{target_sid}", "text_delta", {
                                            "delta": txt, "content": buf["content"],
                                        })
                                elif dtype == "thinking_delta":
                                    th = str(dobj.get("thinking") or "")
                                    if th:
                                        buf["reasoning"] = str(buf.get("reasoning") or "") + th
                                        EVENT_BUS.publish(f"session:workbuddy:{target_sid}", "reasoning_delta", {
                                            "delta": th, "reasoning": buf["reasoning"],
                                        })
                    elif etype == "assistant":
                        msg_obj = ev.get("message") if isinstance(ev.get("message"), dict) else {}
                        text_parts: list[str] = []
                        think_parts: list[str] = []
                        tool_blocks: list[dict[str, Any]] = []
                        for blk in (msg_obj.get("content") or []):
                            if not isinstance(blk, dict):
                                continue
                            bt = str(blk.get("type") or "")
                            if bt == "text" and blk.get("text"):
                                text_parts.append(str(blk["text"]))
                            elif bt in ("thinking", "reasoning") and blk.get("thinking"):
                                think_parts.append(str(blk["thinking"]))
                            elif bt == "tool_use":
                                tool_blocks.append(blk)
                        if target_sid:
                            buf = _LIVE_BUFFERS.setdefault(target_sid, {"content": "", "reasoning": ""})
                            bt_txt = "\n".join(text_parts).strip()
                            if bt_txt:
                                prev = str(buf.get("content") or "")
                                if not prev:
                                    buf["content"] = bt_txt
                                elif bt_txt not in prev and not prev.strip().endswith(bt_txt):
                                    buf["content"] = prev + "\n\n" + bt_txt
                                EVENT_BUS.publish(f"session:workbuddy:{target_sid}", "text_delta", {
                                    "delta": "", "content": buf["content"],
                                })
                            th_txt = "\n".join(think_parts).strip()
                            if th_txt:
                                prev_r = str(buf.get("reasoning") or "")
                                if not prev_r:
                                    buf["reasoning"] = th_txt
                                elif th_txt not in prev_r and not prev_r.strip().endswith(th_txt):
                                    buf["reasoning"] = prev_r + "\n\n" + th_txt
                                EVENT_BUS.publish(f"session:workbuddy:{target_sid}", "reasoning_delta", {
                                    "delta": "", "reasoning": buf["reasoning"],
                                })
                            for tb in tool_blocks:
                                EVENT_BUS.publish(f"session:workbuddy:{target_sid}", "tool_event", {
                                    "name": str(tb.get("name") or "tool"),
                                    "status": "running",
                                    "call_id": str(tb.get("id") or ""),
                                })
                    elif etype == "user":
                        msg_obj = ev.get("message") if isinstance(ev.get("message"), dict) else {}
                        if target_sid:
                            for blk in (msg_obj.get("content") or []):
                                if isinstance(blk, dict) and blk.get("type") == "tool_result":
                                    is_err = bool(blk.get("is_error"))
                                    EVENT_BUS.publish(f"session:workbuddy:{target_sid}", "tool_event", {
                                        "name": "tool",
                                        "status": "error" if is_err else "completed",
                                        "call_id": str(blk.get("tool_use_id") or ""),
                                    })
                    elif etype == "result":
                        if ev.get("is_error"):
                            errs = ev.get("errors") or []
                            last_error_msg = "; ".join(str(x) for x in errs) or str(ev.get("result") or "WorkBuddy 执行失败")
                        elif target_sid:
                            res_txt = str(ev.get("result") or "").strip()
                            if res_txt:
                                buf = _LIVE_BUFFERS.setdefault(target_sid, {"content": "", "reasoning": ""})
                                if not buf.get("content"):
                                    buf["content"] = res_txt
                                    EVENT_BUS.publish(f"session:workbuddy:{target_sid}", "text_delta", {
                                        "delta": "", "content": res_txt,
                                    })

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
                elif timed_out:
                    _JOBS[job_id]["status"] = "error"
                    final_error = f"回合超时（>{timeout_sec} 秒）"
                    _JOBS[job_id]["error"] = final_error
                    final_status = "error"
                elif rc != 0 or last_error_msg:
                    _JOBS[job_id]["status"] = "error"
                    final_error = last_error_msg or "\n".join(list(err_lines)[-8:]) or f"WorkBuddy 退出码 {rc}"
                    _JOBS[job_id]["error"] = final_error
                    final_status = "error"
                else:
                    _JOBS[job_id]["status"] = "done"
            if target_sid:
                self._update_meta(target_sid, updated_at=time.time(), model=run_model, effort=run_effort)
                _LIVE_BUFFERS.pop(target_sid, None)
                EVENT_BUS.publish(f"session:workbuddy:{target_sid}", "done" if final_status != "error" else "error", {
                    "status": final_status, "error": final_error, "session_id": target_sid,
                })
        except Exception as exc:
            with _JOBS_LOCK:
                _JOBS[job_id]["status"] = "error"
                _JOBS[job_id]["error"] = f"执行异常：{exc}"
            if target_sid:
                _LIVE_BUFFERS.pop(target_sid, None)
                EVENT_BUS.publish(f"session:workbuddy:{target_sid}", "error", {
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
                    "agent": "workbuddy", "session_id": target_sid, "job_id": job_id, "status": end_status,
                    **({"error": end_error} if end_status == "error" and end_error else {}),
                })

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
        try:
            model = validate_model_id(str(body.get("model") or "")) or None
        except ValueError as exc:
            return 400, {"error": str(exc)}
        return self._enqueue(
            None, text, is_new=True,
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
        seen: set[str] = set()
        models: list[dict[str, str]] = []
        for mid, lbl in BUILTIN_MODELS:
            seen.add(mid)
            models.append({"id": mid, "key": mid, "model": mid, "label": lbl})

        def _add_model(mid: str, lbl: str = "") -> None:
            mid = (mid or "").strip()
            if mid and mid not in seen:
                seen.add(mid)
                models.append({"id": mid, "key": mid, "model": mid, "label": (lbl or mid).strip()})

        # Sync live models from CodeBuddy local_storage entries
        for ls_dir in (Path.home() / ".codebuddy" / "local_storage", _workbuddy_home() / "local_storage"):
            if not ls_dir.is_dir():
                continue
            try:
                for info_f in sorted(ls_dir.glob("entry_*.info")):
                    if info_f.stat().st_size > 2_000_000:
                        continue
                    obj = read_json_safe(info_f, None)
                    if isinstance(obj, list):
                        for item in obj:
                            if isinstance(item, dict) and isinstance(item.get("data"), dict):
                                mlist = item["data"].get("models")
                                if isinstance(mlist, list):
                                    for m in mlist:
                                        if isinstance(m, dict):
                                            mid = str(m.get("id") or m.get("model") or "").strip()
                                            lbl = str(m.get("name") or m.get("displayName") or mid).strip()
                                            _add_model(mid, lbl)
            except OSError:
                pass

        dbp = self._db_path()
        if dbp.is_file():
            try:
                with closing(sqlite3.connect(sqlite_ro_uri(dbp), uri=True, timeout=3.0)) as conn:
                    for (m,) in conn.execute("SELECT DISTINCT model FROM sessions WHERE model IS NOT NULL AND model != '' LIMIT 20").fetchall():
                        _add_model(str(m))
            except Exception:
                pass
        efforts = [{"value": v, "label": l} for v, l in [("minimal", "Minimal"), ("low", "Low"), ("medium", "Medium"), ("high", "High"), ("xhigh", "XHigh"), ("max", "Max")]]
        return 200, {
            "groups": [{"provider": "workbuddy", "name": "WorkBuddy 模型", "models": models}],
            "default": "hy4flash-free",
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
                with closing(sqlite3.connect(sqlite_ro_uri(dbp), uri=True, timeout=3.0)) as conn:
                    for (wp,) in conn.execute("SELECT path FROM workspaces ORDER BY last_opened_at DESC LIMIT 30").fetchall():
                        _add(str(wp or ""))
            except Exception:
                pass
        for p in parse_extra_roots(_cfg("EXTRA_ALLOWED_ROOTS", "")):
            _add(str(p))
        _add(str(Path.home()))
        return 200, {"workspaces": dirs[:30], "default": _default_cwd()}

    def session_fingerprint(self, sid: str) -> Any:
        try:
            with _CACHE_LOCK:
                fp = _SID_PATH_CACHE.get(sid)
            if fp is None or not fp.is_file():
                fp = self._find_session_jsonl(sid)
                if fp is not None:
                    with _CACHE_LOCK:
                        _SID_PATH_CACHE[sid] = fp
                        prune_dict_fifo(_SID_PATH_CACHE, max_size=200)
            return (stat_sig(fp), sqlite_sig(self._db_path()), stat_sig(META_FILE))
        except Exception:
            return None

    def sessions_fingerprint(self) -> Any:
        try:
            return (sqlite_sig(self._db_path()), stat_sig(META_FILE))
        except Exception:
            return None
