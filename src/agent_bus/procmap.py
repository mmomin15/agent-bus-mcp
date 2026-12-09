"""Map a harness process (e.g. ``agy``) to its conversation id.

Antigravity's MCP server never sees the conversation id, while its hooks and
status line do. All three are descendants of the same ``agy`` process, so the
hook/status line record ``agy pid -> conversation id`` and the MCP server
looks itself up. Uses ``/proc`` on Linux/WSL and falls back to ``ps`` on macOS/BSD.
"""

from __future__ import annotations

import json
import os
import subprocess
from pathlib import Path
from typing import Optional, Sequence, Tuple

PIDS_DIR = Path.home() / ".agent-bus" / "pids"
# harness name -> process name (comm) of the harness that owns MCP/hook children
NAMES = {"antigravity": "agy", "codex": "codex"}


def _proc_info_procfs(pid: int) -> Optional[Tuple[int, str, str]]:
    """Read (ppid, starttime, comm) from Linux /proc/<pid>/stat."""
    try:
        raw = Path("/proc/%d/stat" % pid).read_text()
        comm = raw[raw.index("(") + 1 : raw.rindex(")")]
        rest = raw[raw.rindex(")") + 2 :].split()
        return int(rest[1]), rest[19], comm
    except (OSError, ValueError, IndexError):
        return None


def _proc_info_ps(pid: int) -> Optional[Tuple[int, str, str]]:
    """Read (ppid, starttime, comm) via POSIX/BSD ``ps`` (macOS fallback)."""
    env = dict(os.environ)
    env["LC_ALL"] = "C"
    env["TZ"] = "UTC"
    try:
        out = subprocess.check_output(
            ["ps", "-ww", "-p", str(pid), "-o", "ppid=,lstart=,comm="],
            stderr=subprocess.DEVNULL,
            text=True,
            env=env,
            timeout=2.0,
        ).strip()
    except (OSError, subprocess.SubprocessError):
        return None
    if not out:
        return None
    parts = out.split(None, 6)
    if len(parts) < 7 or not parts[0].isdigit():
        return None
    ppid = int(parts[0])
    # lstart under LC_ALL=C / TZ=UTC is 5 whitespace-separated fields.
    start = " ".join(parts[1:6])
    comm = Path(parts[6].strip()).name
    return ppid, start, comm


def _proc_info(pid: int) -> Optional[Tuple[int, str, str]]:
    """Return (ppid, starttime, comm) for ``pid`` or None."""
    if Path("/proc/self/stat").is_file():
        return _proc_info_procfs(pid)
    return _proc_info_ps(pid)


def harness_pid(names: Sequence[str] = ("agy",), start: Optional[int] = None) -> Optional[int]:
    """Nearest ancestor of ``start`` (default: this process) whose comm is in names."""
    pid = start if start is not None else os.getpid()
    for _ in range(16):
        info = _proc_info(pid)
        if not info or info[0] <= 1:
            return None
        pid = info[0]
        parent = _proc_info(pid)
        if parent and parent[2] in names:
            return pid
    return None


def _tmux_from_env() -> Optional[dict]:
    tmux, pane = os.environ.get("TMUX", ""), os.environ.get("TMUX_PANE", "")
    if not tmux or not pane:
        return None
    return {"socket": tmux.split(",")[0], "pane": pane}


def _herdr_from_env() -> Optional[dict]:
    if os.environ.get("HERDR_ENV") != "1" and not os.environ.get("HERDR_PANE_ID"):
        return None
    pane = os.environ.get("HERDR_PANE_ID", "").strip()
    if not pane:
        return None
    info: dict = {"pane": pane}
    session = (os.environ.get("HERDR_SESSION") or "").strip()
    if session:
        info["session"] = session
    return info


def write_mapping(
    session_id: str, names: Sequence[str] = ("agy",), state: Optional[str] = None
) -> bool:
    """Record pid -> session (+ tmux pane, + last known agent state)."""
    pid = harness_pid(names)
    info = _proc_info(pid) if pid else None
    if not pid or not info or not session_id:
        return False
    try:
        PIDS_DIR.mkdir(parents=True, exist_ok=True)
        path = PIDS_DIR / ("%d.json" % pid)
        old: dict = {}
        try:
            old = json.loads(path.read_text())
        except (OSError, ValueError):
            pass
        if old.get("start") != info[1] or old.get("session_id") != session_id:
            old = {}
        data = {
            "session_id": session_id,
            "start": info[1],
            "tmux": _tmux_from_env() or old.get("tmux"),
            "herdr": _herdr_from_env() or old.get("herdr"),
            "state": state if state is not None else old.get("state"),
        }
        payload = json.dumps(data)
        if not path.exists() or path.read_text() != payload:
            path.write_text(payload)
        _prune()
        return True
    except OSError:
        return False


def find_by_session(session_id: str) -> Optional[dict]:
    """Live mapping entry (tmux pane, state) for a conversation id."""
    for f in PIDS_DIR.glob("*.json"):
        try:
            data = json.loads(f.read_text())
            info = _proc_info(int(f.stem))
        except (OSError, ValueError):
            continue
        if info and data.get("session_id") == session_id and data.get("start") == info[1]:
            return data
    return None


def lookup(names: Sequence[str] = ("agy",)) -> Optional[str]:
    pid = harness_pid(names)
    info = _proc_info(pid) if pid else None
    if not pid or not info:
        return None
    try:
        data = json.loads((PIDS_DIR / ("%d.json" % pid)).read_text())
    except (OSError, ValueError):
        return None
    # Guard against pid reuse.
    return data.get("session_id") if data.get("start") == info[1] else None


def _prune() -> None:
    for f in PIDS_DIR.glob("*.json"):
        try:
            if _proc_info(int(f.stem)) is None:
                f.unlink()
        except (ValueError, OSError):
            pass
