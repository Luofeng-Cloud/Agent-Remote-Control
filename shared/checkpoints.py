"""Zero-pollution Shadow Git checkpoint manager for optional file-change rollback."""

from __future__ import annotations

import hashlib
import os
import secrets
import shutil
import stat
import subprocess
import threading
import time
from pathlib import Path
from typing import Any

from shared.proc import atomic_write_json, read_json_safe

ARC2_ROOT = Path(__file__).resolve().parent.parent
CHECKPOINTS_DIR = ARC2_ROOT / "data" / "checkpoints"
INDEX_FILE = CHECKPOINTS_DIR / "index.json"

EMPTY_TREE_SHA = "4b825dc642cb6eb9a060e54bf8d69288fbee4904"
MAX_SCAN_FILES = 5000
MAX_FILE_BYTES = 5 * 1024 * 1024
MAX_RECORDS_PER_SESSION = 60
MAX_SAFETY_BACKUPS = 30

SKIP_DIRS = {
    ".git",
    "node_modules",
    ".venv",
    "venv",
    "__pycache__",
    ".mypy_cache",
    ".pytest_cache",
    ".ruff_cache",
    ".next",
    ".nuxt",
    "dist",
    "build",
    "target",
    ".turbo",
    ".cache",
    "uploads",
    "coverage",
    "data",
}
SKIP_FILES = {".env", ".env.local"}
SKIP_EXTS = {
    ".mp4",
    ".mov",
    ".avi",
    ".mkv",
    ".webm",
    ".mp3",
    ".wav",
    ".flac",
    ".zip",
    ".7z",
    ".rar",
    ".tar",
    ".gz",
    ".exe",
    ".dll",
    ".pyd",
    ".so",
    ".dylib",
    ".iso",
    ".bin",
    ".pkl",
    ".pt",
    ".onnx",
    ".safetensors",
    ".gguf",
    ".pyc",
    ".pyo",
    ".log",
    ".pid",
    ".db-wal",
    ".db-shm",
}

_GIT_CREATIONFLAGS = 0x08000000 if os.name == "nt" else 0
_LOCK = threading.RLock()
_CWD_LOCKS: dict[str, threading.RLock] = {}


def _normalize_cwd_key(cwd: str | Path) -> str:
    p = Path(cwd)
    try:
        p = p.resolve()
    except OSError:
        pass
    return os.path.normcase(os.path.normpath(str(p)))


def _cwd_lock(cwd_norm: str | Path) -> threading.RLock:
    key = _normalize_cwd_key(cwd_norm)
    with _LOCK:
        lk = _CWD_LOCKS.get(key)
        if lk is None:
            lk = threading.RLock()
            _CWD_LOCKS[key] = lk
        return lk


_WIN_LINK_REPARSE_TAGS = tuple(
    t for t in (
        getattr(stat, "IO_REPARSE_TAG_MOUNT_POINT", None),
        getattr(stat, "IO_REPARSE_TAG_SYMLINK", None),
    )
    if t is not None
)


def _is_link_or_junction(p: Path) -> bool:
    """Return True for symlinks and Windows NTFS mount-point/junction reparse points.

    Uses `st_reparse_tag` instead of raw `FILE_ATTRIBUTE_REPARSE_POINT` (0x0400) so
    OneDrive Files On-Demand cloud placeholders are NOT misclassified as junctions.
    """
    try:
        if p.is_symlink():
            return True
        if os.name == "nt":
            is_junc = getattr(os.path, "isjunction", None)
            if callable(is_junc) and is_junc(p):
                return True
            st = os.lstat(p)
            tag = getattr(st, "st_reparse_tag", 0)
            if tag and tag in _WIN_LINK_REPARSE_TAGS:
                return True
    except OSError:
        return True
    return False


def _has_symlink_parent(cwd_p: Path, rel: str) -> bool:
    cur = cwd_p
    parts = [p for p in Path(rel).parts if p not in ("", ".")]
    for seg in parts[:-1]:
        cur = cur / seg
        if _is_link_or_junction(cur):
            return True
    return False


def _repo_dir_for(cwd: Path) -> Path:
    key = hashlib.sha1(os.path.normcase(str(cwd)).encode("utf-8")).hexdigest()[:16]
    return CHECKPOINTS_DIR / "repos" / f"{key}.git"


def _ensure_shadow_repo(cwd: Path) -> Path:
    with _cwd_lock(cwd):
        shadow = _repo_dir_for(cwd)
        if not (shadow / "HEAD").is_file():
            shadow.mkdir(parents=True, exist_ok=True)
            subprocess.run(
                ["git", "init", "--bare", "--quiet", str(shadow)],
                stdin=subprocess.DEVNULL,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                timeout=15.0,
                creationflags=_GIT_CREATIONFLAGS,
            )
            for key, val in (
                ("gc.auto", "0"),
                ("core.quotepath", "false"),
                ("core.autocrlf", "false"),
            ):
                subprocess.run(
                    ["git", f"--git-dir={shadow}", "config", key, val],
                    stdin=subprocess.DEVNULL,
                    stdout=subprocess.PIPE,
                    stderr=subprocess.PIPE,
                    timeout=10.0,
                    creationflags=_GIT_CREATIONFLAGS,
                )
        return shadow


def _scan_eligible_files(cwd: Path) -> tuple[list[str] | None, str]:
    rel_paths: list[str] = []
    scanned = 0
    cwd_str = str(cwd)
    for root, dirs, files in os.walk(cwd_str):
        root_p = Path(root)
        dirs[:] = sorted(
            d for d in dirs
            if d not in SKIP_DIRS and not _is_link_or_junction(root_p / d)
        )
        for fname in sorted(files):
            scanned += 1
            if scanned > MAX_SCAN_FILES:
                return None, "当前目录文件数过多（超过 5000），已跳过文件快照；请选择具体子项目目录"
            if fname in SKIP_FILES:
                continue
            ext = os.path.splitext(fname)[1].lower()
            if ext in SKIP_EXTS:
                continue
            full = root_p / fname
            try:
                if _is_link_or_junction(full) or not full.is_file():
                    continue
                if full.stat().st_size > MAX_FILE_BYTES:
                    continue
                rel = full.relative_to(cwd).as_posix()
            except (OSError, ValueError):
                continue
            rel_paths.append(rel)
    rel_paths.sort()
    return rel_paths, ""


def _run_git(
    args: list[str],
    *,
    cwd: Path | None = None,
    stdin_bytes: bytes | None = None,
    env: dict[str, str] | None = None,
    timeout: float = 30.0,
) -> tuple[int, bytes, bytes]:
    run_env = os.environ.copy()
    if env:
        run_env.update(env)
    proc = subprocess.run(
        ["git", *args],
        cwd=str(cwd) if cwd else None,
        input=stdin_bytes,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        env=run_env,
        timeout=timeout,
        creationflags=_GIT_CREATIONFLAGS,
    )
    return proc.returncode, proc.stdout, proc.stderr


def _capture_tree(cwd: Path) -> tuple[str | None, Path | None, str]:
    if not cwd.is_dir():
        return None, None, "工作目录不存在，未建立文件快照"
    try:
        resolved = cwd.resolve()
    except OSError:
        return None, None, "工作目录路径无效，未建立文件快照"
    if resolved == resolved.parent:
        return None, None, "当前目录为根目录，已跳过文件快照；请选择具体子项目目录"
    try:
        home_resolved = Path.home().resolve()
    except OSError:
        home_resolved = None
    if home_resolved is not None and os.path.normcase(str(resolved)) == os.path.normcase(str(home_resolved)):
        return None, None, "当前目录为用户主目录，已跳过文件快照；请选择具体子项目目录"

    rel_paths, reason = _scan_eligible_files(resolved)
    if rel_paths is None:
        return None, None, reason

    try:
        shadow = _ensure_shadow_repo(resolved)
    except Exception as exc:
        return None, None, f"初始化影子快照仓库失败：{exc}"

    if not rel_paths:
        return EMPTY_TREE_SHA, shadow, ""

    tmp_idx = shadow / f"idx_{os.getpid()}_{threading.get_ident()}_{secrets.token_hex(4)}"
    env = {"GIT_INDEX_FILE": str(tmp_idx)}
    try:
        nul_input = ("\0".join(rel_paths) + "\0").encode("utf-8")
        rc, _, err = _run_git(
            [
                f"--git-dir={shadow}",
                f"--work-tree={resolved}",
                "-c",
                "core.autocrlf=false",
                "-c",
                "core.quotepath=false",
                "add",
                "-f",
                "--pathspec-from-file=-",
                "--pathspec-file-nul",
            ],
            stdin_bytes=nul_input,
            env=env,
            timeout=30.0,
        )
        if rc != 0:
            return None, None, f"记录文件快照失败：{err.decode('utf-8', 'replace').strip()[:160]}"
        rc, out, err = _run_git(
            [f"--git-dir={shadow}", "write-tree"],
            env=env,
            timeout=15.0,
        )
        if rc != 0:
            return None, None, f"写入快照树失败：{err.decode('utf-8', 'replace').strip()[:160]}"
        tree_sha = out.decode("utf-8", "replace").strip().splitlines()[-1].strip() if out else ""
        if not tree_sha:
            return None, None, "写入快照树为空"
        return tree_sha, shadow, ""
    except Exception as exc:
        return None, None, f"记录文件快照异常：{exc}"
    finally:
        try:
            tmp_idx.unlink(missing_ok=True)
        except OSError:
            pass


def _diff_trees(shadow: Path, from_tree: str, to_tree: str) -> list[dict[str, Any]]:
    if from_tree == to_tree:
        return []
    rc, ns_out, _ = _run_git(
        [
            f"--git-dir={shadow}",
            "-c",
            "core.quotepath=false",
            "diff-tree",
            "-r",
            "--no-renames",
            "--no-commit-id",
            "--name-status",
            "-z",
            from_tree,
            to_tree,
        ]
    )
    if rc != 0 or not ns_out:
        return []
    tokens = ns_out.split(b"\0")
    statuses: list[tuple[str, str]] = []
    i = 0
    while i < len(tokens):
        st_raw = tokens[i]
        if not st_raw:
            i += 1
            continue
        st = st_raw.decode("utf-8", "replace").strip()
        if st.startswith(("R", "C")):
            if i + 2 >= len(tokens):
                break
            old_p = tokens[i + 1].decode("utf-8", "replace")
            new_p = tokens[i + 2].decode("utf-8", "replace")
            statuses.append((st[0], new_p))
            i += 3
        else:
            if i + 1 >= len(tokens):
                break
            p = tokens[i + 1].decode("utf-8", "replace")
            statuses.append((st[0], p))
            i += 2

    stats_map: dict[str, tuple[int | None, int | None]] = {}
    rc_n, num_out, _ = _run_git(
        [
            f"--git-dir={shadow}",
            "-c",
            "core.quotepath=false",
            "diff-tree",
            "-r",
            "--no-renames",
            "--no-commit-id",
            "--numstat",
            "-z",
            from_tree,
            to_tree,
        ]
    )
    if rc_n == 0 and num_out:
        for rec in num_out.split(b"\0"):
            if not rec:
                continue
            parts = rec.split(b"\t", 2)
            if len(parts) < 3:
                continue
            add_s, del_s, path_b = parts[0].decode("utf-8", "replace"), parts[1].decode("utf-8", "replace"), parts[2]
            path_s = path_b.decode("utf-8", "replace")
            if add_s == "-" or del_s == "-":
                stats_map[path_s] = (None, None)
            else:
                try:
                    stats_map[path_s] = (int(add_s), int(del_s))
                except ValueError:
                    stats_map[path_s] = (None, None)

    items: list[dict[str, Any]] = []
    for st_code, path in statuses:
        if st_code == "D":
            action = "delete"
        elif st_code == "A":
            action = "restore"
        else:
            action = "modify"
        adds, dels = stats_map.get(path, (None, None))
        items.append({
            "path": path,
            "action": action,
            "additions": adds,
            "deletions": dels,
            "binary": adds is None or dels is None,
        })
    return items


class CheckpointManager:
    """Thread-safe manager storing turn checkpoints in isolated shadow git repos."""

    def __init__(self) -> None:
        self._lock = threading.RLock()
        self._observed_job_sids: dict[str, str] = {}
        self._staged_keys: set[str] | None = None

    def _load_index(self) -> dict[str, Any]:
        data = read_json_safe(INDEX_FILE, {})
        if not isinstance(data, dict):
            data = {}
        if not isinstance(data.get("sessions"), dict):
            data["sessions"] = {}
        if not isinstance(data.get("staged_jobs"), dict):
            data["staged_jobs"] = {}
        if not isinstance(data.get("safety_backups"), list):
            data["safety_backups"] = []
        return data

    def _save_index(self, data: dict[str, Any]) -> None:
        try:
            CHECKPOINTS_DIR.mkdir(parents=True, exist_ok=True)
            atomic_write_json(INDEX_FILE, data)
        except OSError:
            pass

    @staticmethod
    def _session_key(agent: str, sid: str) -> str:
        return f"{agent}:{sid}"

    def capture_snapshot(self, cwd: str) -> dict[str, Any]:
        cwd_str = (cwd or "").strip()
        if not cwd_str:
            return {
                "cwd": "",
                "tree_sha": None,
                "repo": None,
                "reason": "未指定工作目录，已跳过文件快照",
                "captured_at": time.time(),
            }
        target = Path(cwd_str).expanduser()
        with _cwd_lock(target):
            tree_sha, shadow, reason = _capture_tree(target)
        try:
            resolved_cwd = str(target.resolve()) if target.is_dir() else cwd_str
        except OSError:
            resolved_cwd = cwd_str
        return {
            "cwd": resolved_cwd,
            "tree_sha": tree_sha,
            "repo": str(shadow) if shadow is not None else None,
            "reason": reason,
            "captured_at": time.time(),
        }

    def stage_job(self, agent: str, job_id: str, snap: dict[str, Any], prompt_preview: str = "") -> None:
        if not job_id or not isinstance(snap, dict):
            return
        jkey = f"{agent}:{job_id}"
        with self._lock:
            observed_sid = self._observed_job_sids.pop(jkey, None)
        if observed_sid:
            self.bind_turn(agent, observed_sid, 0, snap, prompt_preview)
            return
        with self._lock:
            data = self._load_index()
            data["staged_jobs"][jkey] = {
                "agent": agent,
                "job_id": job_id,
                "snap": dict(snap),
                "prompt": prompt_preview[:60],
                "staged_at": time.time(),
            }
            if len(data["staged_jobs"]) > 100:
                keys = sorted(
                    data["staged_jobs"],
                    key=lambda k: float(data["staged_jobs"][k].get("staged_at") or 0),
                    reverse=True,
                )
                for old_k in keys[100:]:
                    data["staged_jobs"].pop(old_k, None)
            self._staged_keys = set(data["staged_jobs"].keys())
            self._save_index(data)

    def bind_job_session(self, agent: str, job_id: str, sid: str) -> None:
        if not job_id or not sid or sid.startswith("pending_"):
            return
        jkey = f"{agent}:{job_id}"
        with self._lock:
            if self._staged_keys is None:
                data_init = self._load_index()
                self._staged_keys = set(data_init["staged_jobs"].keys())
            if jkey not in self._staged_keys:
                self._observed_job_sids[jkey] = sid
                while len(self._observed_job_sids) > 128:
                    self._observed_job_sids.pop(next(iter(self._observed_job_sids)))
                return
            data = self._load_index()
            staged = data["staged_jobs"].pop(jkey, None)
            self._staged_keys = set(data["staged_jobs"].keys())
            if not staged:
                return
            self._save_index(data)
        snap = staged.get("snap")
        if isinstance(snap, dict):
            self.bind_turn(agent, sid, 0, snap, str(staged.get("prompt") or ""))

    def bind_turn(
        self,
        agent: str,
        sid: str,
        turn_index: int,
        snap: dict[str, Any],
        prompt_preview: str = "",
    ) -> None:
        if not agent or not sid or turn_index < 0 or not isinstance(snap, dict):
            return
        rec = {
            "turn_index": int(turn_index),
            "cwd": str(snap.get("cwd") or ""),
            "tree_sha": snap.get("tree_sha"),
            "repo": snap.get("repo"),
            "reason": str(snap.get("reason") or ""),
            "captured_at": float(snap.get("captured_at") or time.time()),
            "prompt": prompt_preview[:60],
        }
        key = self._session_key(agent, sid)
        with self._lock:
            data = self._load_index()
            sess_map = data["sessions"]
            records: list[dict[str, Any]] = list(sess_map.get(key) or [])
            records = [r for r in records if int(r.get("turn_index", -1)) != rec["turn_index"]]
            records.append(rec)
            records.sort(key=lambda r: int(r.get("turn_index", 0)))
            if len(records) > MAX_RECORDS_PER_SESSION:
                records = records[-MAX_RECORDS_PER_SESSION:]
            sess_map[key] = records
            self._save_index(data)

    def prune_from_turn(self, agent: str, sid: str, turn_index: int) -> None:
        key = self._session_key(agent, sid)
        with self._lock:
            data = self._load_index()
            sess_map = data["sessions"]
            records = sess_map.get(key)
            if not records:
                return
            kept = [r for r in records if int(r.get("turn_index", -1)) < turn_index]
            if kept:
                sess_map[key] = kept
            else:
                sess_map.pop(key, None)
            self._save_index(data)

    def _find_record(self, agent: str, sid: str, turn_index: int) -> dict[str, Any] | None:
        key = self._session_key(agent, sid)
        with self._lock:
            data = self._load_index()
            records = data["sessions"].get(key) or []
        for r in reversed(records):
            if int(r.get("turn_index", -1)) == int(turn_index):
                return dict(r)
        return None

    def _preview_internal(self, agent: str, sid: str, turn_index: int) -> tuple[dict[str, Any], dict[str, Any] | None]:
        rec = self._find_record(agent, sid, turn_index)
        if not rec:
            return {
                "has_checkpoint": False,
                "cwd": "",
                "files": [],
                "reason": "该条发送时未记录文件快照（仅支持撤回对话历史）",
            }, None
        pre_tree = rec.get("tree_sha")
        repo_str = rec.get("repo")
        cwd_str = rec.get("cwd") or ""
        if not pre_tree or not repo_str:
            return {
                "has_checkpoint": False,
                "cwd": cwd_str,
                "files": [],
                "reason": rec.get("reason") or "该条未建立文件快照，仅支持撤回对话历史",
            }, rec
        shadow = Path(str(repo_str))
        cwd_p = Path(cwd_str)
        if not shadow.is_dir() or not cwd_p.is_dir():
            return {
                "has_checkpoint": False,
                "cwd": cwd_str,
                "files": [],
                "reason": "原工作目录或快照仓库已不存在，仅支持撤回对话历史",
            }, rec

        cur_tree, _, cur_reason = _capture_tree(cwd_p)
        if not cur_tree:
            return {
                "has_checkpoint": False,
                "cwd": cwd_str,
                "files": [],
                "reason": cur_reason or "当前工作区无法建立快照",
            }, rec
        if cur_tree == pre_tree:
            return {
                "has_checkpoint": True,
                "cwd": cwd_str,
                "files": [],
                "reason": "自该条发送以来工作区文件无改动",
            }, rec
        files = _diff_trees(shadow, cur_tree, str(pre_tree))
        return {
            "has_checkpoint": True,
            "cwd": cwd_str,
            "files": files,
            "reason": "" if files else "自该条发送以来工作区文件无改动",
        }, {**rec, "_current_tree": cur_tree}

    def list_checkpoints(self, agent: str, sid: str) -> list[dict[str, Any]]:
        """List saved turn checkpoints for a session, newest first, without leaking internal repo paths."""
        key = self._session_key(agent, sid)
        with self._lock:
            data = self._load_index()
            records = list(data["sessions"].get(key) or [])
        items = [
            {
                "turn_index": int(r.get("turn_index", 0)),
                "cwd": str(r.get("cwd") or ""),
                "has_tree": bool(r.get("tree_sha") and r.get("repo")),
                "captured_at": float(r.get("captured_at") or 0.0),
                "prompt": str(r.get("prompt") or ""),
                "reason": str(r.get("reason") or ""),
            }
            for r in records
            if isinstance(r, dict)
        ]
        items.sort(key=lambda item: item["turn_index"], reverse=True)
        return items

    def preview_restore(self, agent: str, sid: str, turn_index: int) -> dict[str, Any]:
        cwd_str = ""
        rec = self._find_record(agent, sid, turn_index)
        if rec:
            cwd_str = str(rec.get("cwd") or "")
        if not cwd_str:
            preview, _ = self._preview_internal(agent, sid, turn_index)
            return preview
        with _cwd_lock(cwd_str):
            preview, _ = self._preview_internal(agent, sid, turn_index)
            return preview

    def restore_checkpoint(
        self,
        agent: str,
        sid: str,
        turn_index: int,
        *,
        prune_after: bool = True,
    ) -> dict[str, Any]:
        rec = self._find_record(agent, sid, turn_index)
        if not rec:
            return {"ok": False, "restored": 0, "deleted": 0, "error": "未找到该轮文件快照"}
        cwd_str = str(rec.get("cwd") or "")
        if not cwd_str:
            return {"ok": False, "restored": 0, "deleted": 0, "error": "未找到工作目录信息"}

        with _cwd_lock(cwd_str):
            preview, ctx = self._preview_internal(agent, sid, turn_index)
            if ctx is None or not preview.get("has_checkpoint"):
                return {
                    "ok": False,
                    "restored": 0,
                    "deleted": 0,
                    "error": preview.get("reason") or "无可用文件快照",
                }
            files: list[dict[str, Any]] = list(preview.get("files") or [])
            if not files:
                if prune_after:
                    self.prune_from_turn(agent, sid, turn_index)
                return {"ok": True, "restored": 0, "deleted": 0, "safety_tree": ctx.get("_current_tree")}

            shadow = Path(str(rec["repo"]))
            pre_tree = str(rec["tree_sha"])
            cur_tree = str(ctx["_current_tree"])
            cwd_p = Path(cwd_str)

            # Save safety snapshot pointer
            with self._lock:
                data = self._load_index()
                sb = list(data.get("safety_backups") or [])
                sb.append({
                    "agent": agent,
                    "session_id": sid,
                    "turn_index": int(turn_index),
                    "cwd": cwd_str,
                    "tree_sha": cur_tree,
                    "repo": str(shadow),
                    "time": time.time(),
                })
                data["safety_backups"] = sb[-MAX_SAFETY_BACKUPS:]
                self._save_index(data)

            to_checkout = [f["path"] for f in files if f.get("action") in ("modify", "restore")]
            to_delete = [f["path"] for f in files if f.get("action") == "delete"]

            cwd_resolved = cwd_p.resolve()
            for rel in to_checkout:
                if _has_symlink_parent(cwd_p, rel):
                    return {
                        "ok": False,
                        "restored": 0,
                        "deleted": 0,
                        "error": f"路径包含符号链接或目录联接，已拒绝还原：{rel}",
                    }
                raw_target = cwd_p / rel
                if raw_target.exists() and _is_link_or_junction(raw_target):
                    return {
                        "ok": False,
                        "restored": 0,
                        "deleted": 0,
                        "error": f"目标路径为符号链接或目录联接，已拒绝还原：{rel}",
                    }
                try:
                    raw_target.parent.resolve().relative_to(cwd_resolved)
                except (OSError, ValueError):
                    return {
                        "ok": False,
                        "restored": 0,
                        "deleted": 0,
                        "error": f"目标路径越界，已拒绝还原：{rel}",
                    }

            if to_checkout:
                tmp_idx = shadow / f"idx_{os.getpid()}_{threading.get_ident()}_{secrets.token_hex(4)}"
                env = {"GIT_INDEX_FILE": str(tmp_idx)}
                try:
                    rc, _, err = _run_git(
                        [f"--git-dir={shadow}", "read-tree", pre_tree],
                        env=env,
                        timeout=15.0,
                    )
                    if rc != 0:
                        return {
                            "ok": False,
                            "restored": 0,
                            "deleted": 0,
                            "error": f"读取快照索引失败：{err.decode('utf-8', 'replace').strip()[:160]}",
                        }
                    nul_in = ("\0".join(to_checkout) + "\0").encode("utf-8")
                    rc, _, err = _run_git(
                        [
                            f"--git-dir={shadow}",
                            f"--work-tree={cwd_p}",
                            "-c",
                            "core.autocrlf=false",
                            "-c",
                            "core.quotepath=false",
                            "checkout-index",
                            "-f",
                            "--stdin",
                            "-z",
                        ],
                        env=env,
                        stdin_bytes=nul_in,
                        timeout=30.0,
                    )
                    if rc != 0:
                        return {
                            "ok": False,
                            "restored": 0,
                            "deleted": 0,
                            "error": f"还原快照文件失败：{err.decode('utf-8', 'replace').strip()[:160]}",
                        }
                finally:
                    try:
                        tmp_idx.unlink(missing_ok=True)
                    except OSError:
                        pass

            deleted_count = 0
            for rel in to_delete:
                if _has_symlink_parent(cwd_p, rel):
                    continue
                raw_target = cwd_p / rel
                try:
                    raw_parent_res = raw_target.parent.resolve()
                    raw_parent_res.relative_to(cwd_resolved)
                except (OSError, ValueError):
                    continue
                try:
                    if raw_target.is_symlink():
                        raw_target.unlink(missing_ok=True)
                        deleted_count += 1
                    else:
                        resolved_target = raw_target.resolve()
                        resolved_target.relative_to(cwd_resolved)
                        if resolved_target.is_file():
                            resolved_target.unlink(missing_ok=True)
                            deleted_count += 1
                    parent = raw_parent_res
                    while parent != cwd_resolved:
                        try:
                            parent.rmdir()
                        except OSError:
                            break
                        parent = parent.parent
                except (OSError, ValueError):
                    pass

            if prune_after:
                self.prune_from_turn(agent, sid, turn_index)
            return {
                "ok": True,
                "restored": len(to_checkout),
                "deleted": deleted_count,
                "safety_tree": cur_tree,
            }


CHECKPOINT_MANAGER = CheckpointManager()
