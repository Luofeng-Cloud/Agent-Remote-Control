"""Unified file serving (with Range/206), upload handling, and workspace tree browsing."""

from __future__ import annotations

import base64
import mimetypes
import os
import re
import secrets
import threading
import time
import urllib.parse
from pathlib import Path
from typing import Any

from .paths import (
    MEDIA_EXT,
    OFFICE_MIMES,
    TEXT_FILENAMES,
    TEXT_MIME_EXT,
    is_allowed_media_file,
    is_sensitive_path,
    normalize_local_path,
    user_common_dirs,
)

MAX_UPLOAD_BYTES = 25 * 1024 * 1024
UPLOADS_TTL = 7 * 24 * 3600

_SAFE_INLINE_EXT = {
    # Raster images only (explicitly excluding .svg / .svgz)
    ".png", ".jpg", ".jpeg", ".gif", ".webp", ".bmp", ".ico", ".avif",
    # Audio
    ".mp3", ".wav", ".ogg", ".flac", ".aac", ".m4a", ".opus",
    # Video
    ".mp4", ".webm", ".mov", ".m4v", ".avi", ".mkv",
    # PDF
    ".pdf",
}
_ACTIVE_INLINE_MIMES = {
    "text/html",
    "image/svg+xml",
    "application/xhtml+xml",
    "application/xml",
    "text/xml",
    "application/xslt+xml",
}
_BLOCKED_UPLOAD_EXT = {".exe", ".bat", ".cmd", ".ps1", ".vbs", ".msi", ".dll"}
_SAFE_EXT_RE = re.compile(r"^\.[a-z0-9]{1,12}$")

_ALLOWED_FILES_LOCK = threading.Lock()
_MAX_ALLOWED_FILES = 5000
_SESSION_ALLOWED_FILES: dict[str, None] = {}


def register_allowed_files(paths: list[str]) -> None:
    if not paths:
        return
    with _ALLOWED_FILES_LOCK:
        for p in paths:
            norm = normalize_local_path(p)
            if not norm:
                continue
            try:
                rp = str(Path(norm).resolve())
                _SESSION_ALLOWED_FILES[os.path.normcase(rp)] = None
            except OSError:
                continue
        while len(_SESSION_ALLOWED_FILES) > _MAX_ALLOWED_FILES:
            _SESSION_ALLOWED_FILES.pop(next(iter(_SESSION_ALLOWED_FILES)))


def prune_old_uploads(uploads_dir: Path) -> None:
    if not uploads_dir.is_dir():
        return
    cutoff = time.time() - UPLOADS_TTL
    for f in uploads_dir.iterdir():
        try:
            if f.is_file() and f.stat().st_mtime < cutoff:
                f.unlink(missing_ok=True)
        except OSError:
            pass


def _is_path_allowed(fp: Path, extra_roots: list[Path], uploads_dir: Path) -> bool:
    u_root = uploads_dir.resolve()
    if fp != u_root:
        try:
            fp.relative_to(u_root)
            return True
        except ValueError:
            pass

    key = os.path.normcase(str(fp))
    with _ALLOWED_FILES_LOCK:
        if key in _SESSION_ALLOWED_FILES:
            return True

    roots = list(extra_roots) + user_common_dirs()
    for root in roots:
        try:
            rp = root.resolve()
            fp.relative_to(rp)
            return True
        except (OSError, ValueError):
            continue
    return False


def _guess_mime(fp: Path) -> str:
    ext = fp.suffix.lower()
    if ext in OFFICE_MIMES:
        return OFFICE_MIMES[ext]
    if ext in TEXT_MIME_EXT:
        return TEXT_MIME_EXT[ext]
    if fp.name.lower() in TEXT_FILENAMES:
        return "text/plain; charset=utf-8"
    guessed, _ = mimetypes.guess_type(str(fp))
    return guessed or "application/octet-stream"


def _parse_range_header(range_hdr: str, file_size: int) -> tuple[int, int] | None | str:
    """Parse HTTP Range header. Returns None if absent, (start, end), or 'invalid'."""
    if not range_hdr or not range_hdr.startswith("bytes="):
        return None
    spec = range_hdr[6:].split(",", 1)[0].strip()
    if "-" not in spec:
        return "invalid"
    start_s, end_s = spec.split("-", 1)
    try:
        if not start_s:
            length = int(end_s)
            if length <= 0:
                return "invalid"
            start = max(0, file_size - length)
            end = file_size - 1
        else:
            start = int(start_s)
            end = int(end_s) if end_s else file_size - 1
    except ValueError:
        return "invalid"
    if file_size == 0 or start < 0 or start >= file_size or end < start:
        return "invalid"
    end = min(end, file_size - 1)
    return (start, end)


def serve_file(
    handler: Any,
    raw_path: str,
    *,
    extra_roots: list[Path],
    uploads_dir: Path,
    download: str = "",
) -> None:
    """Serve a file securely with full HTTP Range (206) support."""
    norm = normalize_local_path(raw_path)
    if not norm:
        return handler._json(400, {"error": "缺少文件路径"})
    try:
        fp = Path(norm).resolve()
        if is_sensitive_path(fp):
            return handler._json(403, {"error": "敏感文件禁止读取"})
        if not fp.is_file():
            return handler._json(404, {"error": "文件不存在"})
        if not _is_path_allowed(fp, extra_roots, uploads_dir):
            return handler._json(403, {"error": "路径不在允许的工作区或用户目录范围内"})
        in_uploads = False
        try:
            fp.relative_to(uploads_dir.resolve())
            in_uploads = True
        except ValueError:
            pass
        if not in_uploads and not is_allowed_media_file(fp):
            return handler._json(403, {"error": "该文件类型不允许预览"})
        file_size = fp.stat().st_size
    except Exception as exc:
        return handler._json(404, {"error": f"读取失败：{exc}"})

    mime = _guess_mime(fp)
    range_res = _parse_range_header(handler.headers.get("Range", ""), file_size)
    if range_res == "invalid":
        handler.send_response(416)
        handler.send_header("Content-Range", f"bytes */{file_size}")
        handler.end_headers()
        return

    ext = fp.suffix.lower()
    mime_base = mime.split(";", 1)[0].strip().lower()
    is_safe_inline = (ext in _SAFE_INLINE_EXT) and (mime_base not in _ACTIVE_INLINE_MIMES)
    disp_type = "inline" if (download != "1" and is_safe_inline) else "attachment"
    encoded_name = urllib.parse.quote(fp.name)
    disp = f"{disp_type}; filename*=UTF-8''{encoded_name}"

    if isinstance(range_res, tuple):
        start, end = range_res
        length = end - start + 1
        handler.send_response(206)
        handler.send_header("Content-Range", f"bytes {start}-{end}/{file_size}")
        handler.send_header("Content-Length", str(length))
    else:
        start, length = 0, file_size
        handler.send_response(200)
        handler.send_header("Content-Length", str(file_size))

    handler.send_header("Accept-Ranges", "bytes")
    handler.send_header("Content-Type", mime)
    handler.send_header("Content-Disposition", disp)
    handler.send_header("X-Content-Type-Options", "nosniff")
    if not is_safe_inline:
        handler.send_header("Content-Security-Policy", "default-src 'none'; sandbox")
    handler.send_header("Cache-Control", "private, max-age=300")
    handler.end_headers()

    with fp.open("rb") as f:
        if start:
            f.seek(start)
        remaining = length
        while remaining > 0:
            chunk = f.read(min(131072, remaining))
            if not chunk:
                break
            handler.wfile.write(chunk)
            remaining -= len(chunk)


def list_directory_tree(
    raw_dir: str,
    *,
    extra_roots: list[Path],
    uploads_dir: Path,
    max_entries: int = 300,
) -> tuple[int, dict[str, Any]]:
    """Return immediate children (folders first, then files) for a workspace directory."""
    norm = normalize_local_path(raw_dir)
    if not norm:
        roots = [str(r) for r in extra_roots if r.is_dir()]
        for d in user_common_dirs():
            if str(d) not in roots:
                roots.append(str(d))
        return 200, {
            "path": "",
            "parent": "",
            "entries": [
                {"name": Path(r).name or r, "path": r, "is_dir": True, "size": 0, "ext": ""}
                for r in roots
            ],
        }
    try:
        dp = Path(norm).resolve()
    except OSError as exc:
        return 400, {"error": f"路径无效：{exc}"}
    if is_sensitive_path(dp) or not dp.is_dir():
        return 404, {"error": "目录不存在或无权限"}

    roots = [r.resolve() for r in list(extra_roots) + user_common_dirs() if r.is_dir()]
    allowed = False
    for r in roots:
        try:
            dp.relative_to(r)
            allowed = True
            break
        except ValueError:
            continue
    if not allowed:
        return 403, {"error": "目录不在工作区或常用用户目录内"}

    dirs: list[dict[str, Any]] = []
    files: list[dict[str, Any]] = []
    skip_dirs = {"node_modules", ".git", "__pycache__", ".venv", "venv", ".pytest_cache"}
    try:
        for item in dp.iterdir():
            if is_sensitive_path(item):
                continue
            try:
                if item.is_dir():
                    if item.name in skip_dirs:
                        continue
                    dirs.append({
                        "name": item.name,
                        "path": str(item),
                        "is_dir": True,
                        "size": 0,
                        "ext": "",
                    })
                elif item.is_file():
                    ext = item.suffix.lower()
                    if not is_allowed_media_file(item):
                        continue
                    files.append({
                        "name": item.name,
                        "path": str(item),
                        "is_dir": False,
                        "size": item.stat().st_size,
                        "ext": ext,
                    })
            except OSError:
                continue
    except PermissionError:
        return 403, {"error": "目录无访问权限"}

    dirs.sort(key=lambda x: x["name"].lower())
    files.sort(key=lambda x: x["name"].lower())
    entries = (dirs + files)[:max_entries]
    parent = ""
    for r in roots:
        if dp != r:
            try:
                dp.relative_to(r)
                parent = str(dp.parent)
                break
            except ValueError:
                continue
    return 200, {
        "path": str(dp),
        "parent": parent,
        "entries": entries,
        "truncated": len(dirs) + len(files) > max_entries,
    }


def search_workspace_files(
    query: str,
    raw_dir: str = "",
    *,
    extra_roots: list[Path],
    uploads_dir: Path,
    max_results: int = 24,
    max_depth: int = 4,
    max_scan: int = 1200,
) -> tuple[int, dict[str, Any]]:
    """Fast bounded search for files/dirs in the active workspace or allowed roots (for @ mentions)."""
    q = (query or "").strip().lower()
    allowed_roots = [r.resolve() for r in list(extra_roots) + user_common_dirs() if r.is_dir()]
    start_roots: list[Path] = []
    norm = normalize_local_path(raw_dir)
    if norm:
        try:
            dp = Path(norm).resolve()
            if dp.is_dir() and not is_sensitive_path(dp):
                for r in allowed_roots:
                    try:
                        dp.relative_to(r)
                        start_roots = [dp]
                        break
                    except ValueError:
                        continue
        except OSError:
            pass
    if not start_roots:
        for r in extra_roots:
            if r.is_dir():
                start_roots.append(r.resolve())
        if not start_roots:
            start_roots = allowed_roots[:3]

    skip_dirs = {
        "node_modules", ".git", "__pycache__", ".venv", "venv",
        ".pytest_cache", "dist", "build", ".next", ".cache", "target",
    }
    results: list[dict[str, Any]] = []
    seen: set[str] = set()
    scanned = 0

    for root in start_roots:
        if len(results) >= max_results or scanned >= max_scan:
            break
        queue: list[tuple[Path, int]] = [(root, 0)]
        while queue and len(results) < max_results and scanned < max_scan:
            cur, depth = queue.pop(0)
            try:
                children = list(cur.iterdir())
            except OSError:
                continue
            children.sort(key=lambda p: (not p.is_dir(), p.name.lower()))
            for item in children:
                scanned += 1
                if scanned > max_scan:
                    break
                if is_sensitive_path(item):
                    continue
                name = item.name
                try:
                    is_dir = item.is_dir()
                except OSError:
                    continue
                if is_dir and name in skip_dirs:
                    continue
                try:
                    rel = str(item.relative_to(root))
                except ValueError:
                    rel = name
                hay = f"{name} {rel}".lower()
                if not q or q in hay:
                    key = os.path.normcase(str(item))
                    if key not in seen:
                        seen.add(key)
                        size = 0
                        if not is_dir:
                            try:
                                size = item.stat().st_size
                            except OSError:
                                size = 0
                        results.append({
                            "name": name,
                            "rel": rel.replace("\\", "/"),
                            "path": str(item),
                            "is_dir": is_dir,
                            "size": size,
                            "ext": "" if is_dir else item.suffix.lower(),
                        })
                        if len(results) >= max_results:
                            break
                if is_dir and depth < max_depth:
                    queue.append((item, depth + 1))

    return 200, {
        "query": query,
        "root": str(start_roots[0]) if start_roots else "",
        "items": results,
    }


def save_upload(uploads_dir: Path, filename: str, data_str: str) -> tuple[int, dict[str, Any]]:
    prune_old_uploads(uploads_dir)
    orig = (filename or "upload.bin").strip() or "upload.bin"
    if not data_str:
        return 400, {"error": "未提供文件数据"}
    raw_ext = Path(orig).suffix.strip().lower()
    if raw_ext in _BLOCKED_UPLOAD_EXT:
        return 403, {"error": "不允许上传可执行文件"}
    ext = raw_ext if _SAFE_EXT_RE.fullmatch(raw_ext) else ".bin"
    if ext in _BLOCKED_UPLOAD_EXT:
        return 403, {"error": "不允许上传可执行文件"}
    is_image = ext in {".png", ".jpg", ".jpeg", ".gif", ".webp", ".bmp"}
    payload = data_str.split(",", 1)[1] if "," in data_str else data_str
    try:
        raw = base64.b64decode(payload)
    except Exception:
        return 400, {"error": "文件 Base64 解析失败"}
    if len(raw) > MAX_UPLOAD_BYTES:
        return 413, {"error": "文件大小超过 25MB 限制"}
    uploads_dir.mkdir(parents=True, exist_ok=True)
    uploads_root = uploads_dir.resolve()
    stem = re.sub(r"[^\w\u4e00-\u9fa5.-]", "_", Path(orig).stem)[:40] or "file"
    save_name = f"{time.strftime('%Y%m%d_%H%M%S')}_{secrets.token_hex(4)}_{stem}{ext}"
    save_path = (uploads_root / save_name).resolve()
    try:
        save_path.relative_to(uploads_root)
    except ValueError:
        return 400, {"error": "非法上传路径"}
    save_path.write_bytes(raw)
    return 200, {
        "ok": True,
        "name": orig,
        "filename": orig,
        "saved_name": save_name,
        "is_image": is_image,
        "size": len(raw),
        "path": str(save_path),
        "url": f"/api/file?path={urllib.parse.quote(str(save_path))}",
    }
