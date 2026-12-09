"""Doorbell driver for Google Antigravity (``agy`` CLI / IDE).

Antigravity's running TUI does not expose a public prompt-injection socket, so
the driver uses the durable file doorbell plus an optional FIFO wake token. The
FIFO is created by a supervised wrapper (``agent-bus listen`` or a harness
adapter), not by this driver.
"""

from __future__ import annotations

import os
import stat
from pathlib import Path
from typing import Any, Dict, Optional

from ..platform_info import HAS_FIFO
from .base import DoorbellResult
from .file_touch import FileTouchDoorbell
from .herdr_wake import ring_via_herdr
from .tmux_wake import ring_via_tmux


def _ring_fifo(fifo_path: Path, base_ok: bool = True) -> Optional[DoorbellResult]:
    try:
        st = os.stat(str(fifo_path))
    except OSError:
        return None
    if not stat.S_ISFIFO(st.st_mode):
        return DoorbellResult(
            ok=base_ok,
            pushed=False,
            method="file",
            error="doorbell path is not a FIFO: %s" % fifo_path,
        )
    try:
        fd = os.open(str(fifo_path), os.O_WRONLY | os.O_NONBLOCK)
        try:
            os.write(fd, b"WAKE\n")
        finally:
            os.close(fd)
        return DoorbellResult(ok=True, pushed=True, method="fifo")
    except OSError as exc:
        return DoorbellResult(
            ok=base_ok,
            pushed=False,
            method="file",
            error="fifo wake failed: %s" % exc,
        )


class AntigravityDoorbell(FileTouchDoorbell):
    def ring(self, agent_info: Dict[str, Any], message_content: str) -> DoorbellResult:
        agent_id = str(agent_info.get("agent_id") or "antigravity")
        base = super().ring(agent_info, message_content)

        if base.ok:
            woken = ring_via_herdr(agent_info) or ring_via_tmux(agent_info)
            if woken:
                return woken

        if not HAS_FIFO:
            return DoorbellResult(
                ok=base.ok,
                pushed=False,
                method="file",
                error="FIFO unavailable on this platform",
            )

        fifo_path = Path.home() / ".agent-bus" / "doorbells" / ("%s.fifo" % agent_id)
        res = _ring_fifo(fifo_path, base_ok=base.ok)
        if res is not None:
            return res
        return DoorbellResult(ok=base.ok, pushed=False, method="file")
