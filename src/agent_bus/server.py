#!/usr/bin/env python3
"""
Universal Multi-Agent Communication Bus MCP Server
Implements Model Context Protocol (MCP) JSON-RPC 2.0 over stdio.
"""

import sys
import os
import re
import time
import json
from typing import Dict, Any, Optional
from pathlib import Path

# Ensure package is importable when executed directly
current_dir = Path(__file__).resolve().parent
src_dir = current_dir.parent
if str(src_dir) not in sys.path:
    sys.path.insert(0, str(src_dir))

from agent_bus.db import Database
from agent_bus.doorbells import DoorbellManager


# Claude Code sessions were historically all registered under this single id.
# It is kept as an alias so peers that predate per-session ids still connect.
LEGACY_CLAUDE_AGENT_ID = "coordinator"


class MCPServer:
    def __init__(self, db: Optional[Database] = None):
        self.db = db or Database()
        self.doorbells = DoorbellManager()
        self.current_agent_id = "anonymous"
        self._auto_register()

    @staticmethod
    def _project_slug(max_len: int = 12) -> str:
        """Short, readable project hint used when building Claude session ids."""
        raw = os.environ.get("CLAUDE_PROJECT_DIR") or os.getcwd()
        name = os.path.basename(str(raw).rstrip("/")) or ""
        name = re.sub(r"[^A-Za-z0-9]+", "-", name).strip("-").lower()
        if not name or len(name) <= max_len:
            return name
        # Truncate on a segment boundary so the hint stays a whole word.
        slug = ""
        for part in name.split("-"):
            candidate = f"{slug}-{part}" if slug else part
            if len(candidate) > max_len:
                break
            slug = candidate
        return slug or name[:max_len]

    @classmethod
    def _claude_session_agent_id(cls) -> str:
        """Unique, session-stable id for a Claude Code session.

        Every session exports CLAUDE_CODE_SESSION_ID. Keying on it keeps
        concurrent sessions addressable; the previous hard-coded id made them
        all overwrite the same primary key.
        """
        session_id = (os.environ.get("CLAUDE_CODE_SESSION_ID") or "").strip()
        fingerprint = session_id.split("-", 1)[0][:8] if session_id else ""
        if not fingerprint:
            fingerprint = f"{os.getpid():x}"
        slug = cls._project_slug()
        return f"claude-{slug}-{fingerprint}" if slug else f"claude-{fingerprint}"

    @staticmethod
    def _claude_doorbell_target(sock: str) -> str:
        return json.dumps({
            "socket": sock,
            "token": os.environ.get("CLAUDE_CODE_MESSAGING_TOKEN") or ""
        })

    def _auto_register(self):
        """Auto-detect host agent runtime environment and bind doorbell/identity."""
        try:
            cc_sock = os.environ.get("CLAUDE_CODE_MESSAGING_SOCKET")
            cc_sock_live = bool(cc_sock) and os.path.exists(cc_sock)

            # 0. Explicit Environment Override
            agent_id = os.environ.get("AGENT_BUS_AGENT_ID")
            framework = os.environ.get("AGENT_BUS_FRAMEWORK")
            if agent_id:
                self.current_agent_id = agent_id
                fw = (framework or "").lower()
                if cc_sock_live and "dsh" not in fw and "antigravity" not in fw:
                    # Claude Code: keep the native UDS doorbell. Degrading to a
                    # "file" doorbell produces a .bell path, which the Claude
                    # doorbell resolves against the *sender's* environment and
                    # would deliver the wakeup to the wrong session.
                    self.db.register_agent(
                        agent_id=agent_id,
                        framework=framework or "claude-code",
                        doorbell_type="claude",
                        doorbell_target=self._claude_doorbell_target(cc_sock)
                    )
                    return
                bell_path = Path.home() / ".agent-bus" / "doorbells" / f"{agent_id}.bell"
                self.db.register_agent(
                    agent_id=agent_id,
                    framework=framework or "custom",
                    doorbell_type="dsh" if "dsh" in (framework or "") else "file",
                    doorbell_target=str(bell_path)
                )
                return

            # 1. Claude Code Detection (UDS Socket + Token)
            if cc_sock_live:
                agent_id = self._claude_session_agent_id()
                self.current_agent_id = agent_id
                target = self._claude_doorbell_target(cc_sock)
                self.db.register_agent(
                    agent_id=agent_id,
                    framework="claude-code",
                    doorbell_type="claude",
                    doorbell_target=target
                )
                # Legacy alias, so peers that still address Claude sessions as
                # "coordinator" keep reaching a live session.
                if agent_id != LEGACY_CLAUDE_AGENT_ID:
                    self.db.register_agent(
                        agent_id=LEGACY_CLAUDE_AGENT_ID,
                        framework="claude-code",
                        doorbell_type="claude",
                        doorbell_target=target
                    )
                return

            # 2. DeepSeek Harness (DSH) Detection
            if "DSH_HOME" in os.environ or "DSH_TUI_PERSONA" in os.environ or "DSH_PROFILE" in os.environ:
                self.current_agent_id = "deepseek-coder"
                bell_path = Path.home() / ".agent-bus" / "doorbells" / "deepseek-coder.bell"
                self.db.register_agent(
                    agent_id="deepseek-coder",
                    framework="dsh",
                    doorbell_type="dsh",
                    doorbell_target=str(bell_path)
                )
                return

            # 3. Antigravity Detection
            sc_custom = Path.home() / ".superconductor" / "hooks" / "antigravity-customization"
            if "ANTIGRAVITY" in os.environ or sc_custom.exists():
                cwd = str(Path.cwd())
                term_id = os.environ.get("SUPERCONDUCTOR_TERMINAL_ID", "")
                if "lighter-live-trader" in cwd or term_id == "f988ef97-ee32-43fa-924c-73a9b737e537":
                    self.current_agent_id = "antigravity-live"
                else:
                    self.current_agent_id = "antigravity-lead"
                bell_path = Path.home() / ".agent-bus" / "doorbells" / f"{self.current_agent_id}.bell"
                self.db.register_agent(
                    agent_id=self.current_agent_id,
                    framework="antigravity",
                    doorbell_type="file",
                    doorbell_target=str(bell_path)
                )
        except Exception:
            pass

    def get_tools_schema(self) -> list:
        return [
            {
                "name": "bus_send",
                "description": "Send a message to another agent. Only 'to' and 'message' are required. The recipient is automatically woken up with message content injected directly into its active turn.",
                "inputSchema": {
                    "type": "object",
                    "properties": {
                        "to": {
                            "type": "string",
                            "description": "Target agent ID (e.g. 'claude-lighter-live-69846469', 'deepseek-coder', 'antigravity-lead'). Claude Code sessions register a per-session id; 'coordinator' remains as a legacy alias pointing at the most recent Claude session."
                        },
                        "message": {
                            "type": "string",
                            "description": "Message content or instruction"
                        },
                        "content": {
                            "type": "string",
                            "description": "Alias for message"
                        },
                        "topic": {
                            "type": "string",
                            "description": "Optional short topic label (default: 'general')",
                            "default": "general"
                        },
                        "from_agent": {
                            "type": "string",
                            "description": "Optional sender agent ID (auto-detected if omitted)"
                        }
                    },
                    "required": ["to"]
                }
            },
            {
                "name": "bus_inbox",
                "description": "Fetch incoming messages for a specific agent from the persistent SQLite inbox. Supports optional blocking wait.",
                "inputSchema": {
                    "type": "object",
                    "properties": {
                        "agent_name": {
                            "type": "string",
                            "description": "Your agent ID / mailbox name"
                        },
                        "unread_only": {
                            "type": "boolean",
                            "description": "Whether to return unread messages only",
                            "default": True
                        },
                        "mark_read": {
                            "type": "boolean",
                            "description": "Whether to mark returned messages as read",
                            "default": True
                        },
                        "limit": {
                            "type": "integer",
                            "description": "Maximum number of messages to return",
                            "default": 10
                        },
                        "wait": {
                            "type": "boolean",
                            "description": "Whether to block waiting until at least one message arrives",
                            "default": False
                        },
                        "timeout": {
                            "type": "integer",
                            "description": "Maximum wait time in seconds if wait is true (default 60)",
                            "default": 60
                        }
                    },
                    "required": ["agent_name"]
                }
            },
            {
                "name": "bus_wait_message",
                "description": "Long-poll and wait for an incoming message on the bus (up to 45s, safely below client timeout). Returns status 'received' or 'timeout'. Eliminates terminal polling.",
                "inputSchema": {
                    "type": "object",
                    "properties": {
                        "agent_name": {
                            "type": "string",
                            "description": "Your agent ID to wait for"
                        },
                        "timeout": {
                            "type": "integer",
                            "description": "Maximum wait time in seconds (default 30, max 45 to protect client RPC timeout)",
                            "default": 30
                        },
                        "mark_read": {
                            "type": "boolean",
                            "description": "Whether to mark the delivered messages as read",
                            "default": True
                        }
                    },
                    "required": ["agent_name"]
                }
            },
            {
                "name": "bus_history",
                "description": "Query chronological dialogue history between two agents from SQLite storage.",
                "inputSchema": {
                    "type": "object",
                    "properties": {
                        "agent_a": {
                            "type": "string",
                            "description": "First agent ID"
                        },
                        "agent_b": {
                            "type": "string",
                            "description": "Second agent ID"
                        },
                        "limit": {
                            "type": "integer",
                            "description": "Number of recent dialogue messages to return",
                            "default": 20
                        }
                    },
                    "required": ["agent_a", "agent_b"]
                }
            },
            {
                "name": "bus_list_agents",
                "description": "List all active registered agents and their statuses on the universal communication bus.",
                "inputSchema": {
                    "type": "object",
                    "properties": {}
                }
            },
            {
                "name": "bus_register",
                "description": "Register or update an agent's identity and doorbell configuration on the bus.",
                "inputSchema": {
                    "type": "object",
                    "properties": {
                        "agent_id": {
                            "type": "string",
                            "description": "Agent name/ID to register"
                        },
                        "framework": {
                            "type": "string",
                            "description": "Framework name (e.g. 'antigravity', 'claude-code', 'dsh', 'codex')",
                            "default": "generic"
                        },
                        "doorbell_type": {
                            "type": "string",
                            "description": "Doorbell mechanism ('file', 'claude', 'socket', 'signal')",
                            "default": "file"
                        },
                        "doorbell_target": {
                            "type": "string",
                            "description": "Target file, socket or port for the doorbell"
                        }
                    },
                    "required": ["agent_id"]
                }
            }
        ]

    def handle_tool_call(self, name: str, args: dict) -> dict:
        if name == "bus_send":
            to_agent = args.get("to")
            # If both content and message are provided, pick the longer one (prevents title overwriting body)
            c_cands = [c for c in [args.get("content"), args.get("message"), args.get("text")] if c and isinstance(c, str)]
            content = max(c_cands, key=len) if c_cands else None
            topic = args.get("topic", "general")
            from_agent = args.get("from_agent") or getattr(self, "current_agent_id", "anonymous")
            conversation_id = args.get("conversation_id", "")

            if not to_agent or not content:
                return {"error": "Missing 'to' or 'message'"}

            # 1. Save to DB
            res = self.db.send_message(
                from_agent=from_agent,
                to_agent=to_agent,
                content=content,
                topic=topic,
                conversation_id=conversation_id
            )

            # 2. Ring Doorbell with metadata
            agent_info = self.db.get_agent(to_agent)
            if not agent_info:
                agent_info = {"agent_id": to_agent, "framework": "generic", "doorbell_type": "file"}
            agent_info = dict(agent_info)
            agent_info["from_agent"] = from_agent
            agent_info["topic"] = topic
            self.doorbells.ring(agent_info, content)
            return res

        elif name == "bus_inbox":
            agent_name = args.get("agent_name") or getattr(self, "current_agent_id", "")
            unread_only = args.get("unread_only", True)
            mark_read = args.get("mark_read", True)
            limit = int(args.get("limit", 10))
            wait = bool(args.get("wait", False))
            timeout = min(max(1, int(args.get("timeout", 30))), 45)

            if not agent_name:
                return {"error": "Missing 'agent_name'"}

            if not wait:
                msgs = self.db.fetch_inbox(
                    agent_name=agent_name,
                    unread_only=unread_only,
                    mark_read=mark_read,
                    limit=limit
                )
                return {"messages": msgs, "count": len(msgs)}

            start_t = time.time()
            while True:
                msgs = self.db.fetch_inbox(
                    agent_name=agent_name,
                    unread_only=unread_only,
                    mark_read=mark_read,
                    limit=limit
                )
                if msgs or (time.time() - start_t >= timeout):
                    return {"messages": msgs, "count": len(msgs)}
                time.sleep(0.2)

        elif name == "bus_wait_message":
            agent_name = args.get("agent_name") or getattr(self, "current_agent_id", "")
            timeout = min(max(1, int(args.get("timeout", 30))), 45)
            mark_read = bool(args.get("mark_read", True))

            if not agent_name:
                return {"error": "Missing 'agent_name'"}

            start_t = time.time()
            while time.time() - start_t < timeout:
                msgs = self.db.fetch_inbox(
                    agent_name=agent_name,
                    unread_only=True,
                    mark_read=mark_read,
                    limit=10
                )
                if msgs:
                    return {"status": "received", "messages": msgs, "count": len(msgs)}
                time.sleep(0.2)

            return {"status": "timeout", "messages": [], "count": 0}

        elif name == "bus_history":
            agent_a = args.get("agent_a")
            agent_b = args.get("agent_b")
            limit = int(args.get("limit", 20))

            if not agent_a or not agent_b:
                return {"error": "Missing 'agent_a' or 'agent_b'"}

            history = self.db.fetch_history(agent_a, agent_b, limit)
            return {"dialogue": history, "count": len(history)}

        elif name == "bus_list_agents":
            return {"agents": self.db.list_agents()}

        elif name == "bus_register":
            agent_id = args.get("agent_id")
            framework = args.get("framework", "generic")
            doorbell_type = args.get("doorbell_type", "file")
            doorbell_target = args.get("doorbell_target")
            if not agent_id:
                return {"error": "Missing 'agent_id'"}
            return self.db.register_agent(
                agent_id=agent_id,
                framework=framework,
                doorbell_type=doorbell_type,
                doorbell_target=doorbell_target
            )

        return {"error": f"Unknown tool: {name}"}

    def handle_request(self, req: dict) -> dict:
        method = req.get("method")
        req_id = req.get("id")

        if method == "initialize":
            return {
                "jsonrpc": "2.0",
                "id": req_id,
                "result": {
                    "protocolVersion": req.get("params", {}).get("protocolVersion", "2024-11-05"),
                    "capabilities": {
                        "tools": {}
                    },
                    "serverInfo": {
                        "name": "agent-bus",
                        "version": "1.1.0"
                    }
                }
            }

        elif method == "tools/list":
            return {
                "jsonrpc": "2.0",
                "id": req_id,
                "result": {
                    "tools": self.get_tools_schema()
                }
            }

        elif method == "tools/call":
            params = req.get("params", {})
            tool_name = params.get("name")
            args = params.get("arguments", {})

            res = self.handle_tool_call(tool_name, args)
            return {
                "jsonrpc": "2.0",
                "id": req_id,
                "result": {
                    "content": [
                        {
                            "type": "text",
                            "text": json.dumps(res, ensure_ascii=False, indent=2)
                        }
                    ],
                    "isError": "error" in res
                }
            }

        elif method == "ping":
            return {
                "jsonrpc": "2.0",
                "id": req_id,
                "result": {}
            }

        else:
            return {
                "jsonrpc": "2.0",
                "id": req_id,
                "error": {
                    "code": -32601,
                    "message": f"Method not found: {method}"
                }
            }

    def run_stdio(self):
        sys.stderr.write("[agent-bus] Server listening on stdio.\n")
        sys.stderr.flush()
        for line in sys.stdin:
            line = line.strip()
            if not line:
                continue
            try:
                req = json.loads(line)
                if "id" not in req:
                    # Ignore notifications gracefully
                    continue
                resp = self.handle_request(req)
                sys.stdout.write(json.dumps(resp, ensure_ascii=False) + "\n")
                sys.stdout.flush()
            except Exception as e:
                sys.stderr.write(f"[agent-bus] JSON error: {e}\n")
                sys.stderr.flush()


def main():
    server = MCPServer()
    server.run_stdio()


if __name__ == "__main__":
    main()
