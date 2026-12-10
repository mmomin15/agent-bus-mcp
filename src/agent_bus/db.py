"""SQLite storage layer for agent-bus v2.

Design notes
------------
* WAL mode lets many MCP server processes read/write the same bus file.
* Messages move through an explicit state machine (see ``constants.py``).
  ``delivered`` is only written after a doorbell driver actually accepted the
  message; it is never assumed at insert time.
* Sender identity is bound to a bearer token stored as a SHA-256 hash. The
  plaintext token lives in ``~/.agent-bus/tokens/<agent>.token`` (0600).
* A partial unique index provides idempotent sends.
"""

from __future__ import annotations

import json
import os
import socket
import sqlite3
import time
import uuid
from contextlib import contextmanager
from pathlib import Path
from typing import Any, Dict, Iterable, List, Optional, Sequence, Tuple

from . import procmap
from .constants import (
    DEFAULT_AGENT_TTL_SECONDS,
    DEFAULT_MAX_DELIVERY_ATTEMPTS,
    DEFAULT_MESSAGE_TTL_SECONDS,
    LEGACY_CLAUDE_ALIAS,
    SCHEMA_VERSION,
    STATUS_ACKED,
    STATUS_DELIVERED,
    STATUS_EXPIRED,
    STATUS_FAILED,
    STATUS_QUEUED,
    STATUS_READ,
    TRUST_UNVERIFIED,
    TRUST_VERIFIED,
    UNREAD_STATUSES,
)
from .security import hash_token, new_token, token_id, token_matches

DEFAULT_DB_PATH = Path.home() / ".agent-bus" / "bus.db"

_MESSAGE_COLUMNS_V2 = {
    "message_id",
    "conversation_id",
    "from_agent",
    "to_agent",
    "topic",
    "content",
    "status",
    "sender_verified",
    "trust",
    "attempts",
    "last_error",
    "delivery_method",
    "idempotency_key",
    "created_at",
    "delivered_at",
    "acked_at",
    "read_at",
    "expires_at",
}

_AGENT_COLUMNS_V2 = {
    "agent_id",
    "framework",
    "doorbell_type",
    "doorbell_target",
    "status",
    "trust_level",
    "capabilities",
    "pid",
    "host",
    "registered_at",
    "last_seen",
    "token_hash",
    "token_id",
    "token_issued_at",
}


def _pid_alive(pid: int) -> bool:
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except OSError:
        return True
    return True


class Database:
    def __init__(self, db_path: Optional[Path] = None):
        self.db_path = Path(db_path) if db_path else DEFAULT_DB_PATH
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self.init_schema()

    # ------------------------------------------------------------------ utils
    @contextmanager
    def get_connection(self):
        conn = sqlite3.connect(self.db_path, timeout=15.0)
        conn.row_factory = sqlite3.Row
        try:
            with conn:
                yield conn
        finally:
            conn.close()

    @staticmethod
    def _columns(conn: sqlite3.Connection, table: str) -> set:
        try:
            rows = conn.execute("PRAGMA table_info(%s)" % table).fetchall()
        except sqlite3.DatabaseError:
            return set()
        return {row["name"] for row in rows}

    @staticmethod
    def _table_exists(conn: sqlite3.Connection, table: str) -> bool:
        row = conn.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name=?", (table,)
        ).fetchone()
        return row is not None

    # ----------------------------------------------------------------- schema
    def init_schema(self) -> None:
        with self.get_connection() as conn:
            conn.execute("PRAGMA journal_mode=WAL;")
            conn.execute("PRAGMA synchronous=NORMAL;")
            conn.execute("PRAGMA foreign_keys=ON;")
            self._migrate_messages_if_needed(conn)
            self._create_agents_table(conn)
            self._migrate_agents_if_needed(conn)
            self._create_sessions_table(conn)
            self._migrate_sessions_if_needed(conn)
            self._create_claims_table(conn)
            self._create_roles_table(conn)
            self._create_role_members_table(conn)
            self._create_messages_table(conn)
            self._migrate_messages_columns_if_needed(conn)
            self._create_indexes(conn)
            conn.execute(
                "CREATE TABLE IF NOT EXISTS schema_meta ("
                " key TEXT PRIMARY KEY, value TEXT NOT NULL)"
            )
            self._migrate_claims_if_needed(conn)
            conn.execute(
                "INSERT INTO schema_meta(key, value) VALUES('schema_version', ?) "
                "ON CONFLICT(key) DO UPDATE SET value=excluded.value",
                (str(SCHEMA_VERSION),),
            )

    def _create_agents_table(self, conn: sqlite3.Connection) -> None:
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS agents (
                agent_id TEXT PRIMARY KEY,
                framework TEXT NOT NULL,
                doorbell_type TEXT DEFAULT 'file',
                doorbell_target TEXT,
                status TEXT DEFAULT 'active',
                trust_level TEXT DEFAULT 'unverified',
                capabilities TEXT,
                pid INTEGER,
                host TEXT,
                registered_at REAL,
                last_seen REAL,
                token_hash TEXT,
                token_id TEXT,
                token_issued_at REAL,
                display_name TEXT,
                role TEXT,
                ephemeral INTEGER DEFAULT 0
            )
            """
        )

    def _create_sessions_table(self, conn: sqlite3.Connection) -> None:
        """Ephemeral runtime bindings for a stable agent identity.

        An agent_id is human-assigned and stable (e.g. "reviewer"). A session_id
        is the harness's current conversation/process and may change at any time.
        Messages are addressed to the agent_id; delivery resolves the newest
        active session for that agent.
        """
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS sessions (
                session_id TEXT PRIMARY KEY,
                agent_id TEXT NOT NULL,
                harness TEXT,
                doorbell_type TEXT,
                doorbell_target TEXT,
                pid INTEGER,
                host TEXT,
                status TEXT DEFAULT 'active',
                started_at REAL,
                last_seen REAL
            )
            """
        )
        conn.execute(
            "CREATE INDEX IF NOT EXISTS idx_sessions_agent "
            "ON sessions(agent_id, last_seen);"
        )

    def _migrate_sessions_if_needed(self, conn: sqlite3.Connection) -> None:
        cols = self._columns(conn, "sessions")
        if "chat_address" not in cols:
            conn.execute("ALTER TABLE sessions ADD COLUMN chat_address TEXT;")

    def _create_role_members_table(self, conn: sqlite3.Connection) -> None:
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS role_members (
                role_id TEXT NOT NULL,
                session_id TEXT NOT NULL,
                chat_address TEXT NOT NULL,
                joined_at REAL NOT NULL,
                last_assigned_at REAL NOT NULL DEFAULT 0,
                PRIMARY KEY (role_id, session_id)
            )
            """
        )
        conn.execute(
            "CREATE INDEX IF NOT EXISTS idx_role_members_role "
            "ON role_members(role_id, last_assigned_at, joined_at);"
        )

    def _migrate_messages_columns_if_needed(self, conn: sqlite3.Connection) -> None:
        cols = self._columns(conn, "messages")
        if "routed_role" not in cols:
            conn.execute("ALTER TABLE messages ADD COLUMN routed_role TEXT;")

    def _create_roles_table(self, conn: sqlite3.Connection) -> None:
        """Registry of roles an agent may take. Identities must be registered."""
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS roles (
                role_id TEXT PRIMARY KEY,
                icon TEXT NOT NULL,
                display_name TEXT,
                description TEXT,
                builtin INTEGER DEFAULT 0,
                created_at REAL
            )
            """
        )
        from agent_bus import identity as _identity

        now = time.time()
        for role_id, icon in _identity.ICON_PRESETS.items():
            conn.execute(
                "INSERT OR IGNORE INTO roles(role_id, icon, display_name, "
                "description, builtin, created_at) VALUES(?,?,?,?,1,?)",
                (
                    role_id,
                    icon,
                    role_id,
                    _identity.ROLE_DESCRIPTIONS.get(role_id, ""),
                    now,
                ),
            )
            # Built-in icons with a variation selector render with the wrong
            # width in tmux; replace them with the current preset.
            conn.execute(
                "UPDATE roles SET icon=? WHERE role_id=? AND builtin=1 "
                "AND icon LIKE '%' || char(65039) || '%'",
                (icon, role_id),
            )

    def _create_claims_table(self, conn: sqlite3.Connection) -> None:
        """Explicit per-session identity claims.

        A workspace/global binding is only a *suggestion*. A new conversation
        starts unclaimed and must be confirmed by the user before it can send
        or receive messages.
        """
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS claims (
                session_id TEXT PRIMARY KEY,
                agent_id TEXT NOT NULL,
                claimed_at REAL NOT NULL
            )
            """
        )

    def _migrate_claims_if_needed(self, conn: sqlite3.Connection) -> None:
        """v2 -> v3: grandfather sessions that already had a stable identity.

        Only sessions that existed at upgrade time are claimed; every new
        conversation starts unclaimed.
        """
        row = conn.execute(
            "SELECT value FROM schema_meta WHERE key='schema_version'"
        ).fetchone()
        current = int(row[0]) if row and str(row[0]).isdigit() else 1
        if current >= 3:
            return
        conn.execute(
            "INSERT OR IGNORE INTO claims(session_id, agent_id, claimed_at) "
            "SELECT s.session_id, s.agent_id, COALESCE(s.last_seen, s.started_at, 0) "
            "FROM sessions s JOIN agents a ON a.agent_id = s.agent_id "
            "WHERE COALESCE(a.ephemeral, 0) = 0"
        )

    def _create_messages_table(self, conn: sqlite3.Connection) -> None:
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS messages (
                message_id TEXT PRIMARY KEY,
                conversation_id TEXT,
                from_agent TEXT NOT NULL,
                to_agent TEXT NOT NULL,
                topic TEXT DEFAULT 'general',
                content TEXT NOT NULL,
                status TEXT DEFAULT 'queued',
                sender_verified INTEGER DEFAULT 0,
                trust TEXT DEFAULT 'unverified',
                attempts INTEGER DEFAULT 0,
                last_error TEXT,
                delivery_method TEXT,
                idempotency_key TEXT,
                created_at REAL,
                delivered_at REAL,
                acked_at REAL,
                read_at REAL,
                expires_at REAL
            )
            """
        )

    def _create_indexes(self, conn: sqlite3.Connection) -> None:
        conn.execute(
            "CREATE INDEX IF NOT EXISTS idx_messages_to_status "
            "ON messages(to_agent, status);"
        )
        conn.execute(
            "CREATE INDEX IF NOT EXISTS idx_messages_peers "
            "ON messages(from_agent, to_agent);"
        )
        conn.execute(
            "CREATE INDEX IF NOT EXISTS idx_messages_expiry "
            "ON messages(status, expires_at);"
        )
        conn.execute(
            "CREATE UNIQUE INDEX IF NOT EXISTS idx_messages_idempotency "
            "ON messages(from_agent, idempotency_key) "
            "WHERE idempotency_key IS NOT NULL;"
        )

    def _migrate_messages_if_needed(self, conn: sqlite3.Connection) -> None:
        """Upgrade the v1 messages table (INTEGER id, no trust/ack columns)."""
        if not self._table_exists(conn, "messages"):
            return
        cols = self._columns(conn, "messages")
        if "sender_verified" in cols and "expires_at" in cols:
            return

        conn.execute("ALTER TABLE messages RENAME TO messages_v1")
        self._create_messages_table(conn)
        rows = conn.execute("SELECT * FROM messages_v1").fetchall()
        for row in rows:
            data = dict(row)
            conn.execute(
                """
                INSERT OR IGNORE INTO messages (
                    message_id, conversation_id, from_agent, to_agent, topic,
                    content, status, sender_verified, trust, attempts,
                    last_error, delivery_method, idempotency_key, created_at,
                    delivered_at, acked_at, read_at, expires_at
                ) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)
                """,
                (
                    str(uuid.uuid4()),
                    data.get("conversation_id") or "",
                    data.get("from_agent") or "unknown",
                    data.get("to_agent") or "unknown",
                    data.get("topic") or "general",
                    data.get("content") or "",
                    data.get("status") or STATUS_DELIVERED,
                    0,
                    TRUST_UNVERIFIED,
                    1,
                    None,
                    "legacy",
                    None,
                    data.get("created_at") or time.time(),
                    data.get("delivered_at"),
                    None,
                    data.get("read_at"),
                    None,
                ),
            )
        conn.execute("DROP TABLE messages_v1")

    def _migrate_agents_if_needed(self, conn: sqlite3.Connection) -> None:
        cols = self._columns(conn, "agents")
        additions = {
            "trust_level": "TEXT DEFAULT 'unverified'",
            "capabilities": "TEXT",
            "pid": "INTEGER",
            "host": "TEXT",
            "registered_at": "REAL",
            "token_hash": "TEXT",
            "token_id": "TEXT",
            "token_issued_at": "REAL",
            "display_name": "TEXT",
            "role": "TEXT",
            "ephemeral": "INTEGER DEFAULT 0",
        }
        for name, ddl in additions.items():
            if name not in cols:
                conn.execute("ALTER TABLE agents ADD COLUMN %s %s" % (name, ddl))

    # ----------------------------------------------------------------- agents
    def register_agent(
        self,
        agent_id: str,
        framework: str = "generic",
        doorbell_type: str = "file",
        doorbell_target: Optional[str] = None,
        trust_level: Optional[str] = None,
        capabilities: Optional[Iterable[str]] = None,
        pid: Optional[int] = None,
        host: Optional[str] = None,
        issue_token: bool = False,
        display_name: Optional[str] = None,
        role: Optional[str] = None,
        ephemeral: bool = False,
    ) -> Dict[str, Any]:
        now = time.time()
        if not doorbell_target:
            doorbell_target = str(
                Path.home() / ".agent-bus" / "doorbells" / ("%s.bell" % agent_id)
            )

        plaintext_token = None
        hashed = None
        tid = None
        if issue_token:
            plaintext_token = new_token()
            hashed = hash_token(plaintext_token)
            tid = token_id(plaintext_token)

        # Holding a token is what makes an identity verifiable.
        effective_trust = trust_level or (
            TRUST_VERIFIED if issue_token else TRUST_UNVERIFIED
        )

        caps_json = None
        if capabilities is not None:
            caps_json = json.dumps(list(capabilities), ensure_ascii=False)

        with self.get_connection() as conn:
            conn.execute(
                """
                INSERT INTO agents (
                    agent_id, framework, doorbell_type, doorbell_target, status,
                    trust_level, capabilities, pid, host, registered_at, last_seen,
                    token_hash, token_id, token_issued_at,
                    display_name, role, ephemeral
                ) VALUES (?,?,?,?, 'active', ?,?,?,?,?,?,?,?,?,?,?,?)
                ON CONFLICT(agent_id) DO UPDATE SET
                    framework=excluded.framework,
                    doorbell_type=excluded.doorbell_type,
                    doorbell_target=excluded.doorbell_target,
                    status='active',
                    -- Trust is sticky: holding a token (old or new) means verified.
                    trust_level=CASE
                        WHEN COALESCE(excluded.token_hash, agents.token_hash) IS NOT NULL
                        THEN 'verified' ELSE excluded.trust_level END,
                    capabilities=COALESCE(excluded.capabilities, agents.capabilities),
                    pid=excluded.pid,
                    host=excluded.host,
                    last_seen=excluded.last_seen,
                    token_hash=COALESCE(excluded.token_hash, agents.token_hash),
                    token_id=COALESCE(excluded.token_id, agents.token_id),
                    token_issued_at=COALESCE(excluded.token_issued_at, agents.token_issued_at),
                    display_name=COALESCE(excluded.display_name, agents.display_name),
                    role=COALESCE(excluded.role, agents.role),
                    ephemeral=excluded.ephemeral
                """,
                (
                    agent_id,
                    framework,
                    doorbell_type,
                    doorbell_target,
                    effective_trust,
                    caps_json,
                    pid if pid is not None else os.getpid(),
                    host,
                    now,
                    now,
                    hashed,
                    tid,
                    now if hashed else None,
                    display_name,
                    role,
                    1 if ephemeral else 0,
                ),
            )

        result: Dict[str, Any] = {
            "status": "registered",
            "agent_id": agent_id,
            "framework": framework,
            "doorbell_type": doorbell_type,
            "doorbell_target": doorbell_target,
            "trust_level": effective_trust,
            "token_id": tid,
            "display_name": display_name,
            "role": role,
            "ephemeral": ephemeral,
        }
        if plaintext_token:
            # Returned exactly once. Only the hash is persisted.
            result["token"] = plaintext_token
        return result

    def rotate_token(self, agent_id: str) -> Optional[str]:
        plaintext = new_token()
        now = time.time()
        with self.get_connection() as conn:
            cur = conn.execute(
                "UPDATE agents SET token_hash=?, token_id=?, token_issued_at=?, "
                "trust_level='verified' WHERE agent_id=?",
                (hash_token(plaintext), token_id(plaintext), now, agent_id),
            )
            if cur.rowcount == 0:
                return None
        return plaintext

    def set_trust(self, agent_id: str, level: str) -> bool:
        """Set an agent's trust level (used once a valid token is confirmed)."""
        with self.get_connection() as conn:
            cur = conn.execute(
                "UPDATE agents SET trust_level=? WHERE agent_id=?", (level, agent_id)
            )
            return cur.rowcount > 0

    def verify_sender(self, agent_id: str, token: Optional[str]) -> bool:
        agent = self.get_agent(agent_id)
        if not agent:
            return False
        return token_matches(token, agent.get("token_hash"))

    # --------------------------------------------------------------- sessions
    def register_session(
        self,
        session_id: str,
        agent_id: str,
        harness: str = "generic",
        doorbell_type: str = "file",
        doorbell_target: Optional[str] = None,
        pid: Optional[int] = None,
        host: Optional[str] = None,
        chat_address: Optional[str] = None,
    ) -> Dict[str, Any]:
        """Bind an ephemeral runtime session to a stable agent identity."""
        now = time.time()
        if not doorbell_target:
            doorbell_target = str(
                Path.home() / ".agent-bus" / "doorbells" / ("%s.bell" % agent_id)
            )
        with self.get_connection() as conn:
            conn.execute(
                """
                INSERT INTO sessions (
                    session_id, agent_id, harness, doorbell_type,
                    doorbell_target, pid, host, status, started_at, last_seen,
                    chat_address
                ) VALUES (?,?,?,?,?,?,?, 'active', ?, ?, ?)
                ON CONFLICT(session_id) DO UPDATE SET
                    agent_id=excluded.agent_id,
                    harness=excluded.harness,
                    doorbell_type=excluded.doorbell_type,
                    doorbell_target=excluded.doorbell_target,
                    pid=CASE WHEN excluded.pid = 0 THEN sessions.pid ELSE excluded.pid END,
                    host=excluded.host,
                    status='active',
                    last_seen=excluded.last_seen,
                    chat_address=COALESCE(NULLIF(excluded.chat_address, ''), sessions.chat_address)
                """,
                (
                    session_id,
                    agent_id,
                    harness,
                    doorbell_type,
                    doorbell_target,
                    pid if pid is not None else os.getpid(),
                    host,
                    now,
                    now,
                    chat_address or "",
                ),
            )
        return {
            "status": "bound",
            "session_id": session_id,
            "agent_id": agent_id,
            "harness": harness,
            "doorbell_type": doorbell_type,
            "doorbell_target": doorbell_target,
            "chat_address": chat_address or "",
        }

    def get_session(self, session_id: str) -> Optional[Dict[str, Any]]:
        with self.get_connection() as conn:
            row = conn.execute(
                "SELECT * FROM sessions WHERE session_id=?", (session_id,)
            ).fetchone()
        return dict(row) if row else None

    def rebind_session_agent(self, session_id: str, agent_id: str) -> bool:
        """Update only ``agent_id`` on an existing session, preserving its endpoint and pid."""
        with self.get_connection() as conn:
            cur = conn.execute(
                "UPDATE sessions SET agent_id=? WHERE session_id=?",
                (agent_id, session_id),
            )
            return cur.rowcount > 0

    def list_sessions(
        self, agent_id: Optional[str] = None, ttl: float = DEFAULT_AGENT_TTL_SECONDS
    ) -> List[Dict[str, Any]]:
        now = time.time()
        with self.get_connection() as conn:
            if agent_id:
                rows = conn.execute(
                    "SELECT * FROM sessions WHERE agent_id=? "
                    "ORDER BY last_seen DESC",
                    (agent_id,),
                ).fetchall()
            else:
                rows = conn.execute(
                    "SELECT * FROM sessions ORDER BY last_seen DESC"
                ).fetchall()
        result = []
        for row in rows:
            data = dict(row)
            last_seen = data.get("last_seen") or 0
            data["status"] = (
                "active" if last_seen and (now - last_seen) <= ttl else "stale"
            )
            data["age_seconds"] = round(now - last_seen, 1) if last_seen else None
            result.append(data)
        return result

    def resolve_endpoint(self, agent_id: str) -> Optional[Dict[str, Any]]:
        """Newest live session for a stable agent, else the agent's own doorbell."""
        sessions = self.list_sessions(agent_id=agent_id)
        for session in sessions:
            if session["status"] == "active":
                return session
        # An idle or resumed conversation (e.g. an agy reopened in Herdr/tmux
        # before its first hook turn) has no recent heartbeat; a live stored PID
        # or a live procmap entry (written by the status line) makes it reachable.
        for session in sessions:
            pid, host = session.get("pid"), session.get("host")
            if host in (None, "", socket.gethostname()):
                if pid and _pid_alive(int(pid)):
                    return session
                sid = str(session.get("session_id") or "")
                if sid and procmap.find_by_session(sid):
                    return session

        agent = self.get_agent(agent_id)
        with self.get_connection() as conn:
            claim_rows = conn.execute(
                "SELECT session_id FROM claims WHERE agent_id=? ORDER BY claimed_at DESC",
                (agent_id,),
            ).fetchall()
        for row in claim_rows:
            sid = str(row["session_id"] or "")
            if sid and procmap.find_by_session(sid):
                return {
                    "session_id": sid,
                    "agent_id": agent_id,
                    "harness": (agent or {}).get("framework") or "antigravity",
                    "doorbell_type": (agent or {}).get("doorbell_type") or "antigravity",
                    "doorbell_target": (agent or {}).get("doorbell_target") or "",
                    "pid": (agent or {}).get("pid"),
                    "host": (agent or {}).get("host"),
                    "last_seen": (agent or {}).get("last_seen"),
                    "status": "procmap-live",
                }

        if agent:
            return {
                "session_id": None,
                "agent_id": agent_id,
                "harness": agent.get("framework"),
                "doorbell_type": agent.get("doorbell_type"),
                "doorbell_target": agent.get("doorbell_target"),
                "pid": agent.get("pid"),
                "host": agent.get("host"),
                "last_seen": agent.get("last_seen"),
                "status": "agent-default",
            }
        return None

    def session_ids_for(self, agent_id: str) -> List[str]:
        with self.get_connection() as conn:
            rows = conn.execute(
                "SELECT session_id FROM sessions WHERE agent_id=? OR chat_address=?",
                (agent_id, agent_id),
            ).fetchall()
        return [row["session_id"] for row in rows]

    def is_session_live(
        self, session_id: str, ttl: float = DEFAULT_AGENT_TTL_SECONDS
    ) -> bool:
        """True when ``session_id`` has a recent heartbeat, live PID, or procmap entry."""
        sess = self.get_session(session_id)
        if not sess:
            return bool(procmap.find_by_session(session_id))
        now = time.time()
        last_seen = sess.get("last_seen") or 0
        if last_seen and (now - last_seen) <= ttl:
            return True
        host = sess.get("host")
        # Antigravity conversations share the host app's PID, and the procmap
        # entry keyed by that PID names whichever conversation last wrote it.
        # Neither shows that a specific chat is still open, so Antigravity
        # sessions are live only by last_seen TTL.
        if sess.get("harness") == "antigravity":
            return False
        if host in (None, "", socket.gethostname()):
            pid = sess.get("pid")
            if pid and _pid_alive(int(pid)):
                return True
            if procmap.find_by_session(session_id):
                return True
        return False

    def _unread_count_for(
        self, conn: sqlite3.Connection, addresses: Sequence[str]
    ) -> int:
        clean = [a for a in addresses if a]
        if not clean:
            return 0
        addr_ph = ",".join("?" * len(clean))
        st_ph = ",".join("?" * len(UNREAD_STATUSES))
        row = conn.execute(
            "SELECT COUNT(*) AS c FROM messages WHERE to_agent IN (%s) AND status IN (%s)"
            % (addr_ph, st_ph),
            clean + list(UNREAD_STATUSES),
        ).fetchone()
        return int(row["c"]) if row else 0

    def role_members(
        self, role_id: str, ttl: float = DEFAULT_AGENT_TTL_SECONDS
    ) -> List[Dict[str, Any]]:
        """Return every member of ``role_id`` (from role_members + legacy claims)."""
        with self.get_connection() as conn:
            rm_rows = conn.execute(
                "SELECT role_id, session_id, chat_address, joined_at, last_assigned_at "
                "FROM role_members WHERE role_id=? ORDER BY joined_at ASC",
                (role_id,),
            ).fetchall()
            claim_rows = conn.execute(
                "SELECT session_id, claimed_at FROM claims WHERE agent_id=? "
                "ORDER BY claimed_at ASC",
                (role_id,),
            ).fetchall()

        by_sid: Dict[str, Dict[str, Any]] = {}
        for r in rm_rows:
            by_sid[r["session_id"]] = {
                "role_id": role_id,
                "session_id": r["session_id"],
                "chat_address": r["chat_address"],
                "joined_at": float(r["joined_at"] or 0),
                "last_assigned_at": float(r["last_assigned_at"] or 0),
            }
        for c in claim_rows:
            sid = c["session_id"]
            if sid not in by_sid:
                by_sid[sid] = {
                    "role_id": role_id,
                    "session_id": sid,
                    "chat_address": "",
                    "joined_at": float(c["claimed_at"] or 0),
                    "last_assigned_at": 0.0,
                }

        members: List[Dict[str, Any]] = []
        with self.get_connection() as conn:
            for sid, item in by_sid.items():
                sess = self.get_session(sid) or {}
                harness = str(sess.get("harness") or "generic")
                addr = item["chat_address"] or str(sess.get("chat_address") or "")
                if not addr:
                    from agent_bus import identity as _identity

                    addr = _identity.chat_address(harness, sid)
                live = self.is_session_live(sid, ttl=ttl)
                unread = self._unread_count_for(conn, [addr, sid])
                members.append(
                    {
                        "role_id": role_id,
                        "session_id": sid,
                        "chat_address": addr,
                        "harness": harness,
                        "doorbell_type": sess.get("doorbell_type") or (
                            harness if harness in ("antigravity", "dsh", "codex", "cursor") else "file"
                        ),
                        "doorbell_target": sess.get("doorbell_target") or "",
                        "pid": sess.get("pid"),
                        "live": live,
                        "unread": unread,
                        "joined_at": item["joined_at"],
                        "last_assigned_at": item["last_assigned_at"],
                    }
                )
        return members

    def claim_role(
        self,
        session_id: str,
        role_id: str,
        chat_address: str,
        force: bool = False,
        ttl: float = DEFAULT_AGENT_TTL_SECONDS,
    ) -> Dict[str, Any]:
        """Claim or join ``role_id`` for ``session_id`` with stale takeover & mail handoff."""
        now = time.time()
        existing = self.role_members(role_id, ttl=ttl)
        others = [m for m in existing if m["session_id"] != session_id]
        live_others = [m for m in others if m["live"]]
        stale_others = [m for m in others if not m["live"]]

        removed_sids: List[str] = []
        stale_addrs: List[str] = []
        if force:
            action = "taken_over" if others else "claimed"
            removed_sids = [m["session_id"] for m in others]
            stale_addrs = [m["chat_address"] for m in others] + removed_sids
        elif not live_others:
            action = "taken_over" if stale_others else "claimed"
            removed_sids = [m["session_id"] for m in stale_others]
            stale_addrs = [m["chat_address"] for m in stale_others] + removed_sids
        else:
            action = "joined"
            removed_sids = [m["session_id"] for m in stale_others]
            stale_addrs = [m["chat_address"] for m in stale_others] + removed_sids

        inherited = 0
        with self.get_connection() as conn:
            # Remove this session from any previous role in role_members.
            conn.execute(
                "DELETE FROM role_members WHERE session_id=? AND role_id!=?",
                (session_id, role_id),
            )
            for rsid in removed_sids:
                conn.execute(
                    "DELETE FROM role_members WHERE role_id=? AND session_id=?",
                    (role_id, rsid),
                )
                conn.execute(
                    "DELETE FROM claims WHERE agent_id=? AND session_id=?",
                    (role_id, rsid),
                )
            conn.execute(
                "INSERT INTO role_members(role_id, session_id, chat_address, joined_at, last_assigned_at) "
                "VALUES(?,?,?,?,0) "
                "ON CONFLICT(role_id, session_id) DO UPDATE SET chat_address=excluded.chat_address",
                (role_id, session_id, chat_address, now),
            )
            conn.execute(
                "INSERT INTO claims(session_id, agent_id, claimed_at) VALUES(?,?,?) "
                "ON CONFLICT(session_id) DO UPDATE SET "
                "agent_id=excluded.agent_id, claimed_at=excluded.claimed_at",
                (session_id, role_id, now),
            )

            # Hand over unread role mail when taking over a free/stale role (or --force).
            if action in ("claimed", "taken_over"):
                st_ph = ",".join("?" * len(UNREAD_STATUSES))
                cur = conn.execute(
                    "UPDATE messages SET to_agent=?, routed_role=COALESCE(routed_role, ?) "
                    "WHERE to_agent=? AND status IN (%s)" % st_ph,
                    [chat_address, role_id, role_id] + list(UNREAD_STATUSES),
                )
                inherited += cur.rowcount
                clean_stale = [a for a in set(stale_addrs) if a and a != chat_address]
                if clean_stale:
                    a_ph = ",".join("?" * len(clean_stale))
                    cur2 = conn.execute(
                        "UPDATE messages SET to_agent=? "
                        "WHERE routed_role=? AND to_agent IN (%s) AND status IN (%s)"
                        % (a_ph, st_ph),
                        [chat_address, role_id] + clean_stale + list(UNREAD_STATUSES),
                    )
                    inherited += cur2.rowcount

        return {
            "action": action,
            "role_id": role_id,
            "session_id": session_id,
            "chat_address": chat_address,
            "removed_sessions": removed_sids,
            "inherited_messages": inherited,
            "members": self.role_members(role_id, ttl=ttl),
        }

    def select_role_targets(
        self,
        role_id: str,
        fanout: str = "one",
        ttl: float = DEFAULT_AGENT_TTL_SECONDS,
    ) -> List[Dict[str, Any]]:
        """Pick one (idle-first, then LRU) or all live members of ``role_id``."""
        live = [m for m in self.role_members(role_id, ttl=ttl) if m["live"]]
        if not live:
            return []
        now = time.time()
        if fanout == "all":
            chosen = live
        else:
            live.sort(
                key=lambda m: (
                    0 if m["unread"] == 0 else 1,
                    m["last_assigned_at"],
                    m["joined_at"],
                    m["session_id"],
                )
            )
            chosen = [live[0]]
        with self.get_connection() as conn:
            for member in chosen:
                conn.execute(
                    "INSERT INTO role_members(role_id, session_id, chat_address, joined_at, last_assigned_at) "
                    "VALUES(?,?,?,?,?) "
                    "ON CONFLICT(role_id, session_id) DO UPDATE SET last_assigned_at=excluded.last_assigned_at",
                    (
                        role_id,
                        member["session_id"],
                        member["chat_address"],
                        member["joined_at"] or now,
                        now,
                    ),
                )
        return chosen

    # ------------------------------------------------------------------ roles
    def get_role(self, role_id: str) -> Optional[Dict[str, Any]]:
        with self.get_connection() as conn:
            row = conn.execute(
                "SELECT * FROM roles WHERE role_id=?", (role_id,)
            ).fetchone()
        return dict(row) if row else None

    def list_roles(self) -> List[Dict[str, Any]]:
        with self.get_connection() as conn:
            rows = conn.execute(
                "SELECT * FROM roles ORDER BY builtin DESC, role_id"
            ).fetchall()
        return [dict(row) for row in rows]

    def add_role(
        self,
        role_id: str,
        icon: str,
        display_name: str = "",
        description: str = "",
    ) -> Dict[str, Any]:
        """Register a new role. Raises ValueError on invalid input or duplicates."""
        from agent_bus import identity as _identity

        error = _identity.validate_role_id(role_id) or _identity.validate_icon(icon)
        if error:
            raise ValueError(error)
        if self.get_role(role_id):
            raise ValueError("角色 '%s' 已存在" % role_id)
        with self.get_connection() as conn:
            conn.execute(
                "INSERT INTO roles(role_id, icon, display_name, description, "
                "builtin, created_at) VALUES(?,?,?,?,0,?)",
                (role_id, icon.strip(), display_name or role_id, description, time.time()),
            )
        return self.get_role(role_id) or {}

    def update_role(
        self,
        role_id: str,
        icon: str = "",
        display_name: str = "",
        description: str = "",
    ) -> bool:
        from agent_bus import identity as _identity

        if icon:
            error = _identity.validate_icon(icon)
            if error:
                raise ValueError(error)
        if not self.get_role(role_id):
            return False
        with self.get_connection() as conn:
            conn.execute(
                "UPDATE roles SET icon=COALESCE(NULLIF(?,''), icon), "
                "display_name=COALESCE(NULLIF(?,''), display_name), "
                "description=COALESCE(NULLIF(?,''), description) WHERE role_id=?",
                (icon.strip(), display_name, description, role_id),
            )
        return True

    def remove_role(self, role_id: str) -> None:
        """Remove a custom role. Built-ins and roles with claims are protected."""
        role = self.get_role(role_id)
        if not role:
            raise ValueError("角色 '%s' 不存在" % role_id)
        if role.get("builtin"):
            raise ValueError("内置角色 '%s' 不能删除" % role_id)
        if self.claims_for_agent(role_id):
            raise ValueError("角色 '%s' 仍有会话在使用，先释放对应 claim" % role_id)
        with self.get_connection() as conn:
            conn.execute("DELETE FROM roles WHERE role_id=?", (role_id,))

    # ------------------------------------------------------------------ claims
    def set_claim(self, session_id: str, agent_id: str) -> bool:
        """Bind this session to an identity after the user confirmed it."""
        with self.get_connection() as conn:
            conn.execute(
                "INSERT INTO claims(session_id, agent_id, claimed_at) VALUES(?,?,?) "
                "ON CONFLICT(session_id) DO UPDATE SET "
                "agent_id=excluded.agent_id, claimed_at=excluded.claimed_at",
                (session_id, agent_id, time.time()),
            )
        return True

    def get_claim(self, session_id: str) -> Optional[str]:
        with self.get_connection() as conn:
            row = conn.execute(
                "SELECT agent_id FROM claims WHERE session_id=?", (session_id,)
            ).fetchone()
        return row["agent_id"] if row else None

    def clear_claim(self, session_id: str) -> bool:
        with self.get_connection() as conn:
            cur = conn.execute(
                "DELETE FROM claims WHERE session_id=?", (session_id,)
            )
            return cur.rowcount > 0

    def claims_for_agent(self, agent_id: str) -> List[Dict[str, Any]]:
        with self.get_connection() as conn:
            rows = conn.execute(
                "SELECT * FROM claims WHERE agent_id=? ORDER BY claimed_at DESC",
                (agent_id,),
            ).fetchall()
        return [dict(row) for row in rows]

    def closed_claim_sessions(self) -> List[str]:
        """Sessions holding a claim whose harness process has exited.

        A claim belongs to the *conversation*, so it survives a restart/resume
        of that conversation and is never deleted automatically. This only
        tells callers which claims are currently inactive (for warnings and
        display). Claims with no session row, a remote host, or no pid are
        treated as unknown, not closed.
        """
        closed: List[str] = []
        with self.get_connection() as conn:
            rows = conn.execute(
                "SELECT c.session_id AS sid, s.pid AS pid, s.host AS host, "
                "s.last_seen AS last_seen "
                "FROM claims c JOIN sessions s ON s.session_id = c.session_id"
            ).fetchall()
        for row in rows:
            pid, host = row["pid"], row["host"]
            if not pid or host not in (None, "", socket.gethostname()):
                continue
            if time.time() - (row["last_seen"] or 0) <= DEFAULT_AGENT_TTL_SECONDS:
                continue
            if not _pid_alive(int(pid)):
                closed.append(row["sid"])
        return closed

    def list_claims(self) -> List[Dict[str, Any]]:
        with self.get_connection() as conn:
            rows = conn.execute(
                "SELECT * FROM claims ORDER BY claimed_at DESC"
            ).fetchall()
        return [dict(row) for row in rows]

    def heartbeat(self, agent_id: str, session_id: Optional[str] = None) -> bool:
        now = time.time()
        with self.get_connection() as conn:
            cur = conn.execute(
                "UPDATE agents SET last_seen=?, status='active' WHERE agent_id=?",
                (now, agent_id),
            )
            ok = cur.rowcount > 0
            if session_id:
                conn.execute(
                    "UPDATE sessions SET last_seen=?, status='active' "
                    "WHERE session_id=?",
                    (now, session_id),
                )
        return ok

    def get_agent(self, agent_id: str) -> Optional[Dict[str, Any]]:
        with self.get_connection() as conn:
            row = conn.execute(
                "SELECT * FROM agents WHERE agent_id=?", (agent_id,)
            ).fetchone()
        return dict(row) if row else None

    def public_agent(self, agent: Dict[str, Any], ttl: float) -> Dict[str, Any]:
        now = time.time()
        last_seen = agent.get("last_seen") or 0
        raw_status = agent.get("status") or "active"
        if raw_status == "disabled":
            effective = "disabled"
        elif last_seen and (now - last_seen) <= ttl:
            effective = "active"
        else:
            effective = "stale"

        return {
            "agent_id": agent.get("agent_id"),
            "framework": agent.get("framework"),
            "doorbell_type": agent.get("doorbell_type"),
            "doorbell_target": agent.get("doorbell_target"),
            "status": effective,
            "trust_level": agent.get("trust_level"),
            "capabilities": json.loads(agent["capabilities"])
            if agent.get("capabilities")
            else [],
            "pid": agent.get("pid"),
            "host": agent.get("host"),
            "last_seen": last_seen,
            "age_seconds": round(now - last_seen, 1) if last_seen else None,
            "token_id": agent.get("token_id"),
            "display_name": agent.get("display_name"),
            "role": agent.get("role"),
            "ephemeral": bool(agent.get("ephemeral")),
        }

    def list_agents(self, ttl: float = DEFAULT_AGENT_TTL_SECONDS) -> List[Dict[str, Any]]:
        with self.get_connection() as conn:
            rows = conn.execute(
                "SELECT * FROM agents ORDER BY last_seen DESC"
            ).fetchall()
        result = []
        for row in rows:
            data = self.public_agent(dict(row), ttl)
            sessions = self.list_sessions(agent_id=data["agent_id"], ttl=ttl)
            data["sessions"] = sessions
            data["current_session"] = (
                sessions[0]["session_id"]
                if sessions and sessions[0]["status"] == "active"
                else None
            )
            result.append(data)
        return result

    def resolve_recipient(self, to_agent: str) -> Tuple[str, Optional[Dict[str, Any]]]:
        """Resolve an address, including chat_address and the legacy ``coordinator`` alias."""
        exact = self.get_agent(to_agent)
        if exact:
            return to_agent, exact

        # Direct per-chat address (e.g. gemini-a1b2c3d4) stored on a session.
        with self.get_connection() as conn:
            row = conn.execute(
                "SELECT * FROM sessions WHERE chat_address=? ORDER BY last_seen DESC LIMIT 1",
                (to_agent,),
            ).fetchone()
        if row:
            sess = dict(row)
            return to_agent, {
                "agent_id": to_agent,
                "session_id": sess["session_id"],
                "framework": sess.get("harness") or "generic",
                "doorbell_type": sess.get("doorbell_type") or "file",
                "doorbell_target": sess.get("doorbell_target") or "",
                "pid": sess.get("pid"),
                "host": sess.get("host"),
                "last_seen": sess.get("last_seen"),
            }

        # A session id is an endpoint, not an identity. Resolve it to its agent.
        session = self.get_session(to_agent)
        if session:
            agent = self.get_agent(session["agent_id"])
            if agent:
                return agent["agent_id"], agent

        if to_agent == LEGACY_CLAUDE_ALIAS:
            with self.get_connection() as conn:
                row = conn.execute(
                    "SELECT * FROM agents WHERE framework LIKE 'claude%' "
                    "ORDER BY last_seen DESC LIMIT 1"
                ).fetchone()
            if row:
                resolved = dict(row)
                return resolved["agent_id"], resolved

        return to_agent, None

    # --------------------------------------------------------------- messages
    def send_message(
        self,
        from_agent: str,
        to_agent: str,
        content: str,
        topic: str = "general",
        conversation_id: str = "",
        ttl: Optional[float] = None,
        idempotency_key: Optional[str] = None,
        sender_verified: bool = False,
        trust: str = TRUST_UNVERIFIED,
        routed_role: Optional[str] = None,
    ) -> Dict[str, Any]:
        now = time.time()
        expires_at = now + (ttl if ttl is not None else DEFAULT_MESSAGE_TTL_SECONDS)

        if idempotency_key:
            existing = self._find_by_idempotency(from_agent, idempotency_key)
            if existing:
                return self._message_result(existing, idempotent=True)

        message_id = str(uuid.uuid4())
        try:
            with self.get_connection() as conn:
                conn.execute(
                    """
                    INSERT INTO messages (
                        message_id, conversation_id, from_agent, to_agent, topic,
                        content, status, sender_verified, trust, attempts,
                        idempotency_key, created_at, expires_at, routed_role
                    ) VALUES (?,?,?,?,?,?,?,?,?,0,?,?,?,?)
                    """,
                    (
                        message_id,
                        conversation_id,
                        from_agent,
                        to_agent,
                        topic,
                        content,
                        STATUS_QUEUED,
                        1 if sender_verified else 0,
                        trust,
                        idempotency_key,
                        now,
                        expires_at,
                        routed_role,
                    ),
                )
        except sqlite3.IntegrityError:
            existing = self._find_by_idempotency(from_agent, idempotency_key)
            if existing:
                return self._message_result(existing, idempotent=True)
            raise

        with self.get_connection() as conn:
            conn.execute(
                "INSERT INTO agents (agent_id, framework, last_seen) "
                "VALUES (?, 'unknown', ?) "
                "ON CONFLICT(agent_id) DO UPDATE SET last_seen=excluded.last_seen",
                (from_agent, now),
            )

        return {
            "status": STATUS_QUEUED,
            "message_id": message_id,
            "from": from_agent,
            "to": to_agent,
            "topic": topic,
            "created_at": now,
            "expires_at": expires_at,
            "sender_verified": sender_verified,
            "trust": trust,
        }

    def _find_by_idempotency(
        self, from_agent: str, idempotency_key: str
    ) -> Optional[Dict[str, Any]]:
        with self.get_connection() as conn:
            row = conn.execute(
                "SELECT * FROM messages WHERE from_agent=? AND idempotency_key=?",
                (from_agent, idempotency_key),
            ).fetchone()
        return dict(row) if row else None

    def _message_result(self, row: Dict[str, Any], idempotent: bool = False) -> Dict[str, Any]:
        return {
            "status": row.get("status"),
            "message_id": row.get("message_id"),
            "from": row.get("from_agent"),
            "to": row.get("to_agent"),
            "topic": row.get("topic"),
            "created_at": row.get("created_at"),
            "expires_at": row.get("expires_at"),
            "sender_verified": bool(row.get("sender_verified")),
            "trust": row.get("trust"),
            "idempotent": idempotent,
        }

    def mark_delivered(self, message_id: str, method: str) -> bool:
        now = time.time()
        with self.get_connection() as conn:
            row = conn.execute(
                "SELECT status FROM messages WHERE message_id=?", (message_id,)
            ).fetchone()
            if not row:
                return False
            current = row["status"]
            if current in (STATUS_DELIVERED, STATUS_ACKED, STATUS_READ):
                return True
            if current != STATUS_QUEUED:
                return False
            conn.execute(
                "UPDATE messages SET status=?, delivered_at=?, delivery_method=?, "
                "attempts=attempts+1, last_error=NULL WHERE message_id=?",
                (STATUS_DELIVERED, now, method, message_id),
            )
        return True

    def mark_delivery_failed(
        self,
        message_id: str,
        error: str,
        max_attempts: int = DEFAULT_MAX_DELIVERY_ATTEMPTS,
    ) -> bool:
        with self.get_connection() as conn:
            row = conn.execute(
                "SELECT status, attempts FROM messages WHERE message_id=?",
                (message_id,),
            ).fetchone()
            if not row:
                return False
            attempts = (row["attempts"] or 0) + 1
            new_status = (
                STATUS_FAILED
                if attempts >= max_attempts
                else (row["status"] if row["status"] == STATUS_QUEUED else STATUS_QUEUED)
            )
            conn.execute(
                "UPDATE messages SET attempts=?, last_error=?, status=? "
                "WHERE message_id=?",
                (attempts, (error or "")[:500], new_status, message_id),
            )
        return True

    def ack_message(self, agent_id: str, message_ids: Iterable[str]) -> Dict[str, Any]:
        ids = [str(m) for m in message_ids if m]
        if not ids:
            return {"acked": 0, "message_ids": []}
        now = time.time()
        placeholders = ",".join("?" * len(ids))
        session_ids = self.session_ids_for(agent_id)
        if session_ids:
            recipient_clause = "to_agent=? OR to_agent IN (%s)" % ",".join(
                "?" * len(session_ids)
            )
            recipient_params = [agent_id] + session_ids
        else:
            recipient_clause = "to_agent=?"
            recipient_params = [agent_id]

        with self.get_connection() as conn:
            rows = conn.execute(
                "SELECT message_id, status FROM messages "
                "WHERE message_id IN (%s) AND (%s)" % (placeholders, recipient_clause),
                ids + recipient_params,
            ).fetchall()
            acked = []
            for row in rows:
                if row["status"] in (STATUS_QUEUED, STATUS_DELIVERED):
                    conn.execute(
                        "UPDATE messages SET status=?, acked_at=?, "
                        "delivered_at=COALESCE(delivered_at, ?) WHERE message_id=?",
                        (STATUS_ACKED, now, now, row["message_id"]),
                    )
                    acked.append(row["message_id"])
        return {"acked": len(acked), "message_ids": acked}

    def fetch_inbox(
        self,
        agent_name: str,
        unread_only: bool = True,
        mark_read: bool = True,
        limit: int = 10,
        extra_addresses: Optional[Sequence[str]] = None,
    ) -> List[Dict[str, Any]]:
        now = time.time()
        limit = max(1, min(int(limit), 100))
        addrs: List[str] = []
        for a in [agent_name] + list(extra_addresses or []) + self.session_ids_for(agent_name):
            if a and a not in addrs:
                addrs.append(a)
        recipient_clause = "to_agent IN (%s)" % ",".join("?" * len(addrs))
        recipient_params = addrs

        with self.get_connection() as conn:
            if unread_only:
                placeholders = ",".join("?" * len(UNREAD_STATUSES))
                cur = conn.execute(
                    "SELECT * FROM messages WHERE (%s) AND status IN (%s) "
                    "ORDER BY created_at ASC LIMIT ?"
                    % (recipient_clause, placeholders),
                    recipient_params + list(UNREAD_STATUSES) + [limit],
                )
            else:
                cur = conn.execute(
                    "SELECT * FROM messages WHERE (%s) "
                    "ORDER BY created_at DESC LIMIT ?" % recipient_clause,
                    recipient_params + [limit],
                )
            rows = cur.fetchall()
            msg_ids = [r["message_id"] for r in rows]

            if mark_read and msg_ids:
                placeholders = ",".join("?" * len(msg_ids))
                conn.execute(
                    "UPDATE messages SET status=?, read_at=?, "
                    "acked_at=COALESCE(acked_at, ?), "
                    "delivered_at=COALESCE(delivered_at, ?) "
                    "WHERE message_id IN (%s)" % placeholders,
                    [STATUS_READ, now, now, now] + msg_ids,
                )

        return [self._row_to_message(row, mark_read) for row in rows]

    @staticmethod
    def _row_to_message(row: sqlite3.Row, mark_read: bool) -> Dict[str, Any]:
        return {
            "message_id": row["message_id"],
            "conversation_id": row["conversation_id"],
            "from": row["from_agent"],
            "to": row["to_agent"],
            "topic": row["topic"],
            "content": row["content"],
            "status": STATUS_READ if mark_read else row["status"],
            "sender_verified": bool(row["sender_verified"]),
            "trust": row["trust"],
            "attempts": row["attempts"],
            "delivery_method": row["delivery_method"],
            "created_at": row["created_at"],
            "delivered_at": row["delivered_at"],
            "acked_at": row["acked_at"],
            "read_at": row["read_at"],
            "expires_at": row["expires_at"],
        }

    def fetch_history(
        self, agent_a: str, agent_b: str, limit: int = 20
    ) -> List[Dict[str, Any]]:
        limit = max(1, min(int(limit), 500))
        with self.get_connection() as conn:
            rows = conn.execute(
                """
                SELECT * FROM messages
                WHERE (from_agent=? AND to_agent=?)
                   OR (from_agent=? AND to_agent=?)
                ORDER BY created_at DESC LIMIT ?
                """,
                (agent_a, agent_b, agent_b, agent_a, limit),
            ).fetchall()

        return [self._row_to_message(r, mark_read=False) for r in reversed(rows)]

    def expire_messages(self) -> int:
        now = time.time()
        with self.get_connection() as conn:
            cur = conn.execute(
                "UPDATE messages SET status=? "
                "WHERE expires_at IS NOT NULL AND expires_at < ? "
                "AND status IN (?,?,?)",
                (STATUS_EXPIRED, now, STATUS_QUEUED, STATUS_DELIVERED, STATUS_ACKED),
            )
            return cur.rowcount

    def stats(self) -> Dict[str, Any]:
        with self.get_connection() as conn:
            by_status = {
                row["status"]: row["count"]
                for row in conn.execute(
                    "SELECT status, COUNT(*) AS count FROM messages GROUP BY status"
                ).fetchall()
            }
            agents = conn.execute("SELECT COUNT(*) AS c FROM agents").fetchone()["c"]
            total = conn.execute("SELECT COUNT(*) AS c FROM messages").fetchone()["c"]
        return {
            "schema_version": SCHEMA_VERSION,
            "messages_total": total,
            "messages_by_status": by_status,
            "agents_total": agents,
        }
