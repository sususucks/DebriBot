"""Torrent search across several sources (used by /search).

Each source is a coroutine `search_<name>(session, query, limit, cfg)` returning a
list of TorrentResult. `search_all` runs the enabled ones concurrently, tolerates
individual failures/timeouts, merges duplicates by info-hash and sorts by seeders.

Sources: knaben (meta-search over many trackers), apibay (The Pirate Bay),
nyaa (anime), yts (movies), torznab (any Torznab endpoint) and prowlarr (native
Prowlarr JSON API, all configured indexers).
"""

import asyncio
import logging
import re
import time
import xml.etree.ElementTree as ET
from dataclasses import dataclass
from urllib.parse import quote, urlencode, urljoin

import aiohttp

import health as health_mod
import release as release_mod

log = logging.getLogger("bot.search")

SEARCH_TIMEOUT = 15  # seconds for the whole search; slow sources are dropped
TORZNAB_TIMEOUT = 45  # Jackett "all indexers" queries can take 20s+
PROWLARR_TIMEOUT = 30  # Prowlarr queries every indexer; slow ones can take a while
USER_AGENT = "Mozilla/5.0 (compatible; DebridBot/1.0)"
TRACKERS = (
    "udp://tracker.opentrackr.org:1337/announce",
    "udp://open.stealth.si:80/announce",
    "udp://tracker.torrent.eu.org:451/announce",
    "udp://tracker.openbittorrent.com:6969/announce",
    "udp://exodus.desync.com:6969/announce",
    "udp://tracker.dler.org:6969/announce",
)
ALL_SOURCES = ("knaben", "apibay", "nyaa", "yts", "torznab", "prowlarr")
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
    via_prowlarr: bool = False  # torrent_url is a Prowlarr proxy link (see resolve_prowlarr)
    cached: bool | None = None  # set by the debrid cache check (None = unknown)
    category_ids: tuple[int, ...] = ()  # Newznab category ids when the source has them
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
    async with await _get(session, f"{base}/q.php?{urlencode({'q': query, 'cat': 0})}") as resp:
        if resp.status >= 400:
            raise SearchError(f"HTTP {resp.status}")
        data = await resp.json(content_type=None)
    results = []
    for hit in data if isinstance(data, list) else []:
        item = _make(
            hit.get("name") or "",
            "The Pirate Bay",
            info_hash=hit.get("info_hash"),  # "No results" placeholder has an all-zero hash
            seeders=_int(hit.get("seeders")),
            leechers=_int(hit.get("leechers")),
            size=_int(hit.get("size")) or None,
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


async def search_torznab(session, query, limit, cfg, category=None) -> list[TorrentResult]:
    """Any Torznab endpoint (Prowlarr, Jackett…)."""
    if not cfg.torznab_url:
        raise SearchError("TORZNAB_URL is not set")
    params = {"t": "search", "q": query, "limit": limit}
    if category in release_mod.PROWLARR_CATEGORIES:
        params["cat"] = ",".join(str(c) for c in release_mod.PROWLARR_CATEGORIES[category])
    if cfg.torznab_key:
        params["apikey"] = cfg.torznab_key
    async with await _get(
        session, cfg.torznab_url, params=params, timeout=TORZNAB_TIMEOUT - 2
    ) as resp:
        if resp.status >= 400:
            raise SearchError(f"HTTP {resp.status}")
        text = await resp.text()
    try:
        root = ET.fromstring(text)
    except ET.ParseError as exc:
        raise SearchError(f"invalid XML: {exc}") from exc
    results = []
    for node in root.iter("item"):
        attrs = {}
        for el in node:
            if el.tag.endswith("}attr") and el.get("name"):
                attrs.setdefault(el.get("name"), el.get("value"))
        link = node.findtext("link") or ""
        enclosure = node.find("enclosure")
        torrent_url = enclosure.get("url") if enclosure is not None else link
        magnet = attrs.get("magneturl") or (link if link.startswith("magnet:") else None)
        if torrent_url and torrent_url.startswith("magnet:"):
            magnet, torrent_url = magnet or torrent_url, None
        item = _make(
            node.findtext("title") or "",
            node.findtext("jackettindexer") or node.findtext("prowlarrindexer") or "Torznab",
            info_hash=attrs.get("infohash"),
            magnet=magnet,
            seeders=_int(attrs.get("seeders")),
            leechers=_int(attrs.get("peers")) - _int(attrs.get("seeders")),
            size=_int(attrs.get("size") or node.findtext("size")) or None,
            torrent_url=torrent_url if torrent_url and not magnet else None,
        )
        if item:
            item.leechers = max(0, item.leechers)
            results.append(item)
    return results


async def search_prowlarr(session, query, limit, cfg, category=None) -> list[TorrentResult]:
    """Native Prowlarr API: GET /api/v1/search, JSON, X-Api-Key header.

    Prowlarr runs on the user's machine (localhost), so this uses its own session
    that never goes through DEBRID_PROXY.
    """
    if not (cfg.prowlarr_url and cfg.prowlarr_key):
        raise SearchError("PROWLARR_URL / PROWLARR_API_KEY is not set")
    url = cfg.prowlarr_url.rstrip("/") + "/api/v1/search"
    params = [("query", query), ("type", "search"), ("limit", limit)]
    params += [("categories", c) for c in release_mod.PROWLARR_CATEGORIES.get(category, [])]
    timeout = aiohttp.ClientTimeout(total=PROWLARR_TIMEOUT - 2)
    try:
        async with aiohttp.ClientSession(timeout=timeout) as own:
            async with own.get(
                url, params=params, headers={"X-Api-Key": cfg.prowlarr_key}
            ) as resp:
                if resp.status in (401, 403):
                    raise SearchError("authentication failed (check PROWLARR_API_KEY)")
                if resp.status >= 400:
                    raise SearchError(f"HTTP {resp.status}")
                data = await resp.json(content_type=None)
    except aiohttp.ClientConnectorError as exc:
        raise SearchError("cannot connect (is Prowlarr running?)") from exc
    except asyncio.TimeoutError as exc:
        raise SearchError("timed out") from exc
    if not isinstance(data, list):
        raise SearchError("unexpected response")
    return parse_prowlarr(data)


def _category_ids(categories) -> tuple[int, ...]:
    ids = []
    for cat in categories if isinstance(categories, list) else []:
        if isinstance(cat, dict) and isinstance(cat.get("id"), int):
            ids.append(cat["id"])
    return tuple(ids)


def parse_prowlarr(data: list) -> list[TorrentResult]:
    """Normalise Prowlarr's JSON search results; tolerant of missing fields."""
    results = []
    for entry in data:
        if not isinstance(entry, dict):
            continue
        if (entry.get("protocol") or "torrent").lower() != "torrent":
            continue  # usenet results are useless for a torrent debrid
        title = (entry.get("title") or "").strip()
        if not title:
            continue
        magnet_field = entry.get("magnetUrl") or ""
        download = entry.get("downloadUrl") or ""
        # Prowlarr's magnetUrl/downloadUrl are often local proxy links (they contain the
        # API key), not real magnets. Only a "magnet:" value is used as a magnet.
        real_magnet = magnet_field if magnet_field.startswith("magnet:") else None
        if not real_magnet and download.startswith("magnet:"):
            real_magnet = download
        proxy_url = next(
            (u for u in (download, magnet_field) if u.startswith(("http://", "https://"))), None
        )
        item = _make(
            title,
            entry.get("indexer") or "Prowlarr",
            info_hash=entry.get("infoHash"),
            magnet=real_magnet,
            seeders=_int(entry.get("seeders")),
            leechers=_int(entry.get("leechers")),
            size=_int(entry.get("size")) or None,
            torrent_url=proxy_url,
            published=entry.get("publishDate"),
            via_prowlarr=bool(proxy_url),
            category_ids=_category_ids(entry.get("categories")),
        )
        if not item:
            continue
        if item.magnet:  # a magnet is all we need; never keep the keyed proxy link around
            item.torrent_url, item.via_prowlarr = None, False
        results.append(item)
    return results


async def resolve_prowlarr(item: TorrentResult, cfg) -> tuple[str | None, bytes | None]:
    """Turn a Prowlarr proxy link into a magnet (redirect) or .torrent bytes.

    Done server-side so the keyed localhost URL never reaches Telegram or the debrid.
    """
    if not item.torrent_url:
        raise SearchError("no download link for this result")
    timeout = aiohttp.ClientTimeout(total=20)
    url = item.torrent_url
    async with aiohttp.ClientSession(timeout=timeout) as own:
        for _ in range(5):
            async with own.get(
                url, headers={"X-Api-Key": cfg.prowlarr_key or ""}, allow_redirects=False
            ) as resp:
                location = resp.headers.get("Location", "")
                if 300 <= resp.status < 400 and location:
                    if location.startswith("magnet:"):
                        return location, None
                    url = urljoin(url, location)
                    continue
                if resp.status >= 400:
                    raise SearchError(f"Prowlarr download failed (HTTP {resp.status})")
                raw = await resp.read()
                if raw.startswith(b"magnet:"):
                    return raw.decode("utf-8", "ignore").strip(), None
                if not raw.startswith(b"d"):  # bencoded dict = valid .torrent
                    raise SearchError("Prowlarr did not return a torrent file")
                return None, raw
    raise SearchError("too many redirects")


_SOURCES = {
    "knaben": search_knaben,
    "apibay": search_apibay,
    "nyaa": search_nyaa,
    "yts": search_yts,
    "torznab": search_torznab,
    "prowlarr": search_prowlarr,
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


async def prowlarr_failing_indexers(cfg) -> dict[str, str]:
    """Indexers Prowlarr has temporarily disabled after failures ({name: reason}). Best effort."""
    if not (cfg.prowlarr_url and cfg.prowlarr_key):
        return {}
    base = cfg.prowlarr_url.rstrip("/") + "/api/v1"
    headers = {"X-Api-Key": cfg.prowlarr_key}
    try:
        async with aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=5)) as own:
            async with own.get(base + "/indexerstatus", headers=headers) as resp:
                statuses = await resp.json(content_type=None) if resp.status == 200 else []
            if not statuses:
                return {}
            async with own.get(base + "/indexer", headers=headers) as resp:
                names = {i["id"]: i["name"] for i in await resp.json(content_type=None)}
    except Exception:
        return {}
    from datetime import datetime, timezone
    now = datetime.now(timezone.utc)
    failing = {}
    for st in statuses:
        till = st.get("disabledTill")
        try:
            active = bool(till) and datetime.fromisoformat(till.replace("Z", "+00:00")) > now
        except ValueError:
            active = False
        if active and st.get("indexerId") in names:
            failing[names[st["indexerId"]]] = "temporarily disabled"
    return failing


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
    tasks = {
        asyncio.create_task(_timed(name, _SOURCES[name](session, query, limit, cfg, category))): name
        for name in names
    }
    health = asyncio.create_task(prowlarr_failing_indexers(cfg)) if "prowlarr" in names else None
    errors: dict[str, str] = {}
    merged: dict[str, TorrentResult] = {}
    extras: list[TorrentResult] = []  # results without info-hash (.torrent URL only)

    wait = SEARCH_TIMEOUT
    if "torznab" in names:
        wait = max(wait, TORZNAB_TIMEOUT)
    if "prowlarr" in names:
        wait = max(wait, PROWLARR_TIMEOUT)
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
    if health is not None:
        if health.done():
            for name, why in health.result().items():
                errors[f"Prowlarr/{name}"] = why
        else:
            health.cancel()
    results = [r for r in list(merged.values()) + extras if release_mod.matches_category(r, category)]
    results.sort(key=lambda r: (r.seeders, r.size or 0), reverse=True)
    health_mod.record_seen({src for r in results for src in r.source.split(", ")})
    return merge_near_duplicates(results)[:limit], errors
