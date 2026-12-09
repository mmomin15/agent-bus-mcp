"""Doorbell driver for Claude Code.

Claude Code exposes a native cross-session messaging socket through
``CLAUDE_CODE_MESSAGING_SOCKET`` + ``CLAUDE_CODE_MESSAGING_TOKEN`` (and
advertises live sessions in ``~/.claude/sessions/<pid>.json``). Because the
raw socket wire format is private and version-sensitive, this driver:

1. always writes the durable file doorbell first,
2. tries the native authenticated UDS when both socket and token are present,
3. when opted in via ``AGENT_BUS_CLAUDE_CLI_FALLBACK=1``, sends a sanitized
   static wake nudge (never untrusted peer message content) via a locked-down
   one-shot ``claude -p`` ``SendMessage`` relay, and
4. reports honestly whether the push succeeded.
"""

from __future__ import annotations

import json
import os
import re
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
_SAFE_TOKEN_RE = re.compile(r"[^A-Za-z0-9_.:-]")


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
    """Return ``(messagingSocketPath, peer_name)`` for an exact live session match.

    Requires a non-empty ``session_id`` matching either ``sessionId`` or ``name``
    in ``~/.claude/sessions/*.json`` so messages are never misrouted to an
    unrelated Claude conversation.
    """
    if not session_id:
        return None, None
    directory = _sessions_dir()
    if not directory.is_dir():
        return None, None
    for path in directory.glob("*.json"):
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            continue
        if not isinstance(data, dict):
            continue
        pid = data.get("pid")
        sock = data.get("messagingSocketPath")
        name = data.get("name")
        if not isinstance(pid, int) or isinstance(pid, bool) or not _pid_alive(pid):
            continue
        if data.get("sessionId") == session_id or name == session_id:
            return (str(sock) if sock else None), (str(name) if name else None)
    return None, None


def _sanitize_label(value: str, default: str) -> str:
    cleaned = _SAFE_TOKEN_RE.sub("", (value or "").strip())[:64]
    return cleaned or default


def _build_wake_nudge(agent_info: Dict[str, Any]) -> str:
    """Build a static, injection-safe wake nudge pointing the recipient at SQLite inbox."""
    sender = _sanitize_label(str(agent_info.get("from_agent") or ""), "peer")
    topic = _sanitize_label(str(agent_info.get("topic") or ""), "general")
    msg_id = _sanitize_label(str(agent_info.get("message_id") or "")[:12], "new")
    return (
        "[agent-bus] New message #%s from %s (topic: %s). "
        "Read it with bus_inbox or `agent-bus inbox`."
        % (msg_id, sender, topic)
    )


def _send_via_claude_cli(target: str, wake_nudge: str) -> DoorbellResult:
    """Opt-in wake relay via locked-down ``claude -p`` + ``SendMessage`` tool."""
    if os.environ.get(CLAUDE_CLI_FALLBACK_ENV, "0") != "1":
        return DoorbellResult(
            ok=True,
            pushed=False,
            method="file",
            error="claude-cli fallback disabled (set %s=1 to enable)" % CLAUDE_CLI_FALLBACK_ENV,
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
        "to %s. Do not call any other tool."
        % (json.dumps(target), json.dumps(wake_nudge))
    )
    cmd = [
        claude_bin,
        "-p",
        "--model",
        model,
        "--tools",
        "ToolSearch,SendMessage",
        "--allowedTools",
        "ToolSearch,SendMessage",
        "--strict-mcp-config",
        "--setting-sources",
        "",
        "--no-session-persistence",
        "--output-format",
        "json",
    ]
    try:
        with tempfile.TemporaryDirectory(prefix="agent-bus-relay-") as workdir:
            proc = subprocess.run(
                cmd,
                input=prompt,
                capture_output=True,
                text=True,
                cwd=workdir,
                timeout=RELAY_TIMEOUT_SECONDS,
            )
    except (OSError, subprocess.SubprocessError) as exc:
        return DoorbellResult(
            ok=True,
            pushed=False,
            method="file",
            error="claude-cli relay failed: %s" % exc,
        )
    if proc.returncode != 0:
        detail = (proc.stderr or proc.stdout or "").strip()[:200]
        return DoorbellResult(
            ok=True,
            pushed=False,
            method="file",
            error="claude-cli relay exited %d: %s" % (proc.returncode, detail),
        )
    try:
        resp = json.loads(proc.stdout or "")
    except ValueError:
        return DoorbellResult(
            ok=True,
            pushed=False,
            method="file",
            error="claude-cli relay returned non-JSON output",
        )
    if not isinstance(resp, dict) or resp.get("is_error") is True:
        return DoorbellResult(
            ok=True,
            pushed=False,
            method="file",
            error="claude-cli relay reported an error",
        )
    if resp.get("num_turns", 1) < 1:
        return DoorbellResult(
            ok=True,
            pushed=False,
            method="file",
            error="claude-cli relay did not execute any tool turn",
        )
    return DoorbellResult(ok=True, pushed=True, method="claude-cli")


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
        has_live_sock = bool(sock_path and os.path.exists(sock_path))
        if not has_live_sock and not peer_name:
            return DoorbellResult(
                ok=base.ok,
                pushed=False,
                method="file",
                error="no live Claude messaging socket",
            )

        cli_target = ("uds:%s" % sock_path) if has_live_sock else peer_name
        uds_error: Optional[str] = None

        # Authenticated UDS fast path: only send raw UDS frames when a token is
        # present (or no CLI target exists and caller explicitly bound a socket).
        if has_live_sock and token:
            payload = fence_peer_message(
                from_agent=str(agent_info.get("from_agent") or "agent-bus"),
                to_agent=str(agent_info.get("agent_id") or "claude"),
                topic=str(agent_info.get("topic") or "general"),
                trust=str(agent_info.get("trust") or "unverified"),
                verified=bool(agent_info.get("sender_verified")),
                message_id=str(agent_info.get("message_id") or ""),
                content=message_content,
            )
            try:
                conn = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
                conn.settimeout(3.0)
                conn.connect(sock_path)
                try:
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

        if cli_target:
            cli_res = _send_via_claude_cli(cli_target, _build_wake_nudge(agent_info))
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
                    if isinstance(data, dict):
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
