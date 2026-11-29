from __future__ import annotations

from abc import ABC, abstractmethod
from dataclasses import dataclass, field

import aiohttp


class DebridError(Exception):
    """Error returned by a debrid service API."""


@dataclass
class UnrestrictedLink:
    url: str
    filename: str
    host: str
    size: int | None = None
    # "ytdlp" = must be downloaded with yt-dlp (HLS/DASH, etc.), not a plain GET
    via: str | None = None
    # selector de formato yt-dlp (p.ej. "bv*[height=720]+ba/b") si via=ytdlp
    format_selector: str | None = None


@dataclass
class TorrentFile:
    """A file inside a torrent."""

    id: str
    name: str
    path: str = ""
    size: int | None = None
    selected: bool = False
    # Hoster link, or direct link if the service already exposes it (may still
    # need unrestrict; each provider resolves it in torrent_file_link).
    url: str | None = None


@dataclass
class TorrentInfo:
    id: str
    name: str
    status: str  # queued | downloading | ready | error | select
    progress: float  # 0-100
    detail: str = ""  # status text exactly as reported by the service
    files: list[TorrentFile] = field(default_factory=list)
    # True if the service is waiting for us to choose files (Real-Debrid)
    needs_file_selection: bool = False
    # optional extras (download queue, duplicates, retries)
    speed: int | None = None      # bytes/s
    eta: int | None = None        # seconds
    hash: str | None = None       # infohash, lowercase
    size: int | None = None
    created: str | None = None    # ISO 8601
    magnet: str | None = None


class DebridProvider(ABC):
    name: str
    slug: str
    supports_restart: bool = False
    supports_delete: bool = True
    # Real-Debrid (and similar): files must be chosen before downloading
    supports_file_selection: bool = False
    # the service can report which infohashes are already cached (instant download)
    supports_cache_check: bool = False

    def __init__(self, api_key: str, session: aiohttp.ClientSession):
        self.api_key = api_key
        self.session = session
        # infohash -> {extension: bytes}; filled by check_cached for services that can list the
        # files of a cached torrent (TorBox). Lets the search show the real file types.
        self.cached_exts: dict[str, dict[str, int]] = {}

    @abstractmethod
    async def unrestrict(self, link: str) -> UnrestrictedLink:
        """Converts a hoster link into a premium direct link."""

    @abstractmethod
    async def add_magnet(self, magnet: str) -> str:
        """Adds a magnet and returns the torrent id on the service."""

    async def check_cached(self, hashes: list[str]) -> set[str]:
        """Returns the infohashes (lowercase) already cached. Default: none."""
        return set()

    @abstractmethod
    async def add_torrent_file(self, raw: bytes, filename: str) -> str:
        """Adds a .torrent file and returns the torrent id."""

    @abstractmethod
    async def torrent_info(self, torrent_id: str) -> TorrentInfo: ...

    @abstractmethod
    async def torrent_links(self, torrent_id: str) -> list[UnrestrictedLink]:
        """Direct links of an already completed torrent."""

    @abstractmethod
    async def list_torrents(self) -> list[TorrentInfo]: ...

    async def list_all_torrents(self) -> list[TorrentInfo]:
        """The full list (without list_torrents' truncation); paginated services override this."""
        return await self.list_torrents()

    @abstractmethod
    async def delete_torrent(self, torrent_id: str) -> None: ...

    async def restart_torrent(self, torrent_id: str) -> None:
        raise DebridError(f"{self.name}: does not support restarting torrents")

    async def torrent_files(self, torrent_id: str) -> list[TorrentFile]:
        """Torrent files. By default, those in torrent_info."""
        info = await self.torrent_info(torrent_id)
        return list(info.files)

    async def select_torrent_files(self, torrent_id: str, file_ids: list[str]) -> None:
        raise DebridError(f"{self.name}: does not allow choosing torrent files")

    async def torrent_file_link(self, torrent_id: str, file: TorrentFile) -> UnrestrictedLink:
        """Direct link of a specific, already downloaded file."""
        if file.url:
            return UnrestrictedLink(
                url=file.url,
                filename=file.name,
                host=self.slug,
                size=file.size,
            )
        links = await self.torrent_links(torrent_id)
        for link in links:
            if link.filename == file.name or file.name.endswith(link.filename):
                return link
        if len(links) == 1:
            return links[0]
        raise DebridError(f"{self.name}: no link for {file.name}")
