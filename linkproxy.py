"""Download relay: serves debrid links from the bot's own IP.

Debrid services tie each generated link to the IP that requested it; if the bot runs on
a VPS and the user opens the link from home/mobile, the service sees different IPs
and may ban the account. With LINK_PROXY the bot hands out its own URLs
(http://BOT_IP:PORT/dl/token) and downloads from the debrid itself, streaming,
so the service only sees one IP: the bot's (or DEBRID_PROXY's if enabled).
"""

from __future__ import annotations

import asyncio
import logging
import secrets
import time
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from urllib.parse import quote

import aiohttp
from aiohttp import web

from debrid import UnrestrictedLink

log = logging.getLogger("linkproxy")

TOKEN_TTL = 24 * 3600  # relay links expire after 24 h
CHUNK = 256 * 1024

# debrid headers forwarded unchanged to the client
_PASSTHROUGH = ("Content-Length", "Content-Range", "Accept-Ranges", "Content-Type")


@dataclass(frozen=True)
class RelayTarget:
    """URL upstream y cabeceras necesarias para descargarla."""

    url: str
    headers: dict[str, str] = field(default_factory=dict)


TargetResolver = Callable[[], Awaitable[RelayTarget]]


@dataclass
class _RelayEntry:
    link: UnrestrictedLink
    created_at: float
    session: aiohttp.ClientSession
    resolver: TargetResolver | None = None
    resolve_ttl: float = 0
    cached_target: RelayTarget | None = None
    cached_at: float = 0
    resolve_lock: asyncio.Lock = field(default_factory=asyncio.Lock)

    async def target(self) -> RelayTarget:
        if self.resolver is None:
            return RelayTarget(self.link.url)

        now = time.monotonic()
        if self.cached_target and now - self.cached_at < self.resolve_ttl:
            return self.cached_target

        # A browser usually does HEAD followed by GET and download managers open
        # several Range requests at once. A single extraction serves the whole group.
        async with self.resolve_lock:
            now = time.monotonic()
            if self.cached_target and now - self.cached_at < self.resolve_ttl:
                return self.cached_target
            target = await self.resolver()
            self.cached_target = target
            self.cached_at = time.monotonic()
            return target


class LinkProxy:
    def __init__(self, session: aiohttp.ClientSession, base_url: str):
        self.session = session
        self.base_url = base_url.rstrip("/")
        self._links: dict[str, _RelayEntry] = {}
        self._runner: web.AppRunner | None = None

    def register(
        self,
        link: UnrestrictedLink,
        *,
        resolver: TargetResolver | None = None,
        session: aiohttp.ClientSession | None = None,
        resolve_ttl: float = 0,
    ) -> str:
        self._purge()
        token = secrets.token_urlsafe(16)
        self._links[token] = _RelayEntry(
            link=link,
            created_at=time.time(),
            session=session or self.session,
            resolver=resolver,
            resolve_ttl=resolve_ttl,
        )
        return f"{self.base_url}/dl/{token}"

    def _purge(self) -> None:
        cutoff = time.time() - TOKEN_TTL
        for token in [t for t, entry in self._links.items() if entry.created_at < cutoff]:
            del self._links[token]

    async def start(self, host: str, port: int) -> None:
        app = web.Application()
        app.router.add_get("/dl/{token}", self._handle)
        self._runner = web.AppRunner(app, access_log=None)
        await self._runner.setup()
        await web.TCPSite(self._runner, host, port).start()

    async def stop(self) -> None:
        if self._runner:
            await self._runner.cleanup()

    async def _handle(self, request: web.Request) -> web.StreamResponse:
        entry = self._links.get(request.match_info["token"])
        if not entry or time.time() - entry.created_at > TOKEN_TTL:
            raise web.HTTPNotFound(text="Link expired, request it again from the bot.")
        link = entry.link

        try:
            target = await entry.target()
        except Exception:
            log.exception("Could not resolve the temporary origin for %s", link.filename)
            raise web.HTTPBadGateway(
                text="Could not prepare the temporary link. Request it again from the bot."
            )

        # the target may need User-Agent, Referer or other headers from the
        # resolver. Host/Content-Length/Range are controlled by this request.
        headers = {
            key: value
            for key, value in target.headers.items()
            if key.lower() not in ("host", "content-length", "range")
        }
        if "Range" in request.headers:  # resume / ranged download
            headers["Range"] = request.headers["Range"]
        if "If-Range" in request.headers:
            headers["If-Range"] = request.headers["If-Range"]

        async with entry.session.get(target.url, headers=headers) as upstream:
            if upstream.status >= 400:
                log.warning("Origin responded %s for %s", upstream.status, link.filename)
                return web.Response(
                    status=upstream.status, text=f"The origin server responded {upstream.status}"
                )
            resp = web.StreamResponse(status=upstream.status)
            for header in _PASSTHROUGH:
                if header in upstream.headers:
                    resp.headers[header] = upstream.headers[header]
            ascii_name = link.filename.encode("ascii", "replace").decode()
            resp.headers["Content-Disposition"] = (
                f'attachment; filename="{ascii_name}"; '
                f"filename*=UTF-8''{quote(link.filename)}"
            )
            await resp.prepare(request)
            if request.method == "HEAD":
                await resp.write_eof()
                return resp
            try:
                async for chunk in upstream.content.iter_chunked(CHUNK):
                    await resp.write(chunk)
                await resp.write_eof()
            except (ConnectionResetError, asyncio.CancelledError):
                pass  # the client aborted the download; nothing to do
            return resp


async def detect_public_ip(session: aiohttp.ClientSession) -> str:
    async with session.get("https://api.ipify.org") as resp:
        return (await resp.text()).strip()
