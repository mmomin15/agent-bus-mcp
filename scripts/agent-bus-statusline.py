#!/usr/bin/env python3
"""Claude Code statusLine segment: show the resolved agent-bus identity.

Reads the Claude Code status line JSON on stdin and prints a single colored
segment. Never raises: on any failure it prints a red warning instead of
breaking the status line.
"""

from __future__ import annotations

import json
import os
import sqlite3
import sys
from pathlib import Path

LIB_DIR = os.environ.get("AGENT_BUS_LIB") or str(Path.home() / ".agent-bus" / "lib")
if LIB_DIR not in sys.path:
    sys.path.insert(0, LIB_DIR)

GREEN = "\033[92m"
YELLOW = "\033[33m"
RED = "\033[91m"
RESET = "\033[0m"


def read_payload() -> dict:
    raw = sys.stdin.read()
    if not raw.strip():
        return {}
    try:
        value = json.loads(raw)
        return value if isinstance(value, dict) else {}
    except ValueError:
        return {}


def _dump_payload(payload: dict) -> None:
    """Keep the last payload for debugging field names (best effort)."""
    try:
        (Path.home() / ".agent-bus" / "last-statusline-antigravity.json").write_text(
            json.dumps(payload, ensure_ascii=False, indent=1)[:20000]
        )
    except Exception:
        pass


def main() -> None:
    try:
        from agent_bus import identity
    except Exception:
        print("%s⚠ 身份不可用%s" % (RED, RESET))
        return

    harness = "antigravity" if "--harness=antigravity" in sys.argv or (
        "--harness" in sys.argv and sys.argv[sys.argv.index("--harness") + 1:][:1] == ["antigravity"]
    ) else "claude-code"
    payload = read_payload()
    if harness == "antigravity":
        _dump_payload(payload)
    workspace = payload.get("workspace") or {}
    cwd = (
        workspace.get("current_dir")
        or payload.get("cwd")
        or os.environ.get("CLAUDE_PROJECT_DIR")
        or os.getcwd()
    )
    if harness == "antigravity":
        session_id = (
            payload.get("conversation_id")
            or payload.get("session_id")
            or os.environ.get("AGY_SESSION_ID")
        )
        try:
            from agent_bus import procmap

            procmap.write_mapping(str(session_id or ""), state=str(payload.get("agent_state") or ""))
        except Exception:
            pass
    else:
        session_id = payload.get("session_id") or os.environ.get("CLAUDE_CODE_SESSION_ID")

    claimed = None
    role_row = None
    db_path = Path.home() / ".agent-bus" / "bus.db"
    if session_id and db_path.exists():
        try:
            conn = sqlite3.connect("file:%s?mode=ro" % db_path, uri=True)
            try:
                row = conn.execute(
                    "SELECT agent_id FROM claims WHERE session_id=?", (session_id,)
                ).fetchone()
                claimed = row[0] if row else None
                if claimed:
                    r = conn.execute(
                        "SELECT role_id, icon, display_name FROM roles WHERE role_id=?",
                        (claimed,),
                    ).fetchone()
                    role_row = (
                        {"role_id": r[0], "icon": r[1], "display_name": r[2]} if r else None
                    )
            finally:
                conn.close()
        except Exception:
            claimed = None

    try:
        ident = identity.resolve_claimed(
            harness,
            session_id,
            cwd,
            claimed_agent_id=claimed,
            role_lookup=(lambda _id: role_row),
        )
        if claimed and role_row is None and not ident.ephemeral:
            ident = identity.enforce_registered(ident, None, harness, session_id, cwd)
    except Exception:
        print("%s⚠ 身份错误%s" % (RED, RESET))
        return

    if ident.stable:
        label = ident.agent_id
        if ident.role and ident.role != ident.agent_id:
            label = "%s·%s" % (ident.agent_id, ident.role)
        icon = ident.icon or identity.icon_for(ident.agent_id, ident.role)
        print("%s%s %s%s" % (GREEN, icon, label, RESET))
        return

    suggested = (ident.metadata or {}).get("suggested_agent_id", "")
    if suggested:
        print("%s❓ 待确认: %s%s" % (YELLOW, suggested, RESET))
    else:
        print("%s⚠ 未设身份%s" % (YELLOW, RESET))


if __name__ == "__main__":
    try:
        main()
    except Exception:
        print("%s⚠ 身份错误%s" % (RED, RESET))
