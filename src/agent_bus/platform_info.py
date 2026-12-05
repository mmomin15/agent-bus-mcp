"""Runtime platform capabilities.

The bus is intentionally transport-agnostic. On Linux/macOS it can use AF_UNIX
sockets and FIFOs; on Windows those primitives are partially or fully absent, so
the drivers degrade to a durable file doorbell plus polling.
"""

from __future__ import annotations

import os
import socket
import sys
from pathlib import Path
from typing import List

IS_WINDOWS = sys.platform.startswith("win")
IS_MACOS = sys.platform == "darwin"
IS_LINUX = sys.platform.startswith("linux")

HAS_AF_UNIX = hasattr(socket, "AF_UNIX")
HAS_FIFO = hasattr(os, "mkfifo")


def runtime_dir() -> Path:
    """Best-effort per-user runtime directory."""
    xdg = os.environ.get("XDG_RUNTIME_DIR")
    if xdg:
        return Path(xdg)
    if IS_WINDOWS:
        base = os.environ.get("TEMP") or os.environ.get("TMP") or str(Path.home())
        return Path(base)
    if IS_MACOS:
        return Path.home() / "Library" / "Caches"
    if hasattr(os, "getuid"):
        return Path("/run/user") / str(os.getuid())
    return Path("/tmp")


def socket_search_dirs() -> List[Path]:
    """Directories where Claude Code may place its native messaging socket.

    The location changed across versions (``/tmp/cc-socks`` ->
    ``$XDG_RUNTIME_DIR/cc-socks``). We probe all known locations instead of
    hard-coding one.
    """
    candidates = [
        runtime_dir() / "cc-socks",
    ]
    if IS_LINUX and hasattr(os, "getuid"):
        candidates.append(Path("/run/user") / str(os.getuid()) / "cc-socks")
    candidates.append(Path("/tmp/cc-socks"))

    seen = set()
    result: List[Path] = []
    for path in candidates:
        key = str(path)
        if key not in seen:
            seen.add(key)
            result.append(path)
    return result


def capabilities() -> dict:
    """Machine-readable capability report (used by ``agent-bus platform``)."""
    notes = []
    if IS_WINDOWS:
        notes.append(
            "Windows: file doorbell + polling only. AF_UNIX exists on Windows 10+ "
            "but native harness sockets are usually named pipes; FIFO is unavailable."
        )
    elif IS_MACOS:
        notes.append(
            "macOS: AF_UNIX and FIFO supported. Native Claude messaging socket "
            "paths differ from Linux; drivers probe several locations."
        )
    else:
        notes.append("Linux: AF_UNIX, FIFO and SQLite WAL supported.")

    return {
        "platform": sys.platform,
        "is_windows": IS_WINDOWS,
        "is_macos": IS_MACOS,
        "is_linux": IS_LINUX,
        "af_unix": HAS_AF_UNIX,
        "fifo": HAS_FIFO,
        "sqlite": True,
        "sqlite_wal": True,
        "runtime_dir": str(runtime_dir()),
        "socket_search_dirs": [str(p) for p in socket_search_dirs()],
        "notes": notes,
    }
