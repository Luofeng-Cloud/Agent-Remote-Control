"""Kimi Code CLI adapter for ARC 2.1 (~/.kimi-code/sessions + ~/.kimi/sessions + stream-json)."""

from __future__ import annotations

import hashlib
import json
import os
import re
import secrets
import shutil
import subprocess
import threading
import time
from datetime import datetime
from pathlib import Path
from typing import Any

try:
    import tomllib  # Python 3.11+
except ImportError:
    tomllib = None  # type: ignore[assignment]

from .base import BaseAdapter, is_live_already_persisted, stat_sig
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
    validate_model_id,
)
from shared.rewind import atomic_write_lines, backup_file

ARC2_ROOT = Path(__file__).resolve().parent.parent
LOCAL_ENV = ARC2_ROOT / ".env"
META_FILE = ARC2_ROOT / "data" / "kimi_meta.json"

KIMI_DEFAULT_MODELS: list[tuple[str, str]] = [
    ("kimi-k3.1-pro", "Kimi K3.1 Pro (主力推荐)"),
    ("k3.1-pro-highspeed", "Kimi K3.1 Pro Highspeed (极速)"),
    ("kimi-k2.5", "Kimi K2.5"),
]

_META_LOCK = threading.Lock()
_JOBS_LOCK = threading.Lock()
_CACHE_LOCK = threading.Lock()
_AUTH_LOCK = threading.Lock()
_AUTH_CACHE: dict[str, Any] = {"t": 0.0, "val": None}
_JOBS: dict[str, dict[str, Any]] = {}
_SESSION_JOB: dict[str, str] = {}
_SESSION_CACHE: dict[str, tuple[tuple[int, int] | None, tuple[int, int] | None, dict[str, Any], list[dict[str, Any]]]] = {}
_LIVE_BUFFERS: dict[str, dict[str, Any]] = {}


def _cfg(key: str, default: str = "") -> str:
    val = parse_env_file(LOCAL_ENV).get(key)
    if val:
        return val
    return os.environ.get(key) or default


def _default_cwd() -> str:
    cands = [_cfg("DEFAULT_CWD", "")]
    cands.extend(str(p) for p in parse_extra_roots(_cfg("EXTRA_ALLOWED_ROOTS", "")))
    cands.append(str(Path.home()))
    for c in cands:
        if c and os.path.isdir(c):
            return c
    return str(Path.home())


def _kimi_homes() -> list[Path]:
    raw_cands = [
        _cfg("KIMI_CODE_HOME", "").strip(),
        _cfg("KIMI_HOME", "").strip(),
        str(Path.home() / ".kimi-code"),
        str(Path.home() / ".kimi"),
    ]
    out: list[Path] = []
    seen: set[str] = set()
    for raw in raw_cands:
        if not raw:
            continue
        try:
            p = Path(raw).expanduser().resolve()
        except OSError:
            p = Path(raw).expanduser()
        k = os.path.normcase(str(p))
        if k not in seen:
            seen.add(k)
            out.append(p)
    return out


def _kimi_cmd() -> list[str]:
    node_cfg = _cfg("NODE_BIN", "").strip()
    env_bin = _cfg("KIMI_BIN", "").strip()
    if env_bin:
        p = Path(env_bin).expanduser()
        if p.is_file():
            suf = p.suffix.lower()
            if suf in (".js", ".cjs", ".mjs"):
                return [node_cfg or shutil.which("node") or "node", str(p)]
            if suf in (".cmd", ".bat") and os.name == "nt":
                return resolve_cli_cmd(str(p), node_cfg)
            return [str(p)]

    for exe_cand in ("kimi", "kimi.exe", "kimi.cmd"):
        w = shutil.which(exe_cand)
        if w:
            if w.lower().endswith((".cmd", ".bat")) and os.name == "nt":
                return resolve_cli_cmd(w, node_cfg)
            return [w]

    exe_name = "kimi.exe" if os.name == "nt" else "kimi"
    cands: list[Path] = [
        Path.home() / ".local" / "bin" / exe_name,
        Path.home() / ".kimi-code" / "bin" / exe_name,
        Path.home() / ".kimi" / "bin" / exe_name,
        Path("/opt/homebrew/bin/kimi"),
        Path("/usr/local/bin/kimi"),
    ]
    local_app = os.environ.get("LOCALAPPDATA", "").strip()
    if local_app:
        la = Path(local_app)
        cands.extend([
            la / "Programs" / "kimi" / "kimi.exe",
            la / "Programs" / "kimi-code" / "kimi.exe",
            la / "kimi" / "kimi.exe",
        ])
    appdata = os.environ.get("APPDATA", "").strip()
    if appdata:
        cands.append(Path(appdata) / "npm" / "kimi.cmd")

    for c in cands:
        if c.is_file():
            suf = c.suffix.lower()
            if suf in (".js", ".cjs", ".mjs"):
                return [node_cfg or shutil.which("node") or "node", str(c)]
            if suf in (".cmd", ".bat") and os.name == "nt":
                return resolve_cli_cmd(str(c), node_cfg)
            return [str(c)]
    return ["kimi"]


def _read_kimi_toml(path: Path) -> dict[str, Any]:
    if not path.is_file():
        return {}
    try:
        raw_text = path.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return {}
    if tomllib is not None:
        try:
            data = tomllib.loads(raw_text)
            return data if isinstance(data, dict) else {}
        except Exception:
            pass
    out: dict[str, Any] = {}
    for k in ("default_model", "default_effort", "default_permission_mode", "api_key"):
        m = re.search(rf'^\s*{k}\s*=\s*["\']([^"\']+)["\']', raw_text, re.M)
        if m:
            out[k] = m.group(1).strip()
    return out


def _check_kimi_auth(cmd: list[str], ttl: float = 30.0) -> tuple[bool, str]:
    for k in ("KIMI_API_KEY", "MOONSHOT_API_KEY", "KIMI_CODE_API_KEY"):
        if _cfg(k, "").strip():
            return True, "env_api_key"
    for home in _kimi_homes():
        for fn in ("oauth.json", "auth.json", "credentials.json"):
            obj = read_json_safe(home / fn, {})
            if isinstance(obj, dict) and any(obj.get(tk) for tk in ("access_token", "refresh_token", "token", "api_key", "oauth")):
                return True, fn
        cred_dir = home / "credentials"
        if cred_dir.is_dir():
            try:
                for cf in sorted(cred_dir.glob("*.json")):
                    cobj = read_json_safe(cf, {})
                    if isinstance(cobj, dict) and any(cobj.get(tk) for tk in ("access_token", "refresh_token", "token", "api_key", "oauth")):
                        return True, f"credentials/{cf.name}"
            except OSError:
                pass
        tdata = _read_kimi_toml(home / "config.toml")
        if str(tdata.get("api_key") or "").strip():
            return True, "config.toml"
        provs = tdata.get("providers")
        if isinstance(provs, dict):
            for pv in provs.values():
                if isinstance(pv, dict) and str(pv.get("api_key") or "").strip():
                    return True, "config.toml"

    now = time.time()
    with _AUTH_LOCK:
        cached = _AUTH_CACHE.get("val")
        eff_ttl = ttl if (cached is not None and cached[0]) else min(ttl, 5.0)
        if cached is not None and now - float(_AUTH_CACHE.get("t") or 0.0) < eff_ttl:
            return cached
        env = os.environ.copy()
        env.update(parse_env_file(LOCAL_ENV))
        res: tuple[bool, str] = (False, "未登录 Kimi Code 账号（请执行 `kimi login` 或配置 KIMI_API_KEY）")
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
            combined = f"{out_txt}\n{r.stderr or ''}".strip().lower()
            try:
                st_obj = json.loads(out_txt)
            except Exception:
                st_obj = None
            if isinstance(st_obj, dict) and "loggedIn" in st_obj:
                if st_obj.get("loggedIn") is True:
                    res = (True, "cli_auth")
            elif r.returncode == 0 and "not logged in" not in combined and "unauthorized" not in combined:
                res = (True, "cli_auth")
        except Exception:
            pass
        _AUTH_CACHE["val"] = res
        _AUTH_CACHE["t"] = time.time()
        return res


def _parse_ts(val: Any) -> float:
    return parse_ts(val)


def _work_dir_hash_map(homes: list[Path]) -> dict[str, str]:
    mapping: dict[str, str] = {}
    for home in homes:
        kj = read_json_safe(home / "kimi.json", {})
        if not isinstance(kj, dict):
            continue
        wds = kj.get("work_dirs")
        if not isinstance(wds, list):
            continue
        for item in wds:
            p = item.get("path") if isinstance(item, dict) else (item if isinstance(item, str) else "")
            if not isinstance(p, str) or not p.strip():
                continue
            raw_p = p.strip()
            for variant in (raw_p, os.path.normpath(raw_p)):
                digest = hashlib.md5(variant.encode("utf-8")).hexdigest()
                mapping.setdefault(digest, raw_p)
    return mapping


def _session_files(sdir: Path) -> tuple[Path | None, Path | None]:
    state_p = sdir / "state.json"
    state_file = state_p if state_p.is_file() else None
    transcript: Path | None = None
    for cand in (
        sdir / "agents" / "main" / "wire.jsonl",
        sdir / "wire.jsonl",
        sdir / "context.jsonl",
    ):
        if cand.is_file():
            transcript = cand
            break
    return state_file, transcript


def _strip_system_reminders(text: str) -> str:
    if not text:
        return ""
    cleaned = re.sub(r"<system-reminder>[\s\S]*?</system-reminder>", "", text)
    return cleaned.strip()


def _extract_parts_text_and_think(
    content: Any,
    found_paths: list[str],
    tcs: list[dict[str, Any]] | None = None,
    t_outs: list[dict[str, Any]] | None = None,
) -> tuple[list[str], list[str]]:
    texts: list[str] = []
    thinks: list[str] = []

    def _add_p(p: str) -> None:
        if p and p not in found_paths:
            found_paths.append(p)

    if isinstance(content, str):
        t = _strip_system_reminders(content)
        if t:
            texts.append(t)
            for p in extract_paths_from_text(t):
                _add_p(p)
        return texts, thinks

    if isinstance(content, dict):
        content = [content]

    if not isinstance(content, list):
        return texts, thinks

    for blk in content:
        if isinstance(blk, str):
            t = _strip_system_reminders(blk)
            if t:
                texts.append(t)
                for p in extract_paths_from_text(t):
                    _add_p(p)
            continue
        if not isinstance(blk, dict):
            continue
        btype = str(blk.get("type") or "").lower()
        if btype == "text" or ("text" in blk and not btype):
            t = _strip_system_reminders(str(blk.get("text") or ""))
            if t:
                texts.append(t)
                for p in extract_paths_from_text(t):
                    _add_p(p)
        elif btype in ("think", "thinking", "reasoning"):
            th = str(blk.get("think") or blk.get("thinking") or blk.get("text") or "")
            if th:
                thinks.append(th)
        elif btype in ("tool_use", "tool_call") and tcs is not None:
            fn = blk.get("function") if isinstance(blk.get("function"), dict) else {}
            tname = str(blk.get("name") or fn.get("name") or "tool")
            inp = blk.get("input") if "input" in blk else (blk.get("arguments") if "arguments" in blk else fn.get("arguments"))
            for p in extract_files_from_value(inp):
                _add_p(p)
            if isinstance(inp, str):
                astr = inp
            else:
                try:
                    astr = json.dumps(inp, ensure_ascii=False) if inp is not None else "{}"
                except Exception:
                    astr = str(inp)
            tcs.append({"id": str(blk.get("id") or ""), "name": tname, "arguments": astr[:600]})
        elif btype == "tool_result" and t_outs is not None:
            rc = blk.get("content")
            rstr = rc if isinstance(rc, str) else json.dumps(rc, ensure_ascii=False) if rc is not None else ""
            if rstr:
                t_outs.append({"content": rstr, "is_error": bool(blk.get("is_error"))})
                t_paths = extract_paths_from_text(rstr)
                if t_paths:
                    _register_file_entries(t_paths)
    return texts, thinks


def _register_file_entries(found_paths: list[str]) -> list[dict[str, Any]]:
    files: list[dict[str, Any]] = []
    seen_fp: set[str] = set()
    for p in found_paths:
        entry = build_file_entry(p)
        if entry and entry["path"] not in seen_fp:
            seen_fp.add(entry["path"])
            files.append(entry)
    if files:
        register_allowed_files([f["path"] for f in files])
    return files


def _find_kimi_turn_cut(lines: list[str], target_turn: int) -> tuple[int, str] | None:
    turn_counter = 0
    for line_idx, raw_line in enumerate(lines):
        line = raw_line.strip()
        if not line:
            continue
        try:
            obj = json.loads(line)
        except Exception:
            continue
        if not isinstance(obj, dict):
            continue
        msg_env = obj.get("message") if isinstance(obj.get("message"), dict) else None
        ev_type = str(obj.get("type") or (msg_env.get("type") if msg_env else "") or "").strip()
        if ev_type == "SubagentEvent":
            continue
        role_holder = msg_env if (msg_env and "role" in msg_env) else (obj if "role" in obj else None)
        if role_holder is not None and not ev_type.startswith(("Turn", "Content", "Tool")):
            role = str(role_holder.get("role") or "").lower()
            if role in ("_system", "system", ""):
                continue
            if role == "user":
                found_paths: list[str] = []
                texts, _ = _extract_parts_text_and_think(role_holder.get("content"), found_paths)
                body = "\n\n".join(x for x in texts if x.strip()).strip()
                if body or found_paths:
                    if turn_counter == target_turn:
                        return line_idx, body
                    turn_counter += 1
            continue
        payload_src = msg_env if (msg_env and "type" in msg_env) else obj
        payload = payload_src.get("payload") if isinstance(payload_src.get("payload"), dict) else (
            payload_src.get("data") if isinstance(payload_src.get("data"), dict) else payload_src
        )
        if ev_type in ("TurnBegin", "turn.prompt"):
            u_in = payload.get("user_input") if isinstance(payload, dict) else None
            if u_in is None and isinstance(payload, dict):
                u_in = payload.get("prompt") or payload.get("content") or payload.get("text")
            u_paths: list[str] = []
            u_texts, _ = _extract_parts_text_and_think(u_in, u_paths)
            u_body = "\n\n".join(x for x in u_texts if x.strip()).strip()
            if u_body or u_paths:
                if turn_counter == target_turn:
                    return line_idx, u_body
                turn_counter += 1
        elif ev_type in ("context.append_message", "message") and isinstance(payload, dict):
            role = str(payload.get("role") or "assistant").lower()
            if role == "user":
                u_paths2: list[str] = []
                u_texts2, _ = _extract_parts_text_and_think(payload.get("content"), u_paths2)
                u_body2 = "\n\n".join(x for x in u_texts2 if x.strip()).strip()
                if u_body2 or u_paths2:
                    if turn_counter == target_turn:
                        return line_idx, u_body2
                    turn_counter += 1
    return None


def _file_sig(p: Path | None) -> tuple[int, int] | None:
    if p is None:
        return None
    try:
        st = p.stat()
        return (st.st_mtime_ns, st.st_size)
    except OSError:
        return None


def _parse_session_dir(sdir: Path, hash_map: dict[str, str]) -> tuple[dict[str, Any], list[dict[str, Any]]]:
    state_file, transcript = _session_files(sdir)
    if state_file is None and transcript is None:
        return {}, []

    state_sig = _file_sig(state_file)
    trans_sig = _file_sig(transcript)
    cache_key = str(sdir)
    with _CACHE_LOCK:
        cached = _SESSION_CACHE.get(cache_key)
        if cached and cached[0] == state_sig and cached[1] == trans_sig:
            return cached[2], cached[3]

    sid = sdir.name
    state = read_json_safe(state_file, {}) if state_file else {}
    if not isinstance(state, dict):
        state = {}

    cwd = ""
    for k in ("cwd", "work_dir", "working_dir", "workspace"):
        v = state.get(k)
        if isinstance(v, str) and v.strip():
            cwd = v.strip()
            break
    if not cwd:
        cwd = hash_map.get(sdir.parent.name, "")

    custom_title = ""
    for k in ("custom_title", "title", "title_generated"):
        v = state.get(k)
        if isinstance(v, str) and v.strip():
            custom_title = v.strip()
            break

    model = str(state.get("model") or "").strip()
    approval_raw = state.get("approval")
    perm_mode = ""
    if isinstance(approval_raw, dict):
        perm_mode = str(approval_raw.get("mode") or ("yolo" if approval_raw.get("yolo") else "")).strip()
    elif isinstance(approval_raw, str):
        perm_mode = approval_raw.strip()

    updated_at = 0.0
    for p in (transcript, state_file):
        if p is not None:
            try:
                updated_at = max(updated_at, p.stat().st_mtime)
            except OSError:
                pass
    for tk in ("updated_at", "created_at"):
        ts_v = _parse_ts(state.get(tk))
        if ts_v:
            updated_at = max(updated_at, ts_v)

    raw_msgs: list[dict[str, Any]] = []
    first_user = ""
    idx = 0
    user_turn_idx = 0

    pending_asst: dict[str, Any] = {
        "texts": [],
        "thinks": [],
        "tcs": [],
        "paths": [],
        "ts": None,
    }

    def _flush_asst() -> None:
        nonlocal idx
        if not (pending_asst["texts"] or pending_asst["thinks"] or pending_asst["tcs"] or pending_asst["paths"]):
            return
        body = "\n\n".join(x for x in pending_asst["texts"] if str(x).strip()).strip()
        reasoning = "\n\n".join(x for x in pending_asst["thinks"] if str(x).strip()).strip() or None
        files = _register_file_entries(pending_asst["paths"])
        if body or reasoning or pending_asst["tcs"] or files:
            idx += 1
            raw_msgs.append({
                "id": idx,
                "role": "assistant",
                "content": body,
                "reasoning": reasoning,
                "tool_calls": list(pending_asst["tcs"]) or None,
                "files": files,
                "timestamp": pending_asst["ts"],
            })
        pending_asst["texts"].clear()
        pending_asst["thinks"].clear()
        pending_asst["tcs"].clear()
        pending_asst["paths"].clear()
        pending_asst["ts"] = None

    lines: list[str] = []
    if transcript is not None:
        try:
            lines = transcript.read_text(encoding="utf-8", errors="replace").splitlines()
        except OSError:
            lines = []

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

        if not cwd:
            for ck in ("cwd", "work_dir", "working_dir"):
                cv = obj.get(ck)
                if isinstance(cv, str) and cv.strip():
                    cwd = cv.strip()
                    break

        ts = _parse_ts(obj.get("timestamp") or obj.get("ts"))
        if ts:
            updated_at = max(updated_at, ts)

        # Unwrap wire envelope {timestamp, message: {type, payload}} or {type, payload}
        msg_env = obj.get("message") if isinstance(obj.get("message"), dict) else None
        ev_type = str(obj.get("type") or (msg_env.get("type") if msg_env else "") or "").strip()
        if ev_type == "SubagentEvent":
            continue

        # 1. Standard role-based message (context.jsonl / stream-json records)
        role_holder = msg_env if (msg_env and "role" in msg_env) else (obj if "role" in obj else None)
        if role_holder is not None and not ev_type.startswith(("Turn", "Content", "Tool")):
            role = str(role_holder.get("role") or "").lower()
            if role in ("_system", "system", ""):
                continue
            if role == "assistant" and isinstance(role_holder.get("model"), str) and role_holder["model"].strip():
                model = role_holder["model"].strip()
            _flush_asst()

            found_paths: list[str] = []
            tcs: list[dict[str, Any]] = []
            t_outs: list[dict[str, Any]] = []
            texts, thinks = _extract_parts_text_and_think(role_holder.get("content"), found_paths, tcs=tcs, t_outs=t_outs)
            extra_reason = role_holder.get("reasoning_content") or role_holder.get("reasoning") or role_holder.get("thinking")
            if isinstance(extra_reason, str) and extra_reason.strip():
                thinks.append(extra_reason.strip())

            raw_tcs = role_holder.get("tool_calls")
            if isinstance(raw_tcs, list):
                for tc in raw_tcs:
                    if not isinstance(tc, dict):
                        continue
                    fn = tc.get("function") if isinstance(tc.get("function"), dict) else {}
                    tname = str(tc.get("name") or fn.get("name") or "tool")
                    args = tc.get("arguments") if "arguments" in tc else (tc.get("input") if "input" in tc else fn.get("arguments"))
                    for p in extract_files_from_value(args):
                        if p not in found_paths:
                            found_paths.append(p)
                    astr = args if isinstance(args, str) else json.dumps(args, ensure_ascii=False) if args is not None else "{}"
                    tcs.append({"id": str(tc.get("id") or ""), "name": tname, "arguments": astr[:600]})

            files = _register_file_entries(found_paths)
            body = "\n\n".join(x for x in texts if x.strip()).strip()
            if role == "user":
                if body and not first_user:
                    first_user = body.splitlines()[0][:60]
                if body or files:
                    idx += 1
                    raw_msgs.append({"id": idx, "role": "user", "content": body, "files": files, "timestamp": ts or None, "rewind_token": f"turn:{user_turn_idx}"})
                    user_turn_idx += 1
                for to in t_outs:
                    idx += 1
                    raw_msgs.append({"id": idx, "role": "tool", "tool_name": "tool_result", "content": to["content"][:5000], "is_error": to["is_error"]})
            elif role == "tool":
                tname = str(role_holder.get("name") or role_holder.get("tool_name") or "tool")
                if body:
                    idx += 1
                    raw_msgs.append({
                        "id": idx, "role": "tool", "tool_name": tname,
                        "content": body[:5000], "is_error": bool(role_holder.get("is_error")),
                    })
            elif role == "assistant":
                if body or thinks or tcs or files:
                    idx += 1
                    raw_msgs.append({
                        "id": idx, "role": "assistant", "content": body,
                        "reasoning": "\n\n".join(thinks).strip() or None,
                        "tool_calls": tcs or None, "files": files, "timestamp": ts or None,
                    })
            continue

        # 2. Wire event stream (wire.jsonl)
        payload_src = msg_env if (msg_env and "type" in msg_env) else obj
        payload = payload_src.get("payload") if isinstance(payload_src.get("payload"), dict) else (
            payload_src.get("data") if isinstance(payload_src.get("data"), dict) else payload_src
        )

        if ev_type in ("TurnBegin", "turn.prompt"):
            _flush_asst()
            u_in = payload.get("user_input") if isinstance(payload, dict) else None
            if u_in is None and isinstance(payload, dict):
                u_in = payload.get("prompt") or payload.get("content") or payload.get("text")
            u_paths: list[str] = []
            u_texts, _ = _extract_parts_text_and_think(u_in, u_paths)
            u_body = "\n\n".join(x for x in u_texts if x.strip()).strip()
            u_files = _register_file_entries(u_paths)
            if u_body and not first_user:
                first_user = u_body.splitlines()[0][:60]
            if u_body or u_files:
                idx += 1
                raw_msgs.append({"id": idx, "role": "user", "content": u_body, "files": u_files, "timestamp": ts or None, "rewind_token": f"turn:{user_turn_idx}"})
                user_turn_idx += 1
        elif ev_type == "TurnEnd":
            _flush_asst()
        elif ev_type == "ContentPart":
            if ts and pending_asst["ts"] is None:
                pending_asst["ts"] = ts
            t_list, th_list = _extract_parts_text_and_think(payload, pending_asst["paths"])
            pending_asst["texts"].extend(t_list)
            pending_asst["thinks"].extend(th_list)
        elif ev_type in ("ToolCall", "tool_call"):
            if ts and pending_asst["ts"] is None:
                pending_asst["ts"] = ts
            if isinstance(payload, dict):
                fn = payload.get("function") if isinstance(payload.get("function"), dict) else {}
                tname = str(payload.get("name") or fn.get("name") or "tool")
                args = payload.get("arguments") if "arguments" in payload else (payload.get("input") if "input" in payload else fn.get("arguments"))
                for p in extract_files_from_value(args):
                    if p not in pending_asst["paths"]:
                        pending_asst["paths"].append(p)
                astr = args if isinstance(args, str) else json.dumps(args, ensure_ascii=False) if args is not None else "{}"
                pending_asst["tcs"].append({"id": str(payload.get("id") or ""), "name": tname, "arguments": astr[:600]})
        elif ev_type in ("ToolResult", "tool_call_update"):
            _flush_asst()
            if isinstance(payload, dict):
                rv = payload.get("return_value") if isinstance(payload.get("return_value"), dict) else {}
                out_raw = rv.get("output") if "output" in rv else (payload.get("output") if "output" in payload else payload.get("content"))
                if out_raw is None:
                    out_raw = rv.get("message") or payload.get("message") or ""
                out_str = out_raw if isinstance(out_raw, str) else json.dumps(out_raw, ensure_ascii=False) if out_raw is not None else ""
                is_err = bool(rv.get("is_error") or payload.get("is_error"))
                if out_str:
                    t_paths: list[str] = []
                    for p in extract_paths_from_text(out_str):
                        if p not in t_paths:
                            t_paths.append(p)
                    _register_file_entries(t_paths)
                    idx += 1
                    raw_msgs.append({
                        "id": idx,
                        "role": "tool",
                        "tool_name": str(payload.get("name") or payload.get("tool_name") or "tool_result"),
                        "content": out_str[:5000],
                        "is_error": is_err,
                    })
        elif ev_type in ("context.append_message", "message") and isinstance(payload, dict):
            role = str(payload.get("role") or "assistant").lower()
            if role == "user":
                _flush_asst()
                u_paths2: list[str] = []
                u_texts2, _ = _extract_parts_text_and_think(payload.get("content"), u_paths2)
                u_body2 = "\n\n".join(x for x in u_texts2 if x.strip()).strip()
                if u_body2 and not first_user:
                    first_user = u_body2.splitlines()[0][:60]
                if u_body2 or u_paths2:
                    idx += 1
                    raw_msgs.append({"id": idx, "role": "user", "content": u_body2, "files": _register_file_entries(u_paths2), "timestamp": ts or None, "rewind_token": f"turn:{user_turn_idx}"})
                    user_turn_idx += 1
            elif role == "assistant":
                t_list, th_list = _extract_parts_text_and_think(payload.get("content"), pending_asst["paths"], tcs=pending_asst["tcs"])
                pending_asst["texts"].extend(t_list)
                pending_asst["thinks"].extend(th_list)
                if ts and pending_asst["ts"] is None:
                    pending_asst["ts"] = ts

    _flush_asst()

    meta_out = {
        "id": sid,
        "path": str(sdir),
        "cwd": cwd or _default_cwd(),
        "model": model or _cfg("KIMI_DEFAULT_MODEL", "kimi-k3.1-pro") or "kimi-k3.1-pro",
        "git_branch": str(state.get("git_branch") or ""),
        "permission_mode": perm_mode,
        "title": custom_title or first_user or sid[:12],
        "last_activity_at": updated_at,
        "message_count": len(raw_msgs),
    }
    with _CACHE_LOCK:
        _SESSION_CACHE[cache_key] = (state_sig, trans_sig, meta_out, raw_msgs)
        prune_dict_fifo(_SESSION_CACHE, max_size=100)
    return meta_out, raw_msgs


class KimiAdapter(BaseAdapter):
    id = "kimi"
    label = "Kimi Code"
    short_name = "Kimi"
    badge = "Moonshot · CLI"
    accent = "#1d7cf2"
    icon_path = "icons/kimi.png"

    def active_session_ids(self) -> set[str]:
        with _JOBS_LOCK:
            return {sid for sid in _SESSION_JOB.keys() if not sid.startswith("pending_")}

    def default_cwd(self) -> str:
        return _default_cwd()

    def capabilities(self) -> dict[str, Any]:
        return {
            "models": True,
            "effort": False,
            "workspaces": True,
            "rename": True,
            "archive": True,
            "pin": True,
            "rewind": True,
            "upload_file": True,
            "upload_image": True,
            "permission_modes": ["default", "yolo", "auto"],
        }

    def health_info(self) -> dict[str, Any]:
        cmd = _kimi_cmd()
        cmd0 = cmd[0]
        cli_ok = Path(cmd0).is_file() or bool(shutil.which(cmd0))
        if cli_ok and len(cmd) > 1 and ("/" in cmd[1] or "\\" in cmd[1]):
            cli_ok = Path(cmd[1]).is_file()
        sessions_ok = any((h / "sessions").is_dir() for h in _kimi_homes())
        if not cli_ok:
            return {"ok": False, "cli": False, "logged_in": False, "sessions_dir": sessions_ok, "error": "未检测到 Kimi Code CLI"}
        logged_in, reason = _check_kimi_auth(cmd)
        out: dict[str, Any] = {"ok": logged_in, "cli": True, "logged_in": logged_in, "sessions_dir": sessions_ok}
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

    def _migrate_meta(self, old_sid: str, new_sid: str) -> None:
        if not old_sid or not new_sid or old_sid == new_sid:
            return
        with _META_LOCK:
            d = read_json_safe(META_FILE, {})
            if not isinstance(d, dict) or old_sid not in d:
                return
            old_entry = d.pop(old_sid)
            if isinstance(old_entry, dict):
                merged = dict(old_entry)
                if isinstance(d.get(new_sid), dict):
                    merged.update(d[new_sid])
                d[new_sid] = merged
            atomic_write_json(META_FILE, d)

    def _iter_session_dirs(self) -> list[Path]:
        found: list[tuple[float, Path]] = []
        seen: set[str] = set()
        for home in _kimi_homes():
            sess_root = home / "sessions"
            if not sess_root.is_dir():
                continue
            try:
                ws_dirs = list(sess_root.iterdir())
            except OSError:
                continue
            for ws_dir in ws_dirs:
                if not ws_dir.is_dir():
                    continue
                try:
                    sdirs = list(ws_dir.iterdir())
                except OSError:
                    continue
                for sdir in sdirs:
                    if not sdir.is_dir():
                        continue
                    state_f, trans_f = _session_files(sdir)
                    if state_f is None and trans_f is None:
                        continue
                    k = os.path.normcase(str(sdir))
                    if k in seen:
                        continue
                    seen.add(k)
                    mt = 0.0
                    for f in (trans_f, state_f):
                        if f is not None:
                            try:
                                mt = max(mt, f.stat().st_mtime)
                            except OSError:
                                pass
                    found.append((mt, sdir))
        found.sort(key=lambda x: x[0], reverse=True)
        return [x[1] for x in found[:220]]

    def _find_session_dir(self, sid: str) -> Path | None:
        if not sid or "/" in sid or "\\" in sid or ".." in sid:
            return None
        for home in _kimi_homes():
            sess_root = home / "sessions"
            if not sess_root.is_dir():
                continue
            try:
                for ws_dir in sess_root.iterdir():
                    if not ws_dir.is_dir():
                        continue
                    cand = ws_dir / sid
                    if cand.is_dir():
                        state_f, trans_f = _session_files(cand)
                        if state_f is not None or trans_f is not None:
                            return cand
            except OSError:
                continue
        return None

    def list_sessions(self, query: str = "", filter_key: str = "") -> tuple[int, dict[str, Any]]:
        homes = _kimi_homes()
        hash_map = _work_dir_hash_map(homes)
        meta_map = self._load_meta()
        with _JOBS_LOCK:
            active_jobs = dict(_SESSION_JOB)
        seen: dict[str, dict[str, Any]] = {}

        for sdir in self._iter_session_dirs():
            m_info, _ = _parse_session_dir(sdir, hash_map)
            if not m_info:
                continue
            sid = m_info["id"]
            if sid in seen:
                continue
            ov = meta_map.get(sid) or {}
            jid = active_jobs.get(sid)
            seen[sid] = {
                "id": sid,
                "title": ov.get("title") or m_info["title"],
                "source": "kimi",
                "cwd": ov.get("cwd") or m_info["cwd"],
                "model": ov.get("model") or m_info["model"],
                "permission_mode": ov.get("permission_mode") or m_info.get("permission_mode") or _cfg("KIMI_PERMISSION_MODE", "default"),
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
            items = [
                x for x in items
                if ql in (x["title"] or "").lower() or ql in x["id"].lower() or ql in (x["cwd"] or "").lower()
            ]
        items.sort(key=lambda x: (1 if x.get("pinned") else 0, x["last_activity_at"]), reverse=True)
        return 200, {"sessions": items[:100]}

    def get_session(self, sid: str) -> tuple[int, dict[str, Any]]:
        homes = _kimi_homes()
        hash_map = _work_dir_hash_map(homes)
        ov = self._load_meta().get(sid) or {}
        with _JOBS_LOCK:
            active_jid = _SESSION_JOB.get(sid)
        live = _LIVE_BUFFERS.get(sid)
        sdir = self._find_session_dir(sid)
        if sdir:
            m_info, msgs = _parse_session_dir(sdir, hash_map)
        elif ov or active_jid or live:
            m_info = {
                "id": sid,
                "cwd": ov.get("cwd") or _default_cwd(),
                "model": ov.get("model") or _cfg("KIMI_DEFAULT_MODEL", "kimi-k3.1-pro") or "kimi-k3.1-pro",
                "title": ov.get("title") or sid[:12],
                "git_branch": "",
                "permission_mode": ov.get("permission_mode") or "",
            }
            msgs = []
        else:
            return 404, {"error": "会话不存在"}

        out_msgs = list(msgs)
        total_user_turns = sum(1 for m in msgs if m.get("role") == "user")
        if live and (live.get("content") or live.get("reasoning")):
            live_content = str(live.get("content") or "").strip()
            live_reason = str(live.get("reasoning") or "").strip()
            if (live_content or live_reason) and not is_live_already_persisted(out_msgs, live_content, live_reason):
                out_msgs.append({
                    "id": len(out_msgs) + 1,
                    "role": "assistant",
                    "content": live.get("content") or "",
                    "reasoning": live.get("reasoning") or None,
                    "streaming": True,
                    "files": [],
                })
        sliced_msgs = out_msgs[-250:]
        visible_users = sum(1 for m in sliced_msgs if m.get("role") == "user")
        user_turn_offset = max(0, total_user_turns - visible_users)
        return 200, {
            "session": {
                "id": sid,
                "title": ov.get("title") or m_info.get("title") or sid[:12],
                "source": "kimi",
                "cwd": ov.get("cwd") or m_info.get("cwd") or _default_cwd(),
                "model": ov.get("model") or m_info.get("model") or "kimi-k3.1-pro",
                "git_branch": m_info.get("git_branch") or "",
                "permission_mode": ov.get("permission_mode") or m_info.get("permission_mode") or _cfg("KIMI_PERMISSION_MODE", "default"),
                "message_count": len(out_msgs),
                "user_turn_offset": user_turn_offset,
                "active_job_id": active_jid,
                "status": "running" if active_jid else "idle",
            },
            "messages": sliced_msgs,
        }

    def count_user_turns(self, sid: str) -> int | None:
        sdir = self._find_session_dir(sid)
        if not sdir:
            ov = self._load_meta().get(sid)
            return 0 if ov else None
        hash_map = _work_dir_hash_map(_kimi_homes())
        m_info, msgs = _parse_session_dir(sdir, hash_map)
        if not m_info:
            return None
        return sum(1 for m in msgs if m.get("role") == "user")

    def rewind_session(self, sid: str, body: dict[str, Any]) -> tuple[int, dict[str, Any]]:
        if sid in self.active_session_ids():
            return 409, {"error": "当前会话正在运行，请先停止后再撤回"}
        sdir = self._find_session_dir(sid)
        if not sdir or not sdir.is_dir():
            return 404, {"error": "会话目录不存在"}
        token = str(body.get("rewind_token") or "").strip()
        m = re.fullmatch(r"turn:(\d+)", token)
        if not m:
            return 400, {"error": "无效的撤回定位信息"}
        target_turn = int(m.group(1))
        cands: list[Path] = []
        seen: set[str] = set()
        for fp in (
            sdir / "agents" / "main" / "wire.jsonl",
            sdir / "wire.jsonl",
            sdir / "agents" / "main" / "context.jsonl",
            sdir / "context.jsonl",
        ):
            if fp.is_file():
                k = os.path.normcase(str(fp))
                if k not in seen:
                    seen.add(k)
                    cands.append(fp)
        plans: list[tuple[Path, list[str], int, str]] = []
        unmatched: list[Path] = []
        for fp in cands:
            try:
                lines = fp.read_text(encoding="utf-8", errors="replace").splitlines()
            except OSError:
                continue
            if not any(ln.strip() for ln in lines):
                continue
            found = _find_kimi_turn_cut(lines, target_turn)
            if not found:
                unmatched.append(fp)
                continue
            cut_line, text_val = found
            plans.append((fp, lines, cut_line, text_val))
        if not plans:
            return 404, {"error": "未找到对应的用户消息"}
        if any(p.name == "context.jsonl" for p in unmatched):
            return 409, {"error": "会话上下文文件（context.jsonl）与记录轮次不一致，为避免上下文错位已中止撤回"}
        restored_text: str | None = None
        touched: list[Path] = []
        applied: list[tuple[Path, Path]] = []
        for fp, lines, cut_line, text_val in plans:
            bak = backup_file("kimi", sid, fp, label=f"_{fp.stem}")
            if bak is None:
                for prev_fp, prev_bak in reversed(applied):
                    try:
                        shutil.copy2(prev_bak, prev_fp)
                    except OSError:
                        pass
                return 500, {"error": "撤回前备份会话文件失败，已中止撤回操作"}
            try:
                atomic_write_lines(fp, lines[:cut_line])
            except OSError as exc:
                for prev_fp, prev_bak in reversed(applied + [(fp, bak)]):
                    try:
                        shutil.copy2(prev_bak, prev_fp)
                    except OSError:
                        pass
                return 500, {"error": f"写回会话文件失败：{exc}"}
            applied.append((fp, bak))
            touched.append(fp)
            if restored_text is None:
                restored_text = text_val
        with _CACHE_LOCK:
            for ck in list(_SESSION_CACHE.keys()):
                if ck == str(sdir) or ck.startswith(f"{sdir}:"):
                    _SESSION_CACHE.pop(ck, None)
        self._update_meta(sid, updated_at=time.time())
        return 200, {
            "ok": True,
            "text": restored_text or str(body.get("fallback_text") or ""),
            "files_rewound": len(touched),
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

    def _normalize_perm(self, raw: str) -> str:
        s = (raw or "").strip()
        if s == "bypassPermissions":
            return "auto"
        if s == "acceptEdits":
            return "yolo"
        if s in ("default", "yolo", "auto"):
            return s
        return "default"

    def _run_turn(
        self,
        session_id: str,
        text: str,
        job_id: str,
        is_new: bool = False,
        cwd: str | None = None,
        image: str = "",
        file_path: str = "",
        model: str | None = None,
        perm_mode: str = "",
    ) -> None:
        started_ts = time.time()
        meta = self._load_meta().get(session_id) or {}
        sess_info: dict[str, Any] = {}
        if not is_new and session_id and (not meta.get("cwd") or not meta.get("model")):
            sdir = self._find_session_dir(session_id)
            if sdir is not None:
                sess_info, _ = _parse_session_dir(sdir, _work_dir_hash_map(_kimi_homes()))
        run_cwd = cwd or meta.get("cwd") or sess_info.get("cwd") or _default_cwd()
        if not os.path.isdir(run_cwd):
            run_cwd = _default_cwd()
        run_model = (model or meta.get("model") or sess_info.get("model") or _cfg("KIMI_DEFAULT_MODEL", "")).strip()
        run_perm = self._normalize_perm(perm_mode or meta.get("permission_mode") or _cfg("KIMI_PERMISSION_MODE", "default"))

        before_sids: set[str] = set()
        if is_new:
            before_sids = {d.name for d in self._iter_session_dirs()}

        target_sid = session_id
        with _JOBS_LOCK:
            _JOBS[job_id]["session_id"] = None if is_new else target_sid
            _SESSION_JOB[target_sid] = job_id

        sess_chan = f"session:kimi:{target_sid}"
        if not target_sid.startswith("pending_"):
            EVENT_BUS.publish("global", "session_status", {
                "agent": "kimi",
                "session_id": target_sid,
                "job_id": job_id,
                "status": "running",
                "title": (text.splitlines()[0][:50] if is_new and text else None),
            })
            EVENT_BUS.publish(sess_chan, "status", {"status": "running", "job_id": job_id, "session_id": target_sid})

        parts: list[str] = []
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

        cmd = list(_kimi_cmd()) + ["-p", prompt, "--output-format", "stream-json"]
        if not is_new and session_id:
            cmd += ["-S", session_id]
        if run_model:
            cmd += ["--model", run_model]
        if run_perm == "yolo":
            cmd.append("--yolo")
        elif run_perm == "auto":
            cmd.append("--auto")

        _LIVE_BUFFERS[target_sid] = {"content": "", "reasoning": ""}
        proc = None
        timeout_sec = int(_cfg("ARC2_JOB_TIMEOUT", "900") or "900")
        timer = None

        def _rebind_sid(new_sid: str) -> None:
            nonlocal target_sid, sess_chan
            if not new_sid or new_sid == target_sid:
                return
            old_sid = target_sid
            buf = _LIVE_BUFFERS.pop(old_sid, None) or {"content": "", "reasoning": ""}
            _LIVE_BUFFERS[new_sid] = buf
            with _JOBS_LOCK:
                if _SESSION_JOB.get(old_sid) == job_id:
                    _SESSION_JOB.pop(old_sid, None)
                _SESSION_JOB[new_sid] = job_id
                if job_id in _JOBS:
                    _JOBS[job_id]["session_id"] = new_sid
            self._migrate_meta(old_sid, new_sid)
            if is_new:
                meta_kw: dict[str, Any] = {
                    "cwd": run_cwd,
                    "model": run_model or "kimi-k3.1-pro",
                    "permission_mode": run_perm,
                    "updated_at": time.time(),
                }
                if text:
                    meta_kw["title"] = text.splitlines()[0][:50]
                self._update_meta(new_sid, **meta_kw)
            target_sid = new_sid
            sess_chan = f"session:kimi:{target_sid}"
            EVENT_BUS.publish("global", "session_status", {
                "agent": "kimi",
                "session_id": target_sid,
                "job_id": job_id,
                "status": "running",
                "title": (text.splitlines()[0][:50] if is_new and text else None),
            })
            EVENT_BUS.publish(sess_chan, "status", {"status": "running", "job_id": job_id, "session_id": target_sid})

        try:
            with _JOBS_LOCK:
                if (_JOBS.get(job_id) or {}).get("aborted"):
                    _JOBS[job_id]["status"] = "done"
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

            def _emit_text(chunk: str) -> None:
                if not chunk:
                    return
                _LIVE_BUFFERS[target_sid]["content"] += chunk
                EVENT_BUS.publish(sess_chan, "text_delta", {"delta": chunk, "content": _LIVE_BUFFERS[target_sid]["content"]})

            def _emit_think(chunk: str) -> None:
                if not chunk:
                    return
                _LIVE_BUFFERS[target_sid]["reasoning"] += chunk
                EVENT_BUS.publish(sess_chan, "reasoning_delta", {"delta": chunk, "reasoning": _LIVE_BUFFERS[target_sid]["reasoning"]})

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

                    discovered_sid = str(ev.get("session_id") or "").strip()
                    if is_new and discovered_sid and target_sid.startswith("pending_"):
                        _rebind_sid(discovered_sid)

                    ev_type = str(ev.get("type") or "").strip()
                    if ev_type == "session.resume_hint":
                        hint_sid = str(ev.get("session_id") or "").strip()
                        if hint_sid:
                            _rebind_sid(hint_sid)
                        continue

                    role = str(ev.get("role") or "").lower()
                    if role == "assistant" or ev_type == "assistant":
                        msg_obj = ev.get("message") if isinstance(ev.get("message"), dict) else ev
                        rc = msg_obj.get("reasoning_content") or msg_obj.get("thinking")
                        if isinstance(rc, str) and rc:
                            _emit_think(rc)
                        content = msg_obj.get("content")
                        if isinstance(content, str):
                            _emit_text(content)
                        elif isinstance(content, list):
                            for blk in content:
                                if not isinstance(blk, dict):
                                    continue
                                bt = str(blk.get("type") or "").lower()
                                if bt == "text":
                                    _emit_text(str(blk.get("text") or ""))
                                elif bt in ("think", "thinking", "reasoning"):
                                    _emit_think(str(blk.get("think") or blk.get("thinking") or blk.get("text") or ""))
                                elif bt in ("tool_use", "tool_call"):
                                    fn = blk.get("function") if isinstance(blk.get("function"), dict) else {}
                                    EVENT_BUS.publish(sess_chan, "tool_event", {
                                        "name": str(blk.get("name") or fn.get("name") or "tool"),
                                        "status": "running",
                                    })
                        raw_tcs = msg_obj.get("tool_calls")
                        if isinstance(raw_tcs, list):
                            for tc in raw_tcs:
                                if isinstance(tc, dict):
                                    fn = tc.get("function") if isinstance(tc.get("function"), dict) else {}
                                    EVENT_BUS.publish(sess_chan, "tool_event", {
                                        "name": str(tc.get("name") or fn.get("name") or "tool"),
                                        "status": "running",
                                    })
                        EVENT_BUS.publish(sess_chan, "session_updated", {"session_id": target_sid})
                        continue

                    if ev_type == "ContentPart":
                        payload = ev.get("payload") if isinstance(ev.get("payload"), dict) else ev
                        pt = str(payload.get("type") or "").lower()
                        if pt == "text":
                            _emit_text(str(payload.get("text") or ""))
                        elif pt in ("think", "thinking", "reasoning"):
                            _emit_think(str(payload.get("think") or payload.get("thinking") or payload.get("text") or ""))
                    elif ev_type in ("ToolCall", "tool_call"):
                        payload = ev.get("payload") if isinstance(ev.get("payload"), dict) else ev
                        fn = payload.get("function") if isinstance(payload.get("function"), dict) else {}
                        EVENT_BUS.publish(sess_chan, "tool_event", {
                            "name": str(payload.get("name") or fn.get("name") or "tool"),
                            "status": "running",
                        })
                    elif ev_type in ("ToolResult", "tool_call_update", "TurnEnd"):
                        EVENT_BUS.publish(sess_chan, "session_updated", {"session_id": target_sid})

            with _JOBS_LOCK:
                aborted_now = bool((_JOBS.get(job_id) or {}).get("aborted"))
            if aborted_now and proc.poll() is None:
                kill_proc_tree(proc.pid)
            rc = proc.wait()
            err_thread.join(timeout=1.0)

            if is_new and target_sid.startswith("pending_"):
                homes = _kimi_homes()
                hash_map = _work_dir_hash_map(homes)
                with _JOBS_LOCK:
                    busy_sids = set(_SESSION_JOB.keys())
                best_sid = ""
                for sdir in self._iter_session_dirs()[:20]:
                    if sdir.name in before_sids or sdir.name in busy_sids:
                        continue
                    state_f, trans_f = _session_files(sdir)
                    mt = 0.0
                    for f in (trans_f, state_f):
                        if f is not None:
                            try:
                                mt = max(mt, f.stat().st_mtime)
                            except OSError:
                                pass
                    if mt < started_ts - 2.0:
                        continue
                    m_info, _ = _parse_session_dir(sdir, hash_map)
                    if m_info and os.path.normcase(m_info.get("cwd") or "") == os.path.normcase(run_cwd):
                        best_sid = sdir.name
                        break
                if best_sid:
                    _rebind_sid(best_sid)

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
                elif rc != 0:
                    _JOBS[job_id]["status"] = "error"
                    final_error = "\n".join(list(err_lines)[-10:]) or f"Kimi 退出码 {rc}"
                    _JOBS[job_id]["error"] = final_error
                    final_status = "error"
                else:
                    _JOBS[job_id]["status"] = "done"
            if not target_sid.startswith("pending_"):
                self._update_meta(target_sid, updated_at=time.time())
                EVENT_BUS.publish(sess_chan, "done" if final_status != "error" else "error", {
                    "status": final_status,
                    "error": final_error,
                    "session_id": target_sid,
                })
        except Exception as exc:
            with _JOBS_LOCK:
                _JOBS[job_id]["status"] = "error"
                _JOBS[job_id]["error"] = f"执行异常：{exc}"
            if not target_sid.startswith("pending_"):
                EVENT_BUS.publish(sess_chan, "error", {"status": "error", "error": f"执行异常：{exc}", "session_id": target_sid})
        finally:
            if timer:
                timer.cancel()
            close_proc_pipes(proc)
            _LIVE_BUFFERS.pop(target_sid, None)
            end_status = "idle"
            end_error = None
            with _JOBS_LOCK:
                j = _JOBS.get(job_id) or {}
                j["ended_at"] = time.time()
                j["pid"] = None
                if j.get("status") == "error":
                    end_status = "error"
                    end_error = j.get("error")
                if _SESSION_JOB.get(target_sid) == job_id:
                    _SESSION_JOB.pop(target_sid, None)
                if _SESSION_JOB.get(session_id) == job_id:
                    _SESSION_JOB.pop(session_id, None)
            if not target_sid.startswith("pending_"):
                EVENT_BUS.publish("global", "session_status", {
                    "agent": "kimi",
                    "session_id": target_sid,
                    "job_id": job_id,
                    "status": end_status,
                    **({"error": end_error} if end_status == "error" and end_error else {}),
                })

    def _enqueue(self, sid: str, text: str, is_new: bool = False, **kw: Any) -> tuple[int, dict[str, Any]]:
        with _JOBS_LOCK:
            prune_jobs_dict(_JOBS)
            if not is_new and sid in _SESSION_JOB:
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
            model = validate_model_id(str(body.get("model") or "")) or None
        except ValueError as exc:
            return 400, {"error": str(exc)}
        return self._enqueue(
            f"pending_{secrets.token_hex(6)}",
            text,
            is_new=True,
            cwd=str(body.get("cwd") or "").strip() or None,
            image=image,
            file_path=file_path,
            model=model,
            perm_mode=str(body.get("permission_mode") or "").strip(),
        )

    def send_message(self, sid: str, body: dict[str, Any]) -> tuple[int, dict[str, Any]]:
        text = str(body.get("text") or "").strip()
        image = str(body.get("image") or "").strip()
        file_path = str(body.get("file") or "").strip()
        if not text and not image and not file_path:
            return 400, {"error": "消息不能为空"}
        try:
            model = validate_model_id(str(body.get("model") or "")) or None
        except ValueError as exc:
            return 400, {"error": str(exc)}
        return self._enqueue(
            sid,
            text,
            is_new=False,
            cwd=str(body.get("cwd") or "").strip() or None,
            image=image,
            file_path=file_path,
            model=model,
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
        perm = str(body.get("permission_mode") or "").strip()
        if perm:
            self._update_meta(sid, permission_mode=self._normalize_perm(perm))
        return 200, {"ok": True, "permission_mode": perm}

    def list_models(self) -> tuple[int, dict[str, Any]]:
        default_model = _cfg("KIMI_DEFAULT_MODEL", "").strip()
        default_effort = ""
        cfg_models: list[dict[str, str]] = []
        seen_ids: set[str] = set()
        discovered_efforts: list[str] = []

        def _add_cfg_model(mid: str, label: str = "") -> None:
            mid = (mid or "").strip()
            if mid and mid not in seen_ids:
                seen_ids.add(mid)
                cfg_models.append({"id": mid, "key": mid, "model": mid, "label": (label or mid).strip()})

        def _collect_efforts(val: Any) -> None:
            if isinstance(val, list):
                for ev in val:
                    s = str(ev or "").strip().lower()
                    if s and s not in discovered_efforts:
                        discovered_efforts.append(s)

        homes = _kimi_homes()
        for home in homes:
            data = _read_kimi_toml(home / "config.toml")
            if data:
                if not default_model and isinstance(data.get("default_model"), str):
                    default_model = data["default_model"].strip()
                if not default_effort and isinstance(data.get("default_effort"), str):
                    default_effort = data["default_effort"].strip().lower()
                _collect_efforts(data.get("support_efforts"))

                models_tbl = data.get("models")
                if isinstance(models_tbl, dict):
                    for mk, mv in models_tbl.items():
                        if isinstance(mv, dict):
                            mid = str(mk or mv.get("model") or "").strip()
                            lbl = str(mv.get("display_name") or mv.get("name") or mid).strip()
                            _add_cfg_model(mid, lbl)
                            _collect_efforts(mv.get("support_efforts"))
                            if not default_effort and default_model and str(mk).strip() == default_model and isinstance(mv.get("default_effort"), str):
                                de = mv["default_effort"].strip().lower()
                                if de:
                                    default_effort = de
                        else:
                            _add_cfg_model(str(mk))

                provs_tbl = data.get("providers")
                if isinstance(provs_tbl, dict):
                    for pv in provs_tbl.values():
                        if isinstance(pv, dict) and isinstance(pv.get("models"), list):
                            for pm in pv["models"]:
                                if isinstance(pm, str):
                                    _add_cfg_model(pm)
                                elif isinstance(pm, dict):
                                    mid = str(pm.get("model") or pm.get("id") or "").strip()
                                    _add_cfg_model(mid, str(pm.get("display_name") or pm.get("name") or mid))

            cache_dir = home / "cache"
            if cache_dir.is_dir():
                try:
                    for cf in sorted(cache_dir.glob("models*.json")):
                        cobj = read_json_safe(cf, {})
                        clist = cobj.get("models") if isinstance(cobj, dict) else (cobj if isinstance(cobj, list) else None)
                        if isinstance(clist, list):
                            for cm in clist:
                                if isinstance(cm, str):
                                    _add_cfg_model(cm)
                                elif isinstance(cm, dict):
                                    mid = str(cm.get("id") or cm.get("slug") or cm.get("model") or "").strip()
                                    _add_cfg_model(mid, str(cm.get("display_name") or cm.get("name") or mid))
                                    _collect_efforts(cm.get("support_efforts"))
                except OSError:
                    pass

        for sdir in self._iter_session_dirs()[:30]:
            st = read_json_safe(sdir / "state.json", {})
            if isinstance(st, dict) and isinstance(st.get("model"), str):
                _add_cfg_model(st["model"])

        groups: list[dict[str, Any]] = []
        if cfg_models:
            groups.append({"provider": "kimi-config", "name": "本地配置与近期模型（自动同步）", "models": cfg_models})

        official_list: list[dict[str, str]] = []
        for mid, mlabel in KIMI_DEFAULT_MODELS:
            if mid not in seen_ids:
                seen_ids.add(mid)
                official_list.append({"id": mid, "key": mid, "model": mid, "label": mlabel})
        if default_model and default_model not in seen_ids:
            seen_ids.add(default_model)
            official_list.insert(0, {"id": default_model, "key": default_model, "model": default_model, "label": default_model})
        if official_list:
            groups.append({"provider": "moonshot", "name": "Kimi Code 官方模型", "models": official_list})

        custom = _cfg("KIMI_CUSTOM_MODELS", "").strip()
        if custom:
            cmods = [
                {"id": x.strip(), "key": x.strip(), "model": x.strip(), "label": x.strip()}
                for x in custom.split(",")
                if x.strip() and x.strip() not in seen_ids
            ]
            if cmods:
                groups.append({"provider": "custom", "name": "自定义模型", "models": cmods})

        eff_default = default_model or KIMI_DEFAULT_MODELS[0][0]
        return 200, {
            "groups": groups,
            "default": eff_default,
            "efforts": [],
            "effort_levels": [],
            "current_effort": "",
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
        homes = _kimi_homes()
        hash_map = _work_dir_hash_map(homes)
        for p in hash_map.values():
            _add(p)
        for sdir in self._iter_session_dirs()[:30]:
            st = read_json_safe(sdir / "state.json", {})
            if isinstance(st, dict):
                for k in ("cwd", "work_dir", "working_dir", "workspace"):
                    if isinstance(st.get(k), str):
                        _add(st[k])
        for p in parse_extra_roots(_cfg("EXTRA_ALLOWED_ROOTS", "")):
            _add(str(p))
        _add(str(Path.home()))
        return 200, {"workspaces": dirs[:30], "default": _default_cwd()}

    def session_fingerprint(self, sid: str) -> Any:
        try:
            sdir = self._find_session_dir(sid)
            if sdir is None:
                return (None, None, stat_sig(META_FILE))
            sf, tf = _session_files(sdir)
            return (stat_sig(sf), stat_sig(tf), stat_sig(META_FILE))
        except Exception:
            return None

    def sessions_fingerprint(self) -> Any:
        try:
            dirs = self._iter_session_dirs()[:30]
            max_mtime = 0
            max_size = 0
            for sdir in dirs:
                sf, tf = _session_files(sdir)
                for f in (sf, tf):
                    sig = stat_sig(f)
                    if sig is not None:
                        if sig[0] > max_mtime:
                            max_mtime = sig[0]
                        if sig[1] > max_size:
                            max_size = sig[1]
            return (len(dirs), max_mtime, max_size, stat_sig(META_FILE))
        except Exception:
            return None
