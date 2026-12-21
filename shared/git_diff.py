"""Git working tree changes and unified diff collector for workspace review."""

from __future__ import annotations

import os
import subprocess
from pathlib import Path
from typing import Any

from .paths import is_sensitive_path
from .proc import CREATE_NO_WINDOW

MAX_CHANGED_FILES = 100
MAX_DIFF_BYTES = 64 * 1024


def _run_git(cwd: Path, args: list[str], timeout: float = 4.0) -> tuple[int, str]:
    kw: dict[str, Any] = {
        "cwd": str(cwd),
        "capture_output": True,
        "text": True,
        "encoding": "utf-8",
        "errors": "replace",
        "timeout": timeout,
    }
    if os.name == "nt":
        kw["creationflags"] = CREATE_NO_WINDOW
    try:
        r = subprocess.run(["git", *args], **kw)
        return r.returncode, r.stdout or ""
    except Exception:
        return 1, ""


def _synthetic_untracked_diff(root: Path, rel_path: str) -> tuple[str, int, int, bool]:
    fp = (root / rel_path).resolve()
    try:
        fp.relative_to(root.resolve())
    except ValueError:
        return "", 0, 0, False
    if not fp.is_file():
        return "", 0, 0, False
    try:
        raw = fp.read_bytes()
    except OSError:
        return "", 0, 0, False
    if b"\x00" in raw[:4096]:
        return f"Binary file {rel_path} (untracked)", 0, 0, False
    truncated = len(raw) > MAX_DIFF_BYTES
    text = raw[:MAX_DIFF_BYTES].decode("utf-8", errors="replace")
    lines = text.splitlines()
    count = len(lines)
    header = [
        f"diff --git a/{rel_path} b/{rel_path}",
        "new file mode 100644",
        "--- /dev/null",
        f"+++ b/{rel_path}",
        f"@@ -0,0 +1,{count} @@",
    ]
    body = [f"+{line}" for line in lines]
    return "\n".join(header + body), count, 0, truncated


def _unquote_git_path(raw: str) -> str:
    s = raw.strip()
    if len(s) >= 2 and s[0] == '"' and s[-1] == '"':
        s = s[1:-1]
        try:
            s = bytes(s, "utf-8").decode("unicode_escape")
        except Exception:
            pass
    return s


def collect_git_changes(cwd: str) -> dict[str, Any]:
    """Inspect git status and unified diffs for the given workspace directory."""
    empty = {
        "is_git": False,
        "root": cwd or "",
        "branch": "",
        "files": [],
        "summary": {"files": 0, "additions": 0, "deletions": 0},
    }
    if not cwd or not os.path.isdir(cwd):
        return empty
    cwd_path = Path(cwd).resolve()

    rc, top_out = _run_git(cwd_path, ["rev-parse", "--show-toplevel"])
    if rc != 0 or not top_out.strip():
        return empty
    root = Path(top_out.strip()).resolve()

    rc_br, br_out = _run_git(root, ["rev-parse", "--abbrev-ref", "HEAD"])
    branch = br_out.strip() if rc_br == 0 else ""

    rc_head, _ = _run_git(root, ["rev-parse", "--verify", "HEAD"])
    has_head = rc_head == 0

    rc_st, st_out = _run_git(root, ["-c", "core.quotepath=false", "status", "--porcelain=v1", "-uall"])
    if rc_st != 0:
        return {
            "is_git": True,
            "root": str(root),
            "branch": branch,
            "files": [],
            "summary": {"files": 0, "additions": 0, "deletions": 0},
        }

    numstat_map: dict[str, tuple[int, int]] = {}
    diff_base_args = ["diff", "--numstat", "HEAD"] if has_head else ["diff", "--numstat"]
    rc_ns, ns_out = _run_git(root, ["-c", "core.quotepath=false", *diff_base_args])
    if rc_ns == 0:
        for line in ns_out.splitlines():
            parts = line.split("\t", 2)
            if len(parts) != 3:
                continue
            add_s, del_s, p_raw = parts
            adds = int(add_s) if add_s.isdigit() else 0
            dels = int(del_s) if del_s.isdigit() else 0
            p_clean = _unquote_git_path(p_raw)
            if " -> " in p_clean:
                p_clean = p_clean.split(" -> ", 1)[1].strip()
            numstat_map[p_clean.replace("\\", "/")] = (adds, dels)

    files: list[dict[str, Any]] = []
    total_add = 0
    total_del = 0

    for line in st_out.splitlines():
        if len(line) < 4:
            continue
        xy = line[:2]
        raw_path = line[3:]
        if " -> " in raw_path:
            raw_path = raw_path.split(" -> ", 1)[1]
        rel = _unquote_git_path(raw_path).replace("\\", "/")
        abs_fp = (root / rel).resolve()
        if is_sensitive_path(abs_fp):
            continue

        if xy == "??":
            status = "?"
        elif "D" in xy:
            status = "D"
        elif "A" in xy:
            status = "A"
        elif "R" in xy:
            status = "R"
        else:
            status = "M"

        if status == "?":
            diff_text, adds, dels, truncated = _synthetic_untracked_diff(root, rel)
        else:
            adds, dels = numstat_map.get(rel, (0, 0))
            diff_args = (
                ["-c", "core.quotepath=false", "diff", "HEAD", "--", rel]
                if has_head
                else ["-c", "core.quotepath=false", "diff", "--", rel]
            )
            _, diff_text = _run_git(root, diff_args, timeout=5.0)
            truncated = False
            raw_b = diff_text.encode("utf-8", errors="replace")
            if len(raw_b) > MAX_DIFF_BYTES:
                diff_text = raw_b[:MAX_DIFF_BYTES].decode("utf-8", errors="replace") + "\n... [diff truncated]"
                truncated = True
            if adds == 0 and dels == 0 and diff_text:
                for dl in diff_text.splitlines():
                    if dl.startswith("+") and not dl.startswith("+++"):
                        adds += 1
                    elif dl.startswith("-") and not dl.startswith("---"):
                        dels += 1

        total_add += adds
        total_del += dels
        files.append({
            "path": rel,
            "abs_path": str(abs_fp),
            "status": status,
            "additions": adds,
            "deletions": dels,
            "diff": diff_text,
            "truncated": truncated,
        })
        if len(files) >= MAX_CHANGED_FILES:
            break

    return {
        "is_git": True,
        "root": str(root),
        "branch": branch,
        "files": files,
        "summary": {
            "files": len(files),
            "additions": total_add,
            "deletions": total_del,
        },
    }
