"""Search-source health.

Read-only and secret-free (names, counts, times; never URLs or keys): what this bot has seen
during real searches (in memory since the last start): per source the last success / last
error and response time, and when each tracker last returned results.
"""

from __future__ import annotations

import time

_sources: dict[str, dict] = {}        # source name -> {ok_at, ms, count, err, err_at}
_indexers_seen: dict[str, float] = {}  # indexer/tracker name -> last time it returned a result


def record_ok(source: str, ms: float, count: int) -> None:
    s = _sources.setdefault(source, {})
    s.update(ok_at=time.time(), ms=round(ms), count=count)


def record_error(source: str, error: str) -> None:
    s = _sources.setdefault(source, {})
    s.update(err=error[:120], err_at=time.time())


def record_seen(names) -> None:
    now = time.time()
    for name in names:
        _indexers_seen[name] = now


def local_snapshot() -> tuple[dict, dict]:
    return {k: dict(v) for k, v in _sources.items()}, dict(_indexers_seen)


def reset() -> None:
    _sources.clear()
    _indexers_seen.clear()


def ago(ts: float | None, now: float | None = None) -> str:
    if not ts:
        return "never"
    seconds = int((now or time.time()) - ts)
    if seconds < 90:
        return f"{max(seconds, 1)}s ago"
    if seconds < 5400:
        return f"{round(seconds / 60)}m ago"
    if seconds < 172800:
        return f"{round(seconds / 3600)}h ago"
    return f"{seconds // 86400}d ago"


def render(now: float | None = None) -> str:
    """Telegram text: what this bot saw during real searches since it started."""
    sources, seen = local_snapshot()
    lines = ["🛰 **Search source health**"]
    if sources:
        lines.append("\nSearch sources (since the bot started):")
        for name, s in sorted(sources.items()):
            if s.get("err_at") and s["err_at"] >= s.get("ok_at", 0):
                lines.append(f"❌ {name} · {s['err']} · {ago(s['err_at'], now)}")
            else:
                lines.append(f"✅ {name} · {s.get('ms', 0)} ms · {s.get('count', 0)} results · {ago(s.get('ok_at'), now)}")
    else:
        lines.append("No searches yet since the bot started.")
    if seen:
        lines.append("\nTrackers that returned results:")
        for name, ts_ in sorted(seen.items(), key=lambda kv: -kv[1]):
            lines.append(f"• {name} · last result {ago(ts_, now)}")
    return "\n".join(lines)
