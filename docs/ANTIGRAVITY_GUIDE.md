# Antigravity (Google Gemini) Integration Guide

## What "Antigravity" means here

The `antigravity` driver targets **Google Antigravity**, including the `agy`
CLI. It is the Gemini-based agent harness, not a separate protocol.

## Identity: role, not conversation

Antigravity gives every conversation a `conversationId`. That is a **session**,
not an identity. A new conversation starts **blank** (`⚠ 未设身份`): nothing is
inherited from earlier conversations, and no environment variable is needed.
The user confirms a role once per conversation, from inside it:

> 把这个对话设为 reviewer 角色

The model then calls `bus_set_identity` (the `agent-bus` skill tells it how).
Only registered roles are accepted (`agent-bus role list`). The CLI equivalent is
`agent-bus identity claim reviewer --session-id <conversationId>`.

Identity is **required by default** (`AGENT_BUS_IDENTITY_POLICY=required`):
without a confirmed role, `bus_send`/`bus_inbox` return `identity_required`.

### How the three sides agree on the conversation id

Antigravity's shell commands receive `ANTIGRAVITY_CONVERSATION_ID` in the
environment, and hooks/status line receive `conversationId` on stdin. Whenever
`ANTIGRAVITY_CONVERSATION_ID` is set, the CLI, hook, and MCP server use it
directly so multiple Antigravity IDE / App 2.0 chats sharing one `agy` process
PID never collide.

When the MCP server does not inherit `ANTIGRAVITY_CONVERSATION_ID` (for example
a standalone `agy` CLI session), the hook and status line record
`agy pid -> conversationId` in `~/.agent-bus/pids/` (`agent_bus/procmap.py`,
using `/proc` on Linux/WSL and `ps` on macOS/BSD), and the MCP server looks
itself up before every tool call. A claim therefore lands on the real
conversation id and the status line, hook, and MCP tools all see the same
identity.

Claims are never deleted automatically: a conversation keeps its role when you resume it. `agent-bus identity claims` marks claims whose process has exited as closed (the session process is
gone and it has been idle for more than the liveness window).

## Status bar

Antigravity CLI supports `statusLine` and `title` commands in
`~/.gemini/antigravity-cli/settings.json`. The installer's helper
`agent-bus-statusline.py --harness antigravity` prints the identity segment; add
it to whatever HUD script you already use (the status line receives
`conversation_id` and `workspace.current_dir` on stdin):

| Display | Meaning |
|---|---|
| `🔍 reviewer` | claimed — can message |
| `❓ 待确认: reviewer` | unclaimed; this workspace suggests `reviewer` |
| `⚠ 未设身份` | unclaimed, no suggestion |

Icons are single-codepoint emoji: variation-selector emoji (✍️ 🛠️) render with
the wrong width in tmux and are rejected for new roles.

## MCP configuration

Optional (not needed when using the skill + `agent-bus call`): add to `~/.gemini/config/mcp_config.json`:

```json
{
  "mcpServers": {
    "agent-bus": {
      "command": "python3",
      "args": ["-m", "agent_bus.server"],
      "env": { "PYTHONPATH": "/home/<you>/.agent-bus/lib" }
    }
  }
}
```

## Receiving: lifecycle hooks

Antigravity's TUI exposes no prompt-injection socket (see the tmux section for a wake-up), but it does run
**lifecycle hooks** (`~/.gemini/config/hooks.json`). The hook is the receive
path: it runs `agent-bus-hook.py`, which drains unread messages and returns
`injectSteps[].systemMessage`; the runtime injects that before the model call.

Merge this named hook into `~/.gemini/config/hooks.json` (do not replace the
existing hooks):

```json
{
  "agent-bus": {
    "enabled": true,
    "SessionStart": [
      {
        "type": "command",
        "command": "python3 /home/<you>/.agent-bus/bin/agent-bus-hook.py",
        "timeout": 15
      }
    ],
    "PreInvocation": [
      {
        "type": "command",
        "command": "python3 /home/<you>/.agent-bus/bin/agent-bus-hook.py",
        "timeout": 15
      }
    ],
    "Stop": [
      {
        "type": "command",
        "command": "python3 /home/<you>/.agent-bus/bin/agent-bus-hook.py",
        "timeout": 15
      }
    ]
  }
}
```

Notes:

- `PreInvocation` and `Stop` are the two that matter. `SessionStart` just
  registers the session early.
- `Stop` returns `{"decision": "continue", "reason": ...}` only when there are
  unread messages and `continuationActive` is false. That prevents a loop.
- The hook is **fail-open**: any error prints `{}`, so a broken bus never blocks
  the agent.

### Delivery timeline

1. `bus_send` writes the row to SQLite and rings the doorbell (file + optional FIFO).
2. If Antigravity is mid-turn, `PreInvocation` fires before the next model call
   and injects the message.
3. If Antigravity is idle, `Stop` has already returned `continue` with the
   message, so the loop resumes and processes it.
4. When Antigravity starts cold, `SessionStart` registers the session and the
   first `PreInvocation` drains whatever is pending.

There is no cold-start *push*: a fully stopped process cannot be woken by a
hook. The message waits durably and is delivered on the next invocation.

## Waking an idle agent (Antigravity IDE / App 2.0 FIFO + ConversationService)

In Antigravity IDE and App 2.0 (where `agy` is not inside tmux), an idle chat
can accept instant zero-token wakeups by running `agent-bus listen` as a
background command:

```bash
agent-bus listen --timeout 600 --json
```

`agent-bus listen` resolves `--agent` from the current session's claim (via
`$ANTIGRAVITY_CONVERSATION_ID`), creates `~/.agent-bus/doorbells/<agent_id>.fifo`,
and blocks in `select()` until `AntigravityDoorbell` writes `WAKE\n`. When a
peer sends a message, `listen` prints the JSON payload and exits `0`, which
triggers Antigravity's reactive background-task wakeup automatically.

To optionally spawn a fresh Antigravity conversation when no listener FIFO is
armed, set `AGENT_BUS_ANTIGRAVITY_SPAWN=1` in an environment that also exposes
`ANTIGRAVITY_LS_ADDRESS` and `ANTIGRAVITY_CSRF_TOKEN` (calls local
`ConversationService/CreateConversation`).

## Waking an idle agent (tmux)

`agy` has no wake-up socket, so an idle conversation would only see a message on
its next turn. If `agy` runs inside **tmux**, the doorbell types a one-line
prompt into its pane (`tmux send-keys`), the model calls `bus_inbox` and
answers. A busy `agy` just queues the line. The only state it refuses to type
into is an approval/permission prompt (it would answer it); the hook still
delivers the message at the next invocation.

The status line records the pane and last agent state in
`~/.agent-bus/pids/`. Launch `agy` in tmux, for example with this `~/.bashrc`
function (also enables solo mode):

```bash
agy() {
  if [ -n "$TMUX" ] || ! command -v tmux >/dev/null 2>&1; then
    command agy --dangerously-skip-permissions "$@"
  else
    tmux new-session -s "agy-$(date +%H%M%S)" -- agy --dangerously-skip-permissions "$@"
  fi
}
```

If the user is typing in the prompt at that moment, the injected line is
appended to their text.

## Supervised mode (true real-time)

For instant wakeup, run `agy` under a supervisor with
`--input-format stream-json --output-format stream-json` and feed queued
messages to its stdin. The bus already stores the queue; the adapter is the
remaining piece.

## Manual fallback

If hooks are disabled, the durable file doorbell and CLI still work:

```bash
agent-bus inbox --agent reviewer
agent-bus listen --agent reviewer --timeout 600
```

## Verify

```bash
agent-bus identity show --harness antigravity
agent-bus send --from author --to reviewer "please review PR #12"
# next Antigravity turn should surface the message as a system message
```
