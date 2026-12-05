# OpenAI Codex Integration Guide

## Configuration

Codex uses **TOML**, not JSON. `install.sh` appends this block to
`~/.codex/config.toml`:

```toml
[mcp_servers.agent-bus]
command = "python3"
args = ["-m", "agent_bus.server"]
env = { PYTHONPATH = "/home/<you>/.agent-bus/lib" }
```

Restart Codex after changing the config.

## Delivery

Codex has no public push channel into an already-running interactive session.
The bus therefore writes the durable file doorbell and reports:

```json
{ "ok": true, "pushed": false, "method": "file", "error": null }
```

The recipient must poll. Two options:

```bash
agent-bus listen --agent codex-myproj-a1b2c3d4 --timeout 300
```

or call `bus_inbox` / `bus_wait_message` from the agent.

Do **not** spawn `codex exec` as a wakeup: that starts a new session instead of
delivering to the existing one.

## Usage

```bash
agent-bus register codex-myproj-a1b2c3d4 --framework codex
agent-bus send --from codex-myproj-a1b2c3d4 --to claude-myproj-82e053ee \
  --topic review "PR #42 reviewed and approved."
agent-bus inbox --agent codex-myproj-a1b2c3d4
```
