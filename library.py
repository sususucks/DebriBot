"""My Library: browse, search, filter, sort and spot duplicates among the user's debrid torrents.

Pure functions over `TorrentInfo` (no Telegram, no network). The list always comes live from the
debrid service, so the library is never out of sync; nothing is stored locally. Links are not
generated here: opening an item hands over to the bot's existing file picker / link generation.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field

import fileselect
import release

SORTS = ("new", "old", "name", "size")
SORT_LABELS = {"new": "📅 Newest", "old": "📅 Oldest", "name": "🔤 Name A–Z", "size": "📦 Largest"}
_GAME_RE = re.compile(r"\b(fitgirl|repack|codex|plaza|gog|skidrow|elamigos|dodi|steam|game|goldberg|rune|tenoke)\b", re.I)


@dataclass
class LibraryItem:
    id: str
    name: str
    size: int
    created: str
    status: str
    category: str
    file_count: int = 0
    main_files: list[str] = field(default_factory=list)
    dup_names: list[str] = field(default_factory=list)  # other entries that look like the same release/title
    show: str = ""                                       # normalised title (letters+digits) for TV matching
    episodes: list[tuple[int, int]] = field(default_factory=list)  # (season, episode) found in the name/files
    packs: list[int] = field(default_factory=list)                  # seasons this entry covers as a whole pack
    owner: str = ""                                                 # who added it (shown to admins only)

    @property
    def is_dup(self) -> bool:
        return bool(self.dup_names)


def category_for(info) -> str:
    """Name heuristics first, then what the files look like (video episodes vs movie, installers...)."""
    category = release.category_of(info.name)
    files = list(info.files or [])
    if not files:
        return category
    sel = fileselect.select_main(files, info.name)
    if category == "Movies" and sel.kind == "tv":
        return "TV Shows"
    if category == "Other":
        if sel.kind == "movie":
            return "Movies"
        if sel.kind == "tv":
            return "TV Shows"
        if sel.kind == "software":
            return "Games" if _GAME_RE.search(info.name) else "Software"
    return category


def build(infos: list) -> list[LibraryItem]:
    items: list[LibraryItem] = []
    for info in infos:
        files = list(info.files or [])
        sel = fileselect.select_main(files, info.name) if len(files) > 1 else None
        main = [files[i].name for i in sel.main[:3]] if sel and sel.main else [f.name for f in files[:1]]
        rel = release.parse_release(info.name)
        episodes: set[tuple[int, int]] = set()
        if rel.season is not None and rel.episode is not None:
            episodes.add((rel.season, rel.episode))
        for f in files[:500]:
            frel = release.parse_release(f.name)
            if frel.season is not None and frel.episode is not None:
                episodes.add((frel.season, frel.episode))
        items.append(
            LibraryItem(
                id=str(info.id),
                name=info.name,
                size=info.size or sum(f.size or 0 for f in files),
                created=info.created or "",
                status=info.status,
                owner=getattr(info, "owner", "") or "",
                category=category_for(info),
                file_count=len(files),
                main_files=main,
                show=re.sub(r"[^a-z0-9]+", "", rel.base),
                episodes=sorted(episodes),
                # a "pack" counts as the whole season only if no individual episode files were seen for it
                packs=[rel.season] if rel.is_pack and rel.season is not None and not any(se == rel.season for se, _ in episodes) else [],
            )
        )
    _mark_duplicates(items)
    return items


def _dup_key(name: str) -> str:
    rel = release.parse_release(name)
    key = rel.group_key
    # too generic to trust (no year / episode / meaningful title)
    return key if len(rel.base) >= 3 and ("|" in key) else ""


def _mark_duplicates(items: list[LibraryItem]) -> None:
    groups: dict[str, list[LibraryItem]] = {}
    for item in items:
        key = _dup_key(item.name)
        if key:
            groups.setdefault(key, []).append(item)
    for group in groups.values():
        if len(group) > 1:
            for item in group:
                item.dup_names = [other.name for other in group if other is not item]


def filter_items(
    items: list[LibraryItem], query: str = "", category: str = "All", duplicates_only: bool = False
) -> list[LibraryItem]:
    words = [w for w in re.split(r"\s+", query.lower().strip()) if w]
    out = []
    for item in items:
        if category != "All" and item.category != category:
            continue
        if duplicates_only and not item.is_dup:
            continue
        haystack = (item.name + " " + " ".join(item.main_files)).lower()
        if all(w in haystack for w in words):
            out.append(item)
    return out


def sort_items(items: list[LibraryItem], mode: str = "new") -> list[LibraryItem]:
    if mode == "name":
        return sorted(items, key=lambda i: i.name.lower())
    if mode == "size":
        return sorted(items, key=lambda i: i.size, reverse=True)
    return sorted(items, key=lambda i: i.created, reverse=(mode != "old"))


def short_date(iso: str) -> str:
    return iso[:10] if iso else "?"


def serialize(item: LibraryItem) -> dict:
    return {
        "id": item.id,
        "name": item.name,
        "size": item.size,
        "created": item.created,
        "status": item.status,
        "cat": item.category,
        "files": item.file_count,
        "main": item.main_files,
        "dups": item.dup_names[:3],
        "dupn": len(item.dup_names),
        **({"owner": item.owner} if item.owner else {}),
    }


def episodes_present(items: list[LibraryItem], show_title: str) -> tuple[dict[int, set[int]], set[int]]:
    """Episodes of `show_title` already in the library: ({season: {episodes}}, {seasons held as full packs})."""
    key = re.sub(r"[^a-z0-9]+", "", show_title.lower())
    have: dict[int, set[int]] = {}
    packs: set[int] = set()
    if len(key) < 3:
        return have, packs
    for item in items:
        short, long_ = sorted((item.show, key), key=len)
        rest = long_[len(short):]  # e.g. a year ("2005") or country ("us") after the title
        near = len(short) >= 4 and long_.startswith(short) and (len(rest) <= 3 or (len(rest) == 4 and rest.isdigit()))
        if not item.show or not (item.show == key or near):
            continue
        if item.status != "ready":
            continue
        for season, episode in item.episodes:
            have.setdefault(season, set()).add(episode)
        packs.update(item.packs)
    return have, packs
