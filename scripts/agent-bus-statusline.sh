#!/usr/bin/env bash
# Claude Code statusLine wrapper: keep the user's existing status line and
# append the agent-bus identity segment.
#
# The base status line is configurable:
#   AGENT_BUS_BASE_STATUSLINE=/path/to/existing.sh
# If it is missing or fails, only the identity segment is printed.

set -uo pipefail

INPUT=$(cat)

BASE_CMD="${AGENT_BUS_BASE_STATUSLINE:-$HOME/.claude/ccline/ccline-with-cache.sh}"
BASE=""
if [ -x "$BASE_CMD" ]; then
  BASE=$(printf '%s' "$INPUT" | "$BASE_CMD" 2>/dev/null || true)
fi

IDENT=$(printf '%s' "$INPUT" | python3 "$HOME/.agent-bus/bin/agent-bus-statusline.py" 2>/dev/null || true)

SEP=$'\033[37m | \033[0m'
if [ -n "$BASE" ] && [ -n "$IDENT" ]; then
  printf '%s%b%s\n' "$BASE" "$SEP" "$IDENT"
elif [ -n "$BASE" ]; then
  printf '%s\n' "$BASE"
elif [ -n "$IDENT" ]; then
  printf '%s\n' "$IDENT"
fi
