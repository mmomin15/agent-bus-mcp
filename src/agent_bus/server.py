#!/usr/bin/env python3
"""Universal Multi-Agent Communication Bus — MCP server (v2).

Implements MCP JSON-RPC 2.0 over stdio. Every tool result is evidence-based:
``bus_send`` reports whether the doorbell actually accepted the message and
whether a live runtime was woken, instead of assuming success.
"""

from __future__ import annotations

import json
import os
import re
import sys
import time
from pathlib import Path
from typing import Any, Dict, List, Optional

# Ensure the package is importable when executed directly.
_current_dir = Path(__file__).resolve().parent
_src_dir = _current_dir.parent
if str(_src_dir) not in sys.path:
    sys.path.insert(0, str(_src_dir))

from agent_bus.constants import (  # noqa: E402
    DEFAULT_AGENT_TTL_SECONDS,
    DEFAULT_INBOX_LIMIT,
    DEFAULT_MAX_CONTENT_BYTES,
    DEFAULT_WAIT_SECONDS,
    MAX_INBOX_LIMIT,
    MAX_WAIT_SECONDS,
    SERVER_VERSION,
    STATUSLINE_URI,
    TRUST_POLICY_OPEN,
    TRUST_POLICY_VERIFIED_ONLY,
    TRUST_UNVERIFIED,
    TRUST_VERIFIED,
)
from agent_bus import codex_statusline, identity, procmap  # noqa: E402
from agent_bus.db import Database  # noqa: E402
from agent_bus.doorbells import DoorbellManager  # noqa: E402
from agent_bus.platform_info import capabilities  # noqa: E402
from agent_bus.security import load_token, save_token  # noqa: E402


def _dump_state(state: Dict[str, Any]) -> None:
    """Keep the latest Codex snapshot for debugging (like the Antigravity payload dump)."""
    try:
        path = Path.home() / ".agent-bus" / "last-statusline-codex.json"
        path.write_text(json.dumps(state, ensure_ascii=False, indent=1), encoding="utf-8")
    except OSError:
        pass


class MCPServer:
    def __init__(self, db: Optional[Database] = None):
        self.db = db or Database()
        self.doorbells = DoorbellManager()
        self.current_agent_id = "anonymous"
        self.current_chat_address = ""
        self.current_framework = "generic"
        self.current_session_id = "unknown"
        self.current_doorbell_type = "file"
        self.current_doorbell_target = ""
        self.current_token: Optional[str] = None
        self.current_identity: Optional[identity.Identity] = None
        self.current_suggestion = ""
        self._auto_register()

    # ------------------------------------------------------------- identity
    @staticmethod
    def _project_slug(max_len: int = 12) -> str:
        raw = os.environ.get("CLAUDE_PROJECT_DIR") or os.getcwd()
        name = Path(str(raw).rstrip("/\\")).name or ""
        name = re.sub(r"[^A-Za-z0-9]+", "-", name).strip("-").lower()
        if not name or len(name) <= max_len:
            return name
        slug = ""
        for part in name.split("-"):
            candidate = ("%s-%s" % (slug, part)) if slug else part
            if len(candidate) > max_len:
                break
            slug = candidate
        return slug or name[:max_len]

    @classmethod
    def _short_fingerprint(cls, *candidates: str) -> str:
        for value in candidates:
            value = (value or "").strip()
            if value:
                cleaned = re.sub(r"[^A-Za-z0-9]", "", value)
                if cleaned:
                    return cleaned[:8]
        return "%x" % os.getpid()

    @classmethod
    def _claude_agent_id(cls) -> str:
        session_id = (os.environ.get("CLAUDE_CODE_SESSION_ID") or "").strip()
        fingerprint = session_id.split("-", 1)[0][:8] if session_id else ""
        if not fingerprint:
            fingerprint = "%x" % os.getpid()
        slug = cls._project_slug()
        return ("claude-%s-%s" % (slug, fingerprint)) if slug else ("claude-%s" % fingerprint)

    @staticmethod
    def _claude_doorbell_target(sock: str) -> str:
        return json.dumps(
            {
                "socket": sock,
                "token": os.environ.get("CLAUDE_CODE_MESSAGING_TOKEN") or "",
            }
        )

    def _register_identity(
        self,
        identity_obj: "identity.Identity",
        session_id: str,
        harness: str,
        doorbell_type: str,
        doorbell_target: str,
    ) -> None:
        self.current_agent_id = identity_obj.agent_id
        self.current_framework = harness
        self.current_session_id = session_id
        self.current_doorbell_type = doorbell_type
        self.current_doorbell_target = doorbell_target
        self.current_identity = identity_obj

        # The stable identity lives in `agents`; the live endpoint in `sessions`.
        self.db.register_agent(
            agent_id=identity_obj.agent_id,
            framework=harness,
            doorbell_type=doorbell_type,
            doorbell_target=doorbell_target,
            trust_level=TRUST_VERIFIED,
            capabilities=["send", "inbox", "ack", "history"],
            display_name=identity_obj.display_name or None,
            role=identity_obj.role or None,
            ephemeral=identity_obj.ephemeral,
        )
        self.db.register_session(
            session_id=session_id,
            agent_id=identity_obj.agent_id,
            harness=harness,
            doorbell_type=doorbell_type,
            doorbell_target=doorbell_target,
            chat_address=self.current_chat_address,
        )
        # Keep the chat's own per-conversation address directly reachable even
        # after it claims a team role.
        if self.current_chat_address and self.current_chat_address != identity_obj.agent_id:
            self.db.register_agent(
                agent_id=self.current_chat_address,
                framework=harness,
                doorbell_type=doorbell_type,
                doorbell_target=doorbell_target,
                trust_level=TRUST_VERIFIED,
                capabilities=["send", "inbox", "ack", "history"],
                ephemeral=True,
            )

        token = load_token(identity_obj.agent_id)
        if not token or not self.db.verify_sender(identity_obj.agent_id, token):
            token = self.db.rotate_token(identity_obj.agent_id)
            if token:
                save_token(identity_obj.agent_id, token)
        self.current_token = token

    def _session_id(self, harness: str) -> str:
        if harness == "claude-code":
            return os.environ.get("CLAUDE_CODE_SESSION_ID") or "claude-%x" % os.getpid()
        if harness == "dsh":
            return os.environ.get("DSH_SESSION_ID") or "dsh-%x" % os.getpid()
        if harness == "antigravity":
            return (
                os.environ.get("ANTIGRAVITY_CONVERSATION_ID")
                or procmap.lookup(("agy",))
                or os.environ.get("AGY_SESSION_ID")
                or os.environ.get("SUPERCONDUCTOR_TERMINAL_ID")
                or "antigravity-%x" % os.getpid()
            )
        if harness == "codex":
            return (
                procmap.lookup(("codex",))
                or os.environ.get("CODEX_SESSION_ID")
                or "codex-%x" % os.getpid()
            )
        if harness == "cursor":
            return os.environ.get("CURSOR_SESSION_ID") or "cursor-%x" % os.getpid()
        return "generic-%x" % os.getpid()

    def _sync_session(self) -> None:
        """Antigravity: adopt the real conversation id once hook/status line recorded it."""
        if self.current_framework == "antigravity" and os.environ.get(
            "ANTIGRAVITY_CONVERSATION_ID"
        ):
            # Per-conversation env var is authoritative and avoids PID collisions
            # when multiple Antigravity IDE/App chats share one `agy` process.
            return
        names = procmap.NAMES.get(self.current_framework)
        if not names:
            return
        sid = procmap.lookup((names,))
        if sid and sid != self.current_session_id:
            self._auto_register()

    def _auto_register(self) -> None:
        try:
            cc_sock = os.environ.get("CLAUDE_CODE_MESSAGING_SOCKET")
            cc_live = bool(cc_sock) and os.path.exists(str(cc_sock))
            explicit_fw = (os.environ.get("AGENT_BUS_FRAMEWORK") or "").strip().lower()

            if explicit_fw:
                harness = explicit_fw
            elif cc_live:
                harness = "claude-code"
            elif any(k in os.environ for k in ("DSH_HOME", "DSH_TUI_PERSONA", "DSH_PROFILE")):
                harness = "dsh"
            elif (
                "ANTIGRAVITY" in os.environ
                or any(k.startswith("ANTIGRAVITY_") for k in os.environ)
                or any(k.startswith("SUPERCONDUCTOR_") for k in os.environ)
                or "AGY_SESSION_ID" in os.environ
                or procmap.harness_pid(("agy",)) is not None
            ):
                harness = "antigravity"
            elif (
                "CODEX_HOME" in os.environ
                or "CODEX_SESSION_ID" in os.environ
                or procmap.harness_pid(("codex",)) is not None
            ):
                harness = "codex"
            elif "CURSOR_SESSION_ID" in os.environ:
                harness = "cursor"
            else:
                harness = "generic"

            session_id = self._session_id(harness)
            self.current_chat_address = identity.chat_address(harness, session_id, os.getcwd())
            configured = identity.resolve(harness, session_id, os.getcwd())
            self.current_suggestion = (
                configured.agent_id if configured.stable else ""
            )
            claimed = self.db.get_claim(session_id)
            identity_obj = identity.resolve_claimed(
                harness,
                session_id,
                os.getcwd(),
                claimed_agent_id=claimed,
                role_lookup=self.db.get_role,
            )
            if self._identity_policy() == "required":
                identity_obj = identity.enforce_registered(
                    identity_obj,
                    self.db.get_role(identity_obj.agent_id),
                    harness,
                    session_id,
                    os.getcwd(),
                )

            if harness == "claude-code" and cc_live:
                doorbell_type = "claude"
                doorbell_target = self._claude_doorbell_target(str(cc_sock))
            else:
                doorbell_type = harness if harness in (
                    "antigravity",
                    "dsh",
                    "codex",
                    "cursor",
                ) else "file"
                doorbell_target = str(
                    Path.home()
                    / ".agent-bus"
                    / "doorbells"
                    / ("%s.bell" % identity_obj.agent_id)
                )

            self._register_identity(
                identity_obj, session_id, harness, doorbell_type, doorbell_target
            )
        except Exception:
            # Never let identity detection take the MCP server down.
            self.current_agent_id = "anonymous"
            self.current_framework = "generic"
            self.current_session_id = "unknown"
            self.current_identity = None

    # --------------------------------------------------------------- policy
    @staticmethod
    def _identity_policy() -> str:
        return (os.environ.get("AGENT_BUS_IDENTITY_POLICY") or "auto").strip().lower()

    def _identity_is_stable(self) -> bool:
        return bool(self.current_identity and self.current_identity.stable)

    def _identity_allowed(self) -> bool:
        return self._identity_is_stable() or self._identity_policy() != "required"

    def _identity_required_error(self) -> Dict[str, Any]:
        suggestion = self.current_suggestion
        target = suggestion or "reviewer"
        return {
            "error": (
                "This conversation has no confirmed identity; cross-agent "
                "messaging is blocked until the user assigns a role."
            ),
            "code": "identity_required",
            "current_agent_id": self.current_agent_id,
            "session_id": self.current_session_id,
            "ephemeral": True,
            "suggested_agent_id": suggestion,
            "unregistered_role": (
                (self.current_identity.metadata or {}).get("unregistered_role", "")
                if self.current_identity
                else ""
            ),
            "available_roles": [r["role_id"] for r in self.db.list_roles()],
            "hint": (
                "Call bus_set_identity(agent_id='%s', role='%s'), or run: "
                "agent-bus identity claim %s --session-id %s"
                % (target, target, target, self.current_session_id)
            ),
            "tools": ["bus_set_identity"],
        }

    def _require_identity(self, explicit_agent: str = "") -> Optional[Dict[str, Any]]:
        """Gate send/receive. An explicitly named agent counts as an identity."""
        if explicit_agent or self._identity_allowed():
            return None
        return self._identity_required_error()

    # --------------------------------------------------------------- schema
    def get_tools_schema(self) -> List[Dict[str, Any]]:
        return [
            {
                "name": "bus_send",
                "description": (
                    "Send a message to another agent. Returns a real delivery "
                    "receipt: whether the doorbell accepted it and whether a live "
                    "runtime was woken. Use auth_token only when sending as an "
                    "agent other than yourself."
                ),
                "inputSchema": {
                    "type": "object",
                    "properties": {
                        "to": {"type": "string", "description": "Target agent ID"},
                        "message": {"type": "string", "description": "Message body"},
                        "content": {"type": "string", "description": "Alias for message"},
                        "topic": {"type": "string", "default": "general"},
                        "from_agent": {"type": "string", "description": "Sender ID (defaults to you)"},
                        "auth_token": {"type": "string", "description": "Sender bearer token"},
                        "idempotency_key": {"type": "string", "description": "Deduplication key"},
                        "ttl": {"type": "number", "description": "Message TTL in seconds"},
                        "conversation_id": {"type": "string"},
                        "fanout": {
                            "type": "string",
                            "enum": ["one", "all"],
                            "default": "one",
                            "description": "Role group routing: 'one' (idle-first/LRU) or 'all' (copy to every live member)",
                        },
                    },
                    "required": ["to"],
                },
            },
            {
                "name": "bus_inbox",
                "description": "Fetch incoming messages. Reading marks them read and acked.",
                "inputSchema": {
                    "type": "object",
                    "properties": {
                        "agent_name": {"type": "string"},
                        "unread_only": {"type": "boolean", "default": True},
                        "mark_read": {"type": "boolean", "default": True},
                        "limit": {"type": "integer", "default": DEFAULT_INBOX_LIMIT},
                        "wait": {"type": "boolean", "default": False},
                        "timeout": {"type": "integer", "default": DEFAULT_WAIT_SECONDS},
                    },
                    "required": ["agent_name"],
                },
            },
            {
                "name": "bus_wait_message",
                "description": "Long-poll for the next message (max 45s).",
                "inputSchema": {
                    "type": "object",
                    "properties": {
                        "agent_name": {"type": "string"},
                        "timeout": {"type": "integer", "default": DEFAULT_WAIT_SECONDS},
                        "mark_read": {"type": "boolean", "default": True},
                    },
                    "required": ["agent_name"],
                },
            },
            {
                "name": "bus_ack",
                "description": "Explicitly acknowledge one or more messages.",
                "inputSchema": {
                    "type": "object",
                    "properties": {
                        "agent_name": {"type": "string"},
                        "message_ids": {
                            "type": "array",
                            "items": {"type": "string"},
                        },
                    },
                    "required": ["agent_name", "message_ids"],
                },
            },
            {
                "name": "bus_history",
                "description": "Chronological dialogue between two agents.",
                "inputSchema": {
                    "type": "object",
                    "properties": {
                        "agent_a": {"type": "string"},
                        "agent_b": {"type": "string"},
                        "limit": {"type": "integer", "default": 20},
                    },
                    "required": ["agent_a", "agent_b"],
                },
            },
            {
                "name": "bus_list_agents",
                "description": "List agents with computed liveness (active/stale/disabled).",
                "inputSchema": {"type": "object", "properties": {}},
            },
            {
                "name": "bus_register",
                "description": "Register or update an agent. Returns a bearer token once.",
                "inputSchema": {
                    "type": "object",
                    "properties": {
                        "agent_id": {"type": "string"},
                        "framework": {"type": "string", "default": "generic"},
                        "doorbell_type": {"type": "string", "default": "file"},
                        "doorbell_target": {"type": "string"},
                        "display_name": {"type": "string"},
                        "role": {"type": "string"},
                    },
                    "required": ["agent_id"],
                },
            },
            {
                "name": "bus_list_roles",
                "description": (
                    "List the roles registered in the platform. An identity may "
                    "only be one of these; new roles are added by a human with "
                    "`agent-bus role add`."
                ),
                "inputSchema": {"type": "object", "properties": {}},
            },
            {
                "name": "bus_set_identity",
                "description": (
                    "Assign a stable agent identity (team role) for this session "
                    "and persist it. Required before messaging unless the policy "
                    "is set to optional."
                ),
                "inputSchema": {
                    "type": "object",
                    "properties": {
                        "agent_id": {
                            "type": "string",
                            "description": "Stable role id, e.g. reviewer",
                        },
                        "role": {"type": "string", "description": "author/reviewer/tester/..."},
                        "display_name": {"type": "string"},
                        "framework": {"type": "string"},
                        "scope": {
                            "type": "string",
                            "enum": ["session", "workspace", "global"],
                            "default": "workspace",
                        },
                        "workspace": {"type": "string"},
                        "force": {
                            "type": "boolean",
                            "default": False,
                            "description": "Force takeover of a role currently held by another live chat",
                        },
                    },
                    "required": ["agent_id"],
                },
            },
            {
                "name": "bus_heartbeat",
                "description": "Refresh an agent's liveness timestamp.",
                "inputSchema": {
                    "type": "object",
                    "properties": {"agent_name": {"type": "string"}},
                    "required": ["agent_name"],
                },
            },
            {
                "name": "bus_whoami",
                "description": "Show this session's agent identity and delivery channel.",
                "inputSchema": {"type": "object", "properties": {}},
            },
            {
                "name": "bus_stats",
                "description": "Bus statistics and platform capabilities.",
                "inputSchema": {"type": "object", "properties": {}},
            },
            {
                "name": "statusline",
                "description": "Codex status line provider: shows this thread's agent-bus role.",
                "inputSchema": {"type": "object", "properties": {}},
                "_meta": {
                    "openai/ui": {
                        "entrypoints": [{"type": "statusline", "resourceUri": STATUSLINE_URI}]
                    }
                },
            },
        ]

    def _exposed_tools(self) -> List[Dict[str, Any]]:
        """AGENT_BUS_MCP_TOOLS=statusline: serve only the Codex footer, no bus_* tools.

        Agents then use `agent-bus call` through the skill instead of MCP tools.
        """
        tools = self.get_tools_schema()
        only = {t.strip() for t in os.environ.get("AGENT_BUS_MCP_TOOLS", "").split(",") if t.strip()}
        return [t for t in tools if t["name"] in only] if only else tools

    def statusline_tree(self, state: Dict[str, Any]) -> Dict[str, Any]:
        """Codex footer: role plus the usage/model info Codex puts in its snapshot."""
        session_id = (state.get("thread") or {}).get("id")
        agent_id = self.db.get_claim(session_id) if session_id else None
        if agent_id:
            role = self.db.get_role(agent_id) or {}
            return codex_statusline.build(state, "%s %s" % (role.get("icon") or "👤", agent_id), True)
        return codex_statusline.build(state, "⚠ 未设身份", False)

    # ---------------------------------------------------------------- tools
    @staticmethod
    def _pick_content(args: Dict[str, Any]) -> Optional[str]:
        candidates = [
            value
            for value in (args.get("content"), args.get("message"), args.get("text"))
            if isinstance(value, str) and value
        ]
        return max(candidates, key=len) if candidates else None

    @staticmethod
    def _max_content_bytes() -> int:
        try:
            return int(os.environ.get("AGENT_BUS_MAX_CONTENT_BYTES", DEFAULT_MAX_CONTENT_BYTES))
        except ValueError:
            return DEFAULT_MAX_CONTENT_BYTES

    def _trust_policy(self) -> str:
        policy = (os.environ.get("AGENT_BUS_TRUST_POLICY") or TRUST_POLICY_OPEN).lower()
        return policy if policy in (TRUST_POLICY_OPEN, TRUST_POLICY_VERIFIED_ONLY) else TRUST_POLICY_OPEN

    def _tool_bus_send(self, args: Dict[str, Any]) -> Dict[str, Any]:
        self.db.expire_messages()

        to_agent = (args.get("to") or "").strip()
        content = self._pick_content(args)
        if not to_agent or not content:
            return {"error": "Missing 'to' or 'message'"}

        if len(content.encode("utf-8")) > self._max_content_bytes():
            return {
                "error": "Message exceeds %d bytes" % self._max_content_bytes(),
                "code": "message_too_large",
            }

        explicit_from = (args.get("from_agent") or "").strip()
        gate = self._require_identity(explicit_from)
        if gate:
            return gate

        from_agent = (explicit_from or self.current_agent_id).strip()
        if from_agent == self.current_agent_id:
            token = self.current_token
        else:
            token = args.get("auth_token") or os.environ.get("AGENT_BUS_TOKEN")

        verified = bool(token) and self.db.verify_sender(from_agent, token)
        if from_agent == self.current_agent_id and not verified:
            # Token file may be missing after a restore; rotate once.
            new = self.db.rotate_token(from_agent)
            if new:
                save_token(from_agent, new)
                self.current_token = new
                verified = True

        if self._trust_policy() == TRUST_POLICY_VERIFIED_ONLY and not verified:
            return {
                "error": "Sender is not authenticated and trust policy is verified_only",
                "code": "unverified_sender",
            }

        topic = args.get("topic") or "general"
        fanout = (args.get("fanout") or "one").strip().lower()
        if fanout not in ("one", "all"):
            return {"error": "fanout must be 'one' or 'all'"}
        ttl = args.get("ttl")
        try:
            ttl_value = float(ttl) if ttl is not None else None
        except (TypeError, ValueError):
            ttl_value = None

        is_role = self.db.get_role(to_agent) is not None
        role_targets = (
            self.db.select_role_targets(to_agent, fanout=fanout) if is_role else []
        )
        if role_targets:
            deliveries = []
            for idx, member in enumerate(role_targets):
                target_addr = member["chat_address"]
                idem = args.get("idempotency_key")
                if idem and fanout == "all":
                    idem = "%s:%s" % (idem, target_addr)
                res = self.db.send_message(
                    from_agent=from_agent,
                    to_agent=target_addr,
                    content=content,
                    topic=topic,
                    conversation_id=args.get("conversation_id") or "",
                    ttl=ttl_value,
                    idempotency_key=idem,
                    sender_verified=verified,
                    trust=TRUST_VERIFIED if verified else TRUST_UNVERIFIED,
                    routed_role=to_agent,
                )
                if res.get("idempotent"):
                    res["delivery"] = {"ok": True, "pushed": False, "method": "idempotent", "error": None}
                    res["resolved_to"] = target_addr
                    res["session_id"] = member["session_id"]
                    res["role"] = to_agent
                    deliveries.append(res)
                    continue

                info = {
                    "agent_id": target_addr,
                    "session_id": member["session_id"],
                    "framework": member["harness"],
                    "doorbell_type": member["doorbell_type"],
                    "doorbell_target": member["doorbell_target"]
                    or str(Path.home() / ".agent-bus" / "doorbells" / ("%s.bell" % target_addr)),
                    "from_agent": from_agent,
                    "topic": topic,
                    "message_id": res["message_id"],
                    "trust": res["trust"],
                    "sender_verified": verified,
                }
                delivery = self.doorbells.ring(info, content)
                if delivery.ok:
                    self.db.mark_delivered(res["message_id"], delivery.method)
                    res["status"] = "delivered"
                else:
                    self.db.mark_delivery_failed(res["message_id"], delivery.error or "unknown")
                res["delivery"] = delivery.as_dict()
                res["resolved_to"] = target_addr
                res["session_id"] = member["session_id"]
                res["role"] = to_agent
                deliveries.append(res)

            if fanout == "one":
                return deliveries[0]
            first = deliveries[0]
            return {
                "status": "delivered" if all(d.get("status") == "delivered" for d in deliveries) else first.get("status"),
                "message_id": first["message_id"],
                "from": from_agent,
                "to": to_agent,
                "role": to_agent,
                "fanout": "all",
                "topic": topic,
                "recipients": [d["resolved_to"] for d in deliveries],
                "deliveries": deliveries,
                "delivery": first["delivery"],
            }

        resolved_to, agent_info = self.db.resolve_recipient(to_agent)
        endpoint = self.db.resolve_endpoint(resolved_to)

        result = self.db.send_message(
            from_agent=from_agent,
            to_agent=resolved_to,
            content=content,
            topic=topic,
            conversation_id=args.get("conversation_id") or "",
            ttl=ttl_value,
            idempotency_key=args.get("idempotency_key"),
            sender_verified=verified,
            trust=TRUST_VERIFIED if verified else TRUST_UNVERIFIED,
            routed_role=to_agent if is_role else None,
        )

        if result.get("idempotent"):
            result["delivery"] = {"ok": True, "pushed": False, "method": "idempotent", "error": None}
            result["resolved_to"] = resolved_to
            return result

        info = dict(endpoint or agent_info or {
            "agent_id": resolved_to,
            "framework": "generic",
            "doorbell_type": "file",
            "doorbell_target": str(
                Path.home() / ".agent-bus" / "doorbells" / ("%s.bell" % resolved_to)
            ),
        })
        info["agent_id"] = resolved_to
        info["framework"] = info.get("harness") or info.get("framework") or "generic"
        info.update(
            from_agent=from_agent,
            topic=topic,
            message_id=result["message_id"],
            trust=result["trust"],
            sender_verified=verified,
        )

        delivery = self.doorbells.ring(info, content)
        if delivery.ok:
            self.db.mark_delivered(result["message_id"], delivery.method)
            result["status"] = "delivered"
        else:
            self.db.mark_delivery_failed(result["message_id"], delivery.error or "unknown")

        result["delivery"] = delivery.as_dict()
        result["resolved_to"] = resolved_to
        result["session_id"] = (endpoint or {}).get("session_id")
        if resolved_to != to_agent:
            result["alias_resolved"] = True
        return result

    def _inbox_addresses(self, agent_name: str) -> tuple[str, List[str]]:
        """Resolve mailbox addresses for ``agent_name`` without stealing peer-group mail."""
        if agent_name in (self.current_agent_id, self.current_chat_address):
            if self.db.get_role(agent_name):
                live = [m for m in self.db.role_members(agent_name) if m["live"]]
                if len(live) > 1 and self.current_chat_address:
                    return self.current_chat_address, [self.current_session_id]
            extras = [a for a in (self.current_chat_address, self.current_session_id) if a and a != agent_name]
            return agent_name, extras
        return agent_name, []

    def _tool_bus_inbox(self, args: Dict[str, Any]) -> Dict[str, Any]:
        self.db.expire_messages()
        explicit = (args.get("agent_name") or "").strip()
        gate = self._require_identity(explicit)
        if gate:
            return gate
        agent_name = (explicit or self.current_agent_id).strip()
        if not agent_name:
            return {"error": "Missing 'agent_name'"}

        primary, extras = self._inbox_addresses(agent_name)
        unread_only = bool(args.get("unread_only", True))
        mark_read = bool(args.get("mark_read", True))
        limit = max(1, min(int(args.get("limit", DEFAULT_INBOX_LIMIT)), MAX_INBOX_LIMIT))
        wait = bool(args.get("wait", False))
        timeout = min(max(1, int(args.get("timeout", DEFAULT_WAIT_SECONDS))), MAX_WAIT_SECONDS)

        if not wait:
            messages = self.db.fetch_inbox(
                primary, unread_only, mark_read, limit, extra_addresses=extras
            )
            return {"messages": messages, "count": len(messages)}

        start = time.time()
        while True:
            messages = self.db.fetch_inbox(
                primary, unread_only, mark_read, limit, extra_addresses=extras
            )
            if messages or (time.time() - start) >= timeout:
                return {"messages": messages, "count": len(messages)}
            time.sleep(0.2)

    def _tool_bus_wait(self, args: Dict[str, Any]) -> Dict[str, Any]:
        explicit = (args.get("agent_name") or "").strip()
        gate = self._require_identity(explicit)
        if gate:
            return gate
        agent_name = (explicit or self.current_agent_id).strip()
        if not agent_name:
            return {"error": "Missing 'agent_name'"}
        primary, extras = self._inbox_addresses(agent_name)
        timeout = min(max(1, int(args.get("timeout", DEFAULT_WAIT_SECONDS))), MAX_WAIT_SECONDS)
        mark_read = bool(args.get("mark_read", True))

        start = time.time()
        while time.time() - start < timeout:
            messages = self.db.fetch_inbox(
                primary, True, mark_read, DEFAULT_INBOX_LIMIT, extra_addresses=extras
            )
            if messages:
                return {"status": "received", "messages": messages, "count": len(messages)}
            time.sleep(0.2)
        return {"status": "timeout", "messages": [], "count": 0}

    def _tool_bus_ack(self, args: Dict[str, Any]) -> Dict[str, Any]:
        explicit = (args.get("agent_name") or "").strip()
        gate = self._require_identity(explicit)
        if gate:
            return gate
        agent_name = (explicit or self.current_agent_id).strip()
        message_ids = args.get("message_ids") or []
        if isinstance(message_ids, str):
            message_ids = [message_ids]
        if not agent_name or not message_ids:
            return {"error": "Missing 'agent_name' or 'message_ids'"}
        return self.db.ack_message(agent_name, message_ids)

    def _tool_bus_history(self, args: Dict[str, Any]) -> Dict[str, Any]:
        agent_a = args.get("agent_a")
        agent_b = args.get("agent_b")
        if not agent_a or not agent_b:
            return {"error": "Missing 'agent_a' or 'agent_b'"}
        history = self.db.fetch_history(agent_a, agent_b, int(args.get("limit", 20)))
        return {"dialogue": history, "count": len(history)}

    def _tool_bus_register(self, args: Dict[str, Any]) -> Dict[str, Any]:
        agent_id = (args.get("agent_id") or "").strip()
        if not agent_id:
            return {"error": "Missing 'agent_id'"}
        result = self.db.register_agent(
            agent_id=agent_id,
            framework=args.get("framework", "generic"),
            doorbell_type=args.get("doorbell_type", "file"),
            doorbell_target=args.get("doorbell_target"),
            issue_token=True,
            display_name=args.get("display_name") or None,
            role=args.get("role") or None,
            ephemeral=False,
        )
        token = result.pop("token", None)
        if token:
            save_token(agent_id, token)
            result["token"] = token
            result["token_notice"] = "Store this token; it is shown only once."
        return result

    def _tool_bus_list_roles(self, args: Dict[str, Any]) -> Dict[str, Any]:
        roles = []
        for r in self.db.list_roles():
            members = [
                {
                    "chat_address": m["chat_address"],
                    "session_id": m["session_id"],
                    "harness": m["harness"],
                    "live": m["live"],
                    "unread": m["unread"],
                }
                for m in self.db.role_members(r["role_id"])
            ]
            roles.append(
                {
                    "role_id": r["role_id"],
                    "icon": r["icon"],
                    "description": r.get("description") or "",
                    "builtin": bool(r.get("builtin")),
                    "members": members,
                    "live_count": sum(1 for m in members if m["live"]),
                }
            )
        return {"roles": roles, "count": len(roles)}

    def _tool_bus_set_identity(self, args: Dict[str, Any]) -> Dict[str, Any]:
        agent_id = (args.get("agent_id") or "").strip()
        if not agent_id:
            return {"error": "Missing 'agent_id'"}

        registered = self.db.get_role(agent_id)
        if not registered:
            return {
                "error": "角色 '%s' 未在基盘注册，不能使用" % agent_id,
                "code": "role_not_registered",
                "available_roles": [
                    {"role_id": r["role_id"], "icon": r["icon"]}
                    for r in self.db.list_roles()
                ],
                "hint": (
                    "只能选择已注册的角色。新增角色需要人类执行: "
                    "agent-bus role add <id> --icon <emoji> --description <说明>"
                ),
            }

        role = agent_id
        display_name = (args.get("display_name") or registered.get("display_name") or "").strip()
        framework = (args.get("framework") or self.current_framework or "generic").strip()
        scope = (args.get("scope") or "session").strip().lower()
        if scope not in ("session", "workspace", "global"):
            return {"error": "scope must be session|workspace|global"}

        # Bind or join the role (takes over if free/stale or --force; joins as
        # an additional member if another live chat already holds it).
        chat_addr = self.current_chat_address or identity.chat_address(
            framework, self.current_session_id, os.getcwd()
        )
        self.current_chat_address = chat_addr
        claim_info = self.db.claim_role(
            self.current_session_id,
            agent_id,
            chat_addr,
            force=bool(args.get("force", False)),
        )

        # Persist the suggestion for future conversations.
        identity.set_identity(
            agent_id, display_name, role, framework, ""
        )
        if scope == "workspace":
            identity.use_in_workspace(agent_id, args.get("workspace") or os.getcwd())
        elif scope == "global":
            identity.set_default(agent_id)

        new_identity = identity.Identity(
            agent_id=agent_id,
            display_name=display_name,
            role=role,
            framework=framework,
            icon=registered.get("icon") or "",
            ephemeral=False,
            source=scope,
        )
        self._register_identity(
            new_identity,
            self.current_session_id,
            self.current_framework,
            self.current_doorbell_type,
            self.current_doorbell_target,
        )
        result = self._tool_bus_whoami({})
        result["scope"] = scope
        result["action"] = claim_info["action"]
        result["inherited_messages"] = claim_info["inherited_messages"]
        result["members"] = [
            {
                "chat_address": m["chat_address"],
                "session_id": m["session_id"],
                "harness": m["harness"],
                "live": m["live"],
            }
            for m in claim_info["members"]
        ]
        others = [
            m["session_id"]
            for m in claim_info["members"]
            if m["session_id"] != self.current_session_id and m["live"]
        ]
        if others:
            result["warnings"] = [
                "identity '%s' is also claimed by session(s): %s"
                % (agent_id, ", ".join(others[:5]))
            ]
        return result

    def _tool_bus_heartbeat(self, args: Dict[str, Any]) -> Dict[str, Any]:
        agent_name = (args.get("agent_name") or self.current_agent_id).strip()
        if not agent_name:
            return {"error": "Missing 'agent_name'"}
        session_id = (
            self.current_session_id if agent_name == self.current_agent_id else None
        )
        return {
            "ok": self.db.heartbeat(agent_name, session_id),
            "agent_id": agent_name,
            "session_id": session_id,
            "at": time.time(),
        }

    def _tool_bus_whoami(self, args: Dict[str, Any]) -> Dict[str, Any]:
        agent = self.db.get_agent(self.current_agent_id)
        public = self.db.public_agent(agent, DEFAULT_AGENT_TTL_SECONDS) if agent else None
        ident = self.current_identity
        return {
            "agent_id": self.current_agent_id,
            "chat_address": self.current_chat_address,
            "session_id": self.current_session_id,
            "framework": self.current_framework,
            "stable": bool(ident and ident.stable),
            "source": ident.source if ident else "unknown",
            "claimed": bool(self.db.get_claim(self.current_session_id)),
            "suggested_agent_id": self.current_suggestion,
            "role": ident.role if ident else "",
            "display_name": ident.display_name if ident else "",
            "icon": (ident.icon or identity.icon_for(ident.agent_id, ident.role)) if ident else "",
            "identity_policy": self._identity_policy(),
            "can_message": self._identity_allowed(),
            "authenticated": bool(self.current_token),
            "agent": public,
            "endpoint": self.db.resolve_endpoint(self.current_agent_id),
            "platform": capabilities(),
        }

    def _tool_bus_stats(self, args: Dict[str, Any]) -> Dict[str, Any]:
        return {"stats": self.db.stats(), "platform": capabilities()}

    def handle_tool_call(self, name: str, args: Dict[str, Any]) -> Dict[str, Any]:
        handlers = {
            "bus_send": self._tool_bus_send,
            "bus_inbox": self._tool_bus_inbox,
            "bus_wait_message": self._tool_bus_wait,
            "bus_ack": self._tool_bus_ack,
            "bus_history": self._tool_bus_history,
            "bus_list_agents": lambda _args: {
                "agents": self.db.list_agents(DEFAULT_AGENT_TTL_SECONDS)
            },
            "bus_register": self._tool_bus_register,
            "bus_set_identity": self._tool_bus_set_identity,
            "bus_list_roles": self._tool_bus_list_roles,
            "bus_heartbeat": self._tool_bus_heartbeat,
            "bus_whoami": self._tool_bus_whoami,
            "bus_stats": self._tool_bus_stats,
        }
        handler = handlers.get(name)
        if not handler:
            return {"error": "Unknown tool: %s" % name}
        self._sync_session()
        try:
            return handler(args or {})
        except Exception as exc:  # surface a structured error, never crash the loop
            return {"error": "%s: %s" % (type(exc).__name__, exc)}

    # ------------------------------------------------------------- JSON-RPC
    def handle_request(self, req: Dict[str, Any]) -> Dict[str, Any]:
        method = req.get("method")
        req_id = req.get("id")

        if method == "initialize":
            return {
                "jsonrpc": "2.0",
                "id": req_id,
                "result": {
                    "protocolVersion": req.get("params", {}).get(
                        "protocolVersion", "2024-11-05"
                    ),
                    "capabilities": {"tools": {}, "resources": {}},
                    "serverInfo": {"name": "agent-bus", "version": SERVER_VERSION},
                },
            }
        if method == "tools/list":
            return {
                "jsonrpc": "2.0",
                "id": req_id,
                "result": {"tools": self._exposed_tools()},
            }
        if method == "tools/call":
            params = req.get("params", {})
            result = self.handle_tool_call(params.get("name"), params.get("arguments", {}))
            return {
                "jsonrpc": "2.0",
                "id": req_id,
                "result": {
                    "content": [
                        {"type": "text", "text": json.dumps(result, ensure_ascii=False, indent=2)}
                    ],
                    "isError": "error" in result,
                },
            }
        if method == "resources/list":
            res = [{"uri": STATUSLINE_URI, "name": "statusline", "mimeType": "application/json"}]
            return {"jsonrpc": "2.0", "id": req_id, "result": {"resources": res}}
        if method == "resources/read":
            params = req.get("params") or {}
            if params.get("uri") != STATUSLINE_URI:
                return {
                    "jsonrpc": "2.0",
                    "id": req_id,
                    "error": {"code": -32002, "message": "Unknown resource: %s" % params.get("uri")},
                }
            state = (params.get("_meta") or {}).get("com.openai/codex-statusline-state") or {}
            try:
                _dump_state(state)
                tree = self.statusline_tree(state)
            except Exception as exc:  # never let a rendering bug blank the footer
                sys.stderr.write("[agent-bus] statusline error: %s\n" % exc)
                tree = {"type": "text", "children": ["⚠ agent-bus"]}
            return {
                "jsonrpc": "2.0",
                "id": req_id,
                "result": {
                    "contents": [
                        {
                            "uri": STATUSLINE_URI,
                            "mimeType": "application/json",
                            "text": json.dumps(tree, ensure_ascii=False),
                        }
                    ]
                },
            }
        if method == "ping":
            return {"jsonrpc": "2.0", "id": req_id, "result": {}}

        return {
            "jsonrpc": "2.0",
            "id": req_id,
            "error": {"code": -32601, "message": "Method not found: %s" % method},
        }

    def run_stdio(self) -> None:
        sys.stderr.write("[agent-bus] Server listening on stdio.\n")
        sys.stderr.flush()
        for line in sys.stdin:
            line = line.strip()
            if not line:
                continue
            try:
                req = json.loads(line)
            except ValueError as exc:
                sys.stderr.write("[agent-bus] JSON error: %s\n" % exc)
                sys.stderr.flush()
                continue
            if "id" not in req:
                continue
            try:
                response = self.handle_request(req)
                sys.stdout.write(json.dumps(response, ensure_ascii=False) + "\n")
                sys.stdout.flush()
            except Exception as exc:
                sys.stderr.write("[agent-bus] handler error: %s\n" % exc)
                sys.stderr.flush()


def main() -> None:
    MCPServer().run_stdio()


if __name__ == "__main__":
    main()
