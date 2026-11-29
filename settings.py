"""Per-user preferences (stored in the JSON state file; see store.py).

Each setting is a short list of choices; the Telegram /settings screen cycles through them
with one tap. `release.rank` uses the quality preferences, /search applies "cached only", and
the monitor sends push notifications if the user turned them on.
"""

from __future__ import annotations

import store
import release

# key -> (button label, choices, default)
SETTINGS: dict[str, tuple[str, list, object]] = {
    "pref_resolution": ("🎞 Resolution", [None, "2160p", "1080p", "720p"], None),
    "pref_source": ("📀 Quality", [None, "Remux", "BluRay", "WEB-DL", "WEBRip"], None),
    "pref_codec": ("🧬 Codec", [None, "HEVC", "x264", "AV1"], None),
    "max_size_gb": ("📏 Max size", [None, 2, 5, 10, 20, 50], None),
    "cached_only": ("⚡ Cached only", [False, True], False),
    "sort": ("↕ Default sort", list(release.SORT_MODES), "recommended"),
    "recommend": ("⭐ Recommendations", [True, False], True),
    "group_versions": ("🗂 Group versions (Mini App)", [False, True], False),
    "notify_ready": ("🔔 Notify when ready", [False, True], False),
    "notify_failed": ("🔔 Notify on failure", [False, True], False),
}


def get(uid: int, key: str):
    default = SETTINGS[key][2]
    value = store.get(uid, key, default)
    return value if value in SETTINGS[key][1] else default


def cycle(uid: int, key: str):
    choices = SETTINGS[key][1]
    nxt = choices[(choices.index(get(uid, key)) + 1) % len(choices)]
    store.put(uid, key, nxt)
    return nxt


def value_text(key: str, value) -> str:
    if key in ("cached_only", "recommend", "group_versions", "notify_ready", "notify_failed"):
        return "On" if value else "Off"
    if key == "sort":
        return release.SORT_LABELS[value]
    if key == "max_size_gb":
        return "No limit" if value is None else f"{value} GB"
    return "Any" if value is None else str(value)


def rows(uid: int) -> list[tuple[str, str]]:
    """[(key, "Label: value")] in display order."""
    return [(key, f"{label}: {value_text(key, get(uid, key))}") for key, (label, _, _) in SETTINGS.items()]


def prefs_for_ranking(uid: int) -> dict:
    return {
        "resolution": get(uid, "pref_resolution"),
        "source": get(uid, "pref_source"),
        "codec": get(uid, "pref_codec"),
        "max_size_gb": get(uid, "max_size_gb"),
    }
