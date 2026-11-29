"""Optional movie / TV identification with TMDB (https://www.themoviedb.org/).

Needs TMDB_API_KEY (a v3 key or a v4 read-access token). Without a key nothing here is used and
the bot works exactly as before. Matching is plain string/year comparison on TMDB search results;
no AI, no other service. Responses are cached in memory for a few hours.
"""

from __future__ import annotations

import asyncio
import difflib
import logging
import re
import time
from dataclasses import dataclass, field

import aiohttp

log = logging.getLogger("bot.tmdb")

IMG = "https://image.tmdb.org/t/p"
CACHE_TTL = 6 * 3600
_cache: dict[str, tuple[float, object]] = {}


@dataclass
class Media:
    kind: str                 # "movie" | "tv"
    id: int
    title: str
    year: int | None = None
    overview: str = ""
    poster: str | None = None  # TMDB path, e.g. /abc.jpg
    rating: float | None = None
    seasons: list[tuple[int, int]] = field(default_factory=list)  # (season number, episode count), no specials

    def poster_url(self, size: str = "w342") -> str | None:
        return f"{IMG}/{size}{self.poster}" if self.poster else None

    @property
    def label(self) -> str:
        return f"{self.title} ({self.year})" if self.year else self.title


def norm(text: str) -> str:
    return re.sub(r"[^a-z0-9]+", "", text.lower())


class Tmdb:
    def __init__(self, session: aiohttp.ClientSession, key: str, base: str = "https://api.themoviedb.org/3", language: str = "en-US"):
        self.session, self.key, self.base, self.language = session, key, base.rstrip("/"), language

    async def _get(self, path: str, **params):
        ck = path + "?" + "&".join(f"{k}={v}" for k, v in sorted(params.items()))
        hit = _cache.get(ck)
        if hit and time.time() - hit[0] < CACHE_TTL:
            return hit[1]
        headers = {}
        params = {"language": self.language, **params}
        if self.key.startswith("eyJ"):  # v4 read access token
            headers["Authorization"] = f"Bearer {self.key}"
        else:
            params["api_key"] = self.key
        async with self.session.get(
            self.base + path, params=params, headers=headers, timeout=aiohttp.ClientTimeout(total=8)
        ) as resp:
            if resp.status in (401, 403):
                raise RuntimeError("TMDB rejected the API key")
            if resp.status == 404:
                return None
            if resp.status >= 400:
                raise RuntimeError(f"TMDB HTTP {resp.status}")
            data = await resp.json(content_type=None)
        if len(_cache) > 500:
            _cache.clear()
        _cache[ck] = (time.time(), data)
        return data

    async def identify(self, title: str, year: int | None = None, prefer: str | None = None) -> Media | None:
        """Best movie/TV match for a cleaned title (+ optional year, + prefer "tv"/"movie")."""
        title = title.strip()
        if len(title) < 2:
            return None
        data = await self._get("/search/multi", query=title)
        best, best_score = None, 0.0
        for hit in (data or {}).get("results", [])[:10]:
            kind = hit.get("media_type")
            if kind not in ("movie", "tv"):
                continue
            name = hit.get("title") if kind == "movie" else hit.get("name")
            original = hit.get("original_title") if kind == "movie" else hit.get("original_name")
            ratio = max(
                difflib.SequenceMatcher(None, norm(title), norm(name or "")).ratio(),
                difflib.SequenceMatcher(None, norm(title), norm(original or "")).ratio(),
            )
            if ratio < 0.7:
                continue
            date = (hit.get("release_date") if kind == "movie" else hit.get("first_air_date")) or ""
            hit_year = int(date[:4]) if date[:4].isdigit() else None
            score = ratio * 10
            if year and hit_year:
                score += 3 if hit_year == year else (1 if abs(hit_year - year) == 1 else -2)
            if prefer and kind == prefer:
                score += 2
            score += min(float(hit.get("popularity") or 0), 100) / 100  # tie-break
            if score > best_score:
                best, best_score = hit, score
        if not best:
            return None
        kind = best["media_type"]
        date = (best.get("release_date") if kind == "movie" else best.get("first_air_date")) or ""
        return Media(
            kind=kind,
            id=int(best["id"]),
            title=(best.get("title") if kind == "movie" else best.get("name")) or title,
            year=int(date[:4]) if date[:4].isdigit() else None,
            overview=best.get("overview") or "",
            poster=best.get("poster_path"),
            rating=round(best["vote_average"], 1) if best.get("vote_average") else None,
        )

    async def with_seasons(self, media: Media) -> Media:
        """Fill the season list of a TV show (episode counts)."""
        if media.kind != "tv" or media.seasons:
            return media
        data = await self._get(f"/tv/{media.id}")
        media.seasons = [
            (int(s["season_number"]), int(s.get("episode_count") or 0))
            for s in (data or {}).get("seasons", [])
            if int(s.get("season_number", 0)) > 0 and int(s.get("episode_count") or 0) > 0  # skip specials and unaired
        ]
        return media

    async def episodes(self, tv_id: int, season: int) -> list[tuple[int, str]]:
        data = await self._get(f"/tv/{tv_id}/season/{season}")
        return [(int(e["episode_number"]), e.get("name") or "") for e in (data or {}).get("episodes", [])]


async def identify_many(client: Tmdb, queries: list[tuple[str, int | None, str | None]], timeout: float = 5) -> list[Media | None]:
    """Identify several (title, year, prefer) at once; a slow/failing lookup gives None."""
    async def one(q):
        try:
            return await client.identify(*q)
        except Exception as exc:
            log.debug("TMDB lookup failed: %s", exc)
            return None
    try:
        return await asyncio.wait_for(asyncio.gather(*(one(q) for q in queries)), timeout)
    except TimeoutError:
        return [None] * len(queries)


def compress_ranges(numbers: list[int]) -> str:
    """[1,2,3,5,7,8] -> "1-3, 5, 7-8"."""
    nums = sorted(set(numbers))
    out, start, prev = [], None, None
    for n in nums:
        if start is None:
            start = prev = n
        elif n == prev + 1:
            prev = n
        else:
            out.append(f"{start}-{prev}" if prev != start else str(start))
            start = prev = n
    if start is not None:
        out.append(f"{start}-{prev}" if prev != start else str(start))
    return ", ".join(out)
