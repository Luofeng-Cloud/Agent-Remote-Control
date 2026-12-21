"""Base contract for ARC 2.1 backend adapters."""

from __future__ import annotations

from pathlib import Path
from typing import Any

from shared.git_diff import collect_git_changes


class BaseAdapter:
    """Common interface implemented by each agent adapter (Hermes, MiMo, Claude, Codex, Kimi)."""

    id: str = ""
    label: str = ""
    short_name: str = ""
    badge: str = ""
    accent: str = "#4f6ef7"
    icon_path: str = ""

    def meta(self) -> dict[str, Any]:
        return {
            "id": self.id,
            "label": self.label,
            "short_name": self.short_name or self.label,
            "badge": self.badge,
            "accent": self.accent,
            "icon": self.icon_path or f"icons/{self.id}.png",
            "capabilities": self.capabilities(),
            "status": self.health_info(),
        }

    def capabilities(self) -> dict[str, Any]:
        return {
            "models": True,
            "effort": True,
            "workspaces": False,
            "rename": True,
            "archive": False,
            "pin": False,
            "upload_file": True,
            "upload_image": True,
        }

    def health_info(self) -> dict[str, Any]:
        return {"ok": True}

    def active_session_ids(self) -> set[str]:
        return set()

    def extra_file_roots(self) -> list[Path]:
        return []

    def list_sessions(self, query: str = "", filter_key: str = "") -> tuple[int, dict[str, Any]]:
        return 200, {"sessions": []}

    def get_session(self, sid: str) -> tuple[int, dict[str, Any]]:
        return 404, {"error": "会话不存在"}

    def get_session_cwd(self, sid: str) -> str:
        code, res = self.get_session(sid)
        if code == 200 and isinstance(res, dict):
            return str((res.get("session") or {}).get("cwd") or "")
        return ""

    def get_changes(self, sid: str) -> tuple[int, dict[str, Any]]:
        cwd = self.get_session_cwd(sid)
        if not cwd:
            return 200, collect_git_changes("")
        return 200, collect_git_changes(cwd)

    def get_job(self, jid: str) -> tuple[int, dict[str, Any]]:
        return 404, {"error": "任务不存在"}

    def new_conversation(self, body: dict[str, Any]) -> tuple[int, dict[str, Any]]:
        return 400, {"error": "暂不支持新建会话"}

    def send_message(self, sid: str, body: dict[str, Any]) -> tuple[int, dict[str, Any]]:
        return 400, {"error": "暂不支持发送消息"}

    def abort_session(self, sid: str) -> tuple[int, dict[str, Any]]:
        return 200, {"ok": True, "aborted": False}

    def rename_session(self, sid: str, body: dict[str, Any]) -> tuple[int, dict[str, Any]]:
        return 400, {"error": "该 Agent 暂不支持重命名"}

    def archive_session(self, sid: str, body: dict[str, Any]) -> tuple[int, dict[str, Any]]:
        return 400, {"error": "该 Agent 暂不支持归档"}

    def pin_session(self, sid: str, body: dict[str, Any]) -> tuple[int, dict[str, Any]]:
        return 400, {"error": "该 Agent 暂不支持置顶"}

    def switch_model(self, sid: str, body: dict[str, Any]) -> tuple[int, dict[str, Any]]:
        return 400, {"error": "该 Agent 暂不支持切换会话模型"}

    def switch_effort(self, sid: str, body: dict[str, Any]) -> tuple[int, dict[str, Any]]:
        return 400, {"error": "该 Agent 暂不支持切换推理强度"}

    def list_models(self) -> tuple[int, dict[str, Any]]:
        return 200, {"groups": [], "effort_levels": []}

    def list_workspaces(self) -> tuple[int, dict[str, Any]]:
        return 200, {"workspaces": []}
