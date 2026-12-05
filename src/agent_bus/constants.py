"""Shared constants for agent-bus v2.

Keeping the message lifecycle, trust levels and limits in one module makes the
state machine auditable and prevents string drift between the DB, server and
drivers.
"""

from __future__ import annotations

SCHEMA_VERSION = 4
SERVER_VERSION = "2.0.0"

# --- Message lifecycle -------------------------------------------------------
# queued    : persisted, not yet handed to the recipient runtime
# delivered : the recipient's doorbell accepted it (inbox/file/UDS/FIFO)
# acked     : the recipient explicitly confirmed receipt
# read      : the recipient pulled it from the inbox
# failed    : delivery exhausted its retries
# expired   : TTL elapsed before it was read
STATUS_QUEUED = "queued"
STATUS_DELIVERED = "delivered"
STATUS_ACKED = "acked"
STATUS_READ = "read"
STATUS_FAILED = "failed"
STATUS_EXPIRED = "expired"

MESSAGE_STATUSES = (
    STATUS_QUEUED,
    STATUS_DELIVERED,
    STATUS_ACKED,
    STATUS_READ,
    STATUS_FAILED,
    STATUS_EXPIRED,
)

# Statuses that still count as "unread" for inbox purposes.
UNREAD_STATUSES = (STATUS_QUEUED, STATUS_DELIVERED, STATUS_ACKED)

# Allowed forward transitions. Retry is the only backward edge (failed -> queued).
VALID_TRANSITIONS = {
    STATUS_QUEUED: {STATUS_DELIVERED, STATUS_FAILED, STATUS_EXPIRED},
    STATUS_DELIVERED: {STATUS_ACKED, STATUS_READ, STATUS_FAILED, STATUS_EXPIRED},
    STATUS_ACKED: {STATUS_READ},
    STATUS_READ: set(),
    STATUS_FAILED: {STATUS_QUEUED},
    STATUS_EXPIRED: set(),
}

# --- Trust / provenance ------------------------------------------------------
TRUST_VERIFIED = "verified"
TRUST_UNVERIFIED = "unverified"
TRUST_LEVELS = (TRUST_VERIFIED, TRUST_UNVERIFIED)

TRUST_POLICY_OPEN = "open"
TRUST_POLICY_VERIFIED_ONLY = "verified_only"
TRUST_POLICIES = (TRUST_POLICY_OPEN, TRUST_POLICY_VERIFIED_ONLY)

# --- Limits and defaults -----------------------------------------------------
DEFAULT_AGENT_TTL_SECONDS = 120.0
DEFAULT_MESSAGE_TTL_SECONDS = 24 * 3600
DEFAULT_MAX_CONTENT_BYTES = 64 * 1024
DEFAULT_MAX_DELIVERY_ATTEMPTS = 3

DEFAULT_INBOX_LIMIT = 10
MAX_INBOX_LIMIT = 100

DEFAULT_WAIT_SECONDS = 30
MAX_WAIT_SECONDS = 45

# --- Legacy compatibility ----------------------------------------------------
# Older peers address the newest Claude session as "coordinator". We keep the
# alias, but resolve it at send time to the most recently active session
# instead of letting a stale row capture every message.
LEGACY_CLAUDE_ALIAS = "coordinator"
STATUSLINE_URI = "ui://agent-bus/statusline"
