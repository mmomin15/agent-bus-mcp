#!/usr/bin/env bash
# ==============================================================================
# agent-bus-mcp v2 installer (Linux / macOS / WSL)
#
# Installs a self-contained copy under ~/.agent-bus/lib, registers the MCP
# server with every harness it can find, and initializes the SQLite bus.
# ==============================================================================

set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
BASE_DIR="${HOME}/.agent-bus"
LIB_DIR="${BASE_DIR}/lib"
PYTHON_BIN="${PYTHON_BIN:-$(command -v python3 || true)}"

if [ -z "${PYTHON_BIN}" ]; then
  echo "❌ python3 not found on PATH" >&2
  exit 1
fi

"${PYTHON_BIN}" - <<'PY'
import sys
if sys.version_info < (3, 9):
    sys.exit("agent-bus requires Python >= 3.9")
PY

echo "========================================================"
echo "🚀 Installing agent-bus-mcp v2"
echo "   python: ${PYTHON_BIN}"
echo "   target: ${LIB_DIR}"
echo "========================================================"

# 1. Self-contained library copy.
mkdir -p "${BASE_DIR}/doorbells" "${BASE_DIR}/inbox" "${BASE_DIR}/tokens" "${LIB_DIR}" "${HOME}/.local/bin"
rm -rf "${LIB_DIR}/agent_bus"
cp -R "${SCRIPT_DIR}/src/agent_bus" "${LIB_DIR}/agent_bus"

# 1b. Status line helpers (Claude Code) and launcher (Antigravity).
mkdir -p "${BASE_DIR}/bin"
for f in agent-bus-hook.py agent-bus-statusline.py agent-bus-statusline.sh; do
  if [ -f "${SCRIPT_DIR}/scripts/${f}" ]; then
    cp "${SCRIPT_DIR}/scripts/${f}" "${BASE_DIR}/bin/${f}"
    chmod +x "${BASE_DIR}/bin/${f}"
  fi
done

# 1c. Skill (usage guidance) for harnesses that support skills.
if [ -d "${SCRIPT_DIR}/skills/agent-bus" ]; then
  for target in "${HOME}/.claude/skills" "${HOME}/.gemini/config/skills" "${HOME}/.codex/skills"; do
    mkdir -p "${target}"
    rm -rf "${target}/agent-bus"
    cp -R "${SCRIPT_DIR}/skills/agent-bus" "${target}/agent-bus"
    echo "✅ Skill: ${target}/agent-bus"
  done
fi

# 2. Wrapper CLI.
cat > "${HOME}/.local/bin/agent-bus" <<EOF
#!/usr/bin/env bash
export PYTHONPATH="${LIB_DIR}\${PYTHONPATH:+:\${PYTHONPATH}}"
exec "${PYTHON_BIN}" -m agent_bus.cli "\$@"
EOF
chmod +x "${HOME}/.local/bin/agent-bus"
echo "✅ CLI: ${HOME}/.local/bin/agent-bus"

# 3. MCP registration is OFF by default: agents use `agent-bus call ...` through the
#    skill (no per-conversation MCP process). Set AGENT_BUS_REGISTER_MCP=1 to also
#    register the full MCP server. Codex's status line needs a (status-line-only)
#    MCP entry, which `agent-bus hooks install --harness codex` writes.
if [ "${AGENT_BUS_REGISTER_MCP:-0}" = "1" ]; then
register_json() {
  local config="$1"
  local label="$2"
  [ -f "${config}" ] || return 0
  "${PYTHON_BIN}" - "${config}" "${label}" "${PYTHON_BIN}" "${LIB_DIR}" <<'PY'
import json
import sys

path, label, python_bin, lib_dir = sys.argv[1:5]
with open(path, "r", encoding="utf-8") as fh:
    raw = fh.read().strip()
data = json.loads(raw) if raw else {}
servers = data.setdefault("mcpServers", {})
servers["agent-bus"] = {
    "command": python_bin,
    "args": ["-m", "agent_bus.server"],
    "env": {"PYTHONPATH": lib_dir},
}
with open(path, "w", encoding="utf-8") as fh:
    json.dump(data, fh, indent=2, ensure_ascii=False)
print("✅ Registered with %s: %s" % (label, path))
PY
}

register_json "${HOME}/.claude.json" "Claude Code"
register_json "${HOME}/.gemini/config/mcp_config.json" "Antigravity"
register_json "${HOME}/.cursor/mcp.json" "Cursor"
register_json "${HOME}/.codebuddy/mcp.json" "CodeBuddy"
register_json "${HOME}/.kiro/settings/mcp.json" "Kiro"

# 4. Codex uses TOML, not JSON.
CODEX_CONFIG="${HOME}/.codex/config.toml"
if [ -f "${CODEX_CONFIG}" ]; then
  if ! grep -q '^\[mcp_servers\.agent-bus\]' "${CODEX_CONFIG}"; then
    cat >> "${CODEX_CONFIG}" <<EOF

[mcp_servers.agent-bus]
command = "${PYTHON_BIN}"
args = ["-m", "agent_bus.server"]
env = { PYTHONPATH = "${LIB_DIR}" }
EOF
    echo "✅ Registered with Codex: ${CODEX_CONFIG}"
  else
    echo "ℹ️  Codex already registered"
  fi
fi
fi

# 5. DSH convenience link.
if [ -d "${HOME}/.dsh" ]; then
  mkdir -p "${HOME}/.dsh/doorbells"
  ln -sf "${HOME}/.local/bin/agent-bus" "${HOME}/.dsh/bin/agent-bus" 2>/dev/null || true
  echo "✅ DSH detected"
fi

# 6. Initialize the database (no fake agents).
PYTHONPATH="${LIB_DIR}" "${PYTHON_BIN}" - <<'PY'
from agent_bus.db import Database
from agent_bus.platform_info import capabilities
db = Database()
print("✅ Bus initialized: %s" % db.db_path)
print("   platform: %s" % capabilities()["platform"])
PY

echo ""
echo "🎉 Installation complete."
echo "   agent-bus platform    # show transport capabilities"
echo "   agent-bus agents      # list registered agents"
echo "   agent-bus register <id> --framework generic"
echo "   agent-bus identity set reviewer --role reviewer   # stable team identity"
echo "   agent-bus hooks install --harness claude          # receive via hooks"
echo "   agent-bus hooks install --harness antigravity"
