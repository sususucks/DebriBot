"""Client for DripFiles' public free API (https://dripfiles.com/api/v1/free).

Upload (no API key):
  1. POST /uploads              → upload_id + upload_token
  2. POST /uploads/{id}/files   → multipart chunks (files[]) + Content-Range
  3. POST /uploads/{id}/complete
  4. GET  /uploads/{id}         → poll until status=ready → download url

Download (`fetch_share`): the status API requires the upload_token, which only
the uploader has, so for someone else's share the public share page is read and
its `handler/file` links are extracted; anyone can download those.

Free limits (approx.): 2 GB per file, 50 files, expires in 2 days.
"""

from __future__ import annotations

import asyncio
import html as html_mod
import logging
import os
import re
import uuid
from dataclasses import dataclass
from typing import Callable
from urllib.parse import quote, unquote, urlparse

import aiohttp

log = logging.getLogger("bot.dripfiles")

API_BASE = "https://dripfiles.com/api/v1/free"
DEFAULT_CHUNK = 1024 * 1024  # 1 MiB (recommended_chunk_bytes)
MAX_SIZE = 2 * 1024**3
READY_POLL_ATTEMPTS = 40
READY_POLL_DELAY = 0.75


class DripFilesError(Exception):
    """Error creating, uploading or finalizing a DripFiles share."""


def _api_message(data: dict | None, fallback: str) -> str:
    if not isinstance(data, dict):
        return fallback
    return str(data.get("message") or data.get("error") or fallback)


async def _read_json(resp: aiohttp.ClientResponse) -> dict:
    try:
        data = await resp.json(content_type=None)
    except Exception as exc:
        text = await resp.text()
        raise DripFilesError(f"HTTP {resp.status}: non-JSON response ({text[:200]})") from exc
    if not isinstance(data, dict):
        raise DripFilesError(f"HTTP {resp.status}: unexpected JSON")
    return data


async def create_upload(
    session: aiohttp.ClientSession,
    *,
    message: str | None = None,
) -> dict:
    """Creates a free share. `message` = share description (Droppy field)."""
    body: dict = {}
    if message and message.strip():
        body["message"] = message.strip()
    async with session.post(f"{API_BASE}/uploads", json=body) as resp:
        data = await _read_json(resp)
        if resp.status >= 400 or not data.get("ok"):
            raise DripFilesError(_api_message(data, f"could not create the share (HTTP {resp.status})"))
        if not data.get("upload_id") or not data.get("upload_token"):
            raise DripFilesError("the API did not return upload_id/upload_token")
        return data


async def _upload_chunk(
    session: aiohttp.ClientSession,
    *,
    upload_id: str,
    upload_token: str,
    file_uid: str,
    filename: str,
    chunk: bytes,
    start: int,
    total: int,
) -> dict:
    end = start + len(chunk) - 1
    form = aiohttp.FormData()
    form.add_field("upload_id", upload_id)
    form.add_field("file_uid", file_uid)
    form.add_field("original_path", filename)
    # the front end and the free API expect the blueimp `files[]` field
    form.add_field(
        "files[]",
        chunk,
        filename=filename,
        content_type="application/octet-stream",
    )
    headers = {
        "X-Upload-Token": upload_token,
        "X-File-Uid": file_uid,
        "X-File-Name": quote(filename),
        "Content-Range": f"bytes {start}-{end}/{total}",
    }
    url = f"{API_BASE}/uploads/{upload_id}/files"
    async with session.post(url, data=form, headers=headers) as resp:
        data = await _read_json(resp)
        if resp.status >= 400 or not data.get("ok"):
            raise DripFilesError(
                _api_message(data, f"error uploading chunk {start}-{end} (HTTP {resp.status})")
            )
        return data


async def complete_upload(
    session: aiohttp.ClientSession,
    upload_id: str,
    upload_token: str,
    *,
    message: str | None = None,
) -> dict:
    headers = {"X-Upload-Token": upload_token}
    body: dict = {}
    # in case the backend only stores message on complete (as well as on create)
    if message and message.strip():
        body["message"] = message.strip()
    async with session.post(
        f"{API_BASE}/uploads/{upload_id}/complete", json=body, headers=headers
    ) as resp:
        data = await _read_json(resp)
        if resp.status >= 400 or not data.get("ok"):
            raise DripFilesError(_api_message(data, f"error completing the upload (HTTP {resp.status})"))
        return data


async def get_status(
    session: aiohttp.ClientSession, upload_id: str, upload_token: str | None = None
) -> dict:
    headers = {}
    if upload_token:
        headers["X-Upload-Token"] = upload_token
    async with session.get(
        f"{API_BASE}/uploads/{upload_id}", headers=headers or None
    ) as resp:
        data = await _read_json(resp)
        if resp.status >= 400 or not data.get("ok"):
            raise DripFilesError(_api_message(data, f"error checking status (HTTP {resp.status})"))
        return data


async def wait_ready(
    session: aiohttp.ClientSession,
    upload_id: str,
    upload_token: str,
    *,
    attempts: int = READY_POLL_ATTEMPTS,
    delay: float = READY_POLL_DELAY,
) -> dict:
    last: dict | None = None
    for _ in range(attempts):
        last = await get_status(session, upload_id, upload_token)
        status = (last.get("status") or "").lower()
        if status == "ready":
            return last
        if status in ("error", "failed", "expired"):
            raise DripFilesError(
                _api_message(last, f"the share ended in status {status}")
            )
        await asyncio.sleep(delay)
    raise DripFilesError(
        _api_message(last, "timeout waiting for DripFiles to finish the share")
    )


async def upload_path(
    session: aiohttp.ClientSession,
    path: str,
    filename: str | None = None,
    *,
    message: str | None = None,
    on_progress: Callable[[int, int], None] | None = None,
    chunk_size: int | None = None,
) -> dict:
    """Uploads a local file and returns the ready status dict (includes `url`).

    `message`: share description/message (same field as Droppy on the web).
    Sent on create and on complete for backend compatibility.
    """
    if not os.path.isfile(path):
        raise DripFilesError(f"file does not exist: {path}")
    total = os.path.getsize(path)
    if total <= 0:
        raise DripFilesError("the file is empty")
    if total > MAX_SIZE:
        raise DripFilesError(f"exceeds the DripFiles free limit ({MAX_SIZE} bytes)")

    name = filename or os.path.basename(path) or f"file_{uuid.uuid4().hex[:8]}"
    msg = message.strip() if message and message.strip() else None
    meta = await create_upload(session, message=msg)
    upload_id = meta["upload_id"]
    token = meta["upload_token"]
    chunk = int(chunk_size or meta.get("chunk_size") or DEFAULT_CHUNK)
    if chunk < 64 * 1024:
        chunk = DEFAULT_CHUNK
    file_uid = str(uuid.uuid4())

    log.info(
        "DripFiles: subiendo %s (%s bytes) como %s / %s%s",
        name,
        total,
        upload_id,
        file_uid,
        f" msg={msg!r}" if msg else "",
    )

    sent = 0
    with open(path, "rb") as fh:
        while sent < total:
            data = fh.read(chunk)
            if not data:
                break
            await _upload_chunk(
                session,
                upload_id=upload_id,
                upload_token=token,
                file_uid=file_uid,
                filename=name,
                chunk=data,
                start=sent,
                total=total,
            )
            sent += len(data)
            if on_progress:
                try:
                    on_progress(sent, total)
                except Exception:
                    log.debug("dripfiles progress callback failed", exc_info=True)

    await complete_upload(session, upload_id, token, message=msg)
    status = await wait_ready(session, upload_id, token)
    url = status.get("url") or f"https://dripfiles.com/{upload_id}"
    status["url"] = url
    log.info("DripFiles listo: %s", url)
    return status


# ------------------------------------------------------------------ download

SHARE_HOSTS = ("dripfiles.com",)
# site paths that are not shares (avoids treating them as download links)
_RESERVED_PATHS = frozenset({
    "api", "handler", "page", "assets", "login", "logout", "register",
    "signup", "account", "admin", "premium", "terms", "privacy", "faq",
    "hola", "index.php", "robots.txt", "favicon.ico",
})
_SHARE_ID_RE = re.compile(r"^[A-Za-z0-9_-]{4,64}$")
# the site serves the file (or a zip of everything) when the User-Agent doesn't look like
# a browser; with a browser UA it returns the HTML with per-file links
_BROWSER_UA = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/125.0.0.0 Safari/537.36"
)
_FILE_LINK_RE = re.compile(
    r"handler/file\?file_id=(?P<id>\d+)&(?:amp;)?file_secret=(?P<secret>[0-9a-zA-Z]+)",
    re.I,
)
_NAME_RE = re.compile(r'<span class="name">(.*?)</span>', re.I | re.S)
# HTML window after a link in which to look for its name (the card block)
_NAME_WINDOW = 4000


@dataclass(frozen=True)
class ShareFile:
    """A downloadable file within a public share."""

    name: str
    url: str


@dataclass(frozen=True)
class Share:
    """A public DripFiles share with its files."""

    upload_id: str
    url: str
    files: list[ShareFile]


def is_share_url(url: str) -> bool:
    """True if the URL is a DripFiles share (dripfiles.com/XXXXXXXX)."""
    try:
        parsed = urlparse(url.strip())
    except ValueError:
        return False
    if parsed.scheme not in ("http", "https"):
        return False
    host = (parsed.hostname or "").lower().removeprefix("www.")
    if not any(host == h or host.endswith("." + h) for h in SHARE_HOSTS):
        return False
    parts = [p for p in (parsed.path or "").split("/") if p]
    if not parts or len(parts) > 2:
        return False
    if parts[0].lower() in _RESERVED_PATHS:
        return False
    return all(_SHARE_ID_RE.match(p) for p in parts)


def share_id(url: str) -> str:
    parts = [p for p in (urlparse(url).path or "").split("/") if p]
    return parts[0] if parts else url


def _origin(url: str) -> str:
    parsed = urlparse(url)
    return f"{parsed.scheme}://{parsed.netloc}"


def parse_share_html(html: str, base_url: str) -> list[ShareFile]:
    """Extracts the files (link + name) from a share's public page."""
    origin = _origin(base_url)
    # each card repeats its link (preview, button…): keep the
    # first occurrence of each file_id and preserve the page order
    first: dict[str, tuple[str, int]] = {}
    for match in _FILE_LINK_RE.finditer(html):
        first.setdefault(match.group("id"), (match.group("secret"), match.start()))

    entries = sorted(first.items(), key=lambda item: item[1][1])
    files: list[ShareFile] = []
    for index, (file_id, (secret, start)) in enumerate(entries):
        # the name lives inside the card block, between this link and the next
        end = entries[index + 1][1][1] if index + 1 < len(entries) else len(html)
        block = html[start : min(end, start + _NAME_WINDOW)]
        name_match = _NAME_RE.search(block)
        name = (
            html_mod.unescape(name_match.group(1)).strip() if name_match else ""
        ) or f"archivo_{file_id}"
        files.append(
            ShareFile(
                name=name,
                url=(
                    f"{origin}/handler/file?file_id={file_id}"
                    f"&file_secret={secret}&download=true"
                ),
            )
        )
    return files


async def fetch_share(
    session: aiohttp.ClientSession, url: str, *, timeout: float = 45
) -> Share:
    """Reads a public share and returns its files with direct links."""
    url = url.strip()
    headers = {"User-Agent": _BROWSER_UA, "Accept": "text/html,*/*"}
    client_timeout = aiohttp.ClientTimeout(total=timeout, connect=15, sock_read=30)
    try:
        async with session.get(
            url, headers=headers, allow_redirects=True, timeout=client_timeout
        ) as resp:
            if resp.status == 404:
                raise DripFilesError("the share does not exist or has expired")
            if resp.status >= 400:
                raise DripFilesError(f"the share page responded with HTTP {resp.status}")
            ctype = (resp.headers.get("Content-Type") or "").split(";")[0].strip().lower()
            if "html" not in ctype:
                # the server served the file/zip directly: nothing to parse
                name = _filename_from_disposition(
                    resp.headers.get("Content-Disposition")
                ) or f"{share_id(url)}.zip"
                return Share(
                    upload_id=share_id(url),
                    url=url,
                    files=[ShareFile(name=name, url=str(resp.url))],
                )
            body = await resp.text(errors="replace")
            final_url = str(resp.url)
    except aiohttp.ClientError as exc:
        raise DripFilesError(f"could not open the share: {exc}") from exc
    except asyncio.TimeoutError as exc:
        raise DripFilesError("timeout opening the share") from exc

    files = parse_share_html(body, final_url)
    if not files:
        raise DripFilesError(
            "no files found in that share (expired, empty or password-protected?)"
        )
    log.info("DripFiles: %s file(s) in %s", len(files), url)
    return Share(upload_id=share_id(url), url=url, files=files)


_CD_FILENAME_RE = re.compile(
    r"filename\*\s*=\s*(?:UTF-8''|utf-8'')([^;\s]+)|filename\s*=\s*\"([^\"]+)\"",
    re.I,
)


def _filename_from_disposition(header: str | None) -> str | None:
    match = _CD_FILENAME_RE.search(header or "")
    if not match:
        return None
    raw = next(group for group in match.groups() if group)
    return unquote(raw).strip() or None
