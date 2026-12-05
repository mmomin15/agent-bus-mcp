"""Doorbell driver for Claude Code.

Claude Code exposes a native cross-session messaging socket through
``CLAUDE_CODE_MESSAGING_SOCKET`` + ``CLAUDE_CODE_MESSAGING_TOKEN``. That contract
is private and version-sensitive, so this driver:

1. always writes the durable file doorbell first, then
2. tries the native UDS for an active wakeup, and
3. reports honestly whether the push succeeded.
"""

from __future__ import annotations

import json
import os
import socket
from pathlib import Path
from typing import Any, Dict, Optional, Tuple

from ..platform_info import HAS_AF_UNIX, socket_search_dirs
from ..security import fence_peer_message
from .base import DoorbellResult
from .file_touch import FileTouchDoorbell


class ClaudeDoorbell(FileTouchDoorbell):
    def ring(self, agent_info: Dict[str, Any], message_content: str) -> DoorbellResult:
        # 1. Durable fallback / archive.
        base = super().ring(agent_info, message_content)

        if not HAS_AF_UNIX:
            return DoorbellResult(
                ok=base.ok,
                pushed=False,
                method="file",
                error="AF_UNIX unavailable on this platform",
            )

        sock_path, token = self._resolve_socket_and_token(agent_info)
        if not sock_path or not os.path.exists(sock_path):
            return DoorbellResult(
                ok=base.ok,
                pushed=False,
                method="file",
                error="no live Claude messaging socket",
            )

        try:
            payload = fence_peer_message(
                from_agent=str(agent_info.get("from_agent") or "agent-bus"),
                to_agent=str(agent_info.get("agent_id") or "claude"),
                topic=str(agent_info.get("topic") or "general"),
                trust=str(agent_info.get("trust") or "unverified"),
                verified=bool(agent_info.get("sender_verified")),
                message_id=str(agent_info.get("message_id") or ""),
                content=message_content,
            )

            conn = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
            conn.settimeout(3.0)
            conn.connect(sock_path)
            try:
                if token:
                    conn.sendall(
                        (json.dumps({"type": "auth", "token": token}) + "\n").encode(
                            "utf-8"
                        )
                    )
                frame = {
                    "type": "user",
                    "message": {"role": "user", "content": payload},
                }
                conn.sendall((json.dumps(frame, ensure_ascii=False) + "\n").encode("utf-8"))
            finally:
                conn.close()
            return DoorbellResult(ok=True, pushed=True, method="uds")
        except Exception as exc:  # socket errors are numerous; report, don't crash
            return DoorbellResult(
                ok=base.ok,
                pushed=False,
                method="file",
                error="uds delivery failed: %s" % exc,
            )

    def _resolve_socket_and_token(
        self, agent_info: Dict[str, Any]
    ) -> Tuple[Optional[str], Optional[str]]:
        target = agent_info.get("doorbell_target")
        if target:
            text = str(target)
            if text.startswith("{"):
                try:
                    data = json.loads(text)
                    return data.get("socket"), data.get("token")
                except (ValueError, TypeError):
                    pass
            if text.endswith(".sock") and os.path.exists(text):
                env_sock = os.environ.get("CLAUDE_CODE_MESSAGING_SOCKET")
                env_token = os.environ.get("CLAUDE_CODE_MESSAGING_TOKEN")
                if env_sock == text:
                    return text, env_token
                return text, None

        # The caller's own socket is only a valid fallback when the recipient
        # really is a Claude session. Otherwise a generic agent whose name
        # happens to contain "claude" would receive into the sender's session.
        framework = str(agent_info.get("framework") or "").lower()
        doorbell_type = str(agent_info.get("doorbell_type") or "").lower()
        explicit_claude = "claude" in framework or doorbell_type in (
            "claude",
            "claude-code",
        )
        if not explicit_claude:
            return None, None

        env_sock = os.environ.get("CLAUDE_CODE_MESSAGING_SOCKET")
        env_token = os.environ.get("CLAUDE_CODE_MESSAGING_TOKEN")
        if env_sock and os.path.exists(env_sock):
            return env_sock, env_token

        # Probe known socket directories, newest first.
        for directory in socket_search_dirs():
            if not directory.exists():
                continue
            sockets = sorted(
                directory.glob("*.sock"),
                key=lambda p: p.stat().st_mtime,
                reverse=True,
            )
            for path in sockets:
                try:
                    probe = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
                    probe.settimeout(0.5)
                    probe.connect(str(path))
                    probe.close()
                    return str(path), env_token
                except OSError:
                    continue

        return None, None
