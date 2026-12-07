"""Wake an idle TUI agent by typing a one-line prompt into its tmux pane.

Shared by every harness whose interactive TUI accepts typed input (Antigravity,
Codex). The pane is recorded by ``procmap`` when the harness hooks fire.
"""

from __future__ import annotations

import re
import subprocess
from typing import Any, Callable, Dict

from .. import procmap
from .base import DoorbellResult

WAKE_TEXT = "[agent-bus] 你有新的跨 agent 消息，请调用 bus_inbox 查看并处理。"
# Typing while a turn is running just queues the line (fine). The one state we
# must not type into is an approval/permission prompt: it would answer it.
BLOCKED_STATES = re.compile(r"approv|permission|confirm|ask", re.I)


def tmux_wake(entry: Dict[str, Any]) -> DoorbellResult:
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


def wake_mapped_session(
    agent_info: Dict[str, Any],
    wake_fn: Callable[[Dict[str, Any]], DoorbellResult],
) -> DoorbellResult | None:
    """Look up live session mapping and invoke ``wake_fn`` if found."""
    session_id = agent_info.get("session_id")
    entry = procmap.find_by_session(str(session_id)) if session_id else None
    if not entry:
        return None
    woken = wake_fn(entry)
    return woken if (woken.pushed or woken.error) else None


def ring_via_tmux(agent_info: Dict[str, Any]) -> DoorbellResult | None:
    """Wake the agent's pane if known; None when there is nothing to report."""
    return wake_mapped_session(agent_info, tmux_wake)
