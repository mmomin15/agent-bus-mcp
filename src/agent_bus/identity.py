"""Stable agent identity vs ephemeral runtime session.

Business rule
-------------
An **agent_id** is assigned by a human and is stable for the life of the team
role ("author", "reviewer", "tester", "alice"). A **session_id** is the
harness's current conversation/process and may change at any time. Messages are
addressed to the agent_id; the bus resolves the newest live session for
delivery.

Resolution order
----------------
1. ``AGENT_BUS_AGENT_ID`` environment variable (per terminal/session).
2. ``<cwd>/.agent-bus/identity`` workspace binding (JSON or plain text).
3. ``~/.agent-bus/identity.json``: ``by_workspace`` prefix match, then ``default``.
4. Ephemeral fallback derived from the harness session id (explicitly marked).
"""

from __future__ import annotations

import json
import os
import re
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Dict, Optional

GLOBAL_CONFIG = Path.home() / ".agent-bus" / "identity.json"

DEFAULT_ICON = "🤖"
ICON_PRESETS: Dict[str, str] = {
    "author": "📝",
    "coder": "💻",
    "reviewer": "🔍",
    "tester": "🧪",
    "maintainer": "🔧",
    "architect": "📐",
    "researcher": "🔬",
    "planner": "🧭",
    "lead": "👑",
    "ops": "🚀",
    "security": "🔒",
    "docs": "📚",
    "designer": "🎨",
    "data": "📊",
}


ROLE_DESCRIPTIONS: Dict[str, str] = {
    "author": "写代码/文档的作者，提出变更",
    "coder": "实现功能的开发者",
    "reviewer": "审查他人的变更并给出意见",
    "tester": "编写并运行测试，验证行为",
    "maintainer": "基盘维护者：维护总线与基础设施本身",
    "architect": "负责架构与设计决策",
    "researcher": "做调研与实验，不改生产代码",
    "planner": "拆解任务、排期、协调",
    "lead": "团队负责人，做最终决策",
    "ops": "部署与运维",
    "security": "安全审计与加固",
    "docs": "文档与说明",
    "designer": "设计与体验",
    "data": "数据分析与指标",
}

_ROLE_ID_RE = re.compile(r"^[a-z][a-z0-9_-]{1,31}$")


def validate_role_id(role_id: str) -> Optional[str]:
    """Return an error message, or None when valid."""
    if not _ROLE_ID_RE.match(role_id or ""):
        return "角色 id 必须是小写字母开头，仅含 a-z 0-9 _ -，长度 2-32"
    return None


def validate_icon(icon: str) -> Optional[str]:
    icon = (icon or "").strip()
    if not icon:
        return "新增角色必须指定图标 (--icon)"
    if len(icon) > 8 or any(c.isspace() for c in icon):
        return "图标应是单个 emoji（不含空白，最长 8 个字符）"
    if icon.isascii():
        return "图标必须是 emoji 等非 ASCII 字符，不能是普通字母或数字"
    if "\ufe0f" in icon:
        return "图标不要用带变体选择符的 emoji（如 ✍️ 🛠️），终端里宽度会错位；请换成单码点 emoji"
    return None


def enforce_registered(
    ident: "Identity",
    role_row: Optional[Dict[str, Any]],
    harness: str,
    session_id: Optional[str],
    cwd: Optional[str],
) -> "Identity":
    """Downgrade a stable identity whose role is not in the registry.

    Identities may only be registered roles. An env/claim naming an unknown role
    becomes unclaimed, with the bad id surfaced so the user can register it.
    """
    if ident.ephemeral or role_row is not None:
        return ident
    return Identity(
        agent_id=ephemeral_id(harness, session_id, cwd),
        framework=harness,
        ephemeral=True,
        source="unregistered",
        metadata={"suggested_agent_id": "", "unregistered_role": ident.agent_id},
    )


def icon_for(agent_id: str = "", role: str = "", explicit: str = "") -> str:
    """Explicit icon > preset by agent_id > preset by role > default."""
    if explicit:
        return explicit
    return (
        ICON_PRESETS.get((agent_id or "").lower())
        or ICON_PRESETS.get((role or "").lower())
        or DEFAULT_ICON
    )
WORKSPACE_FILE = Path(".agent-bus") / "identity"


@dataclass
class Identity:
    agent_id: str
    display_name: str = ""
    role: str = ""
    framework: str = ""
    icon: str = ""
    ephemeral: bool = False
    source: str = "session"
    metadata: Dict[str, Any] = field(default_factory=dict)

    def as_dict(self) -> Dict[str, Any]:
        return {
            "agent_id": self.agent_id,
            "display_name": self.display_name,
            "role": self.role,
            "framework": self.framework,
            "icon": self.icon or icon_for(self.agent_id, self.role),
            "ephemeral": self.ephemeral,
            "source": self.source,
            "suggested_agent_id": self.metadata.get("suggested_agent_id", ""),
        }

    @property
    def stable(self) -> bool:
        """True when a human assigned this identity (not session-derived)."""
        return not self.ephemeral


def _read_json(path: Path) -> Dict[str, Any]:
    try:
        value = json.loads(Path(path).read_text(encoding="utf-8"))
        return value if isinstance(value, dict) else {}
    except (OSError, ValueError):
        return {}


def _slug(value: str, max_len: int = 12) -> str:
    name = re.sub(r"[^A-Za-z0-9]+", "-", value or "").strip("-").lower()
    return name[:max_len] or "workspace"


def _meta(agent_id: str) -> Dict[str, Any]:
    data = _read_json(GLOBAL_CONFIG)
    identities = data.get("identities") or {}
    entry = identities.get(agent_id) or {}
    return entry if isinstance(entry, dict) else {}


def _workspace_id(cwd: str) -> Optional[str]:
    path = Path(cwd) / WORKSPACE_FILE
    try:
        text = path.read_text(encoding="utf-8").strip()
    except OSError:
        return None
    if not text:
        return None
    if text.startswith("{"):
        try:
            data = json.loads(text)
        except ValueError:
            return None
        value = data.get("agent_id") or data.get("id")
        return str(value).strip() if value else None
    return text


def _global_id(cwd: str) -> Optional[str]:
    data = _read_json(GLOBAL_CONFIG)
    by_workspace = data.get("by_workspace") or {}
    if isinstance(by_workspace, dict):
        best_key = ""
        best_value = None
        for key, value in by_workspace.items():
            key = str(key).rstrip("/\\")
            if cwd == key or cwd.startswith(key + os.sep):
                if len(key) > len(best_key):
                    best_key = key
                    best_value = value
        if best_value:
            return str(best_value).strip()
    default = data.get("default")
    return str(default).strip() if default else None


def resolve(
    harness: str, session_id: Optional[str] = None, cwd: Optional[str] = None
) -> Identity:
    """Resolve the stable identity for this runtime."""
    cwd = str(cwd or os.getcwd())

    env_id = (os.environ.get("AGENT_BUS_AGENT_ID") or "").strip()
    if env_id:
        meta = _meta(env_id)
        return Identity(
            agent_id=env_id,
            display_name=os.environ.get("AGENT_BUS_DISPLAY_NAME")
            or meta.get("display_name", ""),
            role=os.environ.get("AGENT_BUS_ROLE") or meta.get("role", ""),
            framework=meta.get("framework", harness),
            ephemeral=False,
            source="env",
            metadata=meta,
        )

    workspace_id = _workspace_id(cwd)
    if workspace_id:
        meta = _meta(workspace_id)
        return Identity(
            agent_id=workspace_id,
            display_name=meta.get("display_name", ""),
            role=meta.get("role", ""),
            framework=meta.get("framework", harness),
            ephemeral=False,
            source="workspace",
            metadata=meta,
        )

    global_id = _global_id(cwd)
    if global_id:
        meta = _meta(global_id)
        return Identity(
            agent_id=global_id,
            display_name=meta.get("display_name", ""),
            role=meta.get("role", ""),
            framework=meta.get("framework", harness),
            ephemeral=False,
            source="global",
            metadata=meta,
        )

    return Identity(
        agent_id=ephemeral_id(harness, session_id, cwd),
        framework=harness,
        ephemeral=True,
        source="session",
    )


def chat_address(
    harness: str, session_id: Optional[str] = None, cwd: Optional[str] = None
) -> str:
    """Stable per-chat bus address assigned automatically at startup.

    Antigravity chats receive ``gemini-<first 8 of conversation id>``; Claude
    and other harnesses keep ``<harness>-<workspace-slug>-<first 8>``.
    """
    cwd = str(cwd or os.getcwd())
    fingerprint = re.sub(r"[^A-Za-z0-9]", "", session_id or "")[:8]
    if not fingerprint:
        fingerprint = "%x" % os.getpid()
    norm = (harness or "generic").strip().lower()
    if norm == "antigravity":
        return "gemini-%s" % fingerprint
    return "%s-%s-%s" % (norm, _slug(Path(cwd).name), fingerprint)


def ephemeral_id(
    harness: str, session_id: Optional[str] = None, cwd: Optional[str] = None
) -> str:
    """Session-derived id used until a human claims a role."""
    return chat_address(harness, session_id, cwd)


def _stable(
    agent_id: str,
    harness: str,
    source: str,
    role_row: Optional[Dict[str, Any]] = None,
) -> Identity:
    meta = dict(_meta(agent_id))
    if role_row:
        meta.setdefault("role", role_row.get("role_id", agent_id))
        meta.setdefault("display_name", role_row.get("display_name") or "")
        meta.setdefault("icon", role_row.get("icon") or "")
    return Identity(
        agent_id=agent_id,
        display_name=os.environ.get("AGENT_BUS_DISPLAY_NAME")
        or meta.get("display_name", ""),
        role=os.environ.get("AGENT_BUS_ROLE") or meta.get("role", ""),
        framework=meta.get("framework", harness),
        icon=icon_for(
            agent_id,
            os.environ.get("AGENT_BUS_ROLE") or meta.get("role", ""),
            os.environ.get("AGENT_BUS_ICON") or meta.get("icon", ""),
        ),
        ephemeral=False,
        source=source,
        metadata=meta,
    )


def resolve_claimed(
    harness: str,
    session_id: Optional[str] = None,
    cwd: Optional[str] = None,
    claimed_agent_id: Optional[str] = None,
    role_lookup: Optional[Any] = None,
) -> Identity:
    """Resolve a live session under the confirmation model.

    Precedence:
    1. ``AGENT_BUS_AGENT_ID`` — the user set it explicitly for this terminal.
    2. A per-session claim recorded after the user confirmed a role.
    3. No claim — return an ephemeral identity, carrying the workspace/global
       binding only as ``suggested_agent_id``. New conversations start blank.
    """
    cwd = str(cwd or os.getcwd())

    env_id = (os.environ.get("AGENT_BUS_AGENT_ID") or "").strip()
    if env_id:
        row = role_lookup(env_id) if role_lookup else None
        return _stable(env_id, harness, source="env", role_row=row)

    if claimed_agent_id:
        row = role_lookup(claimed_agent_id) if role_lookup else None
        return _stable(claimed_agent_id, harness, source="claimed", role_row=row)

    suggestion = resolve(harness, session_id, cwd)
    suggested = "" if suggestion.ephemeral else suggestion.agent_id
    return Identity(
        agent_id=ephemeral_id(harness, session_id, cwd),
        framework=harness,
        ephemeral=True,
        source="unclaimed",
        metadata={"suggested_agent_id": suggested},
    )


def set_identity(
    agent_id: str,
    display_name: str = "",
    role: str = "",
    framework: str = "",
    icon: str = "",
) -> Dict[str, Any]:
    """Create or update a stable identity in the global registry."""
    data = _read_json(GLOBAL_CONFIG)
    identities = data.setdefault("identities", {})
    entry = identities.setdefault(agent_id, {})
    if display_name:
        entry["display_name"] = display_name
    if role:
        entry["role"] = role
    if framework:
        entry["framework"] = framework
    if icon:
        entry["icon"] = icon
    GLOBAL_CONFIG.parent.mkdir(parents=True, exist_ok=True)
    tmp = GLOBAL_CONFIG.with_suffix(".tmp")
    tmp.write_text(json.dumps(data, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
    os.replace(tmp, GLOBAL_CONFIG)
    return entry


def list_identities() -> Dict[str, Any]:
    return _read_json(GLOBAL_CONFIG).get("identities", {})


def set_default(agent_id: str) -> None:
    data = _read_json(GLOBAL_CONFIG)
    data["default"] = agent_id
    GLOBAL_CONFIG.parent.mkdir(parents=True, exist_ok=True)
    GLOBAL_CONFIG.write_text(
        json.dumps(data, indent=2, ensure_ascii=False) + "\n", encoding="utf-8"
    )


def use_in_workspace(agent_id: str, workspace: Optional[str] = None) -> Path:
    """Write a workspace binding so every session in this project uses it."""
    root = Path(workspace or os.getcwd())
    path = root / WORKSPACE_FILE
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(
        json.dumps({"agent_id": agent_id}, ensure_ascii=False) + "\n", encoding="utf-8"
    )
    return path
