"""Torrent search across several sources (used by /search).

Each source is a coroutine `search_<name>(session, query, limit, cfg)` returning a
list of TorrentResult. `search_all` runs the enabled ones concurrently, tolerates
individual failures/timeouts, merges duplicates by info-hash and sorts by seeders.

Sources: knaben (meta-search over many trackers), apibay (The Pirate Bay),
nyaa (anime), yts (movies), and the hosted APIs torrentio (movies, series, anime), torrentclaw and tsp.
"""

import asyncio
import logging
import re
import time
import xml.etree.ElementTree as ET
from dataclasses import dataclass
from urllib.parse import quote, urlencode

import aiohttp

import health as health_mod
import release as release_mod

log = logging.getLogger("bot.search")

SEARCH_TIMEOUT = 15  # seconds for the whole search; slow sources are dropped
USER_AGENT = "Mozilla/5.0 (compatible; DebridBot/1.0)"
TRACKERS = (
    "udp://tracker.opentrackr.org:1337/announce",
    "udp://open.stealth.si:80/announce",
    "udp://tracker.torrent.eu.org:451/announce",
    "udp://tracker.openbittorrent.com:6969/announce",
    "udp://exodus.desync.com:6969/announce",
    "udp://tracker.dler.org:6969/announce",
)
TORRENTIO_TIMEOUT = 20  # IMDb lookup (Cinemeta) + Torrentio scrape
ALL_SOURCES = ("knaben", "apibay", "nyaa", "yts", "torrentio", "torrentclaw", "tsp")
DEFAULT_SOURCES = ("knaben", "apibay")

_HASH_RE = re.compile(r"^[0-9a-fA-F]{40}$")
_SIZE_RE = re.compile(r"^\s*([\d.]+)\s*([KMGT]?)i?B\s*$", re.I)


class SearchError(Exception):
    """A source failed (network error, bad response…)."""


@dataclass
class TorrentResult:
    title: str
    source: str
    seeders: int = 0
    leechers: int = 0
    size: int | None = None
    info_hash: str | None = None
    magnet: str | None = None
    torrent_url: str | None = None  # .torrent download when no magnet is available
    published: str | None = None  # publication date as reported by the source (ISO 8601)
    cached: bool | None = None  # set by the debrid cache check (None = unknown)
    category_ids: tuple[int, ...] = ()  # category ids when the source has them
    # filled by release.rank(): score, quality-only score, label like "1080p WEB-DL HEVC",
    # group key for similar releases, Recommended flag and the one-line reason
    score: float = 0.0
    qscore: float = 0.0
    label: str = ""
    group_key: str = ""
    recommended: bool = False
    reason: str = ""
    in_library: bool = False  # already in the user's debrid account (by infohash)
    media: dict | None = None  # TMDB identification of the title (poster, overview...), optional
    exts: tuple[str, ...] = ()  # real file types (MKV, ISO...) when the debrid could list the cached files


def build_magnet(info_hash: str, title: str) -> str:
    trackers = "".join(f"&tr={quote(t, safe='')}" for t in TRACKERS)
    return f"magnet:?xt=urn:btih:{info_hash}&dn={quote(title, safe='')}{trackers}"


def _hash_from_magnet(magnet: str) -> str | None:
    match = re.search(r"btih:([0-9a-zA-Z]+)", magnet)
    if match and _HASH_RE.match(match.group(1)):
        return match.group(1).lower()
    return None


def _int(value) -> int:
    try:
        return max(0, int(float(value)))
    except (TypeError, ValueError):
        return 0


def _parse_size(text: str | None) -> int | None:
    match = _SIZE_RE.match(text or "")
    if not match:
        return None
    mult = {"": 1, "K": 1024, "M": 1024**2, "G": 1024**3, "T": 1024**4}
    return int(float(match.group(1)) * mult[match.group(2).upper()])


def _make(title: str, source: str, *, info_hash=None, magnet=None, **kw) -> TorrentResult | None:
    info_hash = (info_hash or "").strip().lower() or None
    if info_hash and not _HASH_RE.match(info_hash) or (info_hash and set(info_hash) == {"0"}):
        info_hash = None
    if magnet and not info_hash:
        info_hash = _hash_from_magnet(magnet)
    if info_hash and not magnet:
        magnet = build_magnet(info_hash, title)
    if not magnet and not kw.get("torrent_url"):
        return None
    return TorrentResult(title=title.strip(), source=source, info_hash=info_hash, magnet=magnet, **kw)


async def _get(session: aiohttp.ClientSession, url: str, **kwargs) -> aiohttp.ClientResponse:
    headers = {"User-Agent": USER_AGENT, **kwargs.pop("headers", {})}
    # Some sites hang on the first connect and answer fine on the second try:
    # two short attempts beat one long one.
    total = kwargs.pop("timeout", None)
    attempts = 1 if total else 2
    timeout = aiohttp.ClientTimeout(total=total or (SEARCH_TIMEOUT - 1) / 2)
    method = kwargs.pop("method", "GET")
    for attempt in range(1, attempts + 1):
        try:
            return await session.request(method, url, headers=headers, timeout=timeout, **kwargs)
        except (aiohttp.ClientError, asyncio.TimeoutError):
            if attempt == attempts:
                raise


# ---------------------------------------------------------------- sources

async def search_knaben(session, query, limit, cfg, category=None) -> list[TorrentResult]:
    """Knaben: meta-search engine over many public trackers."""
    body = {
        "search_type": "100%",
        "search_field": "title",
        "query": query,
        "order_by": "seeders",
        "order_direction": "desc",
        "from": 0,
        "size": limit,
        "hide_unsafe": True,
    }
    async with await _get(session, "https://api.knaben.org/v1", method="POST", json=body) as resp:
        if resp.status >= 400:
            raise SearchError(f"HTTP {resp.status}")
        data = await resp.json(content_type=None)
    results = []
    for hit in data.get("hits") or []:
        item = _make(
            hit.get("title") or "",
            hit.get("tracker") or "Knaben",
            info_hash=hit.get("hash"),
            magnet=hit.get("magnetUrl"),
            seeders=_int(hit.get("seeders")),
            leechers=_int(hit.get("peers")),
            size=_int(hit.get("bytes")) or None,
        )
        if item:
            results.append(item)
    return results


async def search_apibay(session, query, limit, cfg, category=None) -> list[TorrentResult]:
    """The Pirate Bay JSON API."""
    base = (cfg.apibay_url or "https://apibay.org").rstrip("/")

    async def fetch(cat: int) -> list:
        async with await _get(session, f"{base}/q.php?{urlencode({'q': query, 'cat': cat})}") as resp:
            if resp.status >= 400:
                raise SearchError(f"HTTP {resp.status}")
            data = await resp.json(content_type=None)
        return data if isinstance(data, list) else []

    if category == "Books":  # 601 e-books, 602 comics, 102 audiobooks
        pages = await asyncio.gather(fetch(601), fetch(602), fetch(102), return_exceptions=True)
        if all(isinstance(p, Exception) for p in pages):
            raise pages[0]
        rows = [h for p in pages if not isinstance(p, Exception) for h in p]
    else:
        rows = await fetch(0)
    results = []
    for hit in rows:
        item = _make(
            hit.get("name") or "",
            "The Pirate Bay",
            info_hash=hit.get("info_hash"),  # "No results" placeholder has an all-zero hash
            seeders=_int(hit.get("seeders")),
            leechers=_int(hit.get("leechers")),
            size=_int(hit.get("size")) or None,
            category_ids=(7000,) if category == "Books" else (),
        )
        if item:
            results.append(item)
    return results[:limit]


async def search_nyaa(session, query, limit, cfg, category=None) -> list[TorrentResult]:
    """Nyaa RSS (anime)."""
    base = (cfg.nyaa_url or "https://nyaa.si").rstrip("/")
    params = urlencode({"page": "rss", "q": query, "s": "seeders", "o": "desc"})
    async with await _get(session, f"{base}/?{params}") as resp:
        if resp.status >= 400:
            raise SearchError(f"HTTP {resp.status}")
        text = await resp.text()
    ns = {"nyaa": "https://nyaa.si/xmlns/nyaa"}
    try:
        root = ET.fromstring(text)
    except ET.ParseError as exc:
        raise SearchError(f"invalid RSS: {exc}") from exc
    results = []
    for node in root.iter("item"):
        item = _make(
            node.findtext("title") or "",
            "Nyaa",
            info_hash=node.findtext("nyaa:infoHash", namespaces=ns),
            seeders=_int(node.findtext("nyaa:seeders", namespaces=ns)),
            leechers=_int(node.findtext("nyaa:leechers", namespaces=ns)),
            size=_parse_size(node.findtext("nyaa:size", namespaces=ns)),
        )
        if item:
            results.append(item)
    return results[:limit]


async def search_yts(session, query, limit, cfg, category=None) -> list[TorrentResult]:
    """YTS API (movies); one result per quality."""
    base = (cfg.yts_url or "https://yts.mx").rstrip("/")
    params = urlencode({"query_term": query, "limit": min(limit, 20)})
    async with await _get(session, f"{base}/api/v2/list_movies.json?{params}") as resp:
        if resp.status >= 400:
            raise SearchError(f"HTTP {resp.status}")
        data = await resp.json(content_type=None)
    results = []
    for movie in (data.get("data") or {}).get("movies") or []:
        for torrent in movie.get("torrents") or []:
            title = f"{movie.get('title_long') or movie.get('title')} [{torrent.get('quality')} {torrent.get('type')}]"
            item = _make(
                title,
                "YTS",
                info_hash=torrent.get("hash"),
                seeders=_int(torrent.get("seeds")),
                leechers=_int(torrent.get("peers")),
                size=_int(torrent.get("size_bytes")) or None,
            )
            if item:
                results.append(item)
    return results


_EPISODE_RE = re.compile(r"\bS(\d{1,2})\s?E(\d{1,3})\b|\b(\d{1,2})x(\d{1,3})\b", re.I)
_IMDB_RE = re.compile(r"\btt\d{6,10}\b")
CINEMETA = "https://v3-cinemeta.strem.io"


_ANIME_EP_RE = re.compile(r"(?:\s-\s|\sEP?\.?\s?|\s)(\d{1,4})$", re.I)
KITSU = "https://kitsu.io/api/edge"


async def _kitsu_lookup(session, text: str, episode: int | None) -> tuple[str, str] | None:
    """Anime title -> ("anime", "kitsu:<id>:<episode>") via the Kitsu API (no key needed).

    Torrentio indexes anime by Kitsu id. Without an episode number episode 1 is used
    (movies/specials need none).
    """
    url = f"{KITSU}/anime?{urlencode({'filter[text]': text, 'page[limit]': 1, 'fields[anime]': 'subtype'})}"
    async with await _get(session, url, timeout=6, headers={"Accept": "application/vnd.api+json"}) as resp:
        if resp.status >= 400:
            raise SearchError(f"Kitsu lookup failed (HTTP {resp.status})")
        data = await resp.json(content_type=None)
    rows = data.get("data") or []
    if not rows:
        return None
    kitsu_id = rows[0]["id"]
    if (rows[0].get("attributes", {}).get("subtype") or "") in ("movie", "special"):
        return "anime", f"kitsu:{kitsu_id}"
    return "anime", f"kitsu:{kitsu_id}:{episode or 1}"


async def _stremio_lookup(session, query: str, category=None) -> tuple[str, str] | None:
    """Free-text query -> (Stremio stream type, Stremio id), no API keys.

    Movies / series via Cinemeta (IMDb ids): "Movie 2010", "Show S02E05".
    Anime via Kitsu: "Frieren S01E05", "One Piece - 1000", "Frieren ep 5". With the Anime
    category Kitsu is tried first; otherwise it is the fallback when Cinemeta finds nothing.
    """
    episode = _EPISODE_RE.search(query)
    imdb = _IMDB_RE.search(query)
    suffix = ""
    if episode:
        season = episode.group(1) or episode.group(3)
        number = episode.group(2) or episode.group(4)
        suffix = f":{int(season)}:{int(number)}"
    kind = "series" if episode else "movie"
    if imdb:
        return kind, imdb.group(0) + suffix
    text = _IMDB_RE.sub("", _EPISODE_RE.sub("", query)).strip()
    if not text:
        return None
    anime_ep = None
    anime_text = text
    if episode:
        anime_ep = int(episode.group(2) or episode.group(4))
    else:
        tail = _ANIME_EP_RE.search(text)
        if tail and len(text) > tail.end() - tail.start() + 2:
            anime_ep = int(tail.group(1))
            anime_text = text[: tail.start()].strip()
    if category == "Anime":
        found = await _kitsu_lookup(session, anime_text, anime_ep)
        if found:
            return found
    text = re.sub(r"\s+(19|20)\d{2}$", "", text).strip()  # trailing year confuses the search
    url = f"{CINEMETA}/catalog/{kind}/top/search={quote(text, safe='')}.json"
    async with await _get(session, url, timeout=6) as resp:
        if resp.status >= 400:
            raise SearchError(f"IMDb lookup failed (HTTP {resp.status})")
        data = await resp.json(content_type=None)
    for meta in data.get("metas") or []:
        if str(meta.get("imdb_id") or meta.get("id") or "").startswith("tt"):
            return kind, (meta.get("imdb_id") or meta["id"]) + suffix
    if category != "Anime":
        return await _kitsu_lookup(session, anime_text, anime_ep)
    return None


async def search_torrentio(session, query, limit, cfg, category=None) -> list[TorrentResult]:
    """Torrentio (Stremio addon). Needs an IMDb id, so the title is resolved through Cinemeta.

    Movies by title, series episodes as "Show S01E02", anime episodes as "Title - 05".
    """
    found = await _stremio_lookup(session, query, category)
    if not found:
        raise SearchError("no match (Torrentio needs a movie title, 'Show S01E02' or an anime like 'Frieren - 05')")
    kind, stremio_id = found
    base = (cfg.torrentio_url or "https://torrentio.strem.fun").rstrip("/")
    url = f"{base}/stream/{kind}/{quote(stremio_id, safe=':')}.json"
    async with await _get(session, url, timeout=TORRENTIO_TIMEOUT - 8) as resp:
        if resp.status >= 400:
            raise SearchError(f"HTTP {resp.status}")
        data = await resp.json(content_type=None)
    results = []
    for stream in data.get("streams") or []:
        lines = (stream.get("title") or "").split("\n")
        title = lines[0].strip()
        meta = " ".join(lines[1:])
        seeders = re.search(r"👤\s*(\d+)", meta)
        size = re.search(r"💾\s*([\d.]+\s*[KMGT]?i?B)", meta, re.I)
        tracker = re.search(r"⚙️\s*([^\n🇦-🇿]+)", meta)
        item = _make(
            title or stream.get("behaviorHints", {}).get("filename") or "",
            f"Torrentio/{tracker.group(1).strip()}" if tracker else "Torrentio",
            info_hash=stream.get("infoHash"),
            seeders=_int(seeders.group(1)) if seeders else 0,
            size=_parse_size(size.group(1)) if size else None,
        )
        if item:
            results.append(item)
    results.sort(key=lambda r: r.seeders, reverse=True)
    return results[:limit]


async def search_torrentclaw(session, query, limit, cfg, category=None) -> list[TorrentResult]:
    """TorrentClaw JSON API. Info hashes / magnets need a (free) API key."""
    if not cfg.torrentclaw_key:
        raise SearchError("TORRENTCLAW_API_KEY is not set (free key at torrentclaw.com/register)")
    base = (cfg.torrentclaw_url or "https://torrentclaw.com").rstrip("/")
    async with await _get(
        session,
        f"{base}/api/v1/search?{urlencode({'q': query})}",
        headers={"Authorization": f"Bearer {cfg.torrentclaw_key}"},
    ) as resp:
        if resp.status in (401, 403):
            raise SearchError("authentication failed (check TORRENTCLAW_API_KEY)")
        if resp.status >= 400:
            raise SearchError(f"HTTP {resp.status}")
        data = await resp.json(content_type=None)
    results = []
    for movie in data.get("results") or []:
        for tor in movie.get("torrents") or []:
            src = str(tor.get("source") or "")
            item = _make(
                tor.get("rawTitle") or movie.get("title") or "",
                f"TorrentClaw/{src.split(':')[-1]}" if src else "TorrentClaw",
                info_hash=tor.get("infoHash") or tor.get("info_hash") or tor.get("hash"),
                magnet=tor.get("magnetUrl") or tor.get("magnet"),
                seeders=_int(tor.get("seeders")),
                leechers=_int(tor.get("leechers")),
                size=_int(tor.get("sizeBytes")) or None,
                published=tor.get("uploadedAt"),
            )
            if item:
                results.append(item)
    results.sort(key=lambda r: r.seeders, reverse=True)
    return results[:limit]


async def search_tsp(session, query, limit, cfg, category=None) -> list[TorrentResult]:
    """TSP Search (tspsearch.dev): one request to many public indexes, already merged."""
    if not cfg.tsp_key:
        raise SearchError("TSP_API_KEY is not set (copy the key from tspsearch.dev)")
    base = (cfg.tsp_url or "https://api.tspsearch.dev").rstrip("/")
    params = {"q": query, "limit": limit}
    if category == "Books":
        params["cat"] = "document"
    async with await _get(
        session,
        f"{base}/api/v1/search?{urlencode(params)}",
        headers={"X-Api-Key": cfg.tsp_key},
    ) as resp:
        if resp.status in (401, 403):
            raise SearchError("authentication failed (check TSP_API_KEY)")
        if resp.status >= 400:
            raise SearchError(f"HTTP {resp.status}")
        data = await resp.json(content_type=None)
    results = []
    for hit in data.get("torrents") or []:
        item = _make(
            hit.get("name") or "",
            "TSP",
            info_hash=hit.get("infohash"),
            magnet=hit.get("magnet"),
            seeders=_int(hit.get("seeders")),
            leechers=_int(hit.get("leechers")),
            size=_int(hit.get("size_bytes")) or None,
            published=hit.get("first_seen"),
            category_ids=(7000,) if category == "Books" else (),
        )
        if item:
            results.append(item)
    return results[:limit]


_SOURCES = {
    "tsp": search_tsp,
    "torrentio": search_torrentio,
    "torrentclaw": search_torrentclaw,
    "knaben": search_knaben,
    "apibay": search_apibay,
    "nyaa": search_nyaa,
    "yts": search_yts,
}


# ---------------------------------------------------------------- aggregation

def merge_near_duplicates(results: list[TorrentResult]) -> list[TorrentResult]:
    """Same release re-uploaded with another infohash: same normalised title and the same size
    (to the MiB). The copy with most seeders is kept and the sources are combined."""
    seen: dict[tuple[str, int], TorrentResult] = {}
    out: list[TorrentResult] = []
    for item in results:  # already sorted by seeders
        if not item.size:
            out.append(item)
            continue
        key = (re.sub(r"[^a-z0-9]+", "", item.title.lower()), item.size // (1024 * 1024))
        keep = seen.get(key)
        if keep is None:
            seen[key] = item
            out.append(item)
        else:
            for src in item.source.split(", "):
                if src not in keep.source.split(", "):
                    keep.source += f", {src}"
            keep.published = keep.published or item.published
    return out


async def _timed(name: str, coro):
    """Run one source and remember how it went (for /indexers)."""
    started = time.monotonic()
    try:
        found = await coro
    except Exception as exc:
        health_mod.record_error(name, str(exc) or type(exc).__name__)
        raise
    health_mod.record_ok(name, (time.monotonic() - started) * 1000, len(found))
    return found


async def search_all(
    session: aiohttp.ClientSession, query: str, cfg, limit: int = 40, category: str | None = None
) -> tuple[list[TorrentResult], dict[str, str]]:
    """Run every enabled source. Returns (results sorted by seeders, {source: error})."""
    names = [name for name in cfg.search_sources if name in _SOURCES]
    if category and category != "All":  # sources that only carry one kind of content
        if category != "Anime":
            names = [n for n in names if n != "nyaa"]
        if category != "Movies":
            names = [n for n in names if n != "yts"]
        if category == "Books":  # video-only sources
            names = [n for n in names if n not in ("torrentio", "torrentclaw")]
    tasks = {
        asyncio.create_task(_timed(name, _SOURCES[name](session, query, limit, cfg, category))): name
        for name in names
    }
    errors: dict[str, str] = {}
    merged: dict[str, TorrentResult] = {}
    extras: list[TorrentResult] = []  # results without info-hash (.torrent URL only)

    wait = SEARCH_TIMEOUT
    if "torrentio" in names:
        wait = max(wait, TORRENTIO_TIMEOUT)
    done, pending = await asyncio.wait(tasks, timeout=wait)
    for task in pending:
        task.cancel()
        errors[tasks[task]] = "timed out"
        health_mod.record_error(tasks[task], "timed out")
    for task in done:
        name = tasks[task]
        try:
            found = task.result()
        except SearchError as exc:
            errors[name] = str(exc)
            continue
        except (aiohttp.ClientError, asyncio.TimeoutError, ValueError) as exc:
            errors[name] = str(exc) or type(exc).__name__
            continue
        except Exception as exc:  # a broken source must never break the search
            log.exception("search source %s crashed", name)
            errors[name] = f"unexpected error ({type(exc).__name__})"
            continue
        for item in found:
            if not item.info_hash:
                extras.append(item)
                continue
            current = merged.get(item.info_hash)
            if current is None:
                merged[item.info_hash] = item
            else:
                if item.source not in current.source.split(", "):
                    current.source += f", {item.source}"
                if item.seeders > current.seeders:
                    current.seeders, current.leechers = item.seeders, item.leechers
                current.size = current.size or item.size
                current.published = current.published or item.published
    results = [r for r in list(merged.values()) + extras if release_mod.matches_category(r, category)]
    results.sort(key=lambda r: (r.seeders, r.size or 0), reverse=True)
    health_mod.record_seen({src for r in results for src in r.source.split(", ")})
    return merge_near_duplicates(results)[:limit], errors
