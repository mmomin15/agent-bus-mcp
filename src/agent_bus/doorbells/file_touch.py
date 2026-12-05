"""Durable file doorbell.

This is the universal fallback: it works on Linux, macOS and Windows. It writes
a bell marker and appends the fenced message to a per-agent inbox file. It does
not wake a live process, so ``pushed`` is always False.
"""

from __future__ import annotations

import os
import time
from pathlib import Path
from typing import Any, Dict

from ..security import fence_peer_message
from .base import BaseDoorbell, DoorbellResult


class FileTouchDoorbell(BaseDoorbell):
    def ring(self, agent_info: Dict[str, Any], message_content: str) -> DoorbellResult:
        agent_id = agent_info.get("agent_id") or "unknown"
        target = agent_info.get("doorbell_target")

        if target and not str(target).startswith("{"):
            bell_path = Path(str(target))
        else:
            bell_path = Path.home() / ".agent-bus" / "doorbells" / ("%s.bell" % agent_id)
        inbox_path = Path.home() / ".agent-bus" / "inbox" / ("%s.msg" % agent_id)

        payload = fence_peer_message(
            from_agent=str(agent_info.get("from_agent") or "unknown"),
            to_agent=agent_id,
            topic=str(agent_info.get("topic") or "general"),
            trust=str(agent_info.get("trust") or "unverified"),
            verified=bool(agent_info.get("sender_verified")),
            message_id=str(agent_info.get("message_id") or ""),
            content=message_content,
        )

        try:
            bell_path.parent.mkdir(parents=True, exist_ok=True)
            tmp = bell_path.with_suffix(".tmp")
            tmp.write_text("%.6f\n" % time.time(), encoding="utf-8")
            os.replace(tmp, bell_path)

            inbox_path.parent.mkdir(parents=True, exist_ok=True)
            with open(inbox_path, "a", encoding="utf-8") as fh:
                fh.write(payload + "\n")
        except OSError as exc:
            return DoorbellResult(ok=False, pushed=False, method="file", error=str(exc))

        return DoorbellResult(ok=True, pushed=False, method="file")
