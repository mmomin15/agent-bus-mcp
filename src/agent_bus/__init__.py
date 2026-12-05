"""Universal Multi-Agent Communication Bus (agent-bus-mcp).

Connects heterogeneous agents (Claude Code, Codex, Antigravity, Cursor, DSH)
over MCP, a shared SQLite WAL store and per-harness doorbell drivers.
"""

from .constants import SERVER_VERSION

__version__ = SERVER_VERSION
