"""Doorbell driver for Google Antigravity (``agy`` CLI / IDE).

Antigravity's running TUI does not expose a public prompt-injection socket, so
the driver uses the durable file doorbell plus an optional FIFO wake token. The
FIFO is created by a supervised wrapper (``agent-bus listen`` or a harness
adapter), not by this driver.
"""

from __future__ import annotations

import os
import re
import subprocess
from pathlib import Path
from typing import Any, Dict

from .. import procmap
from ..platform_info import HAS_FIFO
from .base import DoorbellResult
from .file_touch import FileTouchDoorbell


WAKE_TEXT = "[agent-bus] 你有新的跨 agent 消息，请调用 bus_inbox 查看并处理。"
# Typing while a turn is running just queues the line (fine). The one state we
# must not type into is an approval/permission prompt: it would answer it.
BLOCKED_STATES = re.compile(r"approv|permission|confirm|ask", re.I)


def _tmux_wake(entry: Dict[str, Any]) -> DoorbellResult:
    tmux = entry.get("tmux") or {}
    if not tmux.get("pane"):
        return DoorbellResult(ok=True, pushed=False, method="file")
    if BLOCKED_STATES.search(str(entry.get("state") or "")):
        # The hook still delivers it at the next invocation.
        return DoorbellResult(ok=True, pushed=False, method="file")
    base = ["tmux"] + (["-S", tmux["socket"]] if tmux.get("socket") else [])
    try:
        for tail in (
            ["send-keys", "-t", tmux["pane"], "-l", WAKE_TEXT],
            ["send-keys", "-t", tmux["pane"], "Enter"],
        ):
            subprocess.run(base + tail, check=True, capture_output=True, timeout=5)
        return DoorbellResult(ok=True, pushed=True, method="tmux")
    except (OSError, subprocess.SubprocessError) as exc:
        return DoorbellResult(ok=True, pushed=False, method="file", error="tmux wake failed: %s" % exc)


class AntigravityDoorbell(FileTouchDoorbell):
    def ring(self, agent_info: Dict[str, Any], message_content: str) -> DoorbellResult:
        agent_id = str(agent_info.get("agent_id") or "antigravity")
        base = super().ring(agent_info, message_content)

        session_id = agent_info.get("session_id")
        entry = procmap.find_by_session(str(session_id)) if session_id else None
        if base.ok and entry:
            woken = _tmux_wake(entry)
            if woken.pushed or woken.error:
                return woken

        if not HAS_FIFO:
            return DoorbellResult(
                ok=base.ok,
                pushed=False,
                method="file",
                error="FIFO unavailable on this platform",
            )

        fifo_path = Path.home() / ".agent-bus" / "doorbells" / ("%s.fifo" % agent_id)
        if not fifo_path.exists():
            return DoorbellResult(ok=base.ok, pushed=False, method="file")

        try:
            fd = os.open(str(fifo_path), os.O_WRONLY | os.O_NONBLOCK)
            try:
                os.write(fd, b"WAKE\n")
            finally:
                os.close(fd)
            return DoorbellResult(ok=True, pushed=True, method="fifo")
        except OSError as exc:
            return DoorbellResult(
                ok=base.ok,
                pushed=False,
                method="file",
                error="fifo wake failed: %s" % exc,
            )
