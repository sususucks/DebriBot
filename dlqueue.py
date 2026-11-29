"""Download-queue helpers: grouping, speed/ETA formatting and text rendering.

Pure functions over `TorrentInfo` objects (no Telegram, no network), shared by the
/queue command and the Mini App's Queue tab. Torrent state always comes live from the
debrid service, so the queue can never go out of sync with it.
"""

from __future__ import annotations

GROUPS = ("active", "queued", "failed", "done")
GROUP_TITLES = {"active": "⬇️ Active", "queued": "🕓 Queued", "failed": "❌ Failed", "done": "✅ Completed"}
DONE_LIMIT = 5
_BAR = 10


def human_bytes(n: float) -> str:
    n = float(n)
    for unit in ("B", "KB", "MB", "GB", "TB"):
        if n < 1024 or unit == "TB":
            return f"{n:.0f} {unit}" if unit == "B" else f"{n:.1f} {unit}"
        n /= 1024
    return f"{n:.1f} TB"


def format_speed(speed: int | None) -> str:
    return f"{human_bytes(speed)}/s" if speed else ""


def format_eta(seconds: int | None) -> str:
    if not seconds or seconds <= 0:
        return ""
    if seconds < 90:
        return f"{seconds}s"
    minutes = round(seconds / 60)
    if minutes < 90:
        return f"{minutes}m"
    hours, minutes = divmod(minutes, 60)
    if hours < 48:
        return f"{hours}h {minutes:02d}m"
    return f"{hours // 24}d {hours % 24}h"


def is_stalled(info) -> bool:
    return info.status in ("downloading", "queued") and "stalled" in (info.detail or "").lower()


def group_of(info) -> str:
    if info.status == "ready":
        return "done"
    if info.status == "error":
        return "failed"
    if info.status == "queued":
        return "queued"
    return "active"  # downloading, select (waiting for you)


def build(infos: list, hidden: set[str] | None = None) -> dict[str, list]:
    """Group torrents; completed ones the user cleared are left out. Newest first."""
    hidden = hidden or set()
    out: dict[str, list] = {g: [] for g in GROUPS}
    for info in sorted(infos, key=lambda i: i.created or "", reverse=True):
        group = group_of(info)
        if group == "done" and str(info.id) in hidden:
            continue
        out[group].append(info)
    return out


def bar(progress: float) -> str:
    filled = max(0, min(_BAR, int(progress / 100 * _BAR)))
    return "▰" * filled + "▱" * (_BAR - filled)


def line(info, number: int | None = None) -> str:
    name = info.name if len(info.name) <= 48 else info.name[:47] + "…"
    owner = getattr(info, "owner", None)  # only set for admins (see scoped.py)
    if owner:
        name += f" 👤{owner.replace('_', ' ').replace('*', '')}"
    prefix = f"**{number}.** " if number else "• "
    group = group_of(info)
    if group == "done":
        size = f" · {human_bytes(info.size)}" if info.size else ""
        return f"{prefix}{name}{size}"
    if group == "failed":
        return f"{prefix}{name}\n      ⚠️ {info.detail or 'failed'}"
    bits = [f"{info.progress:.0f}%"]
    if is_stalled(info):
        bits.append("⚠️ stalled (no seeds)")
    else:
        if info.speed:
            bits.append(format_speed(info.speed))
        if info.eta:
            bits.append(f"ETA {format_eta(info.eta)}")
        if group == "queued":
            bits.append(info.detail or "queued")
    return f"{prefix}{name}\n      `{bar(info.progress)}` " + " · ".join(bits)


def render(groups: dict[str, list], provider_name: str, hidden_done: int = 0) -> tuple[str, list[tuple[str, str]]]:
    """Text for Telegram plus an ordered [(kind, torrent_id)] list: the numbered items that get
    Cancel/Retry buttons (active, queued, failed). Numbers in the text match list positions."""
    actionable: list[tuple[str, str]] = []
    lines = [f"📊 **Queue** · {provider_name}"]
    total = sum(len(v) for v in groups.values())
    if total == 0:
        lines.append("\nNothing here yet. Add a torrent with /search or send a magnet.")
        return "\n".join(lines), actionable
    for group in ("active", "queued", "failed"):
        items = groups[group][:8]
        if not items:
            continue
        extra = len(groups[group]) - len(items)
        lines.append(f"\n{GROUP_TITLES[group]} ({len(groups[group])})")
        for info in items:
            if len(actionable) < 8:
                actionable.append(("stalled" if is_stalled(info) else group, str(info.id)))
                lines.append(line(info, len(actionable)))
            else:
                lines.append(line(info))
        if extra > 0:
            lines.append(f"… and {extra} more")
    done = groups["done"]
    if done:
        lines.append(f"\n{GROUP_TITLES['done']} ({len(done)})")
        for info in done[:DONE_LIMIT]:
            lines.append(line(info))
        if len(done) > DONE_LIMIT:
            lines.append(f"… and {len(done) - DONE_LIMIT} more (see /torrents)")
    if hidden_done:
        lines.append(f"\n🧹 {hidden_done} cleared from this view")
    return "\n".join(lines), actionable


def serialize(info) -> dict:
    return {
        "id": str(info.id),
        "name": info.name,
        "group": group_of(info),
        "status": info.status,
        "progress": round(info.progress, 1),
        "speed": info.speed or 0,
        "eta": info.eta or 0,
        "detail": info.detail or "",
        "stalled": is_stalled(info),
        "size": info.size or 0,
        **({"owner": info.owner} if getattr(info, "owner", None) else {}),
    }
