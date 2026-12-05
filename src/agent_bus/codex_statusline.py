"""Build the Codex footer (MCP status-line provider UI tree).

Codex passes a snapshot (model, usage, rate limits, ...) and renders the
returned tree: ``row`` (needs ``props.gap``) of coloured ``text`` nodes. Git
branch is not part of the snapshot, so it is read from the workspace here.
"""

from __future__ import annotations

import subprocess
import time
from pathlib import Path
from typing import Any, Dict, List, Optional

_STATE_LABEL = {
    "working": "⚙ 执行中",
    "thinking": "💭 思考中",
    "waiting": "⏳ 等待确认",
    "starting": "… 启动中",
    "ready": "✔ 空闲",
}
_APPROVAL_LABEL = {
    "on-request": "按需确认",
    "untrusted": "多数需确认",
    "granular": "分项确认",
    "never": "不确认",
}
_BRANCH_CACHE: Dict[str, Any] = {}
# thread id -> (cache_read, input, recent_rate): the footer is polled every second,
# so the delta between two different readings is the "recent" cache hit rate.
_CACHE_SEEN: Dict[str, Any] = {}


def _git_branch(cwd: str) -> str:
    """'branch' or 'branch ●' when dirty; cached for a few seconds (polled every 1s)."""
    hit = _BRANCH_CACHE.get(cwd)
    if hit and time.time() - hit[0] < 5:
        return hit[1]
    text = ""
    try:
        run = lambda *a: subprocess.run(  # noqa: E731
            ["git", "-C", cwd, *a], capture_output=True, text=True, timeout=0.6
        )
        branch = run("branch", "--show-current")
        if branch.returncode == 0 and branch.stdout.strip():
            text = branch.stdout.strip()
            if run("status", "--porcelain", "-uno").stdout.strip():
                text += " ●"
    except (OSError, subprocess.SubprocessError):
        pass
    _BRANCH_CACHE[cwd] = (time.time(), text)
    return text


def _tokens(n: Optional[float]) -> str:
    if n is None:
        return "?"
    n = float(n)
    if n >= 1_000_000:
        return ("%.1f" % (n / 1_000_000)).rstrip("0").rstrip(".") + "m"
    if n >= 1000:
        return "%dk" % round(n / 1000)
    return "%d" % n


def _window(minutes: Optional[int]) -> str:
    if not minutes:
        return ""
    if minutes % 1440 == 0 and minutes >= 1440:
        return "%dd" % (minutes // 1440)
    if minutes % 60 == 0:
        return "%dh" % (minutes // 60)
    return "%dm" % minutes


def _cache_rates(thread_id: str, total: Dict[str, Any]) -> Optional[tuple]:
    """(overall %, recent % or None) of input tokens served from the prompt cache."""
    read = total.get("cache_read_input_tokens")
    if read is None:
        return None
    parts = [total.get(k) or 0 for k in ("cache_read_input_tokens", "cache_write_input_tokens", "other_input_tokens")]
    inp = sum(parts) if sum(parts) > 0 else (total.get("total_input_tokens") or 0)
    if inp <= 0:
        return None
    prev = _CACHE_SEEN.get(thread_id)
    recent = prev[2] if prev else None
    if prev and (read, inp) != prev[:2] and inp > prev[1]:
        recent = max(0.0, min(1.0, (read - prev[0]) / (inp - prev[1])))
    if not prev or (read, inp) != prev[:2]:
        _CACHE_SEEN[thread_id] = (read, inp, recent)
    return read / inp * 100, (recent * 100 if recent is not None else None)


def _pct_color(pct: Optional[float]) -> str:
    if pct is None:
        return "green"
    return "red" if pct >= 85 else "yellow" if pct >= 60 else "green"


def _seg(text: str, color: Optional[str] = None, bold: bool = False) -> Dict[str, Any]:
    props: Dict[str, Any] = {}
    if color:
        props["color"] = color
    if bold:
        props["weight"] = "bold"
    node: Dict[str, Any] = {"type": "text", "children": [text]}
    if props:
        node["props"] = props
    return node


def build(state: Dict[str, Any], identity_text: str, identity_ok: bool) -> Dict[str, Any]:
    thread = state.get("thread") or {}
    model = thread.get("model") or {}
    usage = thread.get("usage") or {}
    ctx = usage.get("context") or {}
    segs: List[Dict[str, Any]] = []

    run_state = (thread.get("agent") or {}).get("state")
    if run_state in _STATE_LABEL:
        segs.append(_seg(_STATE_LABEL[run_state], "status-state"))

    if model.get("display_name"):
        name = model["display_name"]
        if model.get("reasoning_level"):
            name += " · %s" % model["reasoning_level"]
        segs.append(_seg("🤖 " + name, "status-model"))

    cwd = (thread.get("workspace") or {}).get("cwd") or ""
    if cwd:
        segs.append(_seg("📁 " + (Path(cwd).name or cwd), "status-path"))
        branch = _git_branch(cwd)
        if branch:
            segs.append(_seg("🌿 " + branch, "status-branch"))

    pct = ctx.get("used_percentage")
    if ctx.get("used_tokens") is not None:
        text = "📊 %s/%s" % (_tokens(ctx.get("used_tokens")), _tokens(ctx.get("context_window_size")))
        if pct is not None:
            text += " (%d%%)" % round(pct)
        segs.append(_seg(text, _pct_color(pct)))

    rates = _cache_rates(str(thread.get("id") or ""), usage.get("total") or {})
    if rates:
        overall, recent = rates
        text = "💾 总%d%%" % round(overall)
        if recent is not None:
            text += "·近%d%%" % round(recent)
            if recent >= 90:
                text += " 🔥"
        segs.append(_seg(text, "green" if (recent if recent is not None else overall) >= 70 else "yellow"))

    cost = (usage.get("cost") or {}).get("total_cost_usd")
    if cost is not None:
        segs.append(_seg("💰 $%.2f" % cost, "status-usage"))

    limits = (state.get("account") or {}).get("rate_limits") or []
    for entry in limits[:1]:
        parts = []
        for win in (entry.get("primary_limit"), entry.get("secondary_limit")):
            if win and win.get("used_percent") is not None:
                parts.append("%s %d%%" % (_window(win.get("window_minutes")) or "limit", round(win["used_percent"])))
        if parts:
            worst = max(
                (w["used_percent"] for w in (entry.get("primary_limit"), entry.get("secondary_limit")) if w and w.get("used_percent") is not None),
                default=None,
            )
            segs.append(_seg("⏱ " + " · ".join(parts), _pct_color(worst)))

    approval = (thread.get("approval") or {}).get("policy")
    if approval:
        segs.append(
            _seg("🛡 " + _APPROVAL_LABEL.get(approval, approval), "yellow" if approval == "never" else "status-mode")
        )

    segs.append(_seg(identity_text, "green" if identity_ok else "yellow", bold=True))
    return {"type": "row", "props": {"gap": 2}, "children": segs}
