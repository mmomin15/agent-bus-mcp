"""Wake an idle TUI agent inside a Herdr pane via ``herdr agent prompt``."""

from __future__ import annotations

import shutil
import subprocess
from pathlib import Path
from typing import Any, Dict, Optional

from .base import DoorbellResult
from .tmux_wake import BLOCKED_STATES, WAKE_TEXT, wake_mapped_session


def _herdr_bin() -> Optional[str]:
    found = shutil.which("herdr")
    if found:
        return found
    fallback = Path.home() / ".local" / "bin" / "herdr"
    return str(fallback) if fallback.is_file() else None


def herdr_wake(entry: Dict[str, Any]) -> DoorbellResult:
    """Inject a one-line wakeup prompt into the target Herdr pane."""
    herdr = entry.get("herdr") or {}
    pane = str(herdr.get("pane") or "").strip()
    if not pane:
        return DoorbellResult(ok=True, pushed=False, method="file")
    if BLOCKED_STATES.search(str(entry.get("state") or "")):
        # Approval/permission dialog active: hook delivers at next turn.
        return DoorbellResult(ok=True, pushed=False, method="file")

    exe = _herdr_bin()
    if not exe:
        return DoorbellResult(
            ok=True,
            pushed=False,
            method="file",
            error="herdr CLI not found",
        )

    cmd = [exe]
    session = str(herdr.get("session") or "").strip()
    if session:
        cmd.extend(["--session", session])
    cmd.extend(["agent", "prompt", pane, WAKE_TEXT])

    try:
        subprocess.run(cmd, check=True, capture_output=True, text=True, timeout=10)
        return DoorbellResult(ok=True, pushed=True, method="herdr")
    except subprocess.CalledProcessError as exc:
        detail = (exc.stderr or exc.stdout or str(exc)).strip()
        return DoorbellResult(
            ok=True,
            pushed=False,
            method="file",
            error="herdr wake failed: %s" % detail,
        )
    except (OSError, subprocess.SubprocessError) as exc:
        return DoorbellResult(
            ok=True,
            pushed=False,
            method="file",
            error="herdr wake failed: %s" % exc,
        )


def ring_via_herdr(agent_info: Dict[str, Any]) -> DoorbellResult | None:
    """Wake the agent's Herdr pane if known; None when there is nothing to report."""
    return wake_mapped_session(agent_info, herdr_wake)
