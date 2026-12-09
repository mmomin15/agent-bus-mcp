#!/usr/bin/env python3
"""Command-line interface for agent-bus v2."""

from __future__ import annotations

import argparse
import json
import os
import select
import stat
import sys
import time
from pathlib import Path
from typing import Any, Dict, List, Optional

_current_dir = Path(__file__).resolve().parent
_src_dir = _current_dir.parent
if str(_src_dir) not in sys.path:
    sys.path.insert(0, str(_src_dir))

from agent_bus import identity  # noqa: E402
from agent_bus.constants import (  # noqa: E402
    DEFAULT_AGENT_TTL_SECONDS,
    DEFAULT_INBOX_LIMIT,
    DEFAULT_MAX_CONTENT_BYTES,
    MAX_INBOX_LIMIT,
    TRUST_UNVERIFIED,
    TRUST_VERIFIED,
)
from agent_bus.db import Database  # noqa: E402
from agent_bus.doorbells import DoorbellManager  # noqa: E402
from agent_bus.platform_info import HAS_FIFO, capabilities  # noqa: E402
from agent_bus.security import load_token, save_token  # noqa: E402


def _sender_token(sender: str, explicit: str = "") -> str:
    return explicit or os.environ.get("AGENT_BUS_TOKEN") or (load_token(sender) or "")


def cmd_send(args: argparse.Namespace, db: Database, doorbells: DoorbellManager) -> int:
    content = args.content
    if len(content.encode("utf-8")) > DEFAULT_MAX_CONTENT_BYTES:
        print("❌ Message exceeds %d bytes" % DEFAULT_MAX_CONTENT_BYTES, file=sys.stderr)
        return 2

    token = _sender_token(args.sender, args.auth_token)
    verified = bool(token) and db.verify_sender(args.sender, token)
    if args.require_auth and not verified:
        print("❌ Sender is not authenticated (use `agent-bus register` first)", file=sys.stderr)
        return 3

    fanout = (getattr(args, "fanout", None) or "one").strip().lower()
    is_role = db.get_role(args.to) is not None
    role_targets = db.select_role_targets(args.to, fanout=fanout) if is_role else []
    if role_targets:
        all_ok = True
        for member in role_targets:
            target_addr = member["chat_address"]
            idem = args.idempotency_key
            if idem and fanout == "all":
                idem = "%s:%s" % (idem, target_addr)
            result = db.send_message(
                from_agent=args.sender,
                to_agent=target_addr,
                content=content,
                topic=args.topic,
                conversation_id=args.conv,
                ttl=args.ttl,
                idempotency_key=idem,
                sender_verified=verified,
                trust=TRUST_VERIFIED if verified else TRUST_UNVERIFIED,
                routed_role=args.to,
            )
            if result.get("idempotent"):
                print("ℹ️  Duplicate send (idempotency_key); message #%s already exists." % result["message_id"])
                continue
            info: Dict[str, Any] = {
                "agent_id": target_addr,
                "session_id": member["session_id"],
                "framework": member["harness"],
                "doorbell_type": member["doorbell_type"],
                "doorbell_target": member["doorbell_target"]
                or str(Path.home() / ".agent-bus" / "doorbells" / ("%s.bell" % target_addr)),
                "from_agent": args.sender,
                "topic": args.topic,
                "message_id": result["message_id"],
                "trust": result["trust"],
                "sender_verified": verified,
            }
            delivery = doorbells.ring(info, content)
            if delivery.ok:
                db.mark_delivered(result["message_id"], delivery.method)
                result["status"] = "delivered"
            else:
                db.mark_delivery_failed(result["message_id"], delivery.error or "unknown")
                all_ok = False
            print(
                "✅ #%s [%s] %s -> %s (role=%s) | status=%s | delivery=%s (pushed=%s)"
                % (
                    result["message_id"][:8],
                    args.topic,
                    args.sender,
                    target_addr,
                    args.to,
                    result["status"],
                    delivery.method,
                    delivery.pushed,
                )
            )
            if delivery.error:
                print("   note: %s" % delivery.error)
        return 0 if all_ok else 1

    resolved_to, agent_info = db.resolve_recipient(args.to)
    endpoint = db.resolve_endpoint(resolved_to)  # live session: lets the doorbell wake it
    result = db.send_message(
        from_agent=args.sender,
        to_agent=resolved_to,
        content=content,
        topic=args.topic,
        conversation_id=args.conv,
        ttl=args.ttl,
        idempotency_key=args.idempotency_key,
        sender_verified=verified,
        trust=TRUST_VERIFIED if verified else TRUST_UNVERIFIED,
        routed_role=args.to if is_role else None,
    )

    if result.get("idempotent"):
        print("ℹ️  Duplicate send (idempotency_key); message #%s already exists." % result["message_id"])
        return 0

    info: Dict[str, Any] = dict(endpoint or agent_info or {
        "agent_id": resolved_to,
        "framework": "generic",
        "doorbell_type": "file",
        "doorbell_target": str(Path.home() / ".agent-bus" / "doorbells" / ("%s.bell" % resolved_to)),
    })
    info.update(
        from_agent=args.sender,
        topic=args.topic,
        message_id=result["message_id"],
        trust=result["trust"],
        sender_verified=verified,
    )
    delivery = doorbells.ring(info, content)
    if delivery.ok:
        db.mark_delivered(result["message_id"], delivery.method)
        result["status"] = "delivered"
    else:
        db.mark_delivery_failed(result["message_id"], delivery.error or "unknown")

    if resolved_to != args.to:
        print("ℹ️  Alias '%s' resolved to '%s'" % (args.to, resolved_to))
    print(
        "✅ #%s [%s] %s -> %s | status=%s | delivery=%s (pushed=%s)"
        % (
            result["message_id"][:8],
            args.topic,
            args.sender,
            resolved_to,
            result["status"],
            delivery.method,
            delivery.pushed,
        )
    )
    if delivery.error:
        print("   note: %s" % delivery.error)
    return 0 if delivery.ok else 1


def cmd_inbox(args: argparse.Namespace, db: Database) -> int:
    db.expire_messages()
    messages = db.fetch_inbox(
        args.agent,
        unread_only=not args.all,
        mark_read=not args.no_mark_read,
        limit=min(args.limit, MAX_INBOX_LIMIT),
    )
    if not messages:
        print("Inbox empty for [%s]." % args.agent)
        return 0

    print("📬 Inbox for [%s] (%d messages)" % (args.agent, len(messages)))
    for message in messages:
        stamp = time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(message["created_at"]))
        print(
            "\n[%s] from=%s topic=%s trust=%s status=%s at=%s"
            % (
                message["message_id"][:8],
                message["from"],
                message["topic"],
                message["trust"],
                message["status"],
                stamp,
            )
        )
        print(message["content"])
    return 0


def cmd_ack(args: argparse.Namespace, db: Database) -> int:
    result = db.ack_message(args.agent, args.message_ids)
    print("✅ Acked %d message(s): %s" % (result["acked"], ", ".join(result["message_ids"]) or "-"))
    return 0


def cmd_history(args: argparse.Namespace, db: Database) -> int:
    history = db.fetch_history(args.agent_a, args.agent_b, limit=args.limit)
    if not history:
        print("No dialogue between [%s] and [%s]." % (args.agent_a, args.agent_b))
        return 0
    print("📜 History: [%s] <-> [%s] (%d messages)" % (args.agent_a, args.agent_b, len(history)))
    for message in history:
        stamp = time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(message["created_at"]))
        print(
            "\n[%s] %s -> %s [%s] (%s) trust=%s"
            % (
                message["message_id"][:8],
                message["from"],
                message["to"],
                message["topic"],
                stamp,
                message["trust"],
            )
        )
        print(message["content"])
    return 0


def cmd_agents(args: argparse.Namespace, db: Database) -> int:
    agents = db.list_agents(DEFAULT_AGENT_TTL_SECONDS)
    print(
        "%-22s %-12s %-12s %-9s %-10s %s"
        % ("AGENT ID", "ROLE", "FRAMEWORK", "STATUS", "TRUST", "CURRENT SESSION")
    )
    print("-" * 110)
    for agent in agents:
        print(
            "%-22s %-12s %-12s %-9s %-10s %s"
            % (
                agent["agent_id"][:22],
                (agent.get("role") or "-")[:12],
                agent["framework"][:12],
                agent["status"],
                agent["trust_level"] or "-",
                agent.get("current_session") or "-",
            )
        )
    return 0


def cmd_register(args: argparse.Namespace, db: Database) -> int:
    if args.name or args.role:
        identity.set_identity(
            args.agent_id, args.name or "", args.role or "", args.framework or ""
        )
    result = db.register_agent(
        agent_id=args.agent_id,
        framework=args.framework,
        doorbell_type=args.doorbell_type,
        doorbell_target=args.doorbell_target,
        issue_token=True,
        display_name=args.name or None,
        role=args.role or None,
        ephemeral=False,
    )
    token = result.pop("token", None)
    if token:
        save_token(args.agent_id, token)
    print("✅ Registered [%s] (%s)" % (result["agent_id"], result["framework"]))
    print("   doorbell: %s" % result["doorbell_target"])
    if token:
        print("   token:    %s" % token)
        print("   (stored at %s, mode 0600; shown once)" % (Path.home() / ".agent-bus" / "tokens"))
    return 0


def cmd_heartbeat(args: argparse.Namespace, db: Database) -> int:
    ok = db.heartbeat(args.agent)
    print("✅ Heartbeat recorded for [%s]" % args.agent if ok else "❌ Unknown agent [%s]" % args.agent)
    return 0 if ok else 1


def cmd_token(args: argparse.Namespace, db: Database) -> int:
    agent = db.get_agent(args.agent)
    if not agent:
        print("❌ Unknown agent [%s]" % args.agent, file=sys.stderr)
        return 1
    if args.rotate:
        token = db.rotate_token(args.agent)
        if not token:
            print("❌ Could not rotate token", file=sys.stderr)
            return 1
        save_token(args.agent, token)
        print("🔑 New token for [%s]: %s" % (args.agent, token))
        print("   (shown once; stored at %s)" % (Path.home() / ".agent-bus" / "tokens"))
        return 0
    print("agent:    %s" % args.agent)
    print("token_id: %s" % (agent.get("token_id") or "-"))
    print("file:     %s" % (Path.home() / ".agent-bus" / "tokens" / ("%s.token" % args.agent)))
    print("present:  %s" % bool(load_token(args.agent)))
    return 0


def _detect_harness() -> str:
    if os.environ.get("CLAUDE_CODE_SESSION_ID") or os.environ.get(
        "CLAUDE_CODE_MESSAGING_SOCKET"
    ):
        return "claude-code"
    if os.environ.get("AGY_SESSION_ID") or any(
        k.startswith("ANTIGRAVITY_") for k in os.environ
    ):
        return "antigravity"
    if os.environ.get("DSH_HOME"):
        return "dsh"
    if os.environ.get("CODEX_HOME"):
        return "codex"
    if os.environ.get("CURSOR_SESSION_ID"):
        return "cursor"
    return "generic"


def _env_session_id(harness: str) -> Optional[str]:
    """Return the real session id from harness env vars, or None if absent."""
    harness = (harness or "").lower()
    if harness in ("claude", "claude-code"):
        return os.environ.get("CLAUDE_CODE_SESSION_ID") or None
    if harness == "antigravity":
        return (
            os.environ.get("ANTIGRAVITY_CONVERSATION_ID")
            or os.environ.get("AGY_SESSION_ID")
            or None
        )
    if harness == "dsh":
        return os.environ.get("DSH_SESSION_ID") or None
    if harness == "codex":
        return os.environ.get("CODEX_SESSION_ID") or None
    if harness == "cursor":
        return os.environ.get("CURSOR_SESSION_ID") or None
    return None


def _default_session_id(harness: str) -> str:
    env_sid = _env_session_id(harness)
    if env_sid:
        return env_sid
    harness = (harness or "").lower()
    if harness in ("claude", "claude-code"):
        return "claude-%x" % os.getpid()
    if harness in ("antigravity", "dsh", "codex", "cursor"):
        return "%s-%x" % (harness, os.getpid())
    return "generic-%x" % os.getpid()


def cmd_whoami(args: argparse.Namespace, db: Database) -> int:
    harness = args.harness or _detect_harness()
    session_id = args.session_id or _default_session_id(harness)
    claimed = db.get_claim(session_id)
    ident = identity.resolve_claimed(
        harness,
        session_id,
        args.workspace or os.getcwd(),
        claimed_agent_id=claimed,
        role_lookup=db.get_role,
    )
    ident = identity.enforce_registered(
        ident, db.get_role(ident.agent_id), harness, session_id, args.workspace or os.getcwd()
    )
    print(json.dumps(ident.as_dict(), ensure_ascii=False, indent=2))
    return 0


def _require_registered_role(db: Database, agent_id: str) -> bool:
    if db.get_role(agent_id):
        return True
    names = ", ".join(r["role_id"] for r in db.list_roles())
    print(
        "❌ 角色 '%s' 未在基盘注册，不能使用。\n"
        "   已注册: %s\n"
        "   新增角色: agent-bus role add %s --icon <emoji> --description <说明>"
        % (agent_id, names, agent_id),
        file=sys.stderr,
    )
    return False


def cmd_role_list(args: argparse.Namespace, db: Database) -> int:
    print("%-4s %-14s %-8s %-10s %s" % ("图标", "ROLE", "类型", "MEMBERS", "说明"))
    print("-" * 82)
    for r in db.list_roles():
        members = db.role_members(r["role_id"])
        live_addrs = [m["chat_address"] for m in members if m["live"]]
        stale_count = sum(1 for m in members if not m["live"])
        summary = (
            ",".join(live_addrs) if live_addrs else ("0 live (%d stale)" % stale_count if stale_count else "-")
        )
        print(
            "%-4s %-14s %-8s %-10s %s"
            % (
                r["icon"],
                r["role_id"],
                "内置" if r.get("builtin") else "自定义",
                summary[:24],
                r.get("description") or "",
            )
        )
    return 0


def cmd_role_add(args: argparse.Namespace, db: Database) -> int:
    try:
        role = db.add_role(args.role_id, args.icon, args.name, args.description)
    except ValueError as exc:
        print("❌ %s" % exc, file=sys.stderr)
        return 1
    print("✅ 已注册角色 %s %s" % (role["icon"], role["role_id"]))
    if role.get("description"):
        print("   %s" % role["description"])
    return 0


def cmd_role_update(args: argparse.Namespace, db: Database) -> int:
    try:
        ok = db.update_role(args.role_id, args.icon, args.name, args.description)
    except ValueError as exc:
        print("❌ %s" % exc, file=sys.stderr)
        return 1
    print("✅ 已更新 %s" % args.role_id if ok else "❌ 角色不存在: %s" % args.role_id)
    return 0 if ok else 1


def cmd_role_remove(args: argparse.Namespace, db: Database) -> int:
    try:
        db.remove_role(args.role_id)
    except ValueError as exc:
        print("❌ %s" % exc, file=sys.stderr)
        return 1
    print("✅ 已删除角色 %s" % args.role_id)
    return 0


def _cmd_role(args: argparse.Namespace, db: Database) -> int:
    handlers = {
        "list": cmd_role_list,
        "add": cmd_role_add,
        "update": cmd_role_update,
        "remove": cmd_role_remove,
    }
    handler = handlers.get(getattr(args, "role_command", None) or "list")
    return handler(args, db)


def cmd_identity_claim(args: argparse.Namespace, db: Database) -> int:
    harness = args.harness or _detect_harness()
    workspace = args.workspace or os.getcwd()

    agent_id = (args.agent_id or "").strip()
    if not agent_id:
        suggestion = identity.resolve(harness, None, workspace)
        agent_id = suggestion.agent_id if suggestion.stable else ""
    if not agent_id:
        print(
            "❌ 未指定 agent_id，且本工作区没有建议角色。\n"
            "   usage: agent-bus identity claim reviewer --role reviewer",
            file=sys.stderr,
        )
        return 1

    if not _require_registered_role(db, agent_id):
        return 1

    own_env_sid = _env_session_id(harness)
    explicit_or_env_sid = (args.session_id or "").strip() or own_env_sid
    session_id = explicit_or_env_sid or _default_session_id(harness)
    effective_fw = args.framework or harness
    chat_addr = identity.chat_address(effective_fw, session_id, workspace)
    doorbell_type = (
        "claude"
        if effective_fw in ("claude", "claude-code")
        else effective_fw
        if effective_fw in ("antigravity", "dsh", "codex", "cursor")
        else "file"
    )
    doorbell_target = str(
        Path.home() / ".agent-bus" / "doorbells" / ("%s.bell" % agent_id)
    )
    if args.name or args.framework:
        identity.set_identity(agent_id, args.name, agent_id, args.framework)
    if not db.get_agent(agent_id):
        db.register_agent(
            agent_id,
            framework=effective_fw,
            doorbell_type=doorbell_type,
            doorbell_target=doorbell_target,
            display_name=args.name or None,
            role=args.role or None,
            ephemeral=False,
        )
    if chat_addr != agent_id and not db.get_agent(chat_addr):
        db.register_agent(
            chat_addr,
            framework=effective_fw,
            doorbell_type=doorbell_type,
            doorbell_target=str(Path.home() / ".agent-bus" / "doorbells" / ("%s.bell" % chat_addr)),
            ephemeral=True,
        )
    if explicit_or_env_sid:
        if db.get_session(session_id) is not None:
            db.rebind_session_agent(session_id, agent_id)
        elif effective_fw != "generic":
            db.register_session(
                session_id=session_id,
                agent_id=agent_id,
                harness=effective_fw,
                doorbell_type=doorbell_type,
                doorbell_target=doorbell_target,
                pid=0,
                chat_address=chat_addr,
            )

    claim_info = db.claim_role(
        session_id,
        agent_id,
        chat_addr,
        force=bool(getattr(args, "force", False)),
    )

    if args.remember == "workspace":
        path = identity.use_in_workspace(agent_id, workspace)
        print("   remembered for workspace: %s" % path)
    elif args.remember == "global":
        identity.set_default(agent_id)
        print("   remembered as global default (still requires confirmation)")

    print("✅ 会话已确认身份 (%s)" % claim_info["action"])
    print("   session:  %s" % session_id)
    print("   agent_id: %s" % agent_id)
    print("   address:  %s" % chat_addr)
    if claim_info["inherited_messages"]:
        print("   inherited unread role messages: %d" % claim_info["inherited_messages"])
    return 0


def cmd_identity_icons(args: argparse.Namespace, db: Database) -> int:
    print("预设图标（按 agent_id 或 role 匹配；未匹配用 %s）" % identity.DEFAULT_ICON)
    for name, icon in identity.ICON_PRESETS.items():
        print("  %s  %s" % (icon, name))
    print("\n新增角色（含图标）: agent-bus role add <id> --icon 🐙 --description <说明>")
    return 0


def cmd_identity_unclaim(args: argparse.Namespace, db: Database) -> int:
    removed = 0
    for sid in args.session_ids:
        if db.get_claim(sid):
            db.clear_claim(sid)
            removed += 1
            print("removed claim: %s" % sid)
        else:
            print("no such claim: %s" % sid)
    return 0 if removed else 1


def cmd_identity_claims(args: argparse.Namespace, db: Database) -> int:
    closed = set(db.closed_claim_sessions())
    claims = db.list_claims()
    if not claims:
        print("No session claims. New conversations start unclaimed.")
        return 0
    print("%-40s %-18s %-20s %s" % ("SESSION ID", "AGENT ID", "CLAIMED AT", "STATE"))
    print("-" * 90)
    for claim in claims:
        stamp = time.strftime(
            "%Y-%m-%d %H:%M:%S", time.localtime(claim["claimed_at"])
        )
        print(
            "%-40s %-18s %-20s %s"
            % (
                claim["session_id"][:40],
                claim["agent_id"][:18],
                stamp,
                "closed (kept for resume)" if claim["session_id"] in closed else "",
            )
        )
    return 0


def cmd_identity_set(args: argparse.Namespace, db: Database) -> int:
    if not _require_registered_role(db, args.agent_id):
        return 1
    identity.set_identity(args.agent_id, args.name, args.role, args.framework)
    db.register_agent(
        args.agent_id,
        framework=args.framework or "generic",
        display_name=args.name or None,
        role=args.role or None,
        ephemeral=False,
    )
    scope = getattr(args, "scope", "none") or "none"
    if scope == "workspace":
        path = identity.use_in_workspace(
            args.agent_id, args.workspace or os.getcwd()
        )
        print("   bound:     %s" % path)
    elif scope == "global":
        identity.set_default(args.agent_id)
        print("   bound:     global default")
    print("✅ Identity [%s] (suggestion for future conversations)" % args.agent_id)
    print("   note: each new conversation must confirm it:")
    print("         agent-bus identity claim %s" % args.agent_id)
    if args.name:
        print("   name:      %s" % args.name)
    if args.role:
        print("   role:      %s" % args.role)
    if args.framework:
        print("   framework: %s" % args.framework)
    if scope == "none":
        print("   bind it:   agent-bus identity use %s --workspace <path>" % args.agent_id)
        print("              or: AGENT_BUS_AGENT_ID=%s <harness>" % args.agent_id)
    return 0


def cmd_identity_list(args: argparse.Namespace, db: Database) -> int:
    data = identity.list_identities()
    if not data:
        print("No identities configured. Use: agent-bus identity set <id> --role <role>")
        return 0
    print("%-20s %-18s %-12s %s" % ("AGENT ID", "DISPLAY NAME", "ROLE", "FRAMEWORK"))
    print("-" * 72)
    for agent_id, meta in sorted(data.items()):
        print(
            "%-20s %-18s %-12s %s"
            % (
                agent_id[:20],
                (meta.get("display_name") or "-")[:18],
                (meta.get("role") or "-")[:12],
                meta.get("framework") or "-",
            )
        )
    return 0


def cmd_identity_show(args: argparse.Namespace, db: Database) -> int:
    ident = identity.resolve(
        args.harness, args.session_id or None, args.workspace or os.getcwd()
    )
    print(json.dumps(ident.as_dict(), ensure_ascii=False, indent=2))
    return 0


def cmd_identity_use(args: argparse.Namespace, db: Database) -> int:
    if not _require_registered_role(db, args.agent_id):
        return 1
    path = identity.use_in_workspace(args.agent_id, args.workspace or os.getcwd())
    print("✅ Workspace bound: %s -> %s" % (path, args.agent_id))
    return 0


def _cmd_identity(args: argparse.Namespace, db: Database) -> int:
    if args.identity_command == "set":
        return cmd_identity_set(args, db)
    if args.identity_command == "list":
        return cmd_identity_list(args, db)
    if args.identity_command == "show":
        return cmd_identity_show(args, db)
    if args.identity_command == "use":
        return cmd_identity_use(args, db)
    if args.identity_command == "claim":
        return cmd_identity_claim(args, db)
    if args.identity_command == "icons":
        return cmd_identity_icons(args, db)
    if args.identity_command == "claims":
        return cmd_identity_claims(args, db)
    if args.identity_command == "unclaim":
        return cmd_identity_unclaim(args, db)
    print("usage: agent-bus identity {set|list|show|use|claim|claims|unclaim}")
    return 1


def _hook_command() -> str:
    return "python3 %s" % (Path.home() / ".agent-bus" / "bin" / "agent-bus-hook.py")


def _hooks_snippet(harness: str) -> Dict[str, Any]:
    command = _hook_command()
    if harness == "antigravity":
        handler = {"type": "command", "command": command, "timeout": 15}
        return {
            "agent-bus": {
                "enabled": True,
                "SessionStart": [dict(handler)],
                "PreInvocation": [dict(handler)],
                "Stop": [dict(handler)],
            }
        }
    return {
        "hooks": {
            event: [
                {"hooks": [{"type": "command", "command": command, "timeout": 15}]}
            ]
            for event in ("SessionStart", "UserPromptSubmit", "Stop")
        }
    }


def _backup(path: Path) -> None:
    if path.exists():
        stamp = time.strftime("%Y%m%d-%H%M%S")
        path.with_name(path.name + ".agent-bus.backup." + stamp).write_text(
            path.read_text(encoding="utf-8"), encoding="utf-8"
        )


def _write_json(path: Path, data: Dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(path.suffix + ".tmp")
    tmp.write_text(json.dumps(data, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
    os.replace(tmp, path)


def cmd_hooks_show(args: argparse.Namespace, db: Database) -> int:
    print(json.dumps(_hooks_snippet(args.harness), indent=2, ensure_ascii=False))
    return 0


def cmd_hooks_install(args: argparse.Namespace, db: Database) -> int:
    harness = args.harness
    snippet = _hooks_snippet(harness)
    command = _hook_command()

    if harness == "antigravity":
        path = Path.home() / ".gemini" / "config" / "hooks.json"
        data = json.loads(path.read_text(encoding="utf-8")) if path.exists() else {}
        data["agent-bus"] = snippet["agent-bus"]
        _backup(path)
        _write_json(path, data)
        print("✅ Antigravity hooks merged: %s" % path)
        print("   events: SessionStart, PreInvocation, Stop")
        return 0

    if harness == "codex":
        path = Path.home() / ".codex" / "hooks.json"
        label = "Codex"
    else:
        path = Path.home() / ".claude" / "settings.json"
        label = "Claude Code"
    data = json.loads(path.read_text(encoding="utf-8")) if path.exists() else {}
    hooks = data.setdefault("hooks", {})
    for event, groups in snippet["hooks"].items():
        existing = hooks.setdefault(event, [])
        already = any(
            "agent-bus-hook.py" in handler.get("command", "")
            for group in existing
            for handler in group.get("hooks", [])
        )
        if not already:
            existing.extend(groups)
    _backup(path)
    _write_json(path, data)
    print("✅ %s hooks merged: %s" % (label, path))
    print("   events: SessionStart, UserPromptSubmit, Stop")
    print("   command: %s" % command)
    if harness == "codex":
        _configure_codex()
    return 0


def _toml_ensure(text: str, table: str, lines: list) -> str:
    """Make sure ``table`` has each ``key = value`` line; never overwrite a key."""
    import re

    header = re.search(r"(?m)^\[%s\]\s*$" % re.escape(table), text)
    if not header:
        return text.rstrip("\n") + "\n\n[%s]\n%s\n" % (table, "\n".join(lines))
    end = re.search(r"(?m)^\[", text[header.end():])
    body_end = header.end() + end.start() if end else len(text)
    body = text[header.end():body_end]
    missing = [
        ln for ln in lines if not re.search(r"(?m)^\s*%s\s*=" % re.escape(ln.split("=")[0].strip()), body)
    ]
    if not missing:
        return text
    return text[: header.end()] + "\n" + "\n".join(missing) + text[header.end():]


def _configure_codex() -> None:
    """Codex: enable hooks, register the MCP server, and use it as status line."""
    cfg = Path.home() / ".codex" / "config.toml"
    text = cfg.read_text(encoding="utf-8") if cfg.exists() else ""
    lib = str(Path.home() / ".agent-bus" / "lib")
    out = text
    out = _toml_ensure(out, "features", ["hooks = true", "tui_extensions_statusline = true"])
    out = _toml_ensure(
        out,
        "mcp_servers.agent-bus",
        [
            'command = "/usr/bin/python3"',
            'args = ["-m", "agent_bus.server"]',
        ],
    )
    out = _toml_ensure(
        out,
        "mcp_servers.agent-bus.env",
        ['PYTHONPATH = "%s"' % lib, 'AGENT_BUS_MCP_TOOLS = "statusline"'],
    )
    out = _toml_ensure(
        out, "tui", ['status_line_provider = { server = "agent-bus", tool = "statusline" }']
    )
    if out == text:
        print("   config.toml: already configured")
        return
    _backup(cfg)
    cfg.write_text(out, encoding="utf-8")
    print("   config.toml: hooks, agent-bus MCP server and status line provider configured")


def cmd_call(args: argparse.Namespace, db: Database) -> int:
    """Run an MCP tool in-process: identical identity gating and delivery, no MCP server."""
    from agent_bus.server import MCPServer

    server = MCPServer(db=db)
    tools = {t["name"]: t for t in server.get_tools_schema() if t["name"] != "statusline"}
    if args.list or not args.tool:
        for name, tool in tools.items():
            schema = tool.get("inputSchema", {})
            required = set(schema.get("required", []))
            params = ", ".join(
                ("%s*" if key in required else "%s") % key for key in schema.get("properties", {})
            )
            print("%-18s %s\n%18s (%s)" % (name, tool["description"], "", params or "no args"))
        return 0
    if args.tool not in tools:
        print("unknown tool: %s (see: agent-bus call --list)" % args.tool, file=sys.stderr)
        return 2
    try:
        payload = json.loads(args.json_args) if args.json_args else {}
    except ValueError as exc:
        print("invalid --json: %s" % exc, file=sys.stderr)
        return 2
    for pair in args.pairs:
        key, sep, raw = pair.partition("=")
        if not sep or not key:
            print("expected key=value, got: %s" % pair, file=sys.stderr)
            return 2
        try:
            payload[key] = json.loads(raw)
        except ValueError:
            payload[key] = raw
    result = server.handle_tool_call(args.tool, payload)
    print(json.dumps(result, ensure_ascii=False, indent=2))
    return 1 if "error" in result else 0


def _cmd_hooks(args: argparse.Namespace, db: Database) -> int:
    if getattr(args, "hooks_command", None) == "install":
        return cmd_hooks_install(args, db)
    if not hasattr(args, "harness"):
        print("usage: agent-bus hooks {show|install} --harness claude|antigravity|codex")
        return 1
    return cmd_hooks_show(args, db)


def cmd_platform(args: argparse.Namespace, db: Database) -> int:
    print(json.dumps(capabilities(), ensure_ascii=False, indent=2))
    return 0


def cmd_stats(args: argparse.Namespace, db: Database) -> int:
    print(json.dumps({"stats": db.stats(), "platform": capabilities()}, ensure_ascii=False, indent=2))
    return 0


def _resolve_listen_agent(args: argparse.Namespace, db: Database) -> Optional[str]:
    if args.agent:
        return args.agent
    env_id = (os.environ.get("AGENT_BUS_AGENT_ID") or "").strip()
    if env_id:
        return env_id
    harness = _detect_harness()
    env_sid = _env_session_id(harness)
    if env_sid:
        return identity.chat_address(harness, env_sid, os.getcwd())
    session_id = _default_session_id(harness)
    claimed = db.get_claim(session_id)
    return claimed or None


def _print_listen_messages(messages: List[Dict[str, Any]], as_json: bool) -> None:
    if as_json:
        print(json.dumps(messages, ensure_ascii=False, indent=2), flush=True)
        return
    for message in messages:
        stamp = time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(message["created_at"]))
        print(
            "\n[%s] from=%s topic=%s trust=%s at=%s"
            % (message["message_id"][:8], message["from"], message["topic"], message["trust"], stamp),
            flush=True,
        )
        print(message["content"], flush=True)


def _open_listen_fifo(fifo_path: Path) -> tuple[int, int, bool]:
    """Ensure ``fifo_path`` is a FIFO and open non-blocking read + sentinel write fds."""
    fifo_path.parent.mkdir(parents=True, exist_ok=True)
    created = False
    if fifo_path.exists():
        if not stat.S_ISFIFO(os.stat(str(fifo_path)).st_mode):
            raise OSError("not a FIFO: %s" % fifo_path)
    else:
        os.mkfifo(str(fifo_path), 0o600)
        created = True
    read_fd = os.open(str(fifo_path), os.O_RDONLY | os.O_NONBLOCK)
    try:
        # Keep a dummy writer open so select() does not busy-spin on EOF when
        # no external sender currently holds the write end.
        write_fd = os.open(str(fifo_path), os.O_WRONLY | os.O_NONBLOCK)
    except OSError:
        os.close(read_fd)
        raise
    return read_fd, write_fd, created


def cmd_listen(args: argparse.Namespace, db: Database) -> int:
    agent_id = _resolve_listen_agent(args, db)
    if not agent_id:
        print(
            "No --agent specified and no claimed identity found for this session.",
            file=sys.stderr,
        )
        return 2

    as_json = bool(getattr(args, "as_json", False))
    use_fifo = HAS_FIFO and not bool(getattr(args, "no_fifo", False))
    if not as_json:
        mode = "fifo" if use_fifo else "poll"
        print(
            "Listening for [%s] (mode=%s, timeout=%.0fs)..."
            % (agent_id, mode, args.timeout),
            flush=True,
        )

    fifo_path = Path.home() / ".agent-bus" / "doorbells" / ("%s.fifo" % agent_id)
    read_fd: Optional[int] = None
    write_fd: Optional[int] = None
    created_fifo = False

    try:
        if use_fifo:
            try:
                read_fd, write_fd, created_fifo = _open_listen_fifo(fifo_path)
            except OSError:
                use_fifo = False

        deadline = time.monotonic() + max(0.0, float(args.timeout))
        while True:
            messages = db.fetch_inbox(
                agent_id, unread_only=True, mark_read=True, limit=DEFAULT_INBOX_LIMIT
            )
            if messages:
                _print_listen_messages(messages, as_json)
                return 0

            remaining = deadline - time.monotonic()
            if remaining <= 0:
                break

            if read_fd is not None:
                wait_s = min(remaining, 2.0)
                ready, _, _ = select.select([read_fd], [], [], wait_s)
                if ready:
                    try:
                        os.read(read_fd, 4096)
                    except OSError:
                        pass
            else:
                time.sleep(min(remaining, 0.2))
    finally:
        if write_fd is not None:
            try:
                os.close(write_fd)
            except OSError:
                pass
        if read_fd is not None:
            try:
                os.close(read_fd)
            except OSError:
                pass
        if created_fifo:
            try:
                fifo_path.unlink()
            except OSError:
                pass

    if not as_json:
        print("Listen timeout.", flush=True)
    return 1


def main() -> None:
    parser = argparse.ArgumentParser(description="Universal Multi-Agent Communication Bus (v2)")
    sub = parser.add_subparsers(dest="command")

    p_send = sub.add_parser("send", help="Send a message")
    p_send.add_argument("--to", required=True)
    p_send.add_argument("--from", dest="sender", default="user")
    p_send.add_argument("--topic", default="general")
    p_send.add_argument("--conv", default="")
    p_send.add_argument("--ttl", type=float, default=None)
    p_send.add_argument("--idempotency-key", default=None)
    p_send.add_argument("--auth-token", default="")
    p_send.add_argument("--require-auth", action="store_true")
    p_send.add_argument("--fanout", choices=["one", "all"], default="one")
    p_send.add_argument("content")

    p_inbox = sub.add_parser("inbox", help="View inbox")
    p_inbox.add_argument("--agent", required=True)
    p_inbox.add_argument("--all", action="store_true")
    p_inbox.add_argument("--no-mark-read", action="store_true")
    p_inbox.add_argument("--limit", type=int, default=DEFAULT_INBOX_LIMIT)

    p_ack = sub.add_parser("ack", help="Acknowledge messages")
    p_ack.add_argument("--agent", required=True)
    p_ack.add_argument("message_ids", nargs="+")

    p_hist = sub.add_parser("history", help="Dialogue history")
    p_hist.add_argument("agent_a")
    p_hist.add_argument("agent_b")
    p_hist.add_argument("--limit", type=int, default=20)

    sub.add_parser("agents", help="List agents")

    p_reg = sub.add_parser("register", help="Register an agent")
    p_reg.add_argument("agent_id")
    p_reg.add_argument("--framework", default="generic")
    p_reg.add_argument("--doorbell-type", default="file")
    p_reg.add_argument("--doorbell-target", default=None)
    p_reg.add_argument("--name", default="", help="Human-readable display name")
    p_reg.add_argument("--role", default="", help="Team role (author/reviewer/tester/...)")

    p_hb = sub.add_parser("heartbeat", help="Refresh liveness")
    p_hb.add_argument("--agent", required=True)

    p_tok = sub.add_parser("token", help="Inspect or rotate an agent token")
    p_tok.add_argument("--agent", required=True)
    p_tok.add_argument("--rotate", action="store_true")

    p_ident = sub.add_parser("identity", help="Manage stable agent identities")
    ident_sub = p_ident.add_subparsers(dest="identity_command")
    p_iset = ident_sub.add_parser("set", help="Create or update a stable identity")
    p_iset.add_argument("agent_id")
    p_iset.add_argument("--name", default="")
    p_iset.add_argument("--role", default="")
    p_iset.add_argument("--framework", default="")
    p_iset.add_argument(
        "--scope", choices=["none", "workspace", "global"], default="none"
    )
    p_iset.add_argument("--workspace", default="")
    ident_sub.add_parser("list", help="List configured identities")
    p_ishow = ident_sub.add_parser("show", help="Show the identity resolved here")
    p_ishow.add_argument("--harness", default="generic")
    p_ishow.add_argument("--session-id", default="")
    p_ishow.add_argument("--workspace", default="")
    p_iuse = ident_sub.add_parser("use", help="Bind a workspace to an identity")
    p_iuse.add_argument("agent_id")
    p_iuse.add_argument("--workspace", default="")

    p_iclaim = ident_sub.add_parser(
        "claim", help="Confirm an identity for one session (per conversation)"
    )
    p_iclaim.add_argument("agent_id", nargs="?", default="")
    p_iclaim.add_argument("--session-id", default="")
    p_iclaim.add_argument("--harness", default="")
    p_iclaim.add_argument("--workspace", default="")
    p_iclaim.add_argument("--role", default="")
    p_iclaim.add_argument("--name", default="")
    p_iclaim.add_argument("--framework", default="")
    p_iclaim.add_argument(
        "--remember", choices=["none", "workspace", "global"], default="none"
    )
    p_iclaim.add_argument(
        "--force", action="store_true", help="Force takeover of a role held by another live chat"
    )
    ident_sub.add_parser("claims", help="List per-session identity claims")
    p_unclaim = ident_sub.add_parser("unclaim", help="Remove per-session identity claims")
    p_unclaim.add_argument("session_ids", nargs="+")
    ident_sub.add_parser("icons", help="List preset icons")

    p_hooks = sub.add_parser("hooks", help="Show or install lifecycle hooks")
    hooks_sub = p_hooks.add_subparsers(dest="hooks_command")
    p_hshow = hooks_sub.add_parser("show", help="Print the hook JSON")
    p_hshow.add_argument("--harness", choices=["claude", "antigravity", "codex"], default="claude")
    p_hinst = hooks_sub.add_parser("install", help="Merge the hook into harness config")
    p_hinst.add_argument("--harness", choices=["claude", "antigravity", "codex"], default="claude")

    p_role = sub.add_parser("role", help="Manage the registered role registry")
    role_sub = p_role.add_subparsers(dest="role_command")
    role_sub.add_parser("list", help="List registered roles")
    p_radd = role_sub.add_parser("add", help="Register a new role (icon required)")
    p_radd.add_argument("role_id")
    p_radd.add_argument("--icon", default="")
    p_radd.add_argument("--name", default="")
    p_radd.add_argument("--description", default="")
    p_rupd = role_sub.add_parser("update", help="Change a role's icon/name/description")
    p_rupd.add_argument("role_id")
    p_rupd.add_argument("--icon", default="")
    p_rupd.add_argument("--name", default="")
    p_rupd.add_argument("--description", default="")
    p_rrm = role_sub.add_parser("remove", help="Remove a custom role")
    p_rrm.add_argument("role_id")

    p_who = sub.add_parser("whoami", help="Show this session's effective identity")
    p_who.add_argument("--harness", default="")
    p_who.add_argument("--session-id", default="")
    p_who.add_argument("--workspace", default="")

    sub.add_parser("platform", help="Show platform capabilities")
    sub.add_parser("stats", help="Show bus statistics")

    p_call = sub.add_parser(
        "call",
        help="Call a bus tool as this session (same semantics as the MCP tools)",
        description="agent-bus call bus_send to=reviewer content='hi'   |   agent-bus call --list",
    )
    p_call.add_argument("tool", nargs="?", help="tool name, e.g. bus_send, bus_inbox, bus_whoami")
    p_call.add_argument("pairs", nargs="*", help="key=value arguments (value parsed as JSON, else text)")
    p_call.add_argument("--json", dest="json_args", default="", help="argument object as JSON")
    p_call.add_argument("--list", action="store_true", help="list tools and their arguments")

    p_listen = sub.add_parser("listen", help="Block until a message arrives (FIFO-backed when available)")
    p_listen.add_argument("--agent", default="", help="Agent/role id (defaults to current session claim)")
    p_listen.add_argument("--timeout", type=float, default=600.0)
    p_listen.add_argument("--json", dest="as_json", action="store_true", help="Emit received messages as JSON")
    p_listen.add_argument("--no-fifo", action="store_true", help="Disable FIFO wakeups and use DB polling only")

    args = parser.parse_args()
    db = Database()
    doorbells = DoorbellManager()

    handlers = {
        "send": lambda: cmd_send(args, db, doorbells),
        "inbox": lambda: cmd_inbox(args, db),
        "ack": lambda: cmd_ack(args, db),
        "history": lambda: cmd_history(args, db),
        "agents": lambda: cmd_agents(args, db),
        "register": lambda: cmd_register(args, db),
        "heartbeat": lambda: cmd_heartbeat(args, db),
        "token": lambda: cmd_token(args, db),
        "identity": lambda: _cmd_identity(args, db),
        "hooks": lambda: _cmd_hooks(args, db),
        "role": lambda: _cmd_role(args, db),
        "whoami": lambda: cmd_whoami(args, db),
        "platform": lambda: cmd_platform(args, db),
        "stats": lambda: cmd_stats(args, db),
        "listen": lambda: cmd_listen(args, db),
        "call": lambda: cmd_call(args, db),
    }
    if not args.command:
        parser.print_help()
        return
    sys.exit(handlers[args.command]())


if __name__ == "__main__":
    main()
