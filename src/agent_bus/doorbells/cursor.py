"""Doorbell driver for Cursor Agent CLI.

Same constraint as Codex: no supported injection into a live interactive turn.
The file doorbell is authoritative and the agent polls its inbox.
"""

from __future__ import annotations

from typing import Any, Dict

from .base import DoorbellResult
from .file_touch import FileTouchDoorbell


class CursorDoorbell(FileTouchDoorbell):
    def ring(self, agent_info: Dict[str, Any], message_content: str) -> DoorbellResult:
        base = super().ring(agent_info, message_content)
        return DoorbellResult(
            ok=base.ok,
            pushed=False,
            method="file",
            error=base.error or "cursor has no live push channel; recipient must poll",
        )
