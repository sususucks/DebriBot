from __future__ import annotations

import asyncio
from urllib.parse import urlparse

import aiohttp

from .base import DebridError, DebridProvider, TorrentFile, TorrentInfo, UnrestrictedLink

BASE = "https://api.torbox.app/v1/api"

_ERROR_STATES = {"failed", "error", "missingFiles"}
_QUEUED_STATES = {"queued", "metaDL", "checking", "checkingResumeData", "paused"}


class TorBox(DebridProvider):
    name = "TorBox"
    slug = "torbox"
    supports_cache_check = True
    supports_restart = True

    async def _request(
        self, method: str, path: str, *, params: dict | None = None, data=None, json=None
    ):
        headers = {"Authorization": f"Bearer {self.api_key}"}
        async with self.session.request(
            method, f"{BASE}{path}", params=params, data=data, json=json, headers=headers
        ) as resp:
            payload = await resp.json(content_type=None)
            if not payload.get("success"):
                detail = payload.get("detail") or payload.get("error") or f"HTTP {resp.status}"
                raise DebridError(f"{self.name}: {detail}")
            return payload.get("data")

    async def unrestrict(self, link: str) -> UnrestrictedLink:
        data = await self._request("POST", "/webdl/createwebdownload", data={"link": link})
        web_id = data.get("webdownload_id") or data.get("id")
        if web_id is None:
            raise DebridError(f"{self.name}: could not create the web download")

        host = urlparse(link).netloc
        for _ in range(60):
            item = await self._request(
                "GET", "/webdl/mylist", params={"id": str(web_id), "bypass_cache": "true"}
            )
            if isinstance(item, list):
                item = item[0] if item else None
            if not item:
                raise DebridError(f"{self.name}: the download disappeared from the list")
            state = item.get("download_state") or ""
            if state in _ERROR_STATES:
                raise DebridError(f"{self.name}: hoster error ({state})")
            if item.get("download_present"):
                files = item.get("files") or []
                if not files:
                    raise DebridError(f"{self.name}: the download contains no files")
                file = files[0]
                url = await self._request(
                    "GET",
                    "/webdl/requestdl",
                    params={
                        "token": self.api_key,
                        "web_id": str(web_id),
                        "file_id": str(file["id"]),
                    },
                )
                return UnrestrictedLink(
                    url=url,
                    filename=file.get("short_name") or item.get("name") or "file",
                    host=host,
                    size=file.get("size") or None,
                )
            await asyncio.sleep(2)
        raise DebridError(f"{self.name}: timed out generating the link")

    async def add_magnet(self, magnet: str) -> str:
        form = aiohttp.FormData()
        form.add_field("magnet", magnet)
        data = await self._request("POST", "/torrents/createtorrent", data=form)
        return str(data.get("torrent_id") or data.get("id"))

    async def check_cached(self, hashes: list[str]) -> set[str]:
        hashes = [h.lower() for h in hashes if h]
        if not hashes:
            return set()
        found: set[str] = set()
        for start in range(0, len(hashes), 50):  # keep the query string short
            data = await self._request(
                "GET",
                "/torrents/checkcached",
                # "object" + list_files also returns each cached torrent's files (for the extensions)
                params={"hash": ",".join(hashes[start : start + 50]), "format": "object", "list_files": "true"},
            )
            items = data.values() if isinstance(data, dict) else data or []
            for entry in items:
                if isinstance(entry, dict) and entry.get("hash"):
                    h = str(entry["hash"]).lower()
                    found.add(h)
                    exts: dict[str, int] = {}
                    for f in entry.get("files") or []:
                        name = str(f.get("short_name") or f.get("name") or "")
                        ext = name.rsplit(".", 1)[-1].lower() if "." in name else ""
                        if 1 <= len(ext) <= 5 and ext.isalnum():
                            exts[ext] = exts.get(ext, 0) + int(f.get("size") or 0)
                    if exts:
                        self.cached_exts[h] = exts
                elif isinstance(entry, str):
                    found.add(entry.lower())
        return found

    async def add_torrent_file(self, raw: bytes, filename: str) -> str:
        form = aiohttp.FormData()
        form.add_field("file", raw, filename=filename, content_type="application/x-bittorrent")
        data = await self._request("POST", "/torrents/createtorrent", data=form)
        return str(data.get("torrent_id") or data.get("id"))

    async def _get_torrent(self, torrent_id: str) -> dict:
        item = await self._request(
            "GET", "/torrents/mylist", params={"id": torrent_id, "bypass_cache": "true"}
        )
        if isinstance(item, list):
            item = item[0] if item else None
        if not item:
            raise DebridError(f"{self.name}: torrent not found")
        return item

    async def torrent_info(self, torrent_id: str) -> TorrentInfo:
        return self._to_info(await self._get_torrent(torrent_id))

    async def torrent_files(self, torrent_id: str) -> list[TorrentFile]:
        return _files_from_torbox(await self._get_torrent(torrent_id))

    async def torrent_links(self, torrent_id: str) -> list[UnrestrictedLink]:
        files = await self.torrent_files(torrent_id)
        links = []
        for file in files:
            links.append(await self.torrent_file_link(torrent_id, file))
        return links

    async def torrent_file_link(self, torrent_id: str, file: TorrentFile) -> UnrestrictedLink:
        url = await self._request(
            "GET",
            "/torrents/requestdl",
            params={
                "token": self.api_key,
                "torrent_id": str(torrent_id),
                "file_id": str(file.id),
            },
        )
        return UnrestrictedLink(
            url=url,
            filename=file.name,
            host="torbox",
            size=file.size,
        )

    async def list_torrents(self) -> list[TorrentInfo]:
        data = await self._request("GET", "/torrents/mylist", params={"bypass_cache": "true"})
        items = data if isinstance(data, list) else [data] if data else []
        return [self._to_info(item) for item in items[:100]]

    async def list_all_torrents(self) -> list[TorrentInfo]:
        """The whole account, paged (list_torrents is capped at 100 for the quick views)."""
        out: list[TorrentInfo] = []
        for offset in range(0, 5000, 500):
            data = await self._request(
                "GET", "/torrents/mylist",
                params={"bypass_cache": "true", "limit": "500", "offset": str(offset)},
            )
            items = data if isinstance(data, list) else [data] if data else []
            out.extend(self._to_info(item) for item in items)
            if len(items) < 500:
                break
        return out

    async def restart_torrent(self, torrent_id: str) -> None:
        """Non-destructive nudge: resume, then re-announce to trackers. Raises if TorBox refuses
        both (the caller then re-adds the magnet)."""
        last: DebridError | None = None
        for operation in ("resume", "reannounce"):
            try:
                await self._request(
                    "POST", "/torrents/controltorrent",
                    json={"torrent_id": torrent_id, "operation": operation},
                )
                return
            except DebridError as exc:
                last = exc
        raise last or DebridError(f"{self.name}: could not restart the torrent")

    async def delete_torrent(self, torrent_id: str) -> None:
        await self._request(
            "POST",
            "/torrents/controltorrent",
            json={"torrent_id": torrent_id, "operation": "delete"},
        )

    def _to_info(self, item: dict) -> TorrentInfo:
        state = item.get("download_state") or ""
        if item.get("download_present"):
            status = "ready"
        elif state in _ERROR_STATES:
            status = "error"
        elif state in _QUEUED_STATES:
            status = "queued"
        else:
            status = "downloading"
        return TorrentInfo(
            id=str(item.get("id")),
            name=item.get("name") or "torrent",
            status=status,
            progress=float(item.get("progress") or 0) * 100,
            detail=state,
            files=_files_from_torbox(item),
            speed=int(item.get("download_speed") or 0) or None,
            eta=(int(item.get("eta") or 0) or None) if item.get("download_speed") else None,
            hash=(item.get("hash") or "").lower() or None,
            size=item.get("size") or None,
            created=item.get("created_at"),
            magnet=item.get("magnet") or None,
        )


def _files_from_torbox(item: dict) -> list[TorrentFile]:
    files: list[TorrentFile] = []
    for entry in item.get("files") or []:
        path = entry.get("name") or entry.get("short_name") or "file"
        # TorBox file ids start at 0, so `or` would wrongly fall back to the path.
        file_id = entry.get("id")
        files.append(
            TorrentFile(
                id=str(file_id if file_id is not None else path),
                name=entry.get("short_name") or path.rsplit("/", 1)[-1],
                path=path,
                size=entry.get("size") or None,
                selected=True,
            )
        )
    return files
