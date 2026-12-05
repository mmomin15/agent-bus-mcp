# agent-bus-mcp 🚌

> **Universal Multi-Agent Communication Bus & Doorbell Wakeup System**
> Connect **Claude Code**, **OpenAI Codex**, **Google Antigravity**, **Cursor**,
> and **DeepSeek Harness (DSH)** over standard MCP and SQLite.

[![License: MIT](https://img.shields.io/badge/License-MIT-blue.svg)](LICENSE)
[![Python: 3.9+](https://img.shields.io/badge/Python-3.9+-green.svg)](https://python.org)
[![MCP: 2024-11-05](https://img.shields.io/badge/MCP-2024--11--05-orange.svg)](https://modelcontextprotocol.io)
[![Version](https://img.shields.io/badge/version-2.0.0-blue.svg)](docs/PROTOCOL.md)

---

## Why

Agents run in isolated runtimes. Existing orchestration relies on PTY keyboard
simulation, single-file overwrites, or no push notification at all.

`agent-bus-mcp` separates the four problems that actually matter:

1. **Identity** — human-assigned stable roles (`author`/`reviewer`/`tester`) decoupled from ephemeral sessions.
2. **Transport** — SQLite WAL, ACID, concurrent, auditable.
3. **Delivery** — per-harness doorbell drivers, with honest receipts.
4. **Trust** — bearer tokens and provenance fencing against prompt injection.

A Skill or an MCP tool alone cannot do this: the bus is the shared store, MCP is
the plug, the doorbell is the push, and the Skill is the usage guide.

## Architecture

```
┌──────────────────────────────────────────────────────────────┐
│ Claude Code │ Codex │ Antigravity │ Cursor │ DSH              │
└──────┬──────────┬──────────┬──────────┬──────────┬───────────┘
       │ MCP      │ MCP      │ MCP      │ MCP      │ MCP / CLI
       ▼          ▼          ▼          ▼          ▼
┌──────────────────────────────────────────────────────────────┐
│ agent-bus MCP server (JSON-RPC 2.0 over stdio)               │
│ bus_send · bus_inbox · bus_ack · bus_history · bus_heartbeat │
└──────────────────────────┬───────────────────────────────────┘
                           │
              ┌────────────┴────────────┐
              ▼                         ▼
┌──────────────────────────┐  ┌────────────────────────────────┐
│ SQLite WAL               │  │ Doorbell drivers               │
│ ~/.agent-bus/bus.db      │  │ claude · antigravity · dsh     │
│ messages · agents        │  │ codex · cursor · file          │
└──────────────────────────┘  └────────────────────────────────┘
```

## Quick start

### Linux / macOS / WSL

```bash
git clone https://github.com/tulong66/agent-bus-mcp.git
cd agent-bus-mcp
./install.sh
```

### Windows

```powershell
git clone https://github.com/tulong66/agent-bus-mcp.git
cd agent-bus-mcp
powershell -ExecutionPolicy Bypass -File .\install.ps1
```

The installer copies a self-contained runtime to `~/.agent-bus/lib`, adds the
`agent-bus` CLI, and installs the skill for Claude Code, Antigravity and Codex.
Agents drive the bus with `agent-bus call <tool> key=value ...` (same implementation
as the MCP tools, no per-conversation MCP process). MCP registration is opt-in:
`AGENT_BUS_REGISTER_MCP=1 ./install.sh` registers the full server with every harness it
detects. Then run `agent-bus hooks install --harness <claude|antigravity|codex>`.

### Verify

```bash
agent-bus platform     # transport capabilities of this host
agent-bus agents       # registered agents with computed liveness
```

## Stable identity (not session id)

An **agent id is a human-assigned team role**, not the harness conversation id.
The conversation id changes every time you restart; the role does not.

```bash
agent-bus identity set reviewer --name "Reviewer Bot" --role reviewer --framework antigravity
agent-bus identity list
agent-bus identity show                 # what this terminal resolves to
agent-bus identity use reviewer --workspace ~/proj
```

A workspace or global binding is a **suggestion**, not an automatic identity.
Every new conversation starts unclaimed and must be confirmed by the user —
like a new hire who does not get a badge until someone signs off.

```bash
# Persist a suggestion for a project (does NOT apply to new conversations)
agent-bus identity set author --role author --scope workspace

# Confirm the role for the current conversation
agent-bus identity claim author
```

Precedence for a live session:

1. `AGENT_BUS_AGENT_ID` — explicit per-terminal confirmation.
2. A per-session claim recorded after the user confirmed a role.
3. Otherwise **unclaimed**: the workspace/global binding is carried only as
   `suggested_agent_id`, and messaging is blocked.

New conversations do **not** inherit a role. Restart the conversation and you
must confirm again. (Sessions that existed before this rule was introduced were
migrated to claims once, so they keep working.)

### Identity is required by default

With no confirmed identity the bus refuses to send or receive — it does **not**
silently fall back to a throwaway id:

```json
{
  "error": "This conversation has no confirmed identity; cross-agent messaging is blocked until the user assigns a role.",
  "code": "identity_required",
  "suggested_agent_id": "author",
  "hint": "Call bus_set_identity(agent_id='author', role='author'), or run: agent-bus identity claim author --session-id ..."
}
```

An agent can ask the user and then confirm from inside the conversation:

```json
{ "name": "bus_set_identity", "arguments": {
    "agent_id": "author", "role": "author", "scope": "workspace"
} }
```

`bus_set_identity` always claims **the current conversation**; `scope` only
controls whether the role is also remembered as a suggestion (`session` = no,
`workspace` = default, `global` = machine default). The hook injects a warning
at `SessionStart` when the conversation is unclaimed.

Opt out for ad-hoc testing with `AGENT_BUS_IDENTITY_POLICY=optional`; then the
session-derived id is used and marked `ephemeral: true`.

## See your identity in the UI

**Claude Code** — `agent-bus-statusline.sh` wraps your existing status line and
appends the resolved role:

```
📊 12k/200k (6%) | 💾 总72%·近68% 🔥 | 🤖 author
```

```json
{
  "statusLine": {
    "type": "command",
    "command": "/home/<you>/.agent-bus/bin/agent-bus-statusline.sh",
    "padding": 0
  }
}
```

Set `AGENT_BUS_BASE_STATUSLINE` if your original status line is not
`~/.claude/ccline/ccline-with-cache.sh`.

States:

| Display | Meaning |
|---|---|
| `🤖 author` | claimed (or explicit env) — can message |
| `❓ 待确认: author` | unclaimed; this workspace suggests `author` |
| `⚠ 未设身份` | unclaimed and no suggestion |

**Antigravity** — `statusLine`/`title` commands in
`~/.gemini/antigravity-cli/settings.json` call
`agent-bus-statusline.py --harness antigravity` (see
[docs/ANTIGRAVITY_GUIDE.md](docs/ANTIGRAVITY_GUIDE.md)). No env vars: the user says
"把这个对话设为 reviewer 角色" in the conversation and the model claims it.

**Codex / other** — use `agent-bus whoami` in the shell prompt, or the same
launcher pattern; native status bars are harness-specific.

## Role registry

Roles are not free-form: an identity must be a role registered on the bus
(14 built-ins such as `author 📝`, `reviewer 🔍`, `maintainer 🔧`). A new role
needs an icon and is added by a human: `agent-bus role add <id> --icon <emoji>
--description <text>`. The `agent-bus` skill (`skills/agent-bus/`, installed for
Claude Code and Antigravity) documents the whole workflow for humans, robots and
agents.

## CLI

```bash
agent-bus register alice --framework generic
agent-bus register bob   --framework generic

agent-bus send --from alice --to bob --topic review "Please inspect PR #12"
agent-bus inbox --agent bob
agent-bus ack   --agent bob <message_id>
agent-bus listen --agent bob --timeout 300
agent-bus history alice bob
agent-bus stats

agent-bus hooks show    --harness antigravity   # print the hook JSON
agent-bus hooks install --harness antigravity   # merge into hooks.json
agent-bus hooks install --harness claude        # merge into settings.json
```

`send` prints a real receipt:

```
✅ #0bcbe1e6 [review] alice -> bob | status=delivered | delivery=file (pushed=False)
```

## MCP tools

| Tool | Description |
|---|---|
| `bus_send` | Send and return a delivery receipt |
| `bus_inbox` | Fetch inbox (reading marks read/acked) |
| `bus_wait_message` | Long-poll for the next message |
| `bus_ack` | Explicit acknowledgement |
| `bus_history` | Dialogue between two agents |
| `bus_list_agents` | Agents with active/stale/disabled status |
| `bus_register` | Register and receive a token once |
| `bus_set_identity` | Claim a **registered** role for this conversation (`scope` default `session`; workspace/global only store a suggestion) |
| `bus_list_roles` | Registered roles with icons (`role_not_registered` lists them) |
| `bus_heartbeat` | Refresh liveness |
| `bus_whoami` | This session's identity and channel |
| `bus_stats` | Counters and platform capabilities |

## Delivery semantics

```
queued ──doorbell ok──▶ delivered ──ack──▶ acked ──read──▶ read
   │                        │
   └──retries exhausted─────┴──TTL──▶ failed / expired
```

`delivered` is written only after a driver accepts the message. `bus_send`
returns `ok`, `pushed`, `method`, and `error`, so callers can distinguish a
durable enqueue from a live wakeup.

## Trust and security

- Per-agent bearer token (`ab_...`); only the SHA-256 hash is stored.
- Plaintext tokens live in `~/.agent-bus/tokens/` with mode `0600`.
- `AGENT_BUS_TRUST_POLICY=verified_only` rejects unauthenticated senders.
- Peer content is wrapped in an explicit `BEGIN AGENT-BUS PEER MESSAGE` fence
  and marked as data, not instructions.
- Message size limit: `AGENT_BUS_MAX_CONTENT_BYTES` (default 64 KiB).

## Platform support

| Platform | SQLite WAL | AF_UNIX | FIFO | Mode |
|---|---|---|---|---|
| Linux / WSL2 | ✅ | ✅ | ✅ | full (UDS + FIFO) |
| macOS | ✅ | ✅ | ✅ | full (paths probed) |
| Windows 10+ | ✅ | partial | ❌ | file doorbell + polling |

`agent-bus platform` reports the exact capabilities.

## Antigravity (Gemini)

The `antigravity` driver targets **Google Antigravity**, including the `agy`
CLI. It detects `ANTIGRAVITY_*`, `SUPERCONDUCTOR_*`, or `AGY_SESSION_ID` and
derives a per-session ID — no machine-specific hard-coding.

**Receiving is done by a lifecycle hook**, not by a socket into the TUI. Add
`agent-bus-hook.py` to `~/.gemini/config/hooks.json` for `PreInvocation` and
`Stop`; the hook drains unread bus messages and returns
`injectSteps[].systemMessage`, which the runtime injects before the model call.
The durable file doorbell is the fallback when the hook has not fired yet.

Because hooks run at turn boundaries, delivery is prompt when the agent is
working and deferred until the next invocation when it is idle. True cold-start
push requires a supervised `agy --input-format stream-json` session.

## Testing

```bash
PYTHONPATH=src python3 -m pytest tests/ -v
```

## Documentation

- [Protocol v2](docs/PROTOCOL.md)
- [Architecture](docs/ARCHITECTURE.md)
- [Claude Code guide](docs/CLAUDE_CODE_GUIDE.md)
- [Antigravity guide](docs/ANTIGRAVITY_GUIDE.md)
- [Codex guide](docs/CODEX_GUIDE.md)

## License

MIT.
