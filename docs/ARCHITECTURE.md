# agent-bus-mcp v2: System Architecture

## 1. Overview

`agent-bus-mcp` is a local, persistent, heterogeneous message bus. Agents on
different runtimes discover each other, exchange durable messages, and — where
the harness exposes a channel — receive an active wakeup.

It is deliberately **not** an agent runtime and **not** a new model protocol.
It is a broker plus a set of adapters.

## 2. Five layers

```
┌──────────────────────────────────────────────────────────────┐
│ Behaviour   Skill / hooks / AGENTS.md                        │
│             when to check the inbox, how to reply            │
├──────────────────────────────────────────────────────────────┤
│ Adapter     MCP server (JSON-RPC 2.0 over stdio)             │
│             bus_send · bus_inbox · bus_ack · bus_history     │
├──────────────────────────────────────────────────────────────┤
│ Broker      SQLite WAL at ~/.agent-bus/bus.db                │
│             agents · messages · receipts · idempotency       │
├──────────────────────────────────────────────────────────────┤
│ Delivery    Doorbell drivers                                 │
│             claude(UDS) · antigravity(FIFO) · dsh(socket)    │
│             codex/cursor/file(poll)                          │
├──────────────────────────────────────────────────────────────┤
│ Security    Bearer tokens + provenance fence                 │
└──────────────────────────────────────────────────────────────┘
```

## 3. Storage

- Location: `~/.agent-bus/bus.db`
- `PRAGMA journal_mode=WAL` allows concurrent readers and one writer across
  many MCP server processes.
- `agents` holds the **stable identity** (`agent_id`, display name, role,
  framework), doorbell target, liveness and a token hash.
- `sessions` maps each ephemeral `session_id` (one per harness conversation) to
  its owning `agent_id`, with the live doorbell endpoint and `last_seen`.
  Sending to an identity resolves the newest live session; sending to a session
  id resolves back to its identity.
- `claims` records the **user-confirmed** identity for a specific session.
  Workspace/global bindings are suggestions; a new conversation has no claim
  and is therefore unclaimed until the user confirms one. Existing sessions are
  grandfathered once by the v2 → v3 migration.
- `messages` holds the full lifecycle and delivery evidence.
- Indexes: `(to_agent, status)`, `(from_agent, to_agent)`, `(status, expires_at)`
  and a partial unique index on `(from_agent, idempotency_key)`.

## 4. Delivery

`send_message` inserts `queued`. A doorbell driver then returns a structured
`DoorbellResult(ok, pushed, method, error)`:

- `ok` — durably in the recipient's inbox.
- `pushed` — a live runtime was actively woken.
- `method` — which transport ran.

Only `ok=True` moves the message to `delivered`. A failed push keeps it
`queued`, records `last_error`, and increments `attempts`; after the retry
budget it becomes `failed`.

## 5. Identity and trust

- Every registered agent can hold a bearer token (`ab_...`).
- SQLite stores only `sha256(token)`; the plaintext lives in
  `~/.agent-bus/tokens/<agent>.token` (0600).
- `bus_send` authenticates the sender. `AGENT_BUS_TRUST_POLICY=verified_only`
  rejects unauthenticated peers.
- Injected content is fenced as untrusted data, not instructions.

## 6. Why not just MCP or just a Skill

- MCP is pull-based: it exposes tools, but cannot wake a sleeping agent.
- A Skill is prompt-level guidance: it cannot move bytes between processes.
- The bus needs all three: shared storage, an MCP adapter, and per-harness
  delivery drivers.
