"""Doorbell driver for OpenAI Codex CLI.

Codex runs sessions inside an app-server daemon, and ``codex queue`` injects a
message into an existing thread (``--resume`` makes the daemon start the turn
if the thread is idle; a busy thread just queues it). No tmux is needed. The
durable file doorbell remains the fallback. We never spawn ``codex exec``: that
would start a *new* session.
"""

from __future__ import annotations

import shutil
import subprocess
from typing import Any, Dict

from .base import DoorbellResult
from .file_touch import FileTouchDoorbell
from .tmux_wake import WAKE_TEXT


class CodexDoorbell(FileTouchDoorbell):
    def ring(self, agent_info: Dict[str, Any], message_content: str) -> DoorbellResult:
        base = super().ring(agent_info, message_content)
        session_id = agent_info.get("session_id")
        exe = shutil.which("codex")
        if not (base.ok and session_id and exe):
            return DoorbellResult(ok=base.ok, pushed=False, method="file", error=base.error)
        try:
            subprocess.run(
                [exe, "queue", "--resume", "--thread", str(session_id), "--message", WAKE_TEXT],
                check=True,
                capture_output=True,
                timeout=15,
            )
            return DoorbellResult(ok=True, pushed=True, method="codex-queue")
        except (OSError, subprocess.SubprocessError) as exc:
            return DoorbellResult(ok=True, pushed=False, method="file", error="codex queue failed: %s" % exc)
