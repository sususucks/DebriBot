"""Indexer / search-source health.

Two views, both read-only and secret-free (names, counts, times; never URLs or keys):
  * Prowlarr's own numbers: indexers, enabled/disabled, failing (temporarily disabled by
    Prowlarr), average response time and query/failure counts from its stats API.
  * What this bot has seen during real searches (in memory since the last start): per source
    the last success / last error and response time, and when each indexer last returned results.
Prowlarr has no "last successful search" field, so that part comes from our own searches.
"""

from __future__ import annotations

import time
from datetime import datetime, timezone

import aiohttp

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


async def prowlarr_overview(cfg) -> dict:
    """Structured Prowlarr health. Raises RuntimeError with a short, safe message on failure."""
    if not (cfg.prowlarr_url and cfg.prowlarr_key):
        raise RuntimeError("Prowlarr is not configured")
    base = cfg.prowlarr_url.rstrip("/") + "/api/v1"
    headers = {"X-Api-Key": cfg.prowlarr_key}
    try:
        async with aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=10)) as s:
            async def get(path):
                async with s.get(base + path, headers=headers) as resp:
                    if resp.status in (401, 403):
                        raise RuntimeError("authentication failed (check PROWLARR_API_KEY)")
                    if resp.status >= 400:
                        raise RuntimeError(f"HTTP {resp.status}")
                    return await resp.json(content_type=None)
            indexers = await get("/indexer")
            statuses = await get("/indexerstatus")
            stats = await get("/indexerstats")
            try:
                health = await get("/health")
            except RuntimeError:
                health = []
    except aiohttp.ClientConnectorError as exc:
        raise RuntimeError("cannot connect (is Prowlarr running?)") from exc
    except TimeoutError as exc:
        raise RuntimeError("timed out") from exc
    return summarize(indexers, statuses, stats, health)


def _parse(ts: str | None) -> datetime | None:
    try:
        return datetime.fromisoformat((ts or "").replace("Z", "+00:00"))
    except ValueError:
        return None


def summarize(indexers: list, statuses: list, stats, health: list, now: datetime | None = None) -> dict:
    now = now or datetime.now(timezone.utc)
    stat_by_id = {s.get("indexerId"): s for s in (stats.get("indexers", []) if isinstance(stats, dict) else stats or [])}
    status_by_id = {s.get("indexerId"): s for s in statuses or []}
    rows = []
    for ix in indexers or []:
        if (ix.get("protocol") or "torrent") != "torrent":
            continue
        st = status_by_id.get(ix.get("id"), {})
        sx = stat_by_id.get(ix.get("id"), {})
        till = _parse(st.get("disabledTill"))
        failing = bool(till and till > now)
        queries = sx.get("numberOfQueries") or 0
        failed = sx.get("numberOfFailedQueries") or 0
        if not ix.get("enable"):
            state = "disabled"
        elif failing:
            state = "failing"
        else:
            state = "active"
        rows.append(
            {
                "name": ix.get("name") or f"#{ix.get('id')}",
                "state": state,
                "ms": int(sx.get("averageResponseTime") or 0) or None,
                "queries": queries,
                "failed": failed,
                "fail_pct": round(100 * failed / queries) if queries else 0,
                "disabled_till": till.isoformat() if failing else None,
                "last_failure": st.get("mostRecentFailure"),
            }
        )
    order = {"failing": 0, "disabled": 1, "active": 2}
    rows.sort(key=lambda r: (order[r["state"]], r["name"].lower()))
    return {
        "total": len(rows),
        "active": sum(r["state"] == "active" for r in rows),
        "failing": sum(r["state"] == "failing" for r in rows),
        "disabled": sum(r["state"] == "disabled" for r in rows),
        "indexers": rows,
        "messages": [h.get("message", "")[:160] for h in (health or []) if isinstance(h, dict) and h.get("message")][:5],
    }


def render(overview: dict | None, error: str | None = None, now: float | None = None) -> str:
    """Telegram text. `overview` may be None when Prowlarr is unreachable (error says why)."""
    sources, seen = local_snapshot()
    lines = ["🛰 **Indexer health**"]
    if overview:
        lines.append(
            f"Prowlarr: {overview['total']} indexers · ✅ {overview['active']} active · "
            f"❌ {overview['failing']} failing · ⏸ {overview['disabled']} disabled"
        )
        for msg in overview["messages"]:
            lines.append(f"⚠️ {msg}")
        lines.append("")
        for r in overview["indexers"]:
            icon = {"active": "✅", "failing": "❌", "disabled": "⏸"}[r["state"]]
            bits = []
            if r["ms"]:
                bits.append(f"{r['ms']} ms")
            if r["queries"]:
                bits.append(f"{r['queries']} queries" + (f", {r['fail_pct']}% failed" if r["failed"] else ""))
            if r["state"] == "failing":
                till = _parse(r["disabled_till"])
                bits.append("disabled until " + (till.astimezone().strftime("%H:%M") if till else "later"))
            elif r["state"] == "disabled":
                bits.append("turned off in Prowlarr")
            last = seen.get(r["name"])
            bits.append(f"last result {ago(last, now)}" if last else "no result since start")
            lines.append(f"{icon} {r['name']} · " + " · ".join(bits))
    elif error:
        lines.append(f"Prowlarr: ❌ {error}")
    if sources:
        lines.append("\nSearch sources (since the bot started):")
        for name, s in sorted(sources.items()):
            if s.get("err_at") and s["err_at"] >= s.get("ok_at", 0):
                lines.append(f"❌ {name} · {s['err']} · {ago(s['err_at'], now)}")
            else:
                lines.append(f"✅ {name} · {s.get('ms', 0)} ms · {s.get('count', 0)} results · {ago(s.get('ok_at'), now)}")
    return "\n".join(lines)
