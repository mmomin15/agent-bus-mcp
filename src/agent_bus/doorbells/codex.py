"""Doorbell driver for OpenAI Codex CLI.

Codex has no public push channel into an already-running interactive session.
The durable file doorbell is therefore authoritative; a supervised Codex run can
poll ``bus_inbox`` or use ``agent-bus listen``. We deliberately do not spawn
``codex exec`` here: that would start a *new* session rather than deliver to the
existing one.
"""

from __future__ import annotations

from typing import Any, Dict

from .base import DoorbellResult
from .file_touch import FileTouchDoorbell


class CodexDoorbell(FileTouchDoorbell):
    def ring(self, agent_info: Dict[str, Any], message_content: str) -> DoorbellResult:
        base = super().ring(agent_info, message_content)
        return DoorbellResult(
            ok=base.ok,
            pushed=False,
            method="file",
            error=base.error or "codex has no live push channel; recipient must poll",
        )
