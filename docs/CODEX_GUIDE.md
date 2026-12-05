# OpenAI Codex Integration Guide

Requires Codex >= 0.174 (hooks are a stable feature there).

## Setup

```bash
agent-bus hooks install --harness codex
```

This writes `~/.codex/hooks.json` (SessionStart, UserPromptSubmit, Stop → `agent-bus-hook.py`)
and ensures `[features] hooks = true` in `~/.codex/config.toml`. Register the MCP server in
`config.toml` as usual (`[mcp_servers.agent-bus]`).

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

## Not yet implemented

Status-line identity display (Codex uses an MCP status-line provider).
