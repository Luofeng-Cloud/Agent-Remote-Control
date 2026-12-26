"""DeepSeek Harness (dsh CLI headless + ~/.dsh v4 JSONL zstd session store) adapter for ARC 2.1."""

from __future__ import annotations

import json
import os
import re
import secrets
import shutil
import subprocess
import tempfile
import threading
import time
from datetime import datetime
from pathlib import Path
from typing import Any

from .base import BaseAdapter, is_live_already_persisted, stat_sig
from shared.events import EVENT_BUS
from shared.files import register_allowed_files
from shared.paths import build_file_entry, extract_files_from_value, extract_paths_from_text
from shared.rewind import atomic_write_lines, backup_file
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

ARC2_ROOT = Path(__file__).resolve().parent.parent
LOCAL_ENV = ARC2_ROOT / ".env"
META_FILE = ARC2_ROOT / "data" / "deepseek_meta.json"

_META_LOCK = threading.Lock()
_JOBS_LOCK = threading.Lock()
_CACHE_LOCK = threading.Lock()
_HEALTH_LOCK = threading.Lock()
_HEALTH_CACHE: dict[str, Any] = {"t": 0.0, "val": None}
_MODELS_CACHE: dict[str, Any] = {"t": 0.0, "val": None}
_SCAN_CACHE: dict[str, Any] = {"t": 0.0, "map": {}}
_SESSION_CACHE: dict[str, tuple[tuple[int, int], dict[str, Any]]] = {}
_JOBS: dict[str, dict[str, Any]] = {}
_SESSION_JOB: dict[str, str] = {}
_LIVE_BUFFERS: dict[str, dict[str, Any]] = {}

BUILTIN_MODELS: list[tuple[str, str]] = [
    ("deepseek-flash", "DeepSeek-V4.1-Flash"),
    ("deepseek-v4-pro", "DeepSeek-V4-Pro"),
]

_ZSTD_NODE_SCRIPT = r"""
const fs = require("fs"), zlib = require("zlib");
const buf = fs.readFileSync(process.argv[1]);
const MAGIC = 0xFD2FB528;
let offset = 0;
const out = [];
while (offset < buf.length) {
  if (buf.length - offset < 4) break;
  if (buf.readUInt32LE(offset) !== MAGIC) throw new Error("bad zstd magic at " + offset);
  const start = offset;
  offset += 4;
  if (offset >= buf.length) break;
  const desc = buf.readUInt8(offset++);
  if ((desc & 24) !== 0) break;
  const fcsFlag = desc >>> 6;
  const single = (desc & 32) !== 0;
  const checksum = (desc & 4) !== 0;
  const dictFlag = desc & 3;
  const dictBytes = dictFlag === 3 ? 4 : dictFlag;
  const fcsBytes = fcsFlag === 0 ? (single ? 1 : 0) : (1 << fcsFlag);
  const rem = (single ? 0 : 1) + dictBytes + fcsBytes;
  if (buf.length - offset < rem) break;
  offset += rem;
  let torn = false;
  for (;;) {
    if (buf.length - offset < 3) { torn = true; break; }
    const bh = buf.readUIntLE(offset, 3);
    offset += 3;
    const last = (bh & 1) !== 0;
    const btype = (bh >>> 1) & 3;
    const bsize = bh >>> 3;
    if (btype === 3) throw new Error("reserved block type at " + offset);
    const payload = btype === 1 ? 1 : bsize;
    if (buf.length - offset < payload) { torn = true; break; }
    offset += payload;
    if (last) break;
  }
  if (torn) break;
  if (checksum) {
    if (buf.length - offset < 4) break;
    offset += 4;
  }
  out.push(zlib.zstdDecompressSync(buf.subarray(start, offset)).toString("utf8"));
}
process.stdout.write(out.join(""));
""".strip()


def _cfg(key: str, default: str = "") -> str:
    val = parse_env_file(LOCAL_ENV).get(key)
    if val:
        return val
    return os.environ.get(key) or default


def _dsh_home() -> Path:
    custom = _cfg("DSH_HOME", "").strip()
    if custom:
        return Path(custom).expanduser().resolve()
    return (Path.home() / ".dsh").resolve()


def _node_bin() -> str:
    local_app = os.environ.get("LOCALAPPDATA", "").strip()
    candidates = [
        _cfg("NODE_BIN", "").strip(),
        shutil.which("node"),
        shutil.which("node.exe"),
        str(Path(local_app) / "hermes" / "node" / "node.exe") if local_app else "",
        r"C:\Program Files\nodejs\node.exe",
        "/opt/homebrew/bin/node",
        "/usr/local/bin/node",
        "/usr/bin/node",
    ]
    for cand in candidates:
        if cand and Path(cand).is_file():
            return cand
    return "node"


def _wrap_dsh_path(p: Path | str) -> list[str] | None:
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


def _dsh_cmd() -> list[str]:
    env_bin = _cfg("DSH_BIN", "").strip()
    if env_bin:
        wrapped = _wrap_dsh_path(env_bin)
        if wrapped:
            return wrapped
        p = Path(env_bin)
        if p.suffix.lower() in (".js", ".cjs", ".mjs"):
            return [_node_bin(), env_bin]
        return [env_bin]

    for name in ("dsh", "dsh.exe", "dsh.cmd"):
        w = shutil.which(name)
        if w:
            wrapped = _wrap_dsh_path(w)
            if wrapped:
                return wrapped
            return [w]

    appdata = os.environ.get("APPDATA", "").strip()
    cands: list[Path] = []
    if os.name == "nt":
        cands.extend([
            Path.home() / "DeepSeekHarness" / "node_modules" / "@deepseek-ai" / "dsh" / "lib" / "bin.js",
            Path.home() / ".local" / "bin" / "dsh.exe",
        ])
        if appdata:
            cands.extend([
                Path(appdata) / "npm" / "node_modules" / "@deepseek-ai" / "dsh" / "lib" / "bin.js",
                Path(appdata) / "npm" / "dsh.cmd",
            ])
    cands.extend([
        Path.home() / ".npm-global" / "bin" / "dsh",
        Path.home() / ".local" / "bin" / "dsh",
        Path.home() / ".local" / "share" / "pnpm" / "dsh",
        Path.home() / ".volta" / "bin" / "dsh",
        Path("/opt/homebrew/bin/dsh"),
        Path("/usr/local/bin/dsh"),
    ])
    for c in cands:
        wrapped = _wrap_dsh_path(c)
        if wrapped:
            return wrapped
    return ["dsh"]


def _dsh_cli_ok(cmd: list[str]) -> bool:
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


def _parse_ts(val: Any) -> float:
    return parse_ts(val)


def _credential_status() -> dict[str, bool]:
    """Detect whether DeepSeek Harness has stored account grant or API key, without exposing secrets."""
    has_account = False
    cred_file = _dsh_home() / ".credentials.yaml"
    if cred_file.is_file():
        try:
            if cred_file.stat().st_size > 20:
                txt = cred_file.read_text(encoding="utf-8", errors="replace")
                if "deepseek-account-platform/default:" in txt:
                    has_account = True
        except Exception:
            pass

    has_api_key = bool(_cfg("DEEPSEEK_API_KEY", "").strip())
    if not has_api_key:
        dsh_env = _dsh_home() / ".env"
        if dsh_env.is_file():
            try:
                env_kv = parse_env_file(dsh_env)
                if env_kv.get("DEEPSEEK_API_KEY", "").strip():
                    has_api_key = True
            except Exception:
                pass
    return {"has_account": has_account, "has_api_key": has_api_key}


def _detect_default_model() -> str:
    env_m = _cfg("DSH_DEFAULT_MODEL", "").strip()
    if env_m:
        return env_m
    web_patch = _dsh_home() / "profiles" / "web" / "cordis.patch.yml"
    if web_patch.is_file():
        try:
            lines = web_patch.read_text(encoding="utf-8", errors="replace").splitlines()
            in_model = False
            for ln in lines:
                if re.match(r"^\s*-\s*id:\s*agent-default-model\s*$", ln):
                    in_model = True
                    continue
                if in_model:
                    if re.match(r"^\s*-\s*id:", ln):
                        break
                    m = re.match(r"^\s*model:\s*[\"']?([^\"'\s#]+)[\"']?", ln)
                    if m:
                        return m.group(1).strip()
        except Exception:
            pass
    return "deepseek-flash"


def _resolve_provider_model(run_model: str | None = None) -> tuple[str, str]:
    cred = _credential_status()
    provider = "deepseek-account" if cred["has_account"] else "deepseek-official"
    model = (run_model or "").strip() or _detect_default_model()
    if "/" in model:
        prefix, rest = model.split("/", 1)
        if prefix in ("deepseek-account", "deepseek-official") and rest:
            provider = prefix
            model = rest
    return provider, model


def _decompress_zstd(path: Path) -> str:
    try:
        import zstandard  # type: ignore

        dctx = zstandard.ZstdDecompressor()
        with path.open("rb") as fh:
            return dctx.stream_reader(fh).read().decode("utf-8", "replace")
    except Exception:
        pass

    r = subprocess.run(
        [_node_bin(), "-e", _ZSTD_NODE_SCRIPT, str(path)],
        stdin=subprocess.DEVNULL,
        capture_output=True,
        timeout=25.0,
        creationflags=0x08000000 if os.name == "nt" else 0,
    )
    if r.returncode != 0:
        err = (r.stderr or b"").decode("utf-8", "replace").strip()
        raise RuntimeError(f"zstd 解压失败: {err[:300]}")
    return (r.stdout or b"").decode("utf-8", "replace")


def _scan_session_files(force: bool = False) -> dict[str, Path]:
    now = time.time()
    with _CACHE_LOCK:
        last = float(_SCAN_CACHE.get("t") or 0.0)
        cached: dict[str, Path] = dict(_SCAN_CACHE.get("map") or {})
        has_active = bool(_SESSION_JOB)
        ttl = 1.0 if has_active else 5.0
        if not force and cached and (now - last) < ttl:
            return cached

    root = _dsh_home() / "sessions"
    found: dict[str, Path] = {}
    priority = (
        "session.v4.jsonl.zstd",
        "session.v3.jsonl.zstd",
        "session.v2.jsonl.zstd",
        "session.v1.jsonl.zstd",
        "session.jsonl.zstd",
        "session.v4.jsonl",
        "session.v3.jsonl",
        "session.jsonl",
    )
    if root.is_dir():
        try:
            for proj in root.iterdir():
                if not proj.is_dir():
                    continue
                for entry in proj.iterdir():
                    if not entry.is_dir():
                        continue
                    sid = entry.name
                    for fn in priority:
                        fp = entry / fn
                        if fp.is_file():
                            found[sid] = fp
                            break
                # Also handle flat layout sessions/<sid>/session.*
                sid = proj.name
                if sid not in found and sid != "_no-cwd":
                    for fn in priority:
                        fp = proj / fn
                        if fp.is_file():
                            found[sid] = fp
                            break
        except Exception:
            pass

    with _CACHE_LOCK:
        _SCAN_CACHE["t"] = time.time()
        _SCAN_CACHE["map"] = found
    return found


def _append_block(prev: str, chunk: str) -> str:
    if not chunk:
        return prev
    if not prev:
        return chunk
    return prev + "\n\n" + chunk


def _is_subagent_session(sid: str, fp: Path) -> bool:
    with _CACHE_LOCK:
        cached = _SESSION_CACHE.get(sid)
        if cached is not None:
            return bool((cached[1] or {}).get("is_subagent"))
    try:
        first_line = ""
        if fp.name.endswith(".zstd"):
            try:
                import zstandard  # type: ignore

                dctx = zstandard.ZstdDecompressor()
                with fp.open("rb") as fh:
                    chunk = dctx.stream_reader(fh).read(4096).decode("utf-8", "replace")
                first_line = chunk.split("\n", 1)[0].strip()
            except Exception:
                return False
        else:
            with fp.open("r", encoding="utf-8", errors="replace") as fh:
                for _ in range(12):
                    ln = fh.readline().strip()
                    if not ln:
                        continue
                    if '"delegationDepth"' in ln:
                        first_line = ln
                        break
                    if '"type"' in ln and '"session"' in ln:
                        first_line = ln
                        break
        if not first_line:
            return False
        ev = json.loads(first_line)
        if isinstance(ev, dict) and ev.get("type") == "session" and "seq" not in ev:
            return int(ev.get("delegationDepth") or 0) > 0
    except Exception:
        return False
    return False


def _parse_v4_session(sid: str, fp: Path) -> dict[str, Any]:
    stat = fp.stat()
    sig = (int(stat.st_mtime_ns), int(stat.st_size))
    with _CACHE_LOCK:
        cached = _SESSION_CACHE.get(sid)
        if cached and cached[0] == sig:
            return cached[1]

    if fp.name.endswith(".zstd"):
        raw = _decompress_zstd(fp)
    else:
        raw = fp.read_text(encoding="utf-8", errors="replace")

    header: dict[str, Any] = {"type": "session", "id": sid}
    title = ""
    cwd = ""
    det_model = ""
    last_ts = stat.st_mtime
    is_subagent = False
    last_error = ""
    messages: list[dict[str, Any]] = []
    tool_call_names: dict[str, str] = {}
    idx = 0

    is_compressed = fp.name.endswith(".zstd")
    for line_idx, raw_line in enumerate(raw.splitlines()):
        line = raw_line.strip()
        if not line:
            continue
        try:
            ev = json.loads(line)
        except Exception:
            continue
        if not isinstance(ev, dict):
            continue
        ev_type = str(ev.get("type") or "")
        if ev_type == "session" and "seq" not in ev:
            header = ev
            cwd = str(ev.get("cwd") or cwd)
            created = _parse_ts(ev.get("createdAt"))
            if created:
                last_ts = max(last_ts, created)
            if int(ev.get("delegationDepth") or 0) > 0:
                is_subagent = True
            continue

        ev_time = _parse_ts(ev.get("time"))
        if ev_time:
            last_ts = max(last_ts, ev_time)
        data = ev.get("data") if isinstance(ev.get("data"), dict) else {}

        if ev_type == "session/title":
            t = str(data.get("title") or "").strip()
            if t:
                title = t
        elif ev_type == "request/header":
            hdr = data.get("header") if isinstance(data.get("header"), dict) else {}
            cfg = hdr.get("config") if isinstance(hdr.get("config"), dict) else {}
            m = str(cfg.get("model") or "").strip()
            if m:
                det_model = m
        elif ev_type == "model/selection":
            m = str(data.get("model") or "").strip()
            if m:
                det_model = m
        elif ev_type == "tool/call":
            cid = str(data.get("callId") or "")
            tname = str(data.get("name") or "").strip()
            if cid and tname:
                tool_call_names[cid] = tname
        elif ev_type == "user/message":
            src = data.get("source") if isinstance(data.get("source"), dict) else {}
            src_kind = str(src.get("kind") or "")
            content = data.get("content") if isinstance(data.get("content"), list) else []
            texts = [str(b.get("text") or "") for b in content if isinstance(b, dict) and b.get("type") == "text" and b.get("text")]
            body_txt = "\n".join(texts).strip()
            if src_kind and src_kind != "user":
                continue
            if not src_kind and body_txt.startswith("<system-reminder>"):
                continue
            if not body_txt:
                continue
            found_paths: list[str] = []
            for p in extract_paths_from_text(body_txt):
                if p not in found_paths:
                    found_paths.append(p)
            files = []
            seen_fp: set[str] = set()
            for p in found_paths:
                e = build_file_entry(p)
                if e and e["path"] not in seen_fp:
                    seen_fp.add(e["path"])
                    files.append(e)
            if files:
                register_allowed_files([f["path"] for f in files])
            if not title:
                title = body_txt.splitlines()[0][:50]
            idx += 1
            umsg: dict[str, Any] = {
                "id": idx,
                "role": "user",
                "content": body_txt,
                "files": files,
                "timestamp": ev_time or None,
            }
            if not is_compressed:
                umsg["rewind_token"] = f"line:{line_idx}"
            messages.append(umsg)
        elif ev_type == "assistant/message":
            msg = data.get("message") if isinstance(data.get("message"), dict) else {}
            src = msg.get("source") if isinstance(msg.get("source"), dict) else {}
            msrc_model = str(src.get("model") or "").strip()
            if msrc_model:
                det_model = msrc_model
            blocks = msg.get("content") if isinstance(msg.get("content"), list) else []
            texts = []
            thinks = []
            tcs: list[dict[str, Any]] = []
            found_paths = []
            for blk in blocks:
                if not isinstance(blk, dict):
                    continue
                btype = str(blk.get("type") or "")
                if btype == "text":
                    t = str(blk.get("text") or "").strip()
                    if t:
                        texts.append(t)
                        for p in extract_paths_from_text(t):
                            if p not in found_paths:
                                found_paths.append(p)
                elif btype == "reasoning":
                    rt = str(blk.get("text") or "").strip()
                    if rt:
                        thinks.append(rt)
                elif btype == "tool-call":
                    cid = str(blk.get("id") or blk.get("callId") or "")
                    tname = str(blk.get("name") or blk.get("tool") or "tool")
                    if cid:
                        tool_call_names[cid] = tname
                    raw_args = blk.get("arguments")
                    if isinstance(raw_args, str):
                        astr = raw_args
                        try:
                            parsed_args = json.loads(raw_args)
                        except Exception:
                            parsed_args = None
                        if parsed_args is not None:
                            for p in extract_files_from_value(parsed_args):
                                if p not in found_paths:
                                    found_paths.append(p)
                    else:
                        astr = json.dumps(raw_args, ensure_ascii=False) if raw_args is not None else "{}"
                        for p in extract_files_from_value(raw_args):
                            if p not in found_paths:
                                found_paths.append(p)
                    tcs.append({"id": cid, "name": tname, "arguments": astr[:600]})
            body_txt = "\n\n".join(texts).strip()
            reason_txt = "\n\n".join(thinks).strip()
            files = []
            seen_fp = set()
            for p in found_paths:
                e = build_file_entry(p)
                if e and e["path"] not in seen_fp:
                    seen_fp.add(e["path"])
                    files.append(e)
            if files:
                register_allowed_files([f["path"] for f in files])
            if body_txt or reason_txt or tcs or files:
                idx += 1
                messages.append({
                    "id": idx,
                    "role": "assistant",
                    "content": body_txt,
                    "reasoning": reason_txt or None,
                    "tool_calls": tcs or None,
                    "files": files,
                    "timestamp": ev_time or None,
                })
        elif ev_type == "tool/result":
            if ev.get("surfaceOp") not in (None, "append"):
                continue
            msg = data.get("message") if isinstance(data.get("message"), dict) else {}
            cid = str(msg.get("toolCallId") or data.get("callId") or "")
            tname = tool_call_names.get(cid) or str(msg.get("name") or "tool")
            is_err = bool(msg.get("isError")) or ("error" in data and data.get("error") is not None)
            blocks = msg.get("content") if isinstance(msg.get("content"), list) else []
            texts = [str(b.get("text") or "") for b in blocks if isinstance(b, dict) and b.get("type") == "text" and b.get("text")]
            out_txt = "\n".join(texts).strip()
            if not out_txt and isinstance(data.get("error"), (str, dict)):
                out_txt = data["error"] if isinstance(data["error"], str) else json.dumps(data["error"], ensure_ascii=False)
            found_paths = []
            for p in extract_paths_from_text(out_txt):
                if p not in found_paths:
                    found_paths.append(p)
            files = []
            seen_fp = set()
            for p in found_paths:
                e = build_file_entry(p)
                if e and e["path"] not in seen_fp:
                    seen_fp.add(e["path"])
                    files.append(e)
            if files:
                register_allowed_files([f["path"] for f in files])
            if out_txt or is_err:
                idx += 1
                entry_tool: dict[str, Any] = {
                    "id": idx,
                    "role": "tool",
                    "tool_name": tname,
                    "content": out_txt[:6000],
                    "is_error": is_err,
                    "timestamp": ev_time or None,
                }
                if files:
                    entry_tool["files"] = files
                messages.append(entry_tool)
        elif ev_type == "turn/end":
            reason = data.get("reason") if isinstance(data.get("reason"), dict) else {}
            rkind = str(reason.get("kind") or "")
            if rkind and rkind not in ("completed",):
                last_error = str(reason.get("message") or reason.get("code") or rkind)

    parsed = {
        "header": header,
        "title": title or sid[:18],
        "cwd": cwd,
        "model": det_model,
        "last_activity_at": last_ts,
        "is_subagent": is_subagent,
        "messages": messages,
        "message_count": len(messages),
        "last_error": last_error,
    }
    with _CACHE_LOCK:
        _SESSION_CACHE[sid] = (sig, parsed)
        prune_dict_fifo(_SESSION_CACHE, max_size=100)
    return parsed


class DeepSeekAdapter(BaseAdapter):
    id = "deepseek"
    label = "DeepSeek Harness"
    short_name = "DeepSeek"
    badge = "DeepSeek · dsh CLI"
    accent = "#4d6bfe"
    icon_path = "icons/deepseek.png"

    def active_session_ids(self) -> set[str]:
        with _JOBS_LOCK:
            return set(_SESSION_JOB.keys())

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
            "upload_file": False,
            "upload_image": False,
        }

    def health_info(self) -> dict[str, Any]:
        now = time.time()
        with _HEALTH_LOCK:
            cached = _HEALTH_CACHE.get("val")
            eff_ttl = 60.0 if (isinstance(cached, dict) and cached.get("ok")) else 5.0
            if cached is not None and now - float(_HEALTH_CACHE.get("t") or 0.0) < eff_ttl:
                return cached
            cmd = _dsh_cmd()
            cli_ok = _dsh_cli_ok(cmd)
            cred = _credential_status()
            logged_in = bool(cred["has_account"] or cred["has_api_key"])
            provider = "deepseek-account" if cred["has_account"] else ("deepseek-official" if cred["has_api_key"] else "")
            data_ok = _dsh_home().is_dir()
            if not cli_ok:
                res: dict[str, Any] = {
                    "ok": False,
                    "cli": False,
                    "logged_in": logged_in,
                    "provider": provider,
                    "data_dir": data_ok,
                    "error": "未检测到 DeepSeek Harness CLI（请安装 @deepseek-ai/dsh 或在 .env 中设置 DSH_BIN）",
                }
            elif not logged_in:
                res = {
                    "ok": False,
                    "cli": True,
                    "logged_in": False,
                    "provider": provider,
                    "data_dir": data_ok,
                    "error": "未登录 DeepSeek Harness（请完成 dsh 登录或配置 DEEPSEEK_API_KEY）",
                }
            else:
                res = {
                    "ok": True,
                    "cli": True,
                    "logged_in": True,
                    "provider": provider,
                    "data_dir": data_ok,
                }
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

    def _read_projcache(self, sid: str) -> dict[str, Any]:
        cache_fp = _dsh_home() / "storages" / "session_projcache" / "sessions" / f"{sid}.json"
        if not cache_fp.is_file():
            return {}
        c_obj = read_json_safe(cache_fp, {})
        rec = c_obj.get("record") if isinstance(c_obj, dict) else {}
        if not isinstance(rec, dict):
            return {}
        return rec

    def list_sessions(self, query: str = "", filter_key: str = "") -> tuple[int, dict[str, Any]]:
        meta_map = self._load_meta()
        with _JOBS_LOCK:
            active_jobs = dict(_SESSION_JOB)
        scan_map = _scan_session_files()
        seen: dict[str, dict[str, Any]] = {}
        ws_map: dict[str, tuple[str, float]] = {}

        ws_file = _dsh_home() / "storages" / "workspace.json"
        ws_obj = read_json_safe(ws_file, {})
        tables = ws_obj.get("tables") if isinstance(ws_obj, dict) else {}
        workspaces = tables.get("workspaces") if isinstance(tables, dict) else {}
        if isinstance(workspaces, dict):
            for w in workspaces.values():
                if not isinstance(w, dict):
                    continue
                w_cwd = str(w.get("path") or "")
                ts = _parse_ts(w.get("updatedAt") or w.get("createdAt"))
                for sid in (w.get("sessionIds") or []):
                    ws_map[str(sid)] = (w_cwd, ts)

        cache_dir = _dsh_home() / "storages" / "session_projcache" / "sessions"
        pc_sids: set[str] = set()
        if cache_dir.is_dir():
            for fp in cache_dir.glob("*.json"):
                sid = fp.stem
                pc_sids.add(sid)
                rec = self._read_projcache(sid)
                if not rec:
                    continue
                ident = rec.get("identity") if isinstance(rec.get("identity"), dict) else {}
                rows = rec.get("rows") if isinstance(rec.get("rows"), dict) else {}
                created_ms = ident.get("createdAt") or int(fp.stat().st_mtime * 1000)
                cwd = (
                    str(((rows.get("workingDirectory") or {}).get("val")) or "")
                    or str(ident.get("cwd") or "")
                    or ws_map.get(sid, ("", 0.0))[0]
                )
                title_val = str(((rows.get("title") or {}).get("val")) or "").strip()
                ms_val = ((rows.get("modelSelection") or {}).get("val") or {}) if isinstance(rows.get("modelSelection"), dict) else {}
                last_used = ms_val.get("lastUsed") if isinstance(ms_val, dict) else {}
                model = str((last_used or {}).get("model") or "") if isinstance(last_used, dict) else ""
                list_meta = ((rows.get("sessionListMetadata") or {}).get("val") or {}) if isinstance(rows.get("sessionListMetadata"), dict) else {}
                last_prompt_ms = (list_meta or {}).get("lastPromptAt") if isinstance(list_meta, dict) else None
                ts = max(
                    _parse_ts(last_prompt_ms or created_ms),
                    ws_map.get(sid, ("", 0.0))[1],
                )
                stats_val = ((rows.get("sessionStats") or {}).get("val") or {}) if isinstance(rows.get("sessionStats"), dict) else {}
                turns = int((stats_val or {}).get("turns") or 0) if isinstance(stats_val, dict) else 0
                if not turns:
                    tb_val = ((rows.get("turnBoundary") or {}).get("val") or {}) if isinstance(rows.get("turnBoundary"), dict) else {}
                    turns = int((tb_val or {}).get("lastTurn") or 0) if isinstance(tb_val, dict) else 0
                if not turns:
                    tu_val = ((rows.get("tokenUsage") or {}).get("val") or {}) if isinstance(rows.get("tokenUsage"), dict) else {}
                    last_tu = (tu_val or {}).get("last") if isinstance(tu_val, dict) else {}
                    turns = int((last_tu or {}).get("turn") or 0) if isinstance(last_tu, dict) else 0
                fp_sess = scan_map.get(sid)
                if fp_sess and fp_sess.is_file():
                    ts = max(ts, fp_sess.stat().st_mtime)
                ov = meta_map.get(sid) or {}
                jid = active_jobs.get(sid)
                seen[sid] = {
                    "id": sid,
                    "title": ov.get("title") or title_val or sid[:18],
                    "source": "deepseek",
                    "cwd": ov.get("cwd") or cwd or _default_cwd(),
                    "model": ov.get("model") or model or _detect_default_model(),
                    "last_activity_at": max(ts, float(ov.get("updated_at") or 0)),
                    "message_count": turns * 2,
                    "pinned": bool(ov.get("pinned")),
                    "archived": bool(ov.get("archived")),
                    "status": "running" if jid else "idle",
                    "active_job_id": jid,
                }

        # Sessions on disk that have no projcache file yet
        for sid, fp in scan_map.items():
            if sid in seen:
                continue
            ov = meta_map.get(sid) or {}
            jid = active_jobs.get(sid)
            try:
                mtime = fp.stat().st_mtime
            except Exception:
                mtime = 0.0
            seen[sid] = {
                "id": sid,
                "title": ov.get("title") or sid[:18],
                "source": "deepseek",
                "cwd": ov.get("cwd") or ws_map.get(sid, ("", 0.0))[0] or _default_cwd(),
                "model": ov.get("model") or _detect_default_model(),
                "last_activity_at": max(mtime, float(ov.get("updated_at") or 0)),
                "message_count": 0,
                "pinned": bool(ov.get("pinned")),
                "archived": bool(ov.get("archived")),
                "status": "running" if jid else "idle",
                "active_job_id": jid,
            }

        # Active running jobs (even before first disk flush)
        for sid, jid in active_jobs.items():
            if sid not in seen:
                ov = meta_map.get(sid) or {}
                seen[sid] = {
                    "id": sid,
                    "title": ov.get("title") or sid[:18],
                    "source": "deepseek",
                    "cwd": ov.get("cwd") or _default_cwd(),
                    "model": ov.get("model") or _detect_default_model(),
                    "last_activity_at": float(ov.get("updated_at") or time.time()),
                    "message_count": 0,
                    "pinned": bool(ov.get("pinned")),
                    "archived": bool(ov.get("archived")),
                    "status": "running",
                    "active_job_id": jid,
                }

        for sid, fp in scan_map.items():
            if sid in seen and _is_subagent_session(sid, fp):
                seen.pop(sid, None)
        items = list(seen.values())
        if filter_key == "archived":
            items = [x for x in items if x.get("archived")]
        else:
            items = [x for x in items if not x.get("archived")]
        if query:
            ql = query.lower()
            items = [x for x in items if ql in (x["title"] or "").lower() or ql in x["id"].lower() or ql in (x["cwd"] or "").lower()]
        items.sort(key=lambda x: (1 if x.get("pinned") else 0, x["last_activity_at"]), reverse=True)
        return 200, {"sessions": items[:80]}

    def get_session(self, sid: str) -> tuple[int, dict[str, Any]]:
        ov = self._load_meta().get(sid) or {}
        scan_map = _scan_session_files()
        fp = scan_map.get(sid)
        if fp is None or not fp.is_file():
            scan_map = _scan_session_files(force=True)
            fp = scan_map.get(sid)
        parsed: dict[str, Any] = {}
        parse_error = ""
        if fp and fp.is_file():
            try:
                parsed = _parse_v4_session(sid, fp)
            except Exception as exc:
                parse_error = str(exc)
                parsed = {}
        if parsed.get("is_subagent"):
            return 404, {"error": "会话不存在"}

        with _JOBS_LOCK:
            active_jid = _SESSION_JOB.get(sid)
        live = _LIVE_BUFFERS.get(sid)
        rec = self._read_projcache(sid)
        has_any = bool(parsed or rec or ov or fp or active_jid or live)
        if not has_any:
            return 404, {"error": "会话不存在"}

        rows = rec.get("rows") if isinstance(rec.get("rows"), dict) else {}
        ident = rec.get("identity") if isinstance(rec.get("identity"), dict) else {}
        pc_title = str(((rows.get("title") or {}).get("val")) or "").strip()
        pc_cwd = str(((rows.get("workingDirectory") or {}).get("val")) or "") or str(ident.get("cwd") or "")
        ms_val = ((rows.get("modelSelection") or {}).get("val") or {}) if isinstance(rows.get("modelSelection"), dict) else {}
        last_used = ms_val.get("lastUsed") if isinstance(ms_val, dict) else {}
        pc_model = str((last_used or {}).get("model") or "") if isinstance(last_used, dict) else ""

        title = ov.get("title") or str(parsed.get("title") or "") or pc_title or sid[:18]
        cwd = ov.get("cwd") or str(parsed.get("cwd") or "") or pc_cwd or _default_cwd()
        model = ov.get("model") or str(parsed.get("model") or "") or pc_model or _detect_default_model()
        msgs: list[dict[str, Any]] = list(parsed.get("messages") or [])

        if live and (live.get("content") or live.get("reasoning")):
            live_content = str(live.get("content") or "").strip()
            live_reason = str(live.get("reasoning") or "").strip()
            if not is_live_already_persisted(msgs, live_content, live_reason):
                msgs.append({
                    "id": len(msgs) + 1,
                    "role": "assistant",
                    "content": live_content,
                    "reasoning": live_reason or None,
                    "streaming": True,
                    "files": [],
                })

        if parse_error and not msgs:
            msgs.append({
                "id": 1,
                "role": "assistant",
                "content": f"⚠️ 会话历史解析失败：{parse_error}",
                "files": [],
            })
        elif parsed.get("last_error") and not msgs:
            msgs.append({
                "id": 1,
                "role": "assistant",
                "content": f"⚠️ 错误：{parsed['last_error']}",
                "files": [],
            })

        visible = msgs[-250:]
        total_users = sum(1 for m in msgs if m.get("role") == "user")
        visible_users = sum(1 for m in visible if m.get("role") == "user")
        user_turn_offset = max(0, total_users - visible_users)

        return 200, {
            "session": {
                "id": sid,
                "title": title,
                "source": "deepseek",
                "cwd": cwd,
                "model": model,
                "message_count": len(msgs),
                "user_turn_offset": user_turn_offset,
                "active_job_id": active_jid,
                "status": "running" if active_jid else "idle",
            },
            "messages": visible,
        }

    def count_user_turns(self, sid: str) -> int | None:
        scan_map = _scan_session_files()
        fp = scan_map.get(sid)
        if fp is None or not fp.is_file():
            scan_map = _scan_session_files(force=True)
            fp = scan_map.get(sid)
        if fp and fp.is_file():
            try:
                parsed = _parse_v4_session(sid, fp)
                return sum(1 for m in (parsed.get("messages") or []) if m.get("role") == "user")
            except Exception:
                pass
        return super().count_user_turns(sid)

    def rewind_session(self, sid: str, body: dict[str, Any]) -> tuple[int, dict[str, Any]]:
        if sid in self.active_session_ids():
            return 409, {"error": "当前会话正在运行，请先停止后再撤回"}
        scan_map = _scan_session_files()
        fp = scan_map.get(sid)
        if fp is None or not fp.is_file():
            scan_map = _scan_session_files(force=True)
            fp = scan_map.get(sid)
        if not fp or not fp.is_file():
            return 404, {"error": "会话记录文件不存在"}
        if fp.name.endswith(".zstd"):
            return 400, {"error": "该会话为压缩归档文件，暂不支持原地截断，请使用分支重开或仅还原文件"}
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
        if not isinstance(obj, dict) or obj.get("type") != "user/message":
            return 400, {"error": "目标位置不是用户消息"}
        data = obj.get("data") if isinstance(obj.get("data"), dict) else {}
        content = data.get("content") if isinstance(data.get("content"), list) else []
        texts = [
            str(b.get("text") or "")
            for b in content
            if isinstance(b, dict) and b.get("type") == "text" and b.get("text")
        ]
        restored_text = "\n".join(texts).strip() or str(body.get("fallback_text") or "")
        if backup_file("deepseek", sid, fp) is None:
            return 500, {"error": "撤回前备份会话文件失败，已中止撤回操作"}
        try:
            atomic_write_lines(fp, lines[:cut_idx])
        except OSError as exc:
            return 500, {"error": f"写回会话文件失败：{exc}"}
        with _CACHE_LOCK:
            _SESSION_CACHE.pop(sid, None)
        self._update_meta(sid, updated_at=time.time())
        return 200, {"ok": True, "text": restored_text, "removed_lines": len(lines) - cut_idx}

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

    def _write_patch_file(self, provider: str, model: str) -> str:
        content = (
            "- id: credentials\n"
            "  disabled: false\n"
            "- id: authorization\n"
            "  disabled: false\n"
            "- id: deepseek-account\n"
            "  disabled: false\n"
            "- id: agent-default-model\n"
            "  config:\n"
            f"    provider: {json.dumps(provider)}\n"
            f"    model: {json.dumps(model)}\n"
        )
        tf = tempfile.NamedTemporaryFile(
            mode="w",
            prefix="arc2_dsh_",
            suffix=".yml",
            delete=False,
            encoding="utf-8",
            newline="\n",
        )
        try:
            tf.write(content)
            return tf.name
        finally:
            tf.close()

    def _resolve_session_cwd(self, sid: str) -> str:
        meta = (self._load_meta().get(sid) or {})
        mcwd = str(meta.get("cwd") or "").strip()
        if mcwd and os.path.isdir(mcwd):
            return mcwd
        rec = self._read_projcache(sid)
        rows = rec.get("rows") if isinstance(rec.get("rows"), dict) else {}
        ident = rec.get("identity") if isinstance(rec.get("identity"), dict) else {}
        pcwd = str(((rows.get("workingDirectory") or {}).get("val")) or ident.get("cwd") or "").strip()
        if pcwd and os.path.isdir(pcwd):
            return pcwd
        fp = _scan_session_files().get(sid)
        if fp and fp.is_file():
            try:
                parsed = _parse_v4_session(sid, fp)
                fcwd = str(parsed.get("cwd") or "").strip()
                if fcwd and os.path.isdir(fcwd):
                    return fcwd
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
        model: str | None = None,
    ) -> None:
        h = self.health_info()
        if not h.get("ok"):
            err_msg = str(h.get("error") or "DeepSeek Harness 未就绪")
            with _JOBS_LOCK:
                _JOBS[job_id]["status"] = "error"
                _JOBS[job_id]["error"] = err_msg
                _JOBS[job_id]["ended_at"] = time.time()
                if session_id:
                    _SESSION_JOB.pop(session_id, None)
            if session_id:
                EVENT_BUS.publish(f"session:deepseek:{session_id}", "error", {
                    "status": "error", "error": err_msg, "session_id": session_id,
                })
                EVENT_BUS.publish("global", "session_status", {
                    "agent": "deepseek", "session_id": session_id, "job_id": job_id, "status": "error",
                })
            return

        meta = (self._load_meta().get(session_id) or {}) if session_id else {}
        recorded_cwd = self._resolve_session_cwd(session_id) if (session_id and not is_new) else ""
        run_cwd = recorded_cwd or cwd or meta.get("cwd") or _default_cwd()
        if not os.path.isdir(run_cwd):
            run_cwd = _default_cwd()
        run_model = (model or meta.get("model") or "").strip()
        provider, resolved_model = _resolve_provider_model(run_model)
        permission_mode = _cfg("DSH_PERMISSION_MODE", "workspace-write").strip() or "workspace-write"

        patch_file = ""
        target_sid = "" if is_new else (session_id or "")
        proc = None
        timer = None
        bound_sids: set[str] = {target_sid} if target_sid else set()
        try:
            with _JOBS_LOCK:
                if (_JOBS.get(job_id) or {}).get("aborted"):
                    _JOBS[job_id]["status"] = "done"
                    if target_sid:
                        _LIVE_BUFFERS.pop(target_sid, None)
                    return
            patch_file = self._write_patch_file(provider, resolved_model)
            cmd = list(_dsh_cmd()) + [
                "--profile", "headless",
                "--patch", patch_file,
                "--json",
                "--permission-mode", permission_mode,
                "--approval-policy", "never",
            ]
            if target_sid:
                cmd += ["--session-id", target_sid]
            cmd.append(text or "你好")

            if target_sid:
                _LIVE_BUFFERS[target_sid] = {"content": "", "reasoning": ""}
                EVENT_BUS.publish("global", "session_status", {
                    "agent": "deepseek", "session_id": target_sid, "job_id": job_id, "status": "running",
                })
                EVENT_BUS.publish(f"session:deepseek:{target_sid}", "status", {
                    "status": "running", "job_id": job_id, "session_id": target_sid,
                })

            env = os.environ.copy()
            env.update(parse_env_file(LOCAL_ENV))
            timeout_sec = int(_cfg("ARC2_JOB_TIMEOUT", "900") or "900")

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
            final_text_seen = ""

            def _bind_session(sid_found: str, ev_cwd: str = "") -> None:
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
                _LIVE_BUFFERS.setdefault(target_sid, {"content": "", "reasoning": ""})
                meta_kw: dict[str, Any] = {
                    "cwd": ev_cwd or run_cwd,
                    "model": resolved_model,
                    "updated_at": time.time(),
                }
                if is_new and text:
                    meta_kw["title"] = text.splitlines()[0][:50]
                self._update_meta(target_sid, **meta_kw)
                EVENT_BUS.publish("global", "session_status", {
                    "agent": "deepseek", "session_id": target_sid, "job_id": job_id, "status": "running",
                })
                EVENT_BUS.publish(f"session:deepseek:{target_sid}", "status", {
                    "status": "running", "job_id": job_id, "session_id": target_sid,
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
                    etype = str(ev.get("type") or "")
                    if etype == "session":
                        sid_found = str(ev.get("sessionId") or "")
                        ev_cwd = str(ev.get("cwd") or "")
                        _bind_session(sid_found, ev_cwd)
                    elif etype == "thinking":
                        chunk = str(ev.get("text") or "")
                        if target_sid and chunk:
                            buf = _LIVE_BUFFERS.setdefault(target_sid, {"content": "", "reasoning": ""})
                            buf["reasoning"] = _append_block(buf.get("reasoning") or "", chunk)
                            EVENT_BUS.publish(f"session:deepseek:{target_sid}", "reasoning_delta", {
                                "delta": chunk, "reasoning": buf["reasoning"],
                            })
                    elif etype == "text":
                        chunk = str(ev.get("text") or "")
                        if target_sid and chunk:
                            buf = _LIVE_BUFFERS.setdefault(target_sid, {"content": "", "reasoning": ""})
                            buf["content"] = _append_block(buf.get("content") or "", chunk)
                            EVENT_BUS.publish(f"session:deepseek:{target_sid}", "text_delta", {
                                "delta": chunk, "content": buf["content"],
                            })
                    elif etype == "tool_call":
                        if target_sid:
                            EVENT_BUS.publish(f"session:deepseek:{target_sid}", "tool_event", {
                                "name": str(ev.get("tool") or "tool"),
                                "status": "running",
                                "call_id": str(ev.get("callId") or ""),
                            })
                    elif etype == "tool_result":
                        if target_sid:
                            EVENT_BUS.publish(f"session:deepseek:{target_sid}", "tool_event", {
                                "name": str(ev.get("tool") or "tool"),
                                "status": str(ev.get("status") or "completed"),
                                "call_id": str(ev.get("callId") or ""),
                            })
                    elif etype == "final":
                        final_sid = str(ev.get("sessionId") or "")
                        if final_sid and not target_sid:
                            _bind_session(final_sid, run_cwd)
                        final_text_seen = str(ev.get("text") or "")
                        if final_text_seen and target_sid:
                            buf = _LIVE_BUFFERS.setdefault(target_sid, {"content": "", "reasoning": ""})
                            if not buf.get("content"):
                                buf["content"] = final_text_seen
                                EVENT_BUS.publish(f"session:deepseek:{target_sid}", "text_delta", {
                                    "delta": final_text_seen, "content": final_text_seen,
                                })
                        reason = ev.get("reason")
                        if isinstance(reason, dict):
                            rkind = str(reason.get("kind") or "")
                            if rkind and rkind != "completed":
                                last_error_msg = str(reason.get("message") or reason.get("code") or rkind)
                    elif etype == "error":
                        last_error_msg = str(ev.get("message") or ev.get("error") or "DeepSeek Harness 执行错误")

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
                    err_list = list(err_lines)
                    dsh_errs = [ln for ln in err_list if ln.startswith("dsh:")]
                    detail_err = last_error_msg or "\n".join(dsh_errs[-5:]) or "\n".join(err_list[-10:]) or f"dsh 退出码 {rc}"
                    _JOBS[job_id]["status"] = "error"
                    final_error = detail_err
                    _JOBS[job_id]["error"] = final_error
                    final_status = "error"
                else:
                    _JOBS[job_id]["status"] = "done"
            if target_sid:
                self._update_meta(target_sid, updated_at=time.time(), model=resolved_model)
                _LIVE_BUFFERS.pop(target_sid, None)
                EVENT_BUS.publish(f"session:deepseek:{target_sid}", "done" if final_status != "error" else "error", {
                    "status": final_status,
                    "error": final_error,
                    "session_id": target_sid,
                })
        except Exception as exc:
            with _JOBS_LOCK:
                _JOBS[job_id]["status"] = "error"
                _JOBS[job_id]["error"] = f"执行异常：{exc}"
            if target_sid:
                _LIVE_BUFFERS.pop(target_sid, None)
                EVENT_BUS.publish(f"session:deepseek:{target_sid}", "error", {
                    "status": "error", "error": f"执行异常：{exc}", "session_id": target_sid,
                })
        finally:
            if timer:
                timer.cancel()
            close_proc_pipes(proc)
            if patch_file:
                try:
                    os.unlink(patch_file)
                except Exception:
                    pass
            if target_sid:
                _LIVE_BUFFERS.pop(target_sid, None)
            for bs in bound_sids:
                if bs:
                    _LIVE_BUFFERS.pop(bs, None)
            with _CACHE_LOCK:
                _SCAN_CACHE["t"] = 0.0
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
                    "agent": "deepseek", "session_id": target_sid, "job_id": job_id, "status": end_status,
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
        if not text:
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
            model=model,
        )

    def send_message(self, sid: str, body: dict[str, Any]) -> tuple[int, dict[str, Any]]:
        text = str(body.get("text") or "").strip()
        if not text:
            return 400, {"error": "消息不能为空"}
        try:
            model = validate_model_id(str(body.get("model") or "")) or None
        except ValueError as exc:
            return 400, {"error": str(exc)}
        cwd = str(body.get("cwd") or "").strip() or self._resolve_session_cwd(sid) or None
        return self._enqueue(sid, text, is_new=False, cwd=cwd, model=model)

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

    def list_models(self) -> tuple[int, dict[str, Any]]:
        now = time.time()
        with _HEALTH_LOCK:
            cached = _MODELS_CACHE.get("val")
            if cached is not None and now - float(_MODELS_CACHE.get("t") or 0.0) < 120.0:
                return 200, cached
        seen: set[str] = set()
        mods: list[dict[str, str]] = []
        for m, l in BUILTIN_MODELS:
            if m not in seen:
                seen.add(m)
                mods.append({"id": m, "key": m, "model": m, "label": l})

        extras: list[str] = []

        def _add_extra(mid: str) -> None:
            mid = (mid or "").strip()
            if mid and mid not in seen and re.fullmatch(r"[A-Za-z0-9._:/-]{1,100}", mid):
                seen.add(mid)
                extras.append(mid)

        default_m = _detect_default_model()
        _add_extra(default_m)

        profiles_dir = _dsh_home() / "profiles"
        if profiles_dir.is_dir():
            try:
                for patch_f in sorted(profiles_dir.glob("*/cordis.patch.yml")):
                    try:
                        for ln in patch_f.read_text(encoding="utf-8", errors="replace").splitlines():
                            m = re.match(r"^\s*model:\s*[\"']?([A-Za-z0-9._:/-]+)[\"']?", ln)
                            if m:
                                _add_extra(m.group(1))
                    except OSError:
                        pass
            except OSError:
                pass

        for ov in self._load_meta().values():
            if isinstance(ov, dict) and ov.get("model"):
                _add_extra(str(ov["model"]))

        groups: list[dict[str, Any]] = [{"provider": "deepseek", "name": "DeepSeek Harness 模型", "models": mods}]
        if extras:
            extra_models = [{"id": m, "key": m, "model": m, "label": m} for m in extras]
            groups.append({"provider": "deepseek-custom", "name": "本地配置与历史模型", "models": extra_models})

        if not default_m or default_m not in seen:
            default_m = BUILTIN_MODELS[0][0]
        res = {
            "groups": groups,
            "default": default_m,
            "efforts": [],
            "effort_levels": [],
            "current_effort": "",
        }
        with _HEALTH_LOCK:
            _MODELS_CACHE["val"] = res
            _MODELS_CACHE["t"] = time.time()
        return 200, res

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
        ws_file = _dsh_home() / "storages" / "workspace.json"
        ws_obj = read_json_safe(ws_file, {})
        tables = ws_obj.get("tables") if isinstance(ws_obj, dict) else {}
        workspaces = tables.get("workspaces") if isinstance(tables, dict) else {}
        if isinstance(workspaces, dict):
            for w in workspaces.values():
                if isinstance(w, dict):
                    _add(str(w.get("path") or ""))
        cache_dir = _dsh_home() / "storages" / "session_projcache" / "sessions"
        if cache_dir.is_dir():
            for fp in cache_dir.glob("*.json"):
                rec = self._read_projcache(fp.stem)
                rows = rec.get("rows") if isinstance(rec.get("rows"), dict) else {}
                ident = rec.get("identity") if isinstance(rec.get("identity"), dict) else {}
                _add(str(((rows.get("workingDirectory") or {}).get("val")) or ident.get("cwd") or ""))
        for p in parse_extra_roots(_cfg("EXTRA_ALLOWED_ROOTS", "")):
            _add(str(p))
        _add(str(Path.home()))
        return 200, {"workspaces": dirs[:30], "default": _default_cwd()}

    def session_fingerprint(self, sid: str) -> Any:
        try:
            fp = _scan_session_files().get(sid)
            return (stat_sig(fp), stat_sig(META_FILE))
        except Exception:
            return None

    def sessions_fingerprint(self) -> Any:
        try:
            files = _scan_session_files()
            max_mtime = 0
            for p in files.values():
                sig = stat_sig(p)
                if sig is not None and sig[0] > max_mtime:
                    max_mtime = sig[0]
            return (len(files), max_mtime, stat_sig(_dsh_home() / "sessions"), stat_sig(META_FILE))
        except Exception:
            return None
