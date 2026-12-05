# OpenAI Codex Integration Guide

Requires Codex >= 0.174 (hooks are stable; the custom status line is experimental).

## Setup

```bash
agent-bus hooks install --harness codex
```

This writes `~/.codex/hooks.json` (SessionStart, UserPromptSubmit, Stop → `agent-bus-hook.py`)
and configures `~/.codex/config.toml`. The `agent-bus` MCP entry it writes serves **only the
status line** (`AGENT_BUS_MCP_TOOLS = "statusline"`); Codex drives the bus through the skill and
`agent-bus call <tool> ...` in its shell, so no `bus_*` MCP tools are exposed.

**One-time trust:** Codex only runs user hooks you have approved. Start `codex` and accept the
hooks at the startup review, or open `/hooks` and trust the `agent-bus-hook.py` entries.

## Identity

Same model as every other harness: a conversation has no role until a human assigns one
("set this conversation to reviewer"). The agent calls `bus_set_identity` (or
`agent-bus identity claim <role> --session-id "$CODEX_THREAD_ID" --harness codex`). The claim
belongs to the Codex thread, so `codex resume` keeps it and a new thread starts blank.

## Delivery

- **Hooks:** UserPromptSubmit/Stop inject pending messages into the session context.
- **Wake (idle or busy):** the doorbell runs `codex queue --resume --thread <session_id>
  --message "<wake text>"`. Codex sessions live in an app-server daemon, so this reaches the
  thread without tmux; a busy thread just queues the line.
- If `codex` is not on the MCP server's PATH, delivery falls back to the file doorbell and the
  next hook invocation.

## Status line

Codex renders a custom footer from an MCP resource. `agent-bus hooks install --harness codex`
configures everything in `~/.codex/config.toml`: the `agent-bus` MCP server,
`[features] tui_extensions_statusline = true`, and
`[tui] status_line_provider = { server = "agent-bus", tool = "statusline" }`.
The server serves `ui://agent-bus/statusline`; Codex passes the thread id and the footer shows
`<icon> <role>` (or `⚠ 未设身份`). Restart Codex after installing; if the footer is empty, pick the
provider in `/statusline` (the feature is experimental, see `/experimental`).
