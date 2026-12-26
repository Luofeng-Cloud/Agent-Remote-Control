"""Unified path normalization, file extraction, and security checks for ARC 2.1."""

from __future__ import annotations

import os
import re
import urllib.parse
from pathlib import Path
from typing import Any

from .proc import parse_env_file, parse_extra_roots

APP_DIR = Path(__file__).resolve().parent.parent
LOCAL_ENV = APP_DIR / ".env"

MEDIA_EXT = {
    ".png", ".jpg", ".jpeg", ".gif", ".webp", ".bmp", ".svg", ".ico", ".avif", ".heic", ".heif",
    ".mp3", ".wav", ".ogg", ".flac", ".aac", ".m4a", ".opus",
    ".mp4", ".webm", ".mov", ".m4v", ".avi", ".mkv",
    ".pdf", ".txt", ".md", ".markdown", ".csv", ".tsv", ".json", ".jsonl",
    ".yaml", ".yml", ".toml", ".xml", ".ini", ".cfg", ".conf", ".log",
    ".html", ".htm", ".css", ".scss", ".less",
    ".py", ".pyw", ".js", ".jsx", ".mjs", ".cjs", ".ts", ".tsx",
    ".java", ".c", ".cpp", ".cc", ".h", ".hpp", ".cs", ".go", ".rs",
    ".rb", ".php", ".sh", ".bash", ".zsh", ".ps1", ".bat", ".cmd", ".sql", ".r",
    ".kt", ".kts", ".swift", ".dart", ".lua",
    ".vue", ".svelte", ".ipynb", ".tex", ".diff", ".patch",
    ".doc", ".docx", ".xls", ".xlsx", ".xlsm", ".ppt", ".pptx", ".rtf", ".odt", ".ods", ".odp",
    ".zip", ".tar", ".gz", ".tgz", ".7z", ".rar",
}

TEXT_FILENAMES = {
    "license", "licence", "readme", "makefile", "dockerfile", "containerfile",
    "procfile", "gemfile", "rakefile", "changelog", "authors", "notice",
    ".gitignore", ".gitattributes", ".dockerignore", ".editorconfig", ".npmrc",
    ".prettierrc", ".eslintrc",
}


def is_allowed_media_file(fp: Path) -> bool:
    """Return True if file extension or known extensionless text filename is allowed."""
    return fp.suffix.lower() in MEDIA_EXT or fp.name.lower() in TEXT_FILENAMES

TEXT_MIME_EXT = {
    ".txt": "text/plain; charset=utf-8",
    ".md": "text/markdown; charset=utf-8",
    ".markdown": "text/markdown; charset=utf-8",
    ".csv": "text/csv; charset=utf-8",
    ".tsv": "text/tab-separated-values; charset=utf-8",
    ".json": "application/json; charset=utf-8",
    ".jsonl": "application/x-ndjson; charset=utf-8",
    ".ipynb": "application/json; charset=utf-8",
    ".yaml": "text/yaml; charset=utf-8",
    ".yml": "text/yaml; charset=utf-8",
    ".toml": "text/plain; charset=utf-8",
    ".xml": "application/xml; charset=utf-8",
    ".html": "text/html; charset=utf-8",
    ".htm": "text/html; charset=utf-8",
    ".css": "text/css; charset=utf-8",
    ".js": "text/javascript; charset=utf-8",
    ".mjs": "text/javascript; charset=utf-8",
    ".jsx": "text/javascript; charset=utf-8",
    ".ts": "text/plain; charset=utf-8",
    ".tsx": "text/plain; charset=utf-8",
    ".py": "text/plain; charset=utf-8",
    ".pyw": "text/plain; charset=utf-8",
    ".log": "text/plain; charset=utf-8",
    ".sh": "text/plain; charset=utf-8",
    ".zsh": "text/plain; charset=utf-8",
    ".ps1": "text/plain; charset=utf-8",
    ".bat": "text/plain; charset=utf-8",
    ".cmd": "text/plain; charset=utf-8",
    ".sql": "text/plain; charset=utf-8",
    ".ini": "text/plain; charset=utf-8",
    ".cfg": "text/plain; charset=utf-8",
    ".conf": "text/plain; charset=utf-8",
    ".diff": "text/plain; charset=utf-8",
    ".patch": "text/plain; charset=utf-8",
    ".kt": "text/plain; charset=utf-8",
    ".kts": "text/plain; charset=utf-8",
    ".swift": "text/plain; charset=utf-8",
    ".dart": "text/plain; charset=utf-8",
    ".lua": "text/plain; charset=utf-8",
    ".rtf": "text/plain; charset=utf-8",
}

OFFICE_MIMES = {
    ".docx": "application/vnd.openxmlformats-officedocument.wordprocessingml.document",
    ".doc": "application/msword",
    ".pptx": "application/vnd.openxmlformats-officedocument.presentationml.presentation",
    ".ppt": "application/vnd.ms-powerpoint",
    ".xlsx": "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
    ".xls": "application/vnd.ms-excel",
    ".xlsm": "application/vnd.ms-excel.sheet.macroEnabled.12",
    ".pdf": "application/pdf",
    ".svg": "image/svg+xml",
    ".zip": "application/zip",
}

SENSITIVE_NAMES = {
    "config.yaml", "config.yml", ".env", "auth.json", "state.db", "mimocode.db",
    "credentials", ".credentials.json", "id_rsa", "id_ed25519", "id_ecdsa",
    "known_hosts", "authorized_keys", "opencode.db",
    "conversation_summaries.db", "runtime-state.sqlite", "workbuddy.db", "state_5.sqlite",
}

SENSITIVE_DIRS = {".ssh", ".aws", ".gnupg", ".kube"}

_LOCAL_PATH_RE = re.compile(
    r"(?:"
    r"(?:file:///)?[A-Za-z]:[/\\][^\n\r\"'<>|*?`)\]}（），。；：！？【】《》「」]+"
    r"|/(?:[cdefghCDEFGH])/[^\n\r\"'<>|*?`)\]}（），。；：！？【】《》「」]+"
    r"|/(?:Users|home|tmp|var|opt|mnt)/[^\n\r\"'<>|*?`)\]}（），。；：！？【】《》「」]+"
    r")"
)
_MEDIA_LINE_RE = re.compile(r"(?im)^\s*MEDIA:\s*(.+?)\s*$")


def normalize_local_path(raw: str) -> str:
    """Normalize local filesystem paths including file://, #L anchors, and MSYS /c/... on Windows."""
    s = str(raw or "").strip()
    if not s:
        return ""
    if s.startswith("<") and s.endswith(">"):
        s = s[1:-1].strip()
    s = s.strip("`'\"")
    is_file_uri = False
    if s.lower().startswith("file:///"):
        s = s[8:]
        is_file_uri = True
    elif s.lower().startswith("file://"):
        s = s[7:]
        is_file_uri = True
    if is_file_uri:
        if "#" in s:
            s = s.split("#", 1)[0]
        if "?" in s:
            s = s.split("?", 1)[0]
        s = urllib.parse.unquote(s)
        if os.name == "nt" and re.match(r"^/[A-Za-z]:", s):
            s = s[1:]
    else:
        s = re.sub(r"#L\d+(?:-L?\d+)?$", "", s, flags=re.IGNORECASE)
    if os.name == "nt":
        m = re.match(r"^/([a-zA-Z])/(.*)$", s)
        if m:
            s = f"{m.group(1).upper()}:/{m.group(2)}"
    return s


def is_system_blocked_path(fp: Path) -> bool:
    """Block sensitive OS directories (Windows, Program Files, AppData secrets)."""
    s = os.path.normcase(str(fp))
    if os.name == "nt":
        sys_root = os.path.normcase(os.environ.get("SystemRoot") or r"C:\Windows")
        prog_files = os.path.normcase(os.environ.get("ProgramFiles") or r"C:\Program Files")
        prog_x86 = os.path.normcase(os.environ.get("ProgramFiles(x86)") or r"C:\Program Files (x86)")
        prog_data = os.path.normcase(os.environ.get("ProgramData") or r"C:\ProgramData")
        for blk in (sys_root, prog_files, prog_x86, prog_data):
            if blk and (s == blk or s.startswith(blk + os.sep)):
                return True
    else:
        for blk in ("/etc", "/proc", "/sys", "/dev", "/boot"):
            if s == blk or s.startswith(blk + "/"):
                return True
    return False


def is_sensitive_path(fp: Path) -> bool:
    """Check whether a file path is sensitive or blocked."""
    name = fp.name.lower()
    if name in SENSITIVE_NAMES or name.startswith(".env"):
        return True
    if any(p.lower() in SENSITIVE_DIRS for p in fp.parts):
        return True
    if is_system_blocked_path(fp):
        return True
    return False


def user_common_dirs() -> list[Path]:
    """Return standard user directories plus configured DEFAULT_CWD / EXTRA_ALLOWED_ROOTS."""
    home = Path.home()
    candidates: list[Path] = []
    for sub in ("Desktop", "Documents", "Downloads", "Pictures", "Videos", "Music"):
        candidates.append(home / sub)
        candidates.append(home / "OneDrive" / sub)
    env = parse_env_file(LOCAL_ENV)
    def_cwd = (env.get("DEFAULT_CWD") or os.environ.get("DEFAULT_CWD") or "").strip()
    if def_cwd:
        candidates.append(Path(def_cwd))
    extra_raw = env.get("EXTRA_ALLOWED_ROOTS") or os.environ.get("EXTRA_ALLOWED_ROOTS") or ""
    candidates.extend(parse_extra_roots(extra_raw))
    out: list[Path] = []
    seen: set[str] = set()
    for d in candidates:
        try:
            rd = d.expanduser().resolve()
            if rd.is_dir():
                k = os.path.normcase(str(rd))
                if k not in seen:
                    seen.add(k)
                    out.append(rd)
        except OSError:
            continue
    return out


def trim_path_candidate(raw: str) -> str:
    s = normalize_local_path(raw)
    if not s:
        return ""
    s = re.sub(r"[),.;:!?，。；：！？】）]+$", "", s).strip()
    if len(s) >= 4 and re.match(r"^(?:[A-Za-z]:[/\\]|/)", s):
        return s
    return ""


def _resolve_if_allowed_file(raw: str) -> Path | None:
    cand = trim_path_candidate(raw)
    if not cand:
        return None
    try:
        fp = Path(cand).resolve()
        if not fp.is_file() or is_sensitive_path(fp):
            return None
        if not is_allowed_media_file(fp):
            return None
        return fp
    except OSError:
        return None


def extract_paths_from_text(text: str) -> list[str]:
    """Extract real existing file paths mentioned in text or MEDIA: lines."""
    if not text:
        return []
    found: list[str] = []
    seen: set[str] = set()

    def _add(raw: str) -> None:
        fp = _resolve_if_allowed_file(raw)
        if fp is not None:
            k = os.path.normcase(str(fp))
            if k not in seen:
                seen.add(k)
                found.append(str(fp))

    for m in _MEDIA_LINE_RE.finditer(text):
        _add(m.group(1))
    for m in _LOCAL_PATH_RE.finditer(text):
        _add(m.group(0))
    return found


def extract_files_from_value(obj: Any) -> list[str]:
    """Recursively collect valid existing local file paths from tool arguments/results."""
    found: list[str] = []
    seen: set[str] = set()

    def _walk(v: Any, depth: int = 0) -> None:
        if depth > 6 or v is None:
            return
        if isinstance(v, str):
            fp = _resolve_if_allowed_file(v)
            if fp is not None:
                k = os.path.normcase(str(fp))
                if k not in seen:
                    seen.add(k)
                    found.append(str(fp))
            elif len(v) > 4:
                for p in extract_paths_from_text(v):
                    k = os.path.normcase(p)
                    if k not in seen:
                        seen.add(k)
                        found.append(p)
        elif isinstance(v, dict):
            for k in ("files", "file_path", "filePath", "path", "target_file", "TargetFile", "output", "url"):
                if k in v:
                    _walk(v[k], depth + 1)
            for k, val in v.items():
                if k not in ("files", "file_path", "filePath", "path", "target_file", "TargetFile", "output", "url"):
                    _walk(val, depth + 1)
        elif isinstance(v, (list, tuple)):
            for item in v:
                _walk(item, depth + 1)

    _walk(obj)
    return found


def build_file_entry(fp_str: str) -> dict[str, Any] | None:
    """Build normalized file card descriptor expected by web frontend."""
    try:
        fp = Path(normalize_local_path(fp_str)).resolve()
        if not fp.is_file() or is_sensitive_path(fp):
            return None
        st = fp.stat()
        ext = fp.suffix.lower()
        return {
            "name": fp.name,
            "path": str(fp),
            "ext": ext,
            "size": st.st_size,
            "is_image": ext in {".png", ".jpg", ".jpeg", ".gif", ".webp", ".bmp", ".svg", ".ico"},
        }
    except OSError:
        return None
