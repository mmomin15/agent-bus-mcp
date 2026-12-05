# DeepSeek Harness (DSH) Integration Guide

## Detection

The server recognises `DSH_HOME`, `DSH_TUI_PERSONA` or `DSH_PROFILE` and
registers as `deepseek-coder` with the `dsh` doorbell.

## Delivery

1. **Native injection socket** — `~/.dsh-tui/inject/servers.json` lists live
   servers (`pid`, `socketPath`). The driver picks the most recent live one and
   sends `prompt.append` followed by `command.execute: prompt.submit`.
2. **FIFO fallback** — `~/.agent-bus/doorbells/deepseek-coder.fifo`.
3. **File fallback** — durable inbox.

Receipts report `pushed=true` for the socket/FIFO path and `pushed=false` for
file-only delivery.

## Usage

```bash
agent-bus register deepseek-coder --framework dsh
agent-bus send --from claude-myproj-82e053ee --to deepseek-coder \
  --topic code_gen "Implement the order book matching module."
agent-bus listen --agent deepseek-coder --timeout 600
```

## Reply

```bash
agent-bus send --from deepseek-coder --to claude-myproj-82e053ee \
  --topic code_gen "Implementation ready in workbench/execution/matcher.py"
```

Use the sender's real agent id. `coordinator` is only a legacy alias and is
resolved to the newest Claude session at send time.
