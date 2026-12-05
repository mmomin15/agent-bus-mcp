"""Doorbell driver for DeepSeek Harness (DSH).

DSH exposes an injection socket through ``~/.dsh-tui/inject/servers.json``. We
probe the most recent live server, then fall back to FIFO/file.
"""

from __future__ import annotations

import json
import os
import socket
from pathlib import Path
from typing import Any, Dict

from ..platform_info import HAS_AF_UNIX, HAS_FIFO
from ..security import fence_peer_message
from .base import DoorbellResult
from .file_touch import FileTouchDoorbell


class DSHDoorbell(FileTouchDoorbell):
    def ring(self, agent_info: Dict[str, Any], message_content: str) -> DoorbellResult:
        base = super().ring(agent_info, message_content)
        agent_id = str(agent_info.get("agent_id") or "deepseek-coder")

        payload = fence_peer_message(
            from_agent=str(agent_info.get("from_agent") or "agent-bus"),
            to_agent=agent_id,
            topic=str(agent_info.get("topic") or "general"),
            trust=str(agent_info.get("trust") or "unverified"),
            verified=bool(agent_info.get("sender_verified")),
            message_id=str(agent_info.get("message_id") or ""),
            content=message_content,
        )

        # 1. Native DSH injection socket.
        if HAS_AF_UNIX:
            servers_file = Path.home() / ".dsh-tui" / "inject" / "servers.json"
            if servers_file.exists():
                try:
                    servers = json.loads(servers_file.read_text(encoding="utf-8"))
                except (OSError, ValueError):
                    servers = []
                if isinstance(servers, list):
                    for server in sorted(
                        servers, key=lambda s: s.get("startedAt", 0), reverse=True
                    ):
                        pid = server.get("pid")
                        sock_path = server.get("socketPath")
                        if not pid or not sock_path or not Path(sock_path).exists():
                            continue
                        try:
                            os.kill(int(pid), 0)
                        except OSError:
                            continue
                        try:
                            conn = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
                            conn.settimeout(2.0)
                            conn.connect(sock_path)
                            conn.sendall(
                                (
                                    json.dumps(
                                        {"type": "prompt.append", "text": payload},
                                        ensure_ascii=False,
                                    )
                                    + "\n"
                                ).encode("utf-8")
                            )
                            conn.sendall(
                                (
                                    json.dumps(
                                        {
                                            "type": "command.execute",
                                            "command": "prompt.submit",
                                        }
                                    )
                                    + "\n"
                                ).encode("utf-8")
                            )
                            conn.close()
                            return DoorbellResult(ok=True, pushed=True, method="dsh-socket")
                        except OSError:
                            continue

        # 2. FIFO fallback.
        if HAS_FIFO:
            for candidate in (
                Path(str(agent_info.get("doorbell_target") or ""))
                if agent_info.get("doorbell_target")
                else None,
                Path.home() / ".agent-bus" / "doorbells" / ("%s.fifo" % agent_id),
                Path.home() / ".superconductor" / "inbox" / "dsh.fifo",
            ):
                if candidate is None or not candidate.exists():
                    continue
                try:
                    fd = os.open(str(candidate), os.O_WRONLY | os.O_NONBLOCK)
                    try:
                        os.write(fd, b"WAKE\n")
                    finally:
                        os.close(fd)
                    return DoorbellResult(ok=True, pushed=True, method="fifo")
                except OSError:
                    continue

        return DoorbellResult(ok=base.ok, pushed=False, method="file")
