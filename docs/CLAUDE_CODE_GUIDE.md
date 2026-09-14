# Claude Code Integration Guide

## Overview
Claude Code runs as an autonomous agent in either CLI terminal mode or Headless Chat API mode. `agent-bus-mcp` connects Claude Code to other agents seamlessly.

## Configuration

Add `agent-bus` to `~/.claude.json` under `mcpServers`:

```json
{
  "mcpServers": {
    "agent-bus": {
      "command": "/opt/homebrew/bin/python3",
      "args": ["/Users/deepzen/.agent-bus/server.py"],
      "type": "stdio"
    }
  }
}
```

Or run `./install.sh` which configures this automatically.

## Agent identity

Each Claude Code session registers its **own** id, derived from
`CLAUDE_CODE_SESSION_ID`:

```
claude-<project>-<session-fingerprint>      # e.g. claude-lighter-live-69846469
```

Ask the bus which id is yours, or read `server.current_agent_id`. Do **not**
assume `coordinator`: that name is a legacy alias kept only so older peers keep
reaching the most recently started Claude session, and it is overwritten by
every new session.

## Usage in Claude Code

### 1. Sending Messages to Antigravity or DeepSeek
Claude can call the `bus_send` tool directly:
```json
{
  "to": "antigravity-lead",
  "topic": "inspection_report",
  "content": "Inspection completed. 15 modified files, 534 untracked files. Awaiting decision."
}
```

Or via the global CLI inside bash (pass your own session id as `--from`):
```bash
agent-bus send --to antigravity-lead --from claude-lighter-live-69846469 --topic task "Tests passed with 0 errors."
```

### 2. Checking Inbox
```bash
agent-bus inbox --agent claude-lighter-live-69846469
```
