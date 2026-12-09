"""Doorbell driver for Google Antigravity (``agy`` CLI / IDE / App 2.0).

Antigravity's running UI does not expose a public prompt-injection socket, so
the driver uses:

1. the durable file doorbell (always written first),
2. ``herdr`` / ``tmux`` wakeups when running inside a supervised terminal,
3. a non-blocking FIFO wake token (``~/.agent-bus/doorbells/<id>.fifo``) that
   unblocks an idle ``agent-bus listen`` background task in Antigravity IDE/App
   for zero-token reactive wakeup, and
4. optionally ``ConversationService/CreateConversation`` when
   ``AGENT_BUS_ANTIGRAVITY_SPAWN=1`` and ``ANTIGRAVITY_LS_ADDRESS`` +
   ``ANTIGRAVITY_CSRF_TOKEN`` are present.
"""

from __future__ import annotations

import http.client
import json
import os
import stat
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path
from typing import Any, Dict, List, Optional

from ..platform_info import HAS_FIFO
from ..security import fence_peer_message
from .base import DoorbellResult
from .file_touch import FileTouchDoorbell
from .herdr_wake import ring_via_herdr
from .tmux_wake import ring_via_tmux

_LOOPBACK_HOSTS = {"localhost", "127.0.0.1", "::1"}


def _fifo_candidates(agent_id: str, session_id: Optional[str]) -> List[Path]:
    base = Path.home() / ".agent-bus" / "doorbells"
    paths: List[Path] = []
    if session_id:
        paths.append(base / ("%s.fifo" % session_id))
    paths.append(base / ("%s.fifo" % agent_id))
    return paths


def _ring_fifo(fifo_path: Path) -> Optional[DoorbellResult]:
    try:
        st = os.stat(str(fifo_path))
    except OSError:
        return None
    if not stat.S_ISFIFO(st.st_mode):
        return DoorbellResult(
            ok=True,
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
            ok=True,
            pushed=False,
            method="file",
            error="fifo wake failed: %s" % exc,
        )


def _is_loopback_address(ls_addr: str) -> bool:
    try:
        parsed = urllib.parse.urlsplit("http://%s" % ls_addr)
    except ValueError:
        return False
    return (parsed.hostname or "").lower() in _LOOPBACK_HOSTS and parsed.port is not None


class _NoRedirectHandler(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


def _spawn_via_conversation_service(
    agent_info: Dict[str, Any], message_content: str
) -> Optional[DoorbellResult]:
    """Optionally spawn a new Antigravity conversation via local ConversationService."""
    if os.environ.get("AGENT_BUS_ANTIGRAVITY_SPAWN") != "1":
        return None
    ls_addr = (os.environ.get("ANTIGRAVITY_LS_ADDRESS") or "").strip()
    csrf = (os.environ.get("ANTIGRAVITY_CSRF_TOKEN") or "").strip()
    if not ls_addr or not csrf:
        return None
    if not _is_loopback_address(ls_addr):
        return DoorbellResult(
            ok=True,
            pushed=False,
            method="file",
            error="ConversationService refused non-loopback address",
        )

    payload = fence_peer_message(
        from_agent=str(agent_info.get("from_agent") or "agent-bus"),
        to_agent=str(agent_info.get("agent_id") or "antigravity"),
        topic=str(agent_info.get("topic") or "general"),
        trust=str(agent_info.get("trust") or "unverified"),
        verified=bool(agent_info.get("sender_verified")),
        message_id=str(agent_info.get("message_id") or ""),
        content=message_content,
    )
    body: Dict[str, Any] = {
        "title": "agent-bus: %s -> %s"
        % (agent_info.get("from_agent") or "peer", agent_info.get("agent_id") or "antigravity"),
        "tags": ["agent-bus"],
        "prompt": [{"text": payload}],
    }
    project_id = (os.environ.get("ANTIGRAVITY_PROJECT_ID") or "").strip()
    if project_id:
        body["projectId"] = project_id
    model = (os.environ.get("AGENT_BUS_ANTIGRAVITY_MODEL") or "").strip()
    if model:
        body["model"] = model

    req = urllib.request.Request(
        "http://%s/product.v1.ConversationService/CreateConversation" % ls_addr,
        data=json.dumps(body).encode("utf-8"),
        headers={
            "Content-Type": "application/json",
            "Connect-Protocol-Version": "1",
            "x-antigravity-csrf-token": csrf,
        },
        method="POST",
    )
    opener = urllib.request.build_opener(
        urllib.request.ProxyHandler({}),
        _NoRedirectHandler(),
    )
    try:
        with opener.open(req, timeout=5.0) as resp:
            if 200 <= resp.status < 300:
                return DoorbellResult(ok=True, pushed=True, method="conversation-service")
            return DoorbellResult(
                ok=True,
                pushed=False,
                method="file",
                error="ConversationService returned HTTP %d" % resp.status,
            )
    except (OSError, urllib.error.URLError, http.client.HTTPException, ValueError) as exc:
        return DoorbellResult(
            ok=True,
            pushed=False,
            method="file",
            error="ConversationService wake failed: %s" % exc,
        )


class AntigravityDoorbell(FileTouchDoorbell):
    def ring(self, agent_info: Dict[str, Any], message_content: str) -> DoorbellResult:
        agent_id = str(agent_info.get("agent_id") or "antigravity")
        session_id = str(agent_info.get("session_id") or "").strip() or None
        base = super().ring(agent_info, message_content)

        if base.ok:
            woken = ring_via_herdr(agent_info) or ring_via_tmux(agent_info)
            if woken:
                return woken

        fifo_error: Optional[str] = None
        if HAS_FIFO:
            for fifo_path in _fifo_candidates(agent_id, session_id):
                res = _ring_fifo(fifo_path)
                if res is not None:
                    if res.pushed:
                        return res
                    fifo_error = res.error
        else:
            fifo_error = "FIFO unavailable on this platform"

        spawned = _spawn_via_conversation_service(agent_info, message_content)
        if spawned is not None:
            return spawned

        return DoorbellResult(
            ok=base.ok,
            pushed=False,
            method="file",
            error=fifo_error,
        )
