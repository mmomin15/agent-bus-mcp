"""Doorbell driver for Claude Code.

Claude Code exposes a native cross-session messaging socket through
``CLAUDE_CODE_MESSAGING_SOCKET`` + ``CLAUDE_CODE_MESSAGING_TOKEN`` (and
advertises live sessions in ``~/.claude/sessions/<pid>.json``). Because the
raw socket wire format is private and version-sensitive, this driver:

1. always writes the durable file doorbell first,
2. tries the native UDS for an active wakeup,
3. if UDS fails and ``claude`` CLI is available (unless disabled via
   ``AGENT_BUS_CLAUDE_CLI_FALLBACK=0``), falls back to a one-shot headless
   ``claude -p --allowedTools ToolSearch,SendMessage`` relay targeting
   ``uds:<sock>`` or the registered peer name, and
4. reports honestly whether the push succeeded.
"""

from __future__ import annotations

import json
import os
import shutil
import socket
import subprocess
import tempfile
from pathlib import Path
from typing import Any, Dict, Optional, Tuple

from ..platform_info import HAS_AF_UNIX, socket_search_dirs
from ..security import fence_peer_message
from .base import DoorbellResult
from .file_touch import FileTouchDoorbell

CLAUDE_CLI_MODEL_ENV = "AGENT_BUS_CLAUDE_RELAY_MODEL"
CLAUDE_CLI_FALLBACK_ENV = "AGENT_BUS_CLAUDE_CLI_FALLBACK"
DEFAULT_RELAY_MODEL = "haiku"
RELAY_TIMEOUT_SECONDS = 45.0


def _pid_alive(pid: int) -> bool:
    try:
        os.kill(pid, 0)
        return True
    except PermissionError:
        return True
    except OSError:
        return False


def _sessions_dir() -> Path:
    override = (os.environ.get("CLAUDE_SESSIONS_DIR") or "").strip()
    return Path(override) if override else Path.home() / ".claude" / "sessions"


def _lookup_claude_session(
    session_id: Optional[str] = None,
) -> Tuple[Optional[str], Optional[str]]:
    """Return ``(messagingSocketPath, peer_name)`` from ``~/.claude/sessions/*.json``."""
    directory = _sessions_dir()
    if not directory.is_dir():
        return None, None
    best_live: Optional[Tuple[int, str, Optional[str]]] = None
    for path in directory.glob("*.json"):
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            continue
        pid = data.get("pid")
        sock = data.get("messagingSocketPath")
        name = data.get("name")
        if not isinstance(pid, int) or not _pid_alive(pid):
            continue
        if session_id and (
            data.get("sessionId") == session_id or name == session_id
        ):
            return (str(sock) if sock else None), (str(name) if name else None)
        if sock and os.path.exists(str(sock)):
            updated = int(data.get("updatedAt") or data.get("startedAt") or 0)
            if best_live is None or updated > best_live[0]:
                best_live = (updated, str(sock), str(name) if name else None)
    if best_live is not None:
        return best_live[1], best_live[2]
    return None, None


def _send_via_claude_cli(target: str, payload: str) -> DoorbellResult:
    """Fallback relay via sanctioned ``claude -p`` + ``SendMessage`` tool."""
    if os.environ.get(CLAUDE_CLI_FALLBACK_ENV, "1") == "0":
        return DoorbellResult(
            ok=True, pushed=False, method="file", error="claude-cli fallback disabled"
        )
    claude_bin = shutil.which("claude")
    if not claude_bin:
        return DoorbellResult(
            ok=True, pushed=False, method="file", error="claude CLI not found on PATH"
        )
    model = (os.environ.get(CLAUDE_CLI_MODEL_ENV) or DEFAULT_RELAY_MODEL).strip()
    prompt = (
        "Load SendMessage with ToolSearch (query \"select:SendMessage\"). "
        "Call SendMessage exactly once with `to` set to %s and `message` set "
        "verbatim to the JSON string below. Do not call any other tool.\n\n%s"
        % (json.dumps(target), json.dumps(payload, ensure_ascii=False))
    )
    cmd = [
        claude_bin,
        "-p",
        prompt,
        "--model",
        model,
        "--allowedTools",
        "ToolSearch,SendMessage",
        "--output-format",
        "text",
    ]
    try:
        proc = subprocess.run(
            cmd,
            capture_output=True,
            text=True,
            cwd=tempfile.gettempdir(),
            timeout=RELAY_TIMEOUT_SECONDS,
        )
    except (OSError, subprocess.SubprocessError) as exc:
        return DoorbellResult(
            ok=True,
            pushed=False,
            method="file",
            error="claude-cli relay failed: %s" % exc,
        )
    if proc.returncode == 0:
        return DoorbellResult(ok=True, pushed=True, method="claude-cli")
    detail = (proc.stderr or proc.stdout or "").strip()[:200]
    return DoorbellResult(
        ok=True,
        pushed=False,
        method="file",
        error="claude-cli relay exited %d: %s" % (proc.returncode, detail),
    )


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

        sock_path, token, peer_name = self._resolve_socket_and_token(agent_info)
        if (not sock_path or not os.path.exists(sock_path)) and not peer_name:
            return DoorbellResult(
                ok=base.ok,
                pushed=False,
                method="file",
                error="no live Claude messaging socket",
            )

        payload = fence_peer_message(
            from_agent=str(agent_info.get("from_agent") or "agent-bus"),
            to_agent=str(agent_info.get("agent_id") or "claude"),
            topic=str(agent_info.get("topic") or "general"),
            trust=str(agent_info.get("trust") or "unverified"),
            verified=bool(agent_info.get("sender_verified")),
            message_id=str(agent_info.get("message_id") or ""),
            content=message_content,
        )

        uds_error: Optional[str] = None
        has_live_sock = bool(sock_path and os.path.exists(sock_path))
        cli_target = ("uds:%s" % sock_path) if has_live_sock else peer_name

        # When no UDS auth token is present (e.g. a non-Claude sender reading
        # ~/.claude/sessions/<pid>.json), Claude's peer socket may silently drop
        # unauthenticated raw JSON frames. Prefer the sanctioned `claude -p`
        # SendMessage relay first in that case.
        if not token and cli_target:
            cli_res = _send_via_claude_cli(cli_target, payload)
            if cli_res.pushed:
                return cli_res
            uds_error = cli_res.error

        if has_live_sock:
            try:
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
                    conn.sendall(
                        (json.dumps(frame, ensure_ascii=False) + "\n").encode("utf-8")
                    )
                finally:
                    conn.close()
                return DoorbellResult(ok=True, pushed=True, method="uds")
            except Exception as exc:  # socket errors are numerous; report, don't crash
                uds_error = "uds delivery failed: %s" % exc

        if token and cli_target:
            cli_res = _send_via_claude_cli(cli_target, payload)
            if cli_res.pushed:
                return cli_res
            combined = "; ".join(x for x in (uds_error, cli_res.error) if x)
            return DoorbellResult(
                ok=base.ok,
                pushed=False,
                method="file",
                error=combined or "claude delivery failed",
            )

        return DoorbellResult(
            ok=base.ok,
            pushed=False,
            method="file",
            error=uds_error or "no live Claude messaging socket",
        )

    def _resolve_socket_and_token(
        self, agent_info: Dict[str, Any]
    ) -> Tuple[Optional[str], Optional[str], Optional[str]]:
        target = agent_info.get("doorbell_target")
        if target:
            text = str(target)
            if text.startswith("{"):
                try:
                    data = json.loads(text)
                    return data.get("socket"), data.get("token"), data.get("peer_name")
                except (ValueError, TypeError):
                    pass
            if text.endswith(".sock") and os.path.exists(text):
                env_sock = os.environ.get("CLAUDE_CODE_MESSAGING_SOCKET")
                env_token = os.environ.get("CLAUDE_CODE_MESSAGING_TOKEN")
                if env_sock == text:
                    return text, env_token, None
                return text, None, None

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
            return None, None, None

        env_sock = os.environ.get("CLAUDE_CODE_MESSAGING_SOCKET")
        env_token = os.environ.get("CLAUDE_CODE_MESSAGING_TOKEN")
        if env_sock and os.path.exists(env_sock):
            return env_sock, env_token, None

        reg_sock, reg_name = _lookup_claude_session(
            str(agent_info.get("session_id") or "").strip() or None
        )
        if reg_sock or reg_name:
            return reg_sock, None, reg_name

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
                    return str(path), env_token, None
                except OSError:
                    continue

        return None, None, None
