"""Release-name parsing, scoring, categories, grouping and sorting for /search.

Plain regexes and arithmetic, no external services. `parse_release` extracts resolution,
source, codec, HDR, audio, year, season/episode from a torrent title. `rank` scores every
result (cached availability, quality, seeders, a size sanity check, user preferences),
flags the best one as Recommended and explains why. Weights are configurable with
SCORE_WEIGHTS (e.g. SCORE_WEIGHTS="cached=120,seeders=10").
"""

from __future__ import annotations

import math
import re
from dataclasses import dataclass, field

CATEGORIES = ("Movies", "TV Shows", "Games", "Anime", "Software", "Other")
CATEGORY_ICONS = {
    "All": "🔎", "Movies": "🎬", "TV Shows": "📺", "Games": "🎮",
    "Anime": "🎌", "Software": "💻", "Other": "📚",
}
# Newznab category ids sent to Prowlarr (a parent id also covers its sub-categories).
PROWLARR_CATEGORIES = {
    "Movies": [2000],
    "TV Shows": [5000],
    "Games": [1000, 4050],
    "Anime": [5070],
    "Software": [4000],
    "Other": [3000, 7000, 8000],
}

SORT_MODES = ("recommended", "cached", "quality", "seeders", "small", "large")
SORT_LABELS = {
    "recommended": "⭐ Recommended", "cached": "⚡ Cached first", "quality": "🎞 Quality",
    "seeders": "🌱 Seeders", "small": "📉 Smallest", "large": "📈 Largest",
}

DEFAULT_WEIGHTS: dict[str, float] = {
    "cached": 100,
    "seeders": 15,        # max points, log scale (100+ seeders = full)
    "dead": -30,          # no seeders and not cached
    "size_off": -10,      # suspiciously small/large for its resolution (never a bonus)
    "pref_res": 15, "pref_codec": 6, "pref_source": 10, "over_max_size": -60,
    "res_2160": 30, "res_1080": 28, "res_720": 15, "res_480": 5,
    "src_remux": 24, "src_bluray": 22, "src_webdl": 20, "src_webrip": 14,
    "src_hdtv": 8, "src_dvd": 5, "src_cam": -60,
    "codec_hevc": 8, "codec_av1": 7, "codec_x264": 6, "codec_xvid": 0,
    "hdr_dv": 6, "hdr_hdr10+": 5, "hdr_hdr10": 4, "hdr_hdr": 3,
    "audio_atmos": 6, "audio_truehd": 6, "audio_dtshd": 5, "audio_dts": 4,
    "audio_ddp": 4, "audio_dd": 3, "audio_aac": 2, "audio_flac": 3,
}


def parse_weights(raw: str | None) -> dict[str, float]:
    """DEFAULT_WEIGHTS overridden by "key=value,key=value"; unknown keys are rejected."""
    weights = dict(DEFAULT_WEIGHTS)
    for part in (raw or "").split(","):
        part = part.strip()
        if not part:
            continue
        key, sep, value = part.partition("=")
        key = key.strip().lower()
        if not sep or key not in weights:
            raise ValueError(f"SCORE_WEIGHTS: unknown entry '{part}' (valid keys: {', '.join(sorted(weights))})")
        try:
            weights[key] = float(value)
        except ValueError:
            raise ValueError(f"SCORE_WEIGHTS: '{value.strip()}' is not a number") from None
    return weights


# ---------------------------------------------------------------- parsing

@dataclass
class Release:
    resolution: str | None = None     # 2160p / 1080p / 720p / 480p
    source: str | None = None         # Remux / BluRay / WEB-DL / WEBRip / HDTV / DVD / CAM
    codec: str | None = None          # HEVC / AV1 / x264 / XviD
    hdr: str | None = None            # DV / HDR10+ / HDR10 / HDR
    audio: str | None = None          # Atmos / TrueHD / DTS-HD / DTS / DD+ / DD / AAC / FLAC
    year: int | None = None
    season: int | None = None
    episode: int | None = None
    is_pack: bool = False             # season pack / complete series
    group: str | None = None          # release group
    base: str = ""                    # cleaned title without tags (for grouping)

    @property
    def label(self) -> str:
        return " ".join(p for p in (self.resolution, self.source, self.codec, self.hdr, self.audio) if p)

    @property
    def group_key(self) -> str:
        if self.season is not None and self.episode is not None:
            return f"{self.base}|s{self.season:02d}e{self.episode:03d}"
        if self.episode is not None:
            return f"{self.base}|e{self.episode:03d}"
        if self.season is not None or self.is_pack:
            return f"{self.base}|s{self.season or 0:02d}|pack"
        if self.year:
            return f"{self.base}|{self.year}"
        return self.base


def _norm(title: str) -> str:
    return re.sub(r"[._\-\[\]()+]+", " ", title.lower())


_TAIL_GROUP_RE = re.compile(r"-([A-Za-z0-9]{2,12})(?:\[[^\]]*\])?$")


def parse_release(title: str) -> Release:
    title = re.sub(r"^\s*\[[^\]]*\]\s*", "", title)  # leading [Release Group] (anime)
    raw = title.lower()
    t = _norm(title)
    rel = Release()

    if re.search(r"\b(2160p|4k|uhd)\b", t):
        rel.resolution = "2160p"
    elif re.search(r"\b(1080p|1080i)\b", t):
        rel.resolution = "1080p"
    elif re.search(r"\b720p\b", t):
        rel.resolution = "720p"
    elif re.search(r"\b(480p|576p|dvdrip|dvdscr)\b", t):
        rel.resolution = "480p"

    if "remux" in t:
        rel.source = "Remux"
    elif re.search(r"\b(web ?rip|webrip)\b", t):
        rel.source = "WEBRip"
    elif re.search(r"\b(web ?dl|webdl)\b", t) or (rel.resolution and re.search(r"\bweb\b", t)):
        rel.source = "WEB-DL"
    elif re.search(r"\b(blu ?ray|bdrip|brrip|bd ?rip|bd)\b", t):
        rel.source = "BluRay"
    elif re.search(r"\b(hdtv|pdtv|tvrip)\b", t):
        rel.source = "HDTV"
    elif re.search(r"\b(cam|hdcam|camrip|telesync|hdts|ts|hdtc|telecine)\b", t) and not rel.resolution == "2160p":
        rel.source = "CAM"
    elif re.search(r"\b(dvd|dvdrip|dvdscr)\b", t):
        rel.source = "DVD"

    if re.search(r"\b(hevc|x265|h ?265)\b", t):
        rel.codec = "HEVC"
    elif re.search(r"\bav1\b", t):
        rel.codec = "AV1"
    elif re.search(r"\b(x264|h ?264|avc)\b", t):
        rel.codec = "x264"
    elif re.search(r"\b(xvid|divx)\b", t):
        rel.codec = "XviD"

    if re.search(r"hdr10\+|hdr10plus", raw):
        rel.hdr = "HDR10+"
    elif re.search(r"\b(dolby vision|dovi|dv)\b", t):
        rel.hdr = "DV"
    elif re.search(r"\bhdr10\b", t):
        rel.hdr = "HDR10"
    elif re.search(r"\bhdr\b", t):
        rel.hdr = "HDR"

    if "atmos" in t:
        rel.audio = "Atmos"
    elif "truehd" in t:
        rel.audio = "TrueHD"
    elif re.search(r"\bdts ?(hd|x)\b|dtshd", t):
        rel.audio = "DTS-HD"
    elif re.search(r"\bdts\b", t):
        rel.audio = "DTS"
    elif re.search(r"dd\+|\bddp|\be ?ac ?3\b", raw) or re.search(r"\bddp", t):
        rel.audio = "DD+"
    elif re.search(r"\bdd ?\d|\bdd\b|\bac ?3\b", t):
        rel.audio = "DD"
    elif re.search(r"\baac", t):
        rel.audio = "AAC"
    elif re.search(r"\bflac\b", t):
        rel.audio = "FLAC"

    cut = len(t)

    def mark(match):
        nonlocal cut
        if match:
            cut = min(cut, match.start())
        return match

    year = mark(re.search(r"\b(19[3-9]\d|20[0-4]\d)\b", t))
    if year:
        rel.year = int(year.group(1))
    episode = mark(re.search(r"\bs(\d{1,2}) ?e(\d{1,3})\b", t)) or mark(re.search(r"\b(\d{1,2})x(\d{2,3})\b", t))
    if episode:
        rel.season, rel.episode = int(episode.group(1)), int(episode.group(2))
    else:
        season = mark(re.search(r"\bseason ?(\d{1,2})\b", t)) or mark(re.search(r"\bs(\d{1,2})\b(?! ?e)", t))
        if season:
            rel.season = int(season.group(1))
            rel.is_pack = True
    if re.search(r"\b(complete (series|season|collection)|all seasons|seasons? \d+ ?(-|to) ?\d+)\b", t):
        rel.is_pack = True
    for token in (r"\b(2160p|1080p|1080i|720p|480p|4k|uhd)\b", r"\b(web ?dl|webrip|blu ?ray|bdrip|brrip|hdtv|remux|dvdrip)\b",
                  r"\b(x264|x265|hevc|h ?26[45]|av1)\b"):
        mark(re.search(token, t))

    if rel.season is None and not rel.is_pack:
        anime_ep = re.search(r" - (\d{1,3})(?:v\d)?(?=\s|$|\()", title)
        if anime_ep:  # "Show Name - 05 (1080p)"
            rel.episode = int(anime_ep.group(1))
            cut = min(cut, len(_norm(title[: anime_ep.start()])))
    rel.base = re.sub(r"\s+", " ", t[:cut]).strip()
    match = _TAIL_GROUP_RE.search(title.strip())
    if match and not re.fullmatch(r"\d+p|dl|rip", match.group(1).lower()):
        rel.group = match.group(1)
    return rel


# ---------------------------------------------------------------- categories

_FORMATS = (
    "mkv", "mp4", "avi", "webm", "mov", "wmv", "m4v", "iso", "exe", "msi", "dmg", "apk",
    "zip", "rar", "7z", "tar", "gz", "pdf", "epub", "mobi", "azw3", "cbz", "cbr",
    "mp3", "flac", "m4a", "aac", "wav", "ogg", "opus",
)
# file types that only accompany the real content: shown only when nothing else is in the torrent
_SIDECAR_EXTS = {"nfo", "txt", "jpg", "jpeg", "png", "gif", "srt", "sub", "idx", "ass", "ssa", "url",
                 "sfv", "md5", "diz", "xml", "html", "htm", "db", "log", "cue", "m3u", "lnk"}
_EXT_END_RE = re.compile(r"\.(" + "|".join(_FORMATS) + r")$", re.I)
_FORMAT_TOKEN_RE = re.compile(r"\b(" + "|".join(_FORMATS) + r")\b")
_QUALITY_RANK = {"Other": 1, "CAM": 0, "480p": 2, "720p": 3, "1080p": 4, "2160p": 5, "Remux": 6}


def quality_of(title: str) -> str:
    """Coarse quality label used by the filter chips (Remux / 2160p / ... / CAM / Other)."""
    rel = parse_release(title)
    if rel.source == "Remux":
        return "Remux"
    if rel.resolution:
        return rel.resolution
    return "CAM" if rel.source == "CAM" else "Other"


def exts_of(sizes: dict[str, int], limit: int = 2) -> list[str]:
    """Main file types of a torrent from {extension: bytes} (real file listing), biggest first."""
    real = {e: n for e, n in sizes.items() if e not in _SIDECAR_EXTS} or dict(sizes)
    return [e.upper() for e, _ in sorted(real.items(), key=lambda kv: -kv[1])[:limit]]


def format_of(title: str) -> str:
    match = _EXT_END_RE.search(title.strip())
    if match:
        return match.group(1).upper()
    match = _FORMAT_TOKEN_RE.search(_norm(title))
    return match.group(1).upper() if match else "Unknown"


_VIDEO_EXTS = {"mkv", "mp4", "avi", "webm", "mov", "wmv", "m4v"}
_SOFTWARE_EXTS = {"iso", "exe", "msi", "dmg", "apk", "zip", "rar", "7z", "tar", "gz"}
_NON_VIDEO_EXTS = _SOFTWARE_EXTS | {"pdf", "epub", "mobi", "azw3", "cbz", "cbr",
                                    "mp3", "flac", "m4a", "aac", "wav", "ogg", "opus"}
_VIDEO_HINT_RE = re.compile(
    r"\b(1080p|720p|2160p|480p|4k|uhd|bluray|blu ray|bdrip|brrip|bdremux|remux|webrip|web dl|webdl|hdrip|"
    r"dvdrip|dvdscr|dvd9|hdtv|hdcam|hdts|telesync|telecine|cam|xvid|divx|x264|x265|h264|h265|hevc)\b"
)
_MUSIC_BOOK_RE = re.compile(
    r"\b(flac|mp3|aac|discography|album|ost|soundtrack|320kbps|lossless|epub|pdf|ebook|audiobook|"
    r"mobi|azw3|cbz|cbr|comics?|magazine)\b"
)


def _heuristic_category(title: str, source: str = "") -> str:
    t = _norm(title)
    ext = format_of(title).lower()
    if "nyaa" in source.lower() or re.search(
        r"\b(subsplease|erai raws|horriblesubs|judas|asw|anime|dual audio|bd 1080p)\b", t
    ) or re.match(r"^\s*\[[^\]]+\]\s.+\s(-\s)?\d{1,3}\b", title):
        return "Anime"
    has_video = bool(_VIDEO_HINT_RE.search(t)) or ext in _VIDEO_EXTS
    if re.search(r"\bs\d{1,2} ?e\d{1,3}\b|\bseason\b|\bcomplete series\b|\bs\d{2}\b", t):
        return "TV Shows" if has_video or ext not in _NON_VIDEO_EXTS else "Other"
    if re.search(r"\b(fitgirl|repack|codex|plaza|gog|skidrow|elamigos|dodi|steam|game|games|pc game)\b", t)             and not has_video:
        return "Games"
    if _MUSIC_BOOK_RE.search(t) or ext in {"mp3", "flac", "m4a", "aac", "wav", "ogg", "opus",
                                           "pdf", "epub", "mobi", "azw3", "cbz", "cbr"}:
        return "Other" if not has_video else "Movies"
    if ext in _SOFTWARE_EXTS and not has_video:
        return "Software"
    if re.search(r"\b(ubuntu|debian|linux|windows|office|adobe|photoshop|crack|keygen|portable|macos|software|"
                 r"fedora|mint|arch linux|kali)\b", t) and not has_video:
        return "Software"
    if has_video:
        return "Movies"
    return "Other"


def category_of(title: str, category_ids: tuple[int, ...] = (), source: str = "") -> str:
    """Newznab ids when the source gave them (Prowlarr), cross-checked against the title's
    file type (indexers often mis-file ISOs, music or books under Movies); otherwise heuristics."""
    ids = [c for c in category_ids if isinstance(c, int)]
    found = ""
    has = lambda lo, hi: any(lo <= c < hi for c in ids)
    if 5070 in ids:
        found = "Anime"
    elif has(6000, 7000):
        found = "Other"
    elif has(5000, 6000) and has(2000, 3000):
        # aggregators (Knaben) tag one release with both: the title decides
        found = "TV Shows" if re.search(r"\bs\d{1,2} ?e\d{1,3}\b|\bseason\b", _norm(title)) else "Movies"
    elif has(5000, 6000):
        found = "TV Shows"
    elif has(2000, 3000):
        found = "Movies"
    elif has(3000, 4000):
        found = "Other"
    elif has(1000, 2000) or 4050 in ids:
        found = "Games"
    elif has(4000, 5000):
        found = "Software"
    elif ids:
        found = "Other"
    if not found:
        return _heuristic_category(title, source)
    if found in ("Movies", "TV Shows", "Anime"):
        t = _norm(title)
        ext = format_of(title).lower()
        # an indexer's video category is wrong when the title is clearly a disc image, installer,
        # book or music release and carries no video signal
        if not _VIDEO_HINT_RE.search(t) and ext not in _VIDEO_EXTS and (
            ext in _NON_VIDEO_EXTS or _MUSIC_BOOK_RE.search(t)
        ):
            guess = _heuristic_category(title, source)
            if guess in ("Software", "Games", "Other"):
                return guess
    return found


def matches_category(item, category: str | None) -> bool:
    """Keep an item only when it really belongs to the requested category."""
    if not category or category == "All":
        return True
    ids = tuple(getattr(item, "category_ids", ()) or ())
    return category_of(item.title, ids, item.source) == category


# ---------------------------------------------------------------- scoring

_GB = 1024 ** 3
# Plausible size range per resolution for a single movie/episode release (GB). Only used
# to flag suspicious files, never to reward bigger ones.
_SIZE_RANGE = {"480p": (0.15, 4), "720p": (0.4, 10), "1080p": (0.7, 30), "2160p": (3, 100)}


def quality_points(rel: Release, w: dict[str, float]) -> float:
    pts = 0.0
    if rel.resolution:
        pts += w.get(f"res_{rel.resolution[:-1]}", 0)
    if rel.source:
        pts += w.get({"Remux": "src_remux", "BluRay": "src_bluray", "WEB-DL": "src_webdl", "WEBRip": "src_webrip",
                      "HDTV": "src_hdtv", "DVD": "src_dvd", "CAM": "src_cam"}[rel.source], 0)
    if rel.codec:
        pts += w.get(f"codec_{rel.codec.lower()}", 0)
    if rel.hdr:
        pts += w.get({"DV": "hdr_dv", "HDR10+": "hdr_hdr10+", "HDR10": "hdr_hdr10", "HDR": "hdr_hdr"}[rel.hdr], 0)
    if rel.audio:
        pts += w.get({"Atmos": "audio_atmos", "TrueHD": "audio_truehd", "DTS-HD": "audio_dtshd", "DTS": "audio_dts",
                      "DD+": "audio_ddp", "DD": "audio_dd", "AAC": "audio_aac", "FLAC": "audio_flac"}[rel.audio], 0)
    return pts


def score_item(item, w: dict[str, float], prefs: dict | None = None) -> None:
    """Fill item.score / qscore / label / group_key / reason (not the Recommended flag)."""
    prefs = prefs or {}
    rel = parse_release(item.title)
    item.label = rel.label
    item.group_key = rel.group_key
    item.qscore = quality_points(rel, w)
    score = item.qscore
    reasons: list[str] = []

    if item.cached:
        score += w["cached"]
        reasons.append("⚡ cached on your debrid")
    if rel.resolution or rel.source:
        reasons.append(" ".join(p for p in (rel.resolution, rel.source) if p))
    if rel.codec in ("HEVC", "AV1"):
        reasons.append(f"efficient {rel.codec}")
    if rel.hdr:
        reasons.append({"DV": "Dolby Vision"}.get(rel.hdr, rel.hdr))
    if rel.audio in ("Atmos", "TrueHD", "DTS-HD"):
        reasons.append(f"{rel.audio} audio")

    seeders = max(0, item.seeders)
    score += w["seeders"] * min(1.0, math.log10(1 + seeders) / 2)
    if seeders >= 10:
        reasons.append(f"{seeders} seeders")
    if seeders == 0 and not item.cached:
        score += w["dead"]

    if item.size and rel.resolution in _SIZE_RANGE and not rel.is_pack:
        lo, hi = _SIZE_RANGE[rel.resolution]
        gb = item.size / _GB
        if gb < lo or gb > hi:
            score += w["size_off"]
        else:
            reasons.append(f"reasonable size ({gb:.1f} GB)")

    if prefs.get("resolution") and prefs["resolution"] == rel.resolution:
        score += w["pref_res"]
        reasons.append("your preferred resolution")
    if prefs.get("codec") and prefs["codec"] == rel.codec:
        score += w["pref_codec"]
    if prefs.get("source") and prefs["source"] == rel.source:
        score += w["pref_source"]
        reasons.append(f"your preferred quality ({rel.source})")
    max_gb = prefs.get("max_size_gb")
    if max_gb and item.size and item.size / _GB > max_gb:
        score += w["over_max_size"]

    item.score = round(score, 1)
    item.reason = ", ".join(reasons[:6])


def rank(results: list, weights: dict[str, float] | None = None, prefs: dict | None = None) -> None:
    """Score all results in place and flag the single best one as Recommended."""
    w = weights or DEFAULT_WEIGHTS
    for item in results:
        score_item(item, w, prefs)
        item.recommended = False
    candidates = [r for r in results if (r.cached or r.seeders >= 3) and parse_release(r.title).source != "CAM"]
    if candidates:
        best = max(candidates, key=lambda r: (r.score, r.seeders))
        best.recommended = True


def sort_results(results: list, mode: str = "recommended") -> list:
    keys = {
        "recommended": lambda r: (r.score, r.seeders),
        "cached": lambda r: (bool(r.cached), r.score, r.seeders),
        "quality": lambda r: (r.qscore, r.seeders),
        "seeders": lambda r: (r.seeders, r.score),
        "large": lambda r: (r.size or 0, r.seeders),
    }
    if mode == "small":
        return sorted(results, key=lambda r: (r.size is None, r.size or 0, -r.seeders))
    return sorted(results, key=keys.get(mode, keys["recommended"]), reverse=True)
