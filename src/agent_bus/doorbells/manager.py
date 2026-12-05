"""Doorbell dispatcher.

Selection is driven by explicit framework/agent hints first, then by the stored
doorbell type. Drivers are stateless and safe to share across calls.
"""

from __future__ import annotations

from typing import Any, Dict

from .antigravity import AntigravityDoorbell
from .base import BaseDoorbell, DoorbellResult
from .claude import ClaudeDoorbell
from .codex import CodexDoorbell
from .cursor import CursorDoorbell
from .dsh import DSHDoorbell
from .file_touch import FileTouchDoorbell


class DoorbellManager:
    def __init__(self):
        self._drivers: Dict[str, BaseDoorbell] = {
            "file": FileTouchDoorbell(),
            "claude": ClaudeDoorbell(),
            "claude-code": ClaudeDoorbell(),
            "antigravity": AntigravityDoorbell(),
            "agy": AntigravityDoorbell(),
            "dsh": DSHDoorbell(),
            "deepseek": DSHDoorbell(),
            "codex": CodexDoorbell(),
            "cursor": CursorDoorbell(),
        }
        self._default = FileTouchDoorbell()

    def driver_for(self, agent_info: Dict[str, Any]) -> BaseDoorbell:
        framework = str(agent_info.get("framework") or "").lower()
        doorbell_type = str(agent_info.get("doorbell_type") or "").lower()
        agent_id = str(agent_info.get("agent_id") or "").lower()
        target = str(agent_info.get("doorbell_target") or "")

        if "antigravity" in framework or agent_id.startswith("antigravity"):
            return self._drivers["antigravity"]
        # Do not infer Claude from the agent name: an id like "hooktest-claude"
        # is not a Claude session and must not inherit the caller's socket.
        if "claude" in framework or doorbell_type in ("claude", "claude-code"):
            return self._drivers["claude"]
        if "dsh" in framework or "deepseek" in framework:
            return self._drivers["dsh"]
        if "codex" in framework or agent_id.startswith("codex"):
            return self._drivers["codex"]
        if "cursor" in framework or agent_id.startswith("cursor"):
            return self._drivers["cursor"]
        if doorbell_type in self._drivers:
            return self._drivers[doorbell_type]
        if ".sock" in target:
            return self._drivers["claude"]
        return self._default

    def ring(self, agent_info: Dict[str, Any], message_content: str) -> DoorbellResult:
        return self.driver_for(agent_info).ring(agent_info, message_content)
