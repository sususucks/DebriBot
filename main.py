import asyncio
import logging
import mimetypes
import os
import re
import time
import uuid
from dataclasses import dataclass, field
from urllib.parse import unquote, urlparse

import aiohttp
from pyrogram import Client, enums, filters, idle
from pyrogram.errors import MessageNotModified
from pyrogram.types import (
    BotCommand,
    BotCommandScopeAllGroupChats,
    BotCommandScopeChat,
    BotCommandScopeChatMember,
    CallbackQuery,
    InlineKeyboardButton,
    WebAppInfo,
    InlineKeyboardMarkup,
    Message,
    ReplyParameters,
)

from config import load_config
from controlc import get_paste_links
from debrid import (
    AdStreamProbe,
    AllDebrid,
    DebridError,
    DebridProvider,
    NeedsStreamChoice,
    TorrentFile,
    UnrestrictedLink,
    build_providers,
)
from linkproxy import LinkProxy, RelayTarget, detect_public_ip
from filecrypt import (
    CaptchaRequired,
    FilecryptError,
    PasswordRequired,
    get_folder_links,
    is_filecrypt,
)
import dripfiles as dripfiles_mod
import dlqueue
import health as health_mod
import settings as settings_mod
import tmdb as tmdb_mod
import fileselect
import library as library_mod
import release as release_mod
import store
import users
import scoped
import accessctl
import adminbot
import groups as groups_mod
import webapp as webapp_mod
import torrentsearch as search_mod
import ytdlp as ytdlp_mod

LOG_LEVEL = os.getenv("LOG_LEVEL", "INFO").upper()

logging.basicConfig(
    level=LOG_LEVEL,
    format="%(asctime)s %(levelname)-7s %(name)s: %(message)s",
    datefmt="%H:%M:%S",
)
if LOG_LEVEL != "DEBUG":
    # pyrogram logs every reconnection and session start; only its warnings matter
    logging.getLogger("pyrogram").setLevel(logging.WARNING)
log = logging.getLogger("bot")

cfg = load_config()

app = Client(
    "debrid_bot",
    api_id=cfg.api_id,
    api_hash=cfg.api_hash,
    bot_token=cfg.bot_token,
)

http: aiohttp.ClientSession
debrid_http: aiohttp.ClientSession  # with DEBRID_PROXY it goes through the proxy; otherwise it is `http`
link_proxy: LinkProxy | None = None
webapp_server: webapp_mod.WebApp | None = None
webapp_tunnel_proc = None
webapp_direct_link: str | None = None  # "bot/app" Direct Link Mini App, used for the group button
webapp_base_url: str | None = None  # public https URL of the Mini App (None = disabled)
providers: dict[str, DebridProvider] = {}
user_service: dict[int, str] = {}
pending: dict[str, tuple[UnrestrictedLink, str]] = {}
# token -> MediaProbe (yt-dlp quality menu, utube-bot style)
pending_ytdlp: dict[str, ytdlp_mod.MediaProbe] = {}
# token -> AdStreamProbe (AllDebrid streaming quality menu)
pending_ad_streams: dict[str, AdStreamProbe] = {}
# token -> TorrentPicker (file selection for a torrent)
pending_pickers: dict[str, "TorrentPicker"] = {}
# token -> SearchSession (resultados de /search)
pending_searches: dict[str, "SearchSession"] = {}
pending_queues: dict[str, "QueueView"] = {}
pending_libraries: dict[str, "LibrarySession"] = {}
pending_media: dict[str, "MediaSession"] = {}
tmdb_client: "tmdb_mod.Tmdb | None" = None  # optional: only set when TMDB_API_KEY is configured
media_objs: dict[tuple[str, int], "tmdb_mod.Media"] = {}  # (kind, tmdb id) of titles recognised in searches
queue_tasks: dict[tuple[int, int], "asyncio.Task"] = {}  # (chat id, user id) -> live-refresh task of their /queue message
xfer_jobs: dict[str, tuple[asyncio.Task, int]] = {}  # cancel token -> (running transfer, user id)
xfer_chat: dict[str, int] = {}  # cancel token -> chat it runs in (a revoked group stops its transfers)
# user id -> (group chat id, message id) of their latest request in a group. A Mini App action has no
# chat of its own, so its result is posted back to the group the person is working from.
last_group: dict[int, tuple[int, int]] = {}
progress_markup: dict[tuple[int, int], InlineKeyboardMarkup] = {}  # progress message -> its Cancel button
pending_owner: dict[str, int] = {}  # link token -> user whose torrent produced it (when known)
cancelled_torrents: set[tuple[str, str]] = set()  # (service, id) the user cancelled: monitors stop quietly

# Sites where yt-dlp goes first (if YTDLP=true), before debrid
_YTDLP_FIRST_HOST_SUFFIXES = (
    "instagram.com",
    "instagr.am",
    "cdninstagram.com",
)

# asyncio only keeps weak references to tasks: without this the GC can
# kill a running monitor_torrent/transfer and the message freezes
background_tasks: set[asyncio.Task] = set()

MAX_TG_SIZE = 2 * 1024**3  # upload limit for bots (2 GB)
MAX_TORRENT_FILES = 25
MAX_PICKER_FILES = 200
PICKER_PAGE_SIZE = 8
STATUS_EMOJI = {
    "queued": "🕓",
    "downloading": "⬇️",
    "ready": "✅",
    "error": "❌",
    "select": "📂",
}
_VIDEO_EXTS = {
    ".mkv", ".mp4", ".avi", ".webm", ".mov", ".wmv", ".m4v",
    ".ts", ".m2ts", ".mpg", ".mpeg", ".flv", ".vob", ".iso", ".m2v",
}
_JUNK_EXTS = {
    ".nfo", ".txt", ".jpg", ".jpeg", ".png", ".gif", ".sfv",
    ".url", ".html", ".md5", ".crc", ".srr",
}
_SKIP_VIDEO_RE = re.compile(
    r"(?:^|[\\/._\s-])(?:sample|proof|trailer)(?:[\\/._\s-]|$)",
    re.I,
)
DIRECT_PROVIDER = "Direct"
DRIPFILES_PROVIDER = "DripFiles"
YTDLP_PROVIDER = ytdlp_mod.PROVIDER_NAME
# services downloaded with the normal session, not through the debrid proxy
LOCAL_PROVIDERS = (DIRECT_PROVIDER, DRIPFILES_PROVIDER)
DIRECT_USER_AGENT = (
    "Mozilla/5.0 (compatible; DebridBot/1.0; +https://github.com/Oihalitz/DebridBot)"
)
# /wget identifies itself as real wget (no "Mozilla"), not as a browser
WGET_USER_AGENT = "Wget/1.21.4 (DebridBot/1.0; +https://github.com/Oihalitz/DebridBot)"
# Content-Types that are almost always pages, not file downloads
_PAGE_CONTENT_TYPES = frozenset({
    "text/html",
    "application/xhtml+xml",
    "application/xhtml",
    "text/xhtml",
})
# "Web page" extensions if there is no file Content-Disposition
_PAGE_EXTENSIONS = frozenset({
    ".html", ".htm", ".php", ".asp", ".aspx", ".jsp", ".cgi", ".shtml",
})
_PERCENT_ESCAPE_RE = re.compile(r"%[0-9A-Fa-f]{2}")
# Content-Types unknown to mimetypes that do appear on hosters
_CTYPE_EXTENSIONS = {
    "application/x-zip": ".zip",
    "application/x-zip-compressed": ".zip",
    "application/x-rar": ".rar",
    "application/x-rar-compressed": ".rar",
    "application/x-matroska": ".mkv",
    "application/macbinary": "",  # generic: says nothing about the real content
    "binary/octet-stream": ".bin",
}
_CD_FILENAME_RE = re.compile(
    r"""filename\*\s*=\s*(?:UTF-8''|utf-8'')([^;\s]+)|filename\s*=\s*"([^"]+)"|filename\s*=\s*([^;\s]+)""",
    re.I,
)
# github.com/owner/repo/blob/ref/path → raw.githubusercontent.com/owner/repo/ref/path
_GITHUB_BLOB_RE = re.compile(
    r"^https?://(?:www\.)?github\.com/([^/]+)/([^/]+)/blob/([^/]+)/(.+)$",
    re.I,
)

# Hoster mirrors the debrid doesn't recognize but that point to the same site
MIRRORS = {
    "turbobit.net": [
        "turbobyt.net", "turbobif.com", "turbobit.com", "turb.to", "turb.pw",
        "turb.cc", "turbo.to", "turbo.pw", "turbo.cc", "trbbt.net",
    ],
}


class FileTooLarge(Exception):
    def __init__(self, size: int):
        self.size = size


class DirectDownloadError(Exception):
    """The URL is not a downloadable file (HTML, network error, etc.)."""


def _auth(_, __, update) -> bool:
    """Is this person allowed to use the bot HERE? Group access and private access are separate:
    in a group the member must be approved (and the group authorized, see group_scope); in a private
    chat only admins and people an admin explicitly granted private access get in."""
    user = update.from_user
    if not user:  # channel posts, anonymous admins: no identity, no access
        return False
    chat = getattr(update, "chat", None)
    if groups_mod.is_group_chat(chat):
        # In a group only people who are already authorized count. authorize() would also do the
        # "first writer becomes admin" bootstrap, which must never be reachable from a random group.
        ok = (not getattr(user, "is_bot", False) and users.group_authorized(chat.id)
              and users.authorize_member(user.id, user.username, user.first_name))
        if ok and getattr(update, "id", None):
            last_group[user.id] = (chat.id, update.id)  # where Mini App results for them are posted
        return ok
    if not groups_mod.is_private_chat(chat):
        return False
    return users.authorize_private(user.id, user.username, user.first_name)


auth = filters.create(_auth)

# ---- groups: where the bot answers, and what in a group is addressed to it
groups_mod.install_owner_tracking()  # every bot reply in a group is attributed to a member
group_search_gate = groups_mod.Throttle(limit=6, window=60, min_gap=3)   # unsolicited searches, per member
group_chat_gate = groups_mod.Throttle(limit=20, window=60)               # ... and per group
group_recent = groups_mod.RecentQueries(ttl=60)
group_hint_gate = groups_mod.Throttle(limit=1, window=600)               # "no access" hint, per member


def _bot_username() -> str:
    me = getattr(app, "me", None)
    return (getattr(me, "username", None) or "").strip()


async def _in_scope_group(_, __, message) -> bool:
    chat = getattr(message, "chat", None)
    # only groups the administrator authorized (/approvegroup): re-checked on every update
    return groups_mod.is_group_chat(chat) and groups_mod.group_allowed(
        chat.id, cfg.group_support, users.group_authorized
    )


group_scope = filters.create(_in_scope_group)
chat_ok = filters.private | group_scope  # chats where commands are served


async def _group_candidate(_, __, message) -> bool:
    """Cheap pre-filter (no database): is this group message meant for the bot? Stores the verdict
    as `message.group_intent` for the handlers."""
    user = getattr(message, "from_user", None)
    if not groups_mod.is_human(user) or getattr(message, "via_bot", None):
        return False
    if getattr(message, "forward_origin", None):
        return False  # forwarded text is somebody else's words
    parent = getattr(message, "reply_to_message", None)
    reply_to_bot = bool(parent and getattr(getattr(parent, "from_user", None), "is_bot", False)
                        and getattr(parent.from_user, "id", None) == getattr(getattr(app, "me", None), "id", -1))
    intent = groups_mod.classify_group_text(
        message.text or message.caption,
        bot_username=_bot_username(),
        reply_to_bot=reply_to_bot,
        natural=cfg.group_natural_search and bool(cfg.search_sources),
    )
    message.group_intent = intent
    return intent.kind != "ignore"


async def _group_addressed(_, __, message) -> bool:
    return bool(getattr(getattr(message, "group_intent", None), "addressed", False))


async def _group_torrent_doc(_, __, message) -> bool:
    document = getattr(message, "document", None)
    name = (getattr(document, "file_name", None) or "").lower()
    user = getattr(message, "from_user", None)
    return name.endswith(".torrent") and groups_mod.is_human(user)


group_candidate = filters.create(_group_candidate)
group_addressed = filters.create(_group_addressed)
group_torrent_doc = filters.create(_group_torrent_doc)
ADMIN_CMDS = [*adminbot.ADMIN_COMMANDS, *accessctl.ACCESS_COMMANDS]
ALL_CMDS = [*groups_mod.GROUP_COMMANDS, *ADMIN_CMDS]

# Access requests, admin commands and /usage. Registered here, before the other handlers: Pyrogram
# runs the first matching one, and the catch-all text handler would swallow the admin commands.
adminbot.setup(app, auth, lambda: providers, lambda provider, torrent_id: cancel_torrent(provider, torrent_id),
               group_scope=group_scope)


async def _stop_jobs(user_id: int | None = None, chat_id: int | None = None) -> None:
    """Access was revoked: stop that person's (or that group's) running transfers right away."""
    for token, (task, owner) in list(xfer_jobs.items()):
        if (user_id is not None and owner == user_id) or (chat_id is not None and xfer_chat.get(token) == chat_id):
            if not task.done():
                task.cancel()


# /adduser /removeuser /addprivate /removeprivate /approvegroup /removegroup, group authorization
# and the "bot was added to a group" handling.
accessctl.setup(app, auth, group_scope, enabled=cfg.group_support, leave_after=cfg.group_leave_after,
                bot_username=lambda: _bot_username(), on_revoke=_stop_jobs)


def human_size(size: float) -> str:
    for unit in ("B", "KB", "MB", "GB", "TB"):
        if size < 1024 or unit == "TB":
            return f"{size:.2f} {unit}" if unit != "B" else f"{int(size)} B"
        size /= 1024
    return f"{size:.2f} TB"


def progress_bar(pct: float) -> str:
    filled = min(20, int(pct / 5))
    return "█" * filled + "░" * (20 - filled)


def is_url(text: str) -> bool:
    try:
        parsed = urlparse(text)
        return all([parsed.scheme in ("http", "https"), parsed.netloc])
    except ValueError:
        return False


def spawn(coro) -> asyncio.Task:
    task = asyncio.create_task(coro)
    background_tasks.add(task)
    task.add_done_callback(background_tasks.discard)
    return task


def normalize_mirrors(url: str) -> str:
    parsed = urlparse(url)
    hostname = (parsed.hostname or "").lower()
    for canonical, mirrors in MIRRORS.items():
        for mirror in mirrors:
            if hostname == mirror or hostname.endswith("." + mirror):
                new_host = hostname[: len(hostname) - len(mirror)] + canonical
                netloc = new_host + (f":{parsed.port}" if parsed.port else "")
                return parsed._replace(netloc=netloc).geturl()
    return url


def safe_filename(name: str) -> str:
    name = os.path.basename(name.replace("\\", "/")).strip()
    name = re.sub(r"[\x00-\x1f]", "", name)
    return name or f"file_{uuid.uuid4().hex[:8]}"


def active_slug(user_id: int) -> str:
    slug = user_service.get(user_id)
    return slug if slug in providers else next(iter(providers))


def provider_for(user_id: int) -> DebridProvider:
    """The user's active service, scoped to their own torrents (see scoped.py)."""
    return scoped.ScopedProvider(providers[active_slug(user_id)], user_id)


def scoped_provider(slug: str, user_id: int):
    """Provider by slug for a callback, scoped to whoever pressed the button (None if unknown)."""
    raw = providers.get(slug)
    return scoped.ScopedProvider(raw, user_id) if raw else None


def remember(link: UnrestrictedLink, provider: DebridProvider | str) -> str:
    if len(pending) > 500:
        for key in list(pending)[:100]:
            pending.pop(key, None)
    token = uuid.uuid4().hex[:12]
    name = provider if isinstance(provider, str) else provider.name
    pending[token] = (link, name)
    owner = getattr(provider, "uid", None)  # set when the link came from a user's own (scoped) torrent
    if owner is not None:
        pending_owner[token] = owner
        if len(pending_owner) > 1000:
            for key in list(pending_owner)[:200]:
                pending_owner.pop(key, None)
    return token


def normalize_github_url(url: str) -> str:
    """Converts GitHub /blob/ links to raw.githubusercontent.com."""
    match = _GITHUB_BLOB_RE.match(url.strip())
    if not match:
        return url
    owner, repo, ref, path = match.groups()
    return f"https://raw.githubusercontent.com/{owner}/{repo}/{ref}/{path}"


def filename_from_content_disposition(header: str | None) -> str | None:
    if not header:
        return None
    match = _CD_FILENAME_RE.search(header)
    if not match:
        return None
    raw = next(g for g in match.groups() if g)
    name = unquote(raw.strip().strip('"'))
    # some servers (DripFiles among them) encode the name twice:
    # filename*=UTF-8''debuginfo%2520%25281%2529.zip → debuginfo (1).zip
    if _PERCENT_ESCAPE_RE.search(name):
        name = unquote(name)
    return safe_filename(name)


def extension_for(content_type: str | None) -> str:
    """Typical extension for a Content-Type, including the most common unusual types."""
    ctype = (content_type or "").split(";")[0].strip().lower()
    if not ctype:
        return ""
    return _CTYPE_EXTENSIONS.get(ctype) or mimetypes.guess_extension(ctype) or ""


def filename_from_url(url: str) -> str | None:
    path = unquote(urlparse(url).path or "")
    name = os.path.basename(path.rstrip("/"))
    if not name or "." not in name:
        return None
    return safe_filename(name)


def _looks_like_file_name(name: str | None) -> bool:
    if not name or "." not in name:
        return False
    ext = os.path.splitext(name)[1].lower()
    return bool(ext) and ext not in _PAGE_EXTENSIONS


def is_downloadable_file(
    content_type: str | None,
    content_disposition: str | None,
    final_url: str,
) -> bool:
    """True only if the response looks like a file, not an HTML page."""
    ctype = (content_type or "").split(";")[0].strip().lower()
    cd = content_disposition or ""
    cd_name = filename_from_content_disposition(cd)
    has_attachment = "attachment" in cd.lower()
    url_name = filename_from_url(final_url)

    # HTML / XHTML: never treated as a file download
    if ctype in _PAGE_CONTENT_TYPES:
        return False

    if has_attachment or cd_name:
        # attachment/.filename in CD = file, unless it has a web page extension
        if cd_name:
            ext = os.path.splitext(cd_name)[1].lower()
            if ext in _PAGE_EXTENSIONS:
                return False
        return True

    if not ctype or ctype == "application/octet-stream":
        # no clear type: require a name with a non-page extension
        return _looks_like_file_name(url_name)

    if ctype.startswith(("application/", "video/", "audio/", "image/", "font/", "model/")):
        return True

    # text/* (csv, plain, markdown…): only with a recognizable file name
    if ctype.startswith("text/"):
        return _looks_like_file_name(cd_name or url_name)

    return False


async def _probe_headers(
    session: aiohttp.ClientSession,
    url: str,
    *,
    user_agent: str = DIRECT_USER_AGENT,
    use_head: bool = True,
) -> tuple[str, dict[str, str], int]:
    """Returns (final_url, headers_lower, status). Prefers HEAD; if it fails, a short GET.

    `use_head=False` goes straight to GET: some servers answer HEAD with
    the web page and GET with the file (DripFiles does), so for
    wget mode only what GET says counts.
    """
    headers = {"User-Agent": user_agent, "Accept": "*/*"}
    timeout = aiohttp.ClientTimeout(total=30, connect=15, sock_read=20)

    try:
        if use_head:
            async with session.head(
                url, headers=headers, allow_redirects=True, timeout=timeout
            ) as resp:
                if resp.status < 400:
                    return (
                        str(resp.url),
                        {k.lower(): v for k, v in resp.headers.items()},
                        resp.status,
                    )
                # 405/501 = HEAD unsupported; other 4xx/5xx are retried with GET
    except (aiohttp.ClientError, asyncio.TimeoutError):
        pass

    # GET with Range: headers only (and 1 byte if served); the context manager closes the body
    get_headers = {**headers, "Range": "bytes=0-0"}
    async with session.get(
        url, headers=get_headers, allow_redirects=True, timeout=timeout
    ) as resp:
        return (
            str(resp.url),
            {k.lower(): v for k, v in resp.headers.items()},
            resp.status,
        )


async def probe_direct_file(session: aiohttp.ClientSession, url: str) -> UnrestrictedLink:
    """Checks that the URL delivers a real file and builds an UnrestrictedLink."""
    url = normalize_github_url(url.strip())
    try:
        final_url, hdrs, status = await _probe_headers(session, url)
    except (aiohttp.ClientError, asyncio.TimeoutError) as exc:
        raise DirectDownloadError(f"Could not connect: {exc}") from exc

    if status >= 400:
        raise DirectDownloadError(f"The server responded with HTTP {status}")

    content_type = hdrs.get("content-type")
    content_disposition = hdrs.get("content-disposition")
    if not is_downloadable_file(content_type, content_disposition, final_url):
        ctype = (content_type or "unknown").split(";")[0].strip()
        raise DirectDownloadError(
            f"This doesn't look like a downloadable file (Content-Type: {ctype}). "
            "I only accept direct file links, not web pages."
        )

    filename = (
        filename_from_content_disposition(content_disposition)
        or filename_from_url(final_url)
        or f"file_{uuid.uuid4().hex[:8]}"
    )
    size = None
    # Content-Length normal, o Content-Range: bytes 0-0/12345
    if "content-range" in hdrs:
        cr = hdrs["content-range"]
        if "/" in cr:
            total = cr.rsplit("/", 1)[-1]
            if total.isdigit():
                size = int(total)
    if size is None and "content-length" in hdrs:
        try:
            cl = int(hdrs["content-length"])
            # with Range: bytes=0-0 the Content-Length is usually 1
            if "content-range" not in hdrs:
                size = cl
        except ValueError:
            pass

    host = (urlparse(final_url).hostname or "direct").lower()
    return UnrestrictedLink(url=final_url, filename=filename, host=host, size=size)


def session_for(provider_name: str) -> aiohttp.ClientSession:
    """Own links (direct/DripFiles) use the normal session; the rest go through the debrid."""
    return http if provider_name in LOCAL_PROVIDERS else debrid_http


async def dripfiles_links(url: str) -> tuple[list[UnrestrictedLink], list[str], int]:
    """Converts a DripFiles share into downloadable links (one per file).

    Returns (links, errors, total files in the share). At most
    MAX_CONTAINER_LINKS files are processed, same as for pastes and folders.
    """
    share = await dripfiles_mod.fetch_share(http, url)
    links: list[UnrestrictedLink] = []
    errors: list[str] = []
    for item in share.files[:MAX_CONTAINER_LINKS]:
        try:
            # the DripFiles handler already sends real Content-Disposition and size
            links.append(await probe_direct_file(http, item.url))
        except DirectDownloadError as exc:
            log.info("DripFiles: %s could not be prepared (%s)", item.name, exc)
            errors.append(f"`{item.name}`: {exc}")
    return links, errors, len(share.files)


async def probe_raw_file(session: aiohttp.ClientSession, url: str) -> UnrestrictedLink:
    """Like probe_direct_file but without filters: whatever the server answers is accepted.

    This is `wget` mode: probed with wget's User-Agent (sites that check
    the UA respond differently than to a browser), it isn't checked whether it looks like a
    file (HTML included) and if there are no headers the URL's name is used.
    """
    url = normalize_github_url(url.strip())
    blind = UnrestrictedLink(
        url=url,
        filename=filename_from_url(url) or f"file_{uuid.uuid4().hex[:8]}",
        host=(urlparse(url).hostname or "direct").lower(),
        size=None,
    )
    try:
        final_url, hdrs, status = await _probe_headers(
            session, url, user_agent=WGET_USER_AGENT, use_head=False
        )
    except (aiohttp.ClientError, asyncio.TimeoutError) as exc:
        # without headers we carry on: the download GET decides and tells the truth
        log.info("wget: could not probe %s (%s); downloading blind", url, exc)
        return blind
    if status >= 400:
        # may be the probe's HEAD or Range, not the URL; let the download decide
        log.info("wget: probing %s returned HTTP %s; downloading blind", url, status)
        return blind

    content_type = (hdrs.get("content-type") or "").split(";")[0].strip().lower()
    filename = (
        filename_from_content_disposition(hdrs.get("content-disposition"))
        or filename_from_url(final_url)
        or f"file_{uuid.uuid4().hex[:8]}"
    )
    if "." not in filename:
        # without an extension Telegram doesn't know what it is; infer it from the Content-Type
        filename += extension_for(content_type)
    size = None
    if "content-range" in hdrs:
        total = hdrs["content-range"].rsplit("/", 1)[-1]
        if total.isdigit():
            size = int(total)
    elif "content-length" in hdrs and hdrs["content-length"].isdigit():
        size = int(hdrs["content-length"])
    host = (urlparse(final_url).hostname or "direct").lower()
    return UnrestrictedLink(url=final_url, filename=filename, host=host, size=size)


def prefers_ytdlp_first(url: str) -> bool:
    """Sitios multimedia reconocidos: yt-dlp antes que debrid."""
    host = (urlparse(url).hostname or "").lower().removeprefix("www.")
    if not host:
        return False
    for suffix in _YTDLP_FIRST_HOST_SUFFIXES:
        if host == suffix or host.endswith("." + suffix):
            return True
    return ytdlp_mod.supports_url(url)


async def resolve_link(
    user_id: int,
    url: str,
    *,
    allow_ytdlp: bool = True,
    auto_pick_stream: bool | None = None,
) -> tuple[UnrestrictedLink, str]:
    """Default order: debrid → direct file → yt-dlp.

    For sites recognized by a specific yt-dlp extractor, if
    YTDLP=true and allow_ytdlp, yt-dlp goes **before** debrid. The
    generic one stays as a fallback so hosters aren't delayed.

    For single messages allow_ytdlp=False is used, then the quality menu.
    For batches (paste/filecrypt) allow_ytdlp=True is kept with the default quality.
    auto_pick_stream: AllDebrid streaming picks the best quality without a menu
    (default same as allow_ytdlp).
    """
    url = normalize_mirrors(url)
    errors: list[str] = []
    if auto_pick_stream is None:
        auto_pick_stream = allow_ytdlp

    # DripFiles share: per-file links come from its public page
    if dripfiles_mod.is_share_url(url):
        try:
            links, drip_errors, total = await dripfiles_links(url)
        except dripfiles_mod.DripFilesError as drip_exc:
            raise DebridError(f"💧 DripFiles: {drip_exc}") from drip_exc
        if total > 1:
            raise DebridError(
                f"💧 DripFiles: this share has {total} files; "
                "send me the single link to choose which one you want."
            )
        if not links:
            raise DebridError(
                "💧 DripFiles: " + ("\n".join(drip_errors) or "share has no files")
            )
        return links[0], DRIPFILES_PROVIDER

    # YouTube, Vimeo, Instagram, etc.: yt-dlp primero
    if allow_ytdlp and cfg.ytdlp and prefers_ytdlp_first(url):
        try:
            link = await ytdlp_mod.extract(url, cfg.ytdlp_format)
            return link, YTDLP_PROVIDER
        except ytdlp_mod.YtDlpError as ytdlp_exc:
            log.info("yt-dlp (preferred) could not extract %s: %s", url, ytdlp_exc)
            errors.append(f"🎬 yt-dlp: {ytdlp_exc}")

    if providers:
        try:
            link, used = await unrestrict_url(
                user_id, url, auto_pick_stream=auto_pick_stream
            )
            return link, used.name
        except NeedsStreamChoice:
            raise
        except DebridError as debrid_exc:
            log.info("Debrid could not unlock %s; trying fallbacks", url)
            errors.append(str(debrid_exc))

    try:
        link = await probe_direct_file(http, url)
        return link, DIRECT_PROVIDER
    except DirectDownloadError as direct_exc:
        log.info("Direct download not valid for %s: %s", url, direct_exc)
        errors.append(f"⬇️ Direct: {direct_exc}")

    if allow_ytdlp and cfg.ytdlp and not prefers_ytdlp_first(url):
        try:
            link = await ytdlp_mod.extract(url, cfg.ytdlp_format)
            return link, YTDLP_PROVIDER
        except ytdlp_mod.YtDlpError as ytdlp_exc:
            log.info("yt-dlp could not extract %s: %s", url, ytdlp_exc)
            errors.append(f"🎬 yt-dlp: {ytdlp_exc}")
    elif allow_ytdlp and cfg.ytdlp and prefers_ytdlp_first(url):
        # already tried at the start; don't repeat
        pass

    raise DebridError("\n\n".join(errors) if errors else "Could not resolve the link")


def providers_for_url(user_id: int, url: str) -> list[DebridProvider]:
    """Order of services to try: host rule > active service > the rest (failover)."""
    hostname = (urlparse(url).hostname or "").lower()
    ordered: list[DebridProvider] = []
    for rule_host, slug in cfg.host_rules:
        if rule_host in hostname and slug in providers:
            ordered.append(providers[slug])
            break
    active = providers[active_slug(user_id)]  # raw: unlocking hoster links involves no torrents/ownership
    if active not in ordered:
        ordered.append(active)
    if not cfg.failover:
        return ordered[:1]
    return ordered + [p for p in providers.values() if p not in ordered]


async def unrestrict_url(
    user_id: int, url: str, *, auto_pick_stream: bool = False
) -> tuple[UnrestrictedLink, DebridProvider]:
    """Tries the services in order and returns the first that unlocks the link."""
    errors: list[str] = []
    for provider in providers_for_url(user_id, url):
        try:
            if isinstance(provider, AllDebrid):
                return (
                    await provider.unrestrict(url, auto_pick_stream=auto_pick_stream),
                    provider,
                )
            return await provider.unrestrict(url), provider
        except NeedsStreamChoice:
            # the caller must show a quality menu; no failover
            raise
        except DebridError as exc:
            log.info("Failover: %s did not unlock %s (%s)", provider.name, url, exc)
            errors.append(str(exc))
        except Exception:
            log.exception("Unexpected error unlocking %s with %s", url, provider.name)
            errors.append(f"{provider.name}: unexpected error")
    raise DebridError("\n".join(errors))


def public_url(link: UnrestrictedLink) -> str:
    # with LINK_PROXY the user gets a bot URL, not the debrid's,
    # so the debrid only sees downloads from the server's IP
    if link_proxy:
        if link.via == "ytdlp":

            async def resolve_ytdlp_target() -> RelayTarget:
                target = await ytdlp_mod.stream_target(
                    link.url, ytdlp_format(link)
                )
                return RelayTarget(target.url, target.headers)

            return link_proxy.register(
                link,
                resolver=resolve_ytdlp_target,
                session=http,
                # Avoids repeating the extraction for HEAD + GET and Range
                # concurrent requests; a later resume gets a new URL.
                resolve_ttl=60,
            )
        return link_proxy.register(link)
    return link.url


def describe(link: UnrestrictedLink, provider_name: str) -> str:
    lines = [f"📄 **File:** {link.filename}", f"🌐 **Host:** {link.host}"]
    if link.size:
        lines.append(f"📦 **Size:** {human_size(link.size)}")
    if link.format_selector and provider_name == YTDLP_PROVIDER:
        # show something readable if it's a specific height
        sel = link.format_selector
        if "height=" in sel:
            m = re.search(r"height=(\d+)", sel)
            if m:
                lines.append(f"📺 **Quality:** {m.group(1)}p")
        elif sel in ("ba/b", "bestaudio/best"):
            lines.append("📺 **Quality:** audio only")
        elif sel in ("bv*+ba/b", "best"):
            lines.append("📺 **Quality:** best")
    lines.append(f"⚙️ **Service:** {provider_name}")
    return "\n".join(lines)


def for_line(chat, user) -> str:
    """'\\n👤 For <mention>' in a group: the card says who it was made for. Empty in a private chat."""
    tag = tag_for(chat, getattr(user, "id", None), getattr(user, "first_name", None))
    return f"\n👤 For {tag}" if tag else ""


def action_keyboard(token: str) -> InlineKeyboardMarkup:
    # A bot cannot push a file to the user's disk: "📤 File" meant download on the server and
    # upload again. For service links the 🔗 Link is the direct route (the user's own browser
    # downloads straight from the service), so File only remains for yt-dlp media, which has no
    # direct URL for merged/HLS streams.
    entry = pending.get(token)
    is_ytdlp = bool(entry) and (entry[1] == YTDLP_PROVIDER or entry[0].via == "ytdlp")
    row = [InlineKeyboardButton("🔗 Link", callback_data=f"link:{token}")]
    if is_ytdlp:
        row.append(InlineKeyboardButton("📤 File", callback_data=f"file:{token}"))
    rows = [row]
    if cfg.dripfiles:
        rows.append(
            [
                InlineKeyboardButton(
                    "💧 DripFiles", callback_data=f"drip:{token}"
                )
            ]
        )
    return InlineKeyboardMarkup(rows)


def remember_ytdlp(media: ytdlp_mod.MediaProbe) -> str:
    if len(pending_ytdlp) > 200:
        for key in list(pending_ytdlp)[:50]:
            pending_ytdlp.pop(key, None)
    token = uuid.uuid4().hex[:12]
    pending_ytdlp[token] = media
    return token


def remember_ad_streams(probe: AdStreamProbe) -> str:
    if len(pending_ad_streams) > 200:
        for key in list(pending_ad_streams)[:50]:
            pending_ad_streams.pop(key, None)
    token = uuid.uuid4().hex[:12]
    pending_ad_streams[token] = probe
    return token


def quality_keyboard(token: str, options: list[ytdlp_mod.QualityOption]) -> InlineKeyboardMarkup:
    """yt-dlp quality buttons in rows of 2 (utube-bot style)."""
    rows: list[list[InlineKeyboardButton]] = []
    row: list[InlineKeyboardButton] = []
    for opt in options:
        # callback_data max 64 bytes: yq:{12}:{key} cabe holgado
        row.append(
            InlineKeyboardButton(opt.label, callback_data=f"yq:{token}:{opt.key}")
        )
        if len(row) == 2:
            rows.append(row)
            row = []
    if row:
        rows.append(row)
    return InlineKeyboardMarkup(rows)


def ad_stream_keyboard(token: str, probe: AdStreamProbe) -> InlineKeyboardMarkup:
    """Botones de calidad AllDebrid streaming (aq:token:stream_id)."""
    rows: list[list[InlineKeyboardButton]] = []
    row: list[InlineKeyboardButton] = []
    for opt in probe.streams:
        # stream ids like "137+140" → fit in 64 bytes with a 12-char token
        sid = opt.id.replace(":", "_")
        label = opt.label[:60] if len(opt.label) > 60 else opt.label
        row.append(
            InlineKeyboardButton(label, callback_data=f"aq:{token}:{sid}")
        )
        if len(row) == 2:
            rows.append(row)
            row = []
    if row:
        rows.append(row)
    return InlineKeyboardMarkup(rows)


def describe_ad_streams(probe: AdStreamProbe) -> str:
    host = probe.host or probe.host_domain or "stream"
    lines = [
        f"🎬 **{probe.filename}**",
        f"🌐 **{host}**",
        f"⚙️ **Service:** AllDebrid",
        "",
        "Choose the **quality** (AllDebrid stream):",
    ]
    return "\n".join(lines)


def ytdlp_format(link: UnrestrictedLink) -> str:
    return link.format_selector or cfg.ytdlp_format


def service_keyboard(user_id: int) -> InlineKeyboardMarkup:
    active = active_slug(user_id)
    rows = [
        [
            InlineKeyboardButton(
                ("✅ " if slug == active else "") + provider.name,
                callback_data=f"svc:{slug}",
            )
        ]
        for slug, provider in providers.items()
    ]
    rows.append(HOME_ROW)
    return InlineKeyboardMarkup(rows)


async def safe_edit(message: Message, text: str, **kwargs):
    if "reply_markup" not in kwargs:  # an edit without markup would drop the Cancel button
        markup = progress_markup.get((message.chat.id, message.id))
        if markup is not None:
            kwargs["reply_markup"] = markup
    try:
        await message.edit_text(text, **kwargs)
    except MessageNotModified:
        pass
    except Exception:
        log.exception("Could not edit the message")


# ---------------------------------------------------------------- comandos

def build_help_text(group: bool = False, admin: bool = False) -> str:
    sources =["hoster links", "direct file links", "magnets / .torrent", "DripFiles shares",
               "controlc pastes", "filecrypt folders"]
    if cfg.ytdlp:
        sources.insert(2, "videos (yt-dlp)")
    lines = [
        "📖 **Help**\n",
        "**Just send me**",
        "• " + ", ".join(sources) + ".",
        "• I unlock it, then you pick: direct link or upload here.",
        "• Multi-file torrents and shares let you choose which files.",
        "• Password-protected folders: send the password after the link.\n",
        "**Commands**",
    ]
    if cfg.search_sources:
        lines.append("/search `query` — find torrents and add with one tap")
    lines.extend(
        [
            "/torrents — progress, links, restart or delete",
            "/queue — active and queued downloads",
            "/library `[words]` — browse your debrid files",
            "/wget `URL [name]` — download a URL as is and upload it",
            "/service — switch debrid service",
            "/usage — your limits and usage",
            "/settings · /indexers · /menu" if admin else "/settings · /menu",  # indexer health: admins only
        ]
    )
    if group:
        lines.append("")
        if cfg.search_sources and cfg.group_natural_search:
            lines.append("**In this group** you can also just type a title (`dune part two`) or "
                         "mention me: `@%s title`." % (_bot_username() or "bot"))
        lines.append("Everything is yours alone: your searches, downloads, library and settings follow "
                     "**you**, and only you can press the buttons on your messages.")
    return "\n".join(lines)


def welcome_text(name: str | None = None) -> str:
    hello = f"👋 Hi {name}!" if name else "👋 Hi there!"
    return (
        f"{hello} Welcome to **Debrid Bot**.\n\n"
        "Send me a link, magnet or torrent file and I'll take care of the rest.\n"
        "Tap a button below to get started, or /help for details."
    )


def tag_for(chat, user_id: int | None, name: str | None = None) -> str:
    """'👤 <mention>' when `chat` is a group (so everybody sees whose request this is), else ''."""
    if user_id is None or not groups_mod.is_group_chat(chat):
        return ""
    return groups_mod.mention(user_id, name or users.display_name(user_id).lstrip("@"))


def menu_text(user_id: int | None = None, chat=None) -> str:
    text = "**DEBRIDBOT**\nWhat do you want to do?"
    if user_id is not None and providers:
        text += f"\n\n🔌 Service: **{providers[active_slug(user_id)].name}**"
        if users.is_admin(user_id):
            text += " · 🛡 admin"
    tag = tag_for(chat, user_id)
    return text + (f"\n👤 {tag}" if tag else "")


def menu_keyboard(user_id: int | None = None, group: bool = False) -> InlineKeyboardMarkup:
    is_admin = user_id is not None and users.is_admin(user_id)
    rows = [
        [
            InlineKeyboardButton("🔎 Search", callback_data="mn:search"),
            InlineKeyboardButton("📥 Downloads", callback_data="mn:downloads"),
        ],
        [
            InlineKeyboardButton("📚 My Library", callback_data="mn:library"),
            InlineKeyboardButton("📊 Queue", callback_data="mn:queue"),
        ],
        [
            InlineKeyboardButton("⚙️ Settings", callback_data="mn:settings"),
            *([InlineKeyboardButton("📡 Indexers", callback_data="mn:indexers")] if is_admin else []),  # admins only
        ],
    ]
    if len(providers) > 1:
        rows.append([InlineKeyboardButton("🔄 Switch service", callback_data="mn:service")])
    rows.append([InlineKeyboardButton("❓ Help", callback_data="mn:help")])
    if user_id is not None and users.is_admin(user_id) and not group:  # panels never in a shared chat
        rows.append([adminbot.ADMIN_BUTTON])
    return InlineKeyboardMarkup(rows)


HOME_ROW = [InlineKeyboardButton("🏠 Menu", callback_data="mn:home")]


@app.on_message(filters.command("start") & chat_ok & auth)
async def cmd_start(_, message: Message):
    in_group = groups_mod.is_group_chat(message.chat)
    who = message.from_user
    if in_group:
        hello = welcome_text(tag_for(message.chat, who.id, who.first_name))
        if cfg.search_sources and cfg.group_natural_search:
            hello += "\nIn this group you can also just type a title, e.g. `dune part two`."
        await message.reply_text(hello, reply_markup=menu_keyboard(who.id, group=True))
        return
    await message.reply_text(welcome_text(who.first_name), reply_markup=menu_keyboard(who.id))


@app.on_message(filters.command("help") & chat_ok & auth)
async def cmd_help(_, message: Message):
    await message.reply_text(
        build_help_text(group=groups_mod.is_group_chat(message.chat), admin=users.is_admin(message.from_user.id)),
        reply_markup=InlineKeyboardMarkup([HOME_ROW]),
    )


@app.on_message(filters.command("menu") & chat_ok & auth)
async def cmd_menu(_, message: Message):
    in_group = groups_mod.is_group_chat(message.chat)
    await message.reply_text(
        menu_text(message.from_user.id, message.chat),
        reply_markup=menu_keyboard(message.from_user.id, group=in_group),
    )


@app.on_message(filters.command("service") & chat_ok & auth)
async def cmd_service(_, message: Message):
    if not providers:
        await message.reply_text("❌ No debrid services configured.")
        return
    await message.reply_text(
        "⚙️ Choose the active debrid service:",
        reply_markup=service_keyboard(message.from_user.id),
    )


@app.on_message(filters.command("wget") & chat_ok & auth)
async def cmd_wget(client: Client, message: Message):
    """/wget URL [name] — downloads the URL as is, without debrid or checks."""
    parts = message.text.split(maxsplit=2)
    url = parts[1].strip() if len(parts) > 1 else ""
    if not is_url(url):
        await message.reply_text(
            "Usage: `/wget https://example.com/file.zip [name.ext]`\n\n"
            "Downloads the URL as is (no debrid, no yt-dlp and no check on whether it "
            "\"looks like\" a file) and uploads it here. The name is optional, like `wget -O`."
        )
        return

    rename = safe_filename(parts[2].strip()) if len(parts) > 2 and parts[2].strip() else None
    status = await message.reply_text("🔎 Checking the URL...")
    try:
        link = await probe_raw_file(http, url)
    except DirectDownloadError as exc:
        await safe_edit(status, f"❌ {exc}")
        return
    except Exception as exc:
        log.exception("wget: could not open %s", url)
        await safe_edit(status, f"❌ Could not open the URL: {exc}")
        return

    if rename:
        link = UnrestrictedLink(
            url=link.url, filename=rename, host=link.host, size=link.size
        )
    if link.size and link.size > MAX_TG_SIZE:
        await safe_edit(
            status,
            f"❌ **{link.filename}** is {human_size(link.size)} and exceeds "
            "Telegram's 2 GB limit.",
        )
        return

    try:
        await status.delete()
    except Exception:
        pass
    # session=http: it's our own download, it must not go through DEBRID_PROXY.
    # autoname: with no requested name, the server's wins (probing may fail)
    spawn(
        transfer(client, message, link, session=http, raw=True, autoname=not rename,
                 owner_id=message.from_user.id)
    )


TORRENTS_PAGE_SIZE = 8
# key -> (button label, statuses it includes; None = all)
TORRENT_FILTERS = {
    "all": ("All", None),
    "active": ("⏬", ("queued", "downloading", "select")),
    "ready": ("✅", ("ready",)),
    "error": ("❌", ("error",)),
}
# last page/filter each user was viewing, so "Back" doesn't send you to the first one
# (keyed by user: in a group several members share one chat)
torrents_view_state: dict[int, tuple[int, str]] = {}


@dataclass
class TorrentPicker:
    slug: str
    torrent_id: str
    name: str
    files: list[TorrentFile]
    mode: str  # "select" (before downloading) | "ready" (already completed)
    selected: set[int] = field(default_factory=set)
    page: int = 0
    links: dict[str, UnrestrictedLink] = field(default_factory=dict)
    # smart selection (ready mode): the full file list, the auto-detected main files,
    # which of the two `files` currently shows, and ids to flag with a star when unsure
    all_files: list[TorrentFile] = field(default_factory=list)
    main_files: list[TorrentFile] = field(default_factory=list)
    main_only: bool = False
    suggested: set[str] = field(default_factory=set)
    note: str = ""


def remember_picker(picker: TorrentPicker) -> str:
    if len(pending_pickers) > 200:
        for key in list(pending_pickers)[:50]:
            pending_pickers.pop(key, None)
    token = uuid.uuid4().hex[:12]
    pending_pickers[token] = picker
    return token


def _is_main_video(file: TorrentFile) -> bool:
    ext = os.path.splitext(file.name)[1].lower()
    if ext not in _VIDEO_EXTS:
        return False
    return not _SKIP_VIDEO_RE.search(file.path or file.name)


def default_selected(files: list[TorrentFile]) -> set[int]:
    smart = fileselect.select_main(files)
    if smart.main:
        return set(smart.main)
    videos = {i for i, f in enumerate(files) if _is_main_video(f)}
    if videos:
        return videos
    useful = {
        i
        for i, f in enumerate(files)
        if os.path.splitext(f.name)[1].lower() not in _JUNK_EXTS
    }
    return useful if useful else set(range(len(files)))


def _file_button_label(
    file: TorrentFile, files: list[TorrentFile], checked: bool | None, suggested: bool = False
) -> str:
    if checked is True:
        mark = "☑️ "
    elif checked is False:
        mark = "☐ "
    else:
        mark = "⭐ " if suggested else "📄 "
    names = [item.name for item in files]
    name = file.path if names.count(file.name) > 1 and file.path else file.name
    size = f" · {human_size(file.size)}" if file.size else ""
    budget = 64 - len(mark) - len(size)
    if budget < 4:
        return (mark + name)[:63] + "…"
    if len(name) > budget:
        name = name[: budget - 1] + "…"
    return f"{mark}{name}{size}"


def picker_text(picker: TorrentPicker, provider_name: str) -> str:
    total_size = sum(f.size or 0 for f in picker.files)
    size_s = f" · {human_size(total_size)}" if total_size else ""
    extra = ""
    if len(picker.files) >= MAX_PICKER_FILES:
        extra = f" (first {MAX_PICKER_FILES})"
    if picker.mode == "select":
        sel = [picker.files[i] for i in picker.selected if i < len(picker.files)]
        sel_size = sum(f.size or 0 for f in sel)
        sel_s = f" · {human_size(sel_size)}" if sel_size else ""
        return (
            f"🧲 **{picker.name}**\n"
            f"📂 {len(picker.files)} file(s){extra}{size_s} · {provider_name}\n"
            f"☑️ {len(picker.selected)} selected{sel_s}\n\n"
            "Tick what you want and press **Download**.\n"
            "__Default: videos (no samples).__"
        )
    return (
        f"✅ **{picker.name}**\n"
        f"📂 {len(picker.files)} file(s){extra}{size_s} · {provider_name}\n"
        + (f"{picker.note}\n" if picker.note else "")
        + "\nTap a file to get a **link** or **upload it** here."
    )


def picker_keyboard(token: str, picker: TorrentPicker) -> InlineKeyboardMarkup:
    pages = max(1, -(-len(picker.files) // PICKER_PAGE_SIZE))
    picker.page = max(0, min(picker.page, pages - 1))
    start = picker.page * PICKER_PAGE_SIZE
    chunk = picker.files[start : start + PICKER_PAGE_SIZE]
    rows: list[list[InlineKeyboardButton]] = []
    for i, torrent_file in enumerate(chunk, start=start):
        if picker.mode == "select":
            rows.append(
                [
                    InlineKeyboardButton(
                        _file_button_label(
                            torrent_file, picker.files, i in picker.selected
                        ),
                        callback_data=f"tf:{token}:t:{i}",
                    )
                ]
            )
        else:
            rows.append(
                [
                    InlineKeyboardButton(
                        _file_button_label(
                            torrent_file, picker.files, None, torrent_file.id in picker.suggested
                        ),
                        callback_data=f"tf:{token}:f:{i}",
                    )
                ]
            )
    if picker.mode == "select":
        rows.append(
            [
                InlineKeyboardButton("All", callback_data=f"tf:{token}:all"),
                InlineKeyboardButton("Videos", callback_data=f"tf:{token}:vid"),
                InlineKeyboardButton("None", callback_data=f"tf:{token}:none"),
            ]
        )
        n = len(picker.selected)
        rows.append(
            [
                InlineKeyboardButton(
                    f"⬇️ Download ({n})" if n else "⬇️ Pick a file",
                    callback_data=f"tf:{token}:go",
                )
            ]
        )
    else:
        rows.append(
            [
                InlineKeyboardButton(
                    f"📦 Send these {len(picker.files)}" if picker.main_only else "📦 Send all",
                    callback_data=f"tf:{token}:dump",
                )
            ]
        )
        if picker.main_only and len(picker.all_files) > len(picker.files):
            rows.append(
                [
                    InlineKeyboardButton(
                        f"📂 Show all {len(picker.all_files)} files", callback_data=f"tf:{token}:showall"
                    )
                ]
            )
        elif picker.main_files and len(picker.main_files) < len(picker.files):
            rows.append([InlineKeyboardButton("🎯 Main files only", callback_data=f"tf:{token}:main")])
    if pages > 1:
        nav = []
        if picker.page > 0:
            nav.append(
                InlineKeyboardButton("⬅️", callback_data=f"tf:{token}:p:{picker.page - 1}")
            )
        nav.append(
            InlineKeyboardButton(f"{picker.page + 1}/{pages}", callback_data="noop:-")
        )
        if picker.page < pages - 1:
            nav.append(
                InlineKeyboardButton("➡️", callback_data=f"tf:{token}:p:{picker.page + 1}")
            )
        rows.append(nav)
    return InlineKeyboardMarkup(rows)


async def torrents_list_view(
    provider: DebridProvider, chat_id: int, page: int = 0, flt: str = "all"
) -> tuple[str, InlineKeyboardMarkup]:
    if flt not in TORRENT_FILTERS:
        flt = "all"
    torrents = await provider.list_torrents()
    statuses = TORRENT_FILTERS[flt][1]
    filtered = [t for t in torrents if statuses is None or t.status in statuses]

    pages = max(1, -(-len(filtered) // TORRENTS_PAGE_SIZE))
    page = max(0, min(page, pages - 1))
    torrents_view_state[chat_id] = (page, flt)
    slug = provider.slug

    rows = []
    for torrent in filtered[page * TORRENTS_PAGE_SIZE : (page + 1) * TORRENTS_PAGE_SIZE]:
        emoji = STATUS_EMOJI.get(torrent.status, "❔")
        label = f"{emoji} {torrent.name[:35]} · {torrent.progress:.0f}%"
        rows.append([InlineKeyboardButton(label, callback_data=f"tor:{slug}:{torrent.id}")])

    filter_row = [
        InlineKeyboardButton(
            f"· {label} ·" if key == flt else label,
            callback_data=f"torlist:{slug}:0:{key}",
        )
        for key, (label, _) in TORRENT_FILTERS.items()
    ]
    rows.append(filter_row)

    nav_row = []
    if pages > 1:
        if page > 0:
            nav_row.append(
                InlineKeyboardButton("⬅️", callback_data=f"torlist:{slug}:{page - 1}:{flt}")
            )
        nav_row.append(InlineKeyboardButton(f"{page + 1}/{pages}", callback_data="noop:-"))
        if page < pages - 1:
            nav_row.append(
                InlineKeyboardButton("➡️", callback_data=f"torlist:{slug}:{page + 1}:{flt}")
            )
    nav_row.append(InlineKeyboardButton("🔄", callback_data=f"torlist:{slug}:{page}:{flt}"))
    rows.append(nav_row)
    rows.append(HOME_ROW)

    if not torrents:
        text = f"You have no torrents on {provider.name}."
    elif not filtered:
        text = f"🧲 **{provider.name}**: no torrents match that filter ({len(torrents)} in total)."
    else:
        shown = f"{len(filtered)}" if flt == "all" else f"{len(filtered)} of {len(torrents)}"
        text = f"🧲 **Torrents on {provider.name}** ({shown})\nTap one to manage it:"
    return text, InlineKeyboardMarkup(rows)


async def torrent_detail_view(
    provider: DebridProvider, torrent_id: str
) -> tuple[str, InlineKeyboardMarkup]:
    info = await provider.torrent_info(torrent_id)
    emoji = STATUS_EMOJI.get(info.status, "❔")
    text = (
        f"{emoji} **{info.name}**\n"
        f"`[{progress_bar(info.progress)}]` {info.progress:.1f}%\n"
        f"Status: {info.detail or info.status} · {provider.name}"
    )
    if info.files:
        text += f"\n📂 {len(info.files)} file(s)"
    slug = provider.slug
    rows = []
    if info.needs_file_selection or info.status == "select":
        rows.append(
            [
                InlineKeyboardButton(
                    "📂 Choose files", callback_data=f"torfiles:{slug}:{torrent_id}"
                )
            ]
        )
    elif info.status == "ready":
        rows.append(
            [
                InlineKeyboardButton(
                    "📂 Files", callback_data=f"torfiles:{slug}:{torrent_id}"
                )
            ]
        )
    action_row = [InlineKeyboardButton("🔄 Refresh", callback_data=f"tor:{slug}:{torrent_id}")]
    if provider.supports_restart and (info.status == "error" or dlqueue.is_stalled(info)):
        action_row.append(
            InlineKeyboardButton("♻️ Restart", callback_data=f"torre:{slug}:{torrent_id}")
        )
    rows.append(action_row)
    last_row = []
    if provider.supports_delete:
        last_row.append(
            InlineKeyboardButton("🗑 Delete", callback_data=f"tordel:{slug}:{torrent_id}")
        )
    last_row.append(InlineKeyboardButton("⬅️ Back", callback_data=f"torlist:{slug}"))
    rows.append(last_row)
    return text, InlineKeyboardMarkup(rows)


@app.on_message(filters.command("torrents") & chat_ok & auth)
async def cmd_torrents(_, message: Message):
    if not providers:
        await message.reply_text("❌ No debrid services configured.")
        return
    provider = provider_for(message.from_user.id)
    status = await message.reply_text(f"🔎 Fetching torrents from {provider.name}...")
    try:
        text, keyboard = await torrents_list_view(provider, message.from_user.id)
    except DebridError as exc:
        await safe_edit(status, f"❌ {exc}")
        return
    await safe_edit(status, text, reply_markup=keyboard)


# ---------------------------------------------------------------- download queue

@dataclass
class QueueView:
    user_id: int
    slug: str
    items: list[tuple[str, str]] = field(default_factory=list)  # (kind, torrent id) behind the numbered buttons
    paused: bool = False  # a confirmation is showing: the live refresh must not overwrite it


async def _session_is_yours(query: CallbackQuery, owner_id: int) -> bool:
    """Inline-menu sessions (queue, library, results...) belong to the user who opened them."""
    if query.from_user.id == owner_id:
        return True
    await query.answer("This menu belongs to another user.", show_alert=True)
    return False


def remember_queue(view: QueueView) -> str:
    if len(pending_queues) > 100:
        for key in list(pending_queues)[:25]:
            pending_queues.pop(key, None)
    token = uuid.uuid4().hex[:12]
    pending_queues[token] = view
    return token


def _hidden_done(user_id: int, slug: str) -> set[str]:
    return set((store.get(user_id, "queue_hidden", {}) or {}).get(slug, []))


async def clear_completed(user_id: int, provider: DebridProvider) -> int:
    """Hide completed torrents from the queue view. Nothing is deleted from the service."""
    infos = await provider.list_torrents()
    done = {str(i.id) for i in infos if i.status == "ready"}
    hidden = store.get(user_id, "queue_hidden", {}) or {}
    merged = (set(hidden.get(provider.slug, [])) | done)
    hidden[provider.slug] = sorted(merged)[-300:]
    store.put(user_id, "queue_hidden", hidden)
    return len(done)


async def retry_torrent(provider: DebridProvider, info) -> str:
    """Restart a failed/stalled torrent. Tries the service's own restart first; if that is not
    possible, deletes the dead entry and adds its magnet again. Returns the (possibly new) id."""
    if provider.supports_restart:
        try:
            await provider.restart_torrent(info.id)
            return str(info.id)
        except DebridError as exc:
            log.info("Native restart unavailable (%s), re-adding the magnet", exc)
    magnet = info.magnet if (info.magnet or "").startswith("magnet:") else None
    if not magnet and info.hash:
        magnet = search_mod.build_magnet(info.hash, info.name)
    if not magnet:
        raise DebridError(f"{provider.name}: cannot retry, no magnet is stored for this torrent")
    if provider.supports_delete:
        await provider.delete_torrent(info.id)
    new_id = await provider.add_magnet(magnet)
    cancelled_torrents.discard((provider.slug, str(new_id)))
    return str(new_id)


async def cancel_torrent(provider: DebridProvider, torrent_id: str) -> None:
    """Cancel = remove it from the service (the only way to stop a download); monitors stop quietly."""
    cancelled_torrents.add((provider.slug, str(torrent_id)))
    if len(cancelled_torrents) > 500:
        cancelled_torrents.clear()
    await provider.delete_torrent(torrent_id)


def mini_app_target(user_id: int, session=None) -> tuple[int, int | None] | None:
    """Where a Mini App action posts its messages: the group the search came from, else a private chat
    (only when the person may use one), else the group they last used the bot in. The Mini App
    itself carries no chat. A group that is no longer authorized is never a target."""
    chat_id = getattr(session, "chat_id", None)
    if chat_id and users.group_authorized(chat_id):
        return chat_id, getattr(session, "reply_to", None)
    if users.private_allowed(user_id):
        return user_id, None
    chat_id, reply_to = last_group.get(user_id, (None, None))
    if chat_id and users.group_authorized(chat_id):
        return chat_id, reply_to
    return None


async def send_for_user(user_id: int, text: str, session=None) -> Message:
    """app.send_message for a Mini App action. In a group it replies to the member's own message and
    tags them, and the new message belongs to them (only they can press its buttons)."""
    target = mini_app_target(user_id, session)
    if target is None:
        raise DebridError("Open the Mini App from the group where you use the bot, so I know where to answer.")
    chat_id, reply_to = target
    if chat_id == user_id:
        return await app.send_message(user_id, text)
    tag = groups_mod.mention(user_id, users.display_name(user_id).lstrip("@"))
    sent = await app.send_message(
        chat_id, f"{text}\n👤 {tag}",
        reply_parameters=ReplyParameters(message_id=reply_to) if reply_to else None,
    )
    groups_mod.owners.set(chat_id, sent.id, user_id)
    return sent


async def retry_and_follow(user_id: int, provider: DebridProvider, torrent_id: str) -> str:
    """Retry and keep the user informed in chat like any other add (progress, then the file picker)."""
    info = await provider.torrent_info(torrent_id)
    new_id = await retry_torrent(provider, info)
    message = await send_for_user(user_id, f"♻️ Retrying **{_md_safe(info.name[:100])}**...")
    spawn(monitor_torrent(provider, message, new_id))
    return new_id


async def queue_view_data(user_id: int, provider: DebridProvider):
    infos = await provider.list_torrents()
    hidden = _hidden_done(user_id, provider.slug)
    groups = dlqueue.build(infos, hidden)
    cleared = sum(1 for i in infos if i.status == "ready" and str(i.id) in hidden)
    return groups, cleared


async def queue_render(user_id: int, provider: DebridProvider, token: str):
    view = pending_queues[token]
    groups, cleared = await queue_view_data(user_id, provider)
    text, actionable = dlqueue.render(groups, provider.name, cleared)
    view.items = actionable
    rows: list[list[InlineKeyboardButton]] = []
    cancel_btns = [
        InlineKeyboardButton(f"✖ {n}", callback_data=f"qx:{token}:{n - 1}")
        for n, (kind, _) in enumerate(actionable, start=1)
        if kind in ("active", "queued", "stalled")
    ]
    retry_btns = [
        InlineKeyboardButton(f"♻️ {n}", callback_data=f"qr:{token}:{n - 1}")
        for n, (kind, _) in enumerate(actionable, start=1)
        if kind in ("failed", "stalled")
    ]
    for chunk in (cancel_btns[:4], cancel_btns[4:8], retry_btns[:4], retry_btns[4:8]):
        if chunk:
            rows.append(chunk)
    last = [InlineKeyboardButton("🔄 Refresh", callback_data=f"qrf:{token}")]
    if groups["done"]:
        last.append(InlineKeyboardButton("🧹 Clear completed", callback_data=f"qc:{token}"))
    rows.append(last)
    rows.append([InlineKeyboardButton("🧲 All torrents", callback_data=f"torlist:{provider.slug}"), *HOME_ROW])
    live = bool(groups["active"] or groups["queued"])
    return text, InlineKeyboardMarkup(rows), live


async def queue_autorefresh(message: Message, user_id: int, provider: DebridProvider, token: str):
    """Keep one /queue message live: edit it every few seconds while something is downloading."""
    last = ""
    try:
        for _ in range(120):  # ~10 minutes, then the Refresh button is there
            await asyncio.sleep(5)
            view = pending_queues.get(token)
            if view is None:
                return
            if view.paused:
                continue
            text, keyboard, live = await queue_render(user_id, provider, token)
            if text != last:
                await message.edit_text(text, reply_markup=keyboard)
                last = text
            if not live:
                return
    except MessageNotModified:
        pass
    except Exception:
        log.debug("queue autorefresh stopped", exc_info=True)


@app.on_message(filters.command("queue") & chat_ok & auth)
async def cmd_queue(_, message: Message):
    if not providers:
        await message.reply_text("❌ No debrid services configured.")
        return
    uid = message.from_user.id
    provider = provider_for(uid)
    status = await message.reply_text(f"📊 Loading the queue from {provider.name}...")
    token = remember_queue(QueueView(user_id=uid, slug=provider.slug))
    try:
        text, keyboard, live = await queue_render(uid, provider, token)
    except DebridError as exc:
        await safe_edit(status, f"❌ {exc}")
        return
    await safe_edit(status, text, reply_markup=keyboard)
    # one live queue per member (a group chat is shared by many)
    old = queue_tasks.pop((message.chat.id, uid), None)
    if old:
        old.cancel()
    if live:
        queue_tasks[(message.chat.id, uid)] = asyncio.create_task(queue_autorefresh(status, uid, provider, token))


async def handle_queue_callback(query: CallbackQuery, action: str, value: str):
    token, _, arg = value.partition(":")
    view = pending_queues.get(token)
    if not view:
        await query.answer("This queue view expired. Send /queue again.", show_alert=True)
        return
    if not await _session_is_yours(query, view.user_id):
        return
    provider = scoped_provider(view.slug, query.from_user.id)
    if not provider:
        await query.answer("That service is no longer configured.", show_alert=True)
        return
    uid = query.from_user.id

    async def refresh(toast: str | None = None):
        view.paused = False
        text, keyboard, _ = await queue_render(uid, provider, token)
        await safe_edit(query.message, text, reply_markup=keyboard)

    try:
        if action == "qrf":
            await query.answer()
            await refresh()
        elif action == "qc":
            n = await clear_completed(uid, provider)
            await query.answer(f"🧹 {n} completed item(s) cleared from the queue (still on {provider.name}).")
            await refresh()
        elif action in ("qx", "qr", "qxok"):
            idx = int(arg)
            if not 0 <= idx < len(view.items):
                await query.answer("That item is no longer in the list.", show_alert=True)
                await refresh()
                return
            kind, tid = view.items[idx]
            if action == "qx":
                view.paused = True
                await query.answer()
                try:
                    await query.message.edit_reply_markup(
                        InlineKeyboardMarkup(
                            [
                                [
                                    InlineKeyboardButton(
                                        f"⚠️ Yes, cancel #{idx + 1} (removes it from {provider.name})",
                                        callback_data=f"qxok:{token}:{idx}",
                                    )
                                ],
                                [InlineKeyboardButton("⬅️ Back", callback_data=f"qrf:{token}")],
                            ]
                        )
                    )
                except MessageNotModified:
                    pass
            elif action == "qxok":
                await cancel_torrent(provider, tid)
                await query.answer("🚫 Cancelled and removed.")
                await refresh()
            else:
                await query.answer("♻️ Retrying...")
                await retry_and_follow(uid, provider, tid)
                await refresh()
    except DebridError as exc:
        await query.answer(f"❌ {str(exc)[:180]}", show_alert=True)
    except Exception:
        log.exception("Error in queue %s", query.data)
        await query.answer("❌ Unexpected error.", show_alert=True)


async def webapp_queue(user_id: int) -> dict:
    """Mini App Queue tab."""
    provider = provider_for(user_id)
    groups, cleared = await queue_view_data(user_id, provider)
    return {
        "provider": provider.name,
        "can_retry": bool(provider.supports_restart or provider.supports_delete),
        "cleared": cleared,
        "groups": {
            g: [dlqueue.serialize(i) for i in groups[g][: (8 if g != "done" else dlqueue.DONE_LIMIT)]]
            for g in dlqueue.GROUPS
        },
        "counts": {g: len(groups[g]) for g in dlqueue.GROUPS},
    }


async def webapp_queue_action(user_id: int, action: str, torrent_id: str) -> tuple[bool, str]:
    provider = provider_for(user_id)
    try:
        if action == "cancel":
            await cancel_torrent(provider, torrent_id)
            return True, "Cancelled and removed."
        if action == "retry":
            await retry_and_follow(user_id, provider, torrent_id)
            return True, "Retrying, progress will appear in the chat."
        if action == "clear":
            n = await clear_completed(user_id, provider)
            return True, f"{n} completed item(s) cleared from the queue."
    except DebridError as exc:
        return False, str(exc)
    return False, "Unknown action."


# ---------------------------------------------------------------- biblioteca

LIBRARY_PAGE_SIZE = 8
LIBRARY_STATUS = {"ready": "✅", "downloading": "⬇️", "queued": "🕓", "error": "❌", "select": "📂"}


@dataclass
class LibrarySession:
    user_id: int
    slug: str
    query: str = ""
    category: str = "All"
    sort: str = "new"
    page: int = 0
    items: list = field(default_factory=list)  # snapshot of the whole account
    view: list = field(default_factory=list)   # after search / category / sort

    def apply(self) -> None:
        self.view = library_mod.sort_items(
            library_mod.filter_items(self.items, self.query, self.category), self.sort
        )
        pages = max(1, -(-len(self.view) // LIBRARY_PAGE_SIZE))
        self.page = max(0, min(self.page, pages - 1))


def remember_library(session: LibrarySession) -> str:
    if len(pending_libraries) > 100:
        for key in list(pending_libraries)[:25]:
            pending_libraries.pop(key, None)
    token = uuid.uuid4().hex[:12]
    pending_libraries[token] = session
    return token


async def library_sync(session: LibrarySession, provider: DebridProvider) -> None:
    session.items = library_mod.build(await provider.list_all_torrents())
    session.apply()


def library_text(session: LibrarySession, provider_name: str) -> str:
    pages = max(1, -(-len(session.view) // LIBRARY_PAGE_SIZE))
    icon = release_mod.CATEGORY_ICONS.get(session.category, "🔎")
    head = f"📚 **My Library** · {provider_name} · {len(session.view)}"
    if len(session.view) != len(session.items):
        head += f" of {len(session.items)}"
    head += f" · {library_mod.SORT_LABELS[session.sort]} · page {session.page + 1}/{pages}"
    lines = [head]
    if session.query or session.category != "All":
        lines.append(
            "Filter: "
            + (f"“{_md_safe(session.query)}” " if session.query else "")
            + (f"{icon} {session.category}" if session.category != "All" else "")
        )
    lines.append("")
    if not session.view:
        lines.append("Nothing matches." if session.items else "Your library is empty. Add something with /search.")
        return "\n".join(lines)
    start = session.page * LIBRARY_PAGE_SIZE
    for n, item in enumerate(session.view[start : start + LIBRARY_PAGE_SIZE], start=1):
        name = _md_safe(item.name)
        if len(name) > 90:
            name = name[:89] + "…"
        cat = release_mod.CATEGORY_ICONS.get(item.category, "")
        size = human_size(item.size) if item.size else "? size"
        extra = f" · 📂 {item.file_count}" if item.file_count > 1 else ""
        dup = f" · ♊ {len(item.dup_names)} similar" if item.is_dup else ""
        lines.append(
            f"**{n}.** {LIBRARY_STATUS.get(item.status, '❔')}{cat} {name}\n"
            f"      📦 {size} · 📅 {library_mod.short_date(item.created)}{extra}{dup}"
        )
    lines.append("\nTap a number to open it (files, links, delete).")
    return "\n".join(lines)


def library_keyboard(token: str, session: LibrarySession) -> InlineKeyboardMarkup:
    pages = max(1, -(-len(session.view) // LIBRARY_PAGE_SIZE))
    start = session.page * LIBRARY_PAGE_SIZE
    shown = session.view[start : start + LIBRARY_PAGE_SIZE]
    nums = [InlineKeyboardButton(str(n), callback_data=f"lbo:{token}:{start + n - 1}") for n in range(1, len(shown) + 1)]
    rows = [nums[:4], nums[4:]] if nums else []
    rows = [r for r in rows if r]
    if pages > 1:
        nav = []
        if session.page > 0:
            nav.append(InlineKeyboardButton("⬅️", callback_data=f"lbp:{token}:{session.page - 1}"))
        nav.append(InlineKeyboardButton(f"{session.page + 1}/{pages}", callback_data="noop:-"))
        if session.page < pages - 1:
            nav.append(InlineKeyboardButton("➡️", callback_data=f"lbp:{token}:{session.page + 1}"))
        rows.append(nav)
    rows.append(
        [
            InlineKeyboardButton(f"↕ {library_mod.SORT_LABELS[session.sort]}", callback_data=f"lbs:{token}:next"),
            InlineKeyboardButton("🔄 Sync", callback_data=f"lbr:{token}:0"),
        ]
    )
    rows.extend(category_rows("lbc", session.category, token))
    rows.append(HOME_ROW)
    return InlineKeyboardMarkup(rows)


@app.on_message(filters.command("library") & chat_ok & auth)
async def cmd_library(_, message: Message):
    if not providers:
        await message.reply_text("❌ No debrid services configured.")
        return
    uid = message.from_user.id
    provider = provider_for(uid)
    parts = message.text.split(maxsplit=1)
    status = await message.reply_text(f"📚 Loading your {provider.name} library...")
    session = LibrarySession(
        user_id=uid,
        slug=provider.slug,
        query=parts[1].strip()[:80] if len(parts) > 1 else "",
        sort=store.get(uid, "lib_sort", "new"),
    )
    try:
        await library_sync(session, provider)
    except DebridError as exc:
        await safe_edit(status, f"❌ {exc}")
        return
    token = remember_library(session)
    await safe_edit(status, library_text(session, provider.name), reply_markup=library_keyboard(token, session))


async def library_card(provider: DebridProvider, item, token: str) -> tuple[str, InlineKeyboardMarkup]:
    """Item detail = the existing torrent card (Files -> smart picker -> Link/File/DripFiles, Delete)."""
    text, keyboard = await torrent_detail_view(provider, item.id)
    cat = release_mod.CATEGORY_ICONS.get(item.category, "")
    extra = [f"{cat} {item.category} · 📦 {human_size(item.size) if item.size else '? size'} · 📅 {library_mod.short_date(item.created)}"]
    if item.main_files:
        extra.append("🎯 " + _md_safe(", ".join(item.main_files[:2])))
    if item.is_dup:
        extra.append("♊ Similar entries: " + _md_safe("; ".join(n[:50] for n in item.dup_names[:3])))
    for row in keyboard.inline_keyboard:  # "Back" returns to the library page, not the old list
        for button in row:
            if (button.callback_data or "").startswith("torlist:"):
                button.callback_data = f"lbb:{token}:0"
    return text + "\n" + "\n".join(extra), keyboard


async def handle_library_callback(query: CallbackQuery, action: str, value: str):
    token, _, arg = value.partition(":")
    session = pending_libraries.get(token)
    if not session:
        await query.answer("This library view expired. Send /library again.", show_alert=True)
        return
    if not await _session_is_yours(query, session.user_id):
        return
    provider = scoped_provider(session.slug, query.from_user.id)
    if not provider:
        await query.answer("That service is no longer configured.", show_alert=True)
        return

    async def render():
        await safe_edit(
            query.message, library_text(session, provider.name), reply_markup=library_keyboard(token, session)
        )

    try:
        if action == "lbp":
            session.page = int(arg)
            session.apply()
            await query.answer()
            await render()
        elif action == "lbs":
            modes = library_mod.SORTS
            session.sort = modes[(modes.index(session.sort) + 1) % len(modes)]
            store.put(session.user_id, "lib_sort", session.sort)
            session.page = 0
            session.apply()
            await query.answer(library_mod.SORT_LABELS[session.sort])
            await render()
        elif action == "lbc":
            if arg not in ("All", *release_mod.CATEGORIES):
                await query.answer()
                return
            session.category, session.page = arg, 0
            session.apply()
            await query.answer()
            await render()
        elif action == "lbr":
            await query.answer("Syncing with " + provider.name + "...")
            await library_sync(session, provider)
            await render()
        elif action == "lbb":
            await query.answer()
            await library_sync(session, provider)
            await render()
        elif action == "lbo":
            idx = int(arg)
            if not 0 <= idx < len(session.view):
                await query.answer("That item is no longer in the list.", show_alert=True)
                return
            await query.answer()
            text, keyboard = await library_card(provider, session.view[idx], token)
            await safe_edit(query.message, text, reply_markup=keyboard)
    except ValueError:
        await query.answer()
    except DebridError as exc:
        await query.answer(f"❌ {str(exc)[:180]}", show_alert=True)
    except Exception:
        log.exception("Error in library %s", query.data)
        await query.answer("❌ Unexpected error.", show_alert=True)


async def webapp_library(user_id: int) -> dict:
    """Mini App Library tab: the whole account; search/filter/sort run in the browser."""
    provider = provider_for(user_id)
    items = library_mod.build(await provider.list_all_torrents())
    return {
        "provider": provider.name,
        "categories": ["All", *release_mod.CATEGORIES],
        "items": [library_mod.serialize(i) for i in items],
    }


async def webapp_library_open(user_id: int, torrent_id: str) -> tuple[bool, str]:
    """'Open in chat': the same file picker / link generation as everywhere else, in a chat message."""
    provider = provider_for(user_id)
    try:
        message = await send_for_user(user_id, "📂 Opening from your library...")
        await present_torrent_picker(provider, message, torrent_id)
    except DebridError as exc:
        return False, str(exc)
    return True, "Opened in the chat."


# ---------------------------------------------------------------- menu, settings, indexer health

def settings_view(uid: int) -> tuple[str, InlineKeyboardMarkup]:
    rows = [
        [InlineKeyboardButton(label, callback_data=f"st:c:{key}")] for key, label in settings_mod.rows(uid)
    ]
    rows.append(
        [
            *([InlineKeyboardButton("🛰 Indexer health", callback_data="mn:indexers")] if users.is_admin(uid) else []),
            InlineKeyboardButton("🕘 Clear history", callback_data="st:h"),
        ]
    )
    rows.append(HOME_ROW)
    text = (
        "⚙️ **Settings**\nTap a setting to change it.\n\n"
        "Resolution, quality, codec and max size steer the ⭐ Recommended pick. "
        "Cached only hides releases your debrid does not already have. "
        "Notifications send a new message (with a push) when a download finishes or fails."
    )
    return text, InlineKeyboardMarkup(rows)


async def indexers_view() -> tuple[str, InlineKeyboardMarkup]:
    overview, error = None, None
    if cfg.prowlarr_url and cfg.prowlarr_key:
        try:
            overview = await health_mod.prowlarr_overview(cfg)
        except RuntimeError as exc:
            error = str(exc)
    text = health_mod.render(overview, error)
    return text, InlineKeyboardMarkup(
        [[InlineKeyboardButton("🔄 Refresh", callback_data="mn:indexers")], [InlineKeyboardButton("⬅️ Settings", callback_data="mn:settings"), *HOME_ROW]]
    )


@app.on_message(filters.command("settings") & chat_ok & auth)
async def cmd_settings(_, message: Message):
    text, keyboard = settings_view(message.from_user.id)
    await message.reply_text(text, reply_markup=keyboard)


@app.on_message(filters.command("indexers") & chat_ok & auth)
async def cmd_indexers(_, message: Message):
    if not users.is_admin(message.from_user.id):
        await message.reply_text("🔒 Indexer health is for admins only.")
        return
    status = await message.reply_text("🛰 Checking indexers...")
    text, keyboard = await indexers_view()
    await safe_edit(status, text, reply_markup=keyboard)


async def handle_menu_callback(query: CallbackQuery, action: str, value: str):
    uid = query.from_user.id
    msg = query.message
    in_group = groups_mod.is_group_chat(msg.chat)
    try:
        if action == "st":
            cmd, _, arg = value.partition(":")
            if cmd == "c" and arg in settings_mod.SETTINGS:
                new = settings_mod.cycle(uid, arg)
                await query.answer(settings_mod.value_text(arg, new))
                text, keyboard = settings_view(uid)
                await safe_edit(msg, text, reply_markup=keyboard)
            elif cmd == "h":
                await query.answer()
                await safe_edit(
                    msg,
                    "🕘 Clear your recent searches? This cannot be undone.",
                    reply_markup=InlineKeyboardMarkup(
                        [[InlineKeyboardButton("⚠️ Yes, clear", callback_data="st:hok"), InlineKeyboardButton("Cancel", callback_data="mn:settings")]]
                    ),
                )
            elif cmd == "hok":
                store.clear_history(uid)
                await query.answer("History cleared.")
                text, keyboard = settings_view(uid)
                await safe_edit(msg, text, reply_markup=keyboard)
            else:
                await query.answer()
            return

        if value == "home":
            await query.answer()
            await safe_edit(msg, menu_text(uid, msg.chat), reply_markup=menu_keyboard(uid, group=in_group))
        elif value == "help":
            await query.answer()
            await safe_edit(msg, build_help_text(group=in_group, admin=users.is_admin(uid)), reply_markup=InlineKeyboardMarkup([HOME_ROW]))
        elif value == "service":
            await query.answer()
            await safe_edit(msg, "🔄 Choose the active debrid service:", reply_markup=service_keyboard(uid))
        elif value == "settings":
            await query.answer()
            text, keyboard = settings_view(uid)
            await safe_edit(msg, text, reply_markup=keyboard)
        elif value == "indexers":
            if not users.is_admin(uid):
                await query.answer("Indexer health is for admins only.", show_alert=True)
                return
            await query.answer("Checking indexers...")
            text, keyboard = await indexers_view()
            await safe_edit(msg, text, reply_markup=keyboard)
        elif not providers:
            await query.answer("No debrid services configured.", show_alert=True)
        elif value == "search":
            await query.answer()
            if not cfg.search_sources:
                await safe_edit(msg, "❌ Torrent search is disabled (SEARCH_SOURCES=none).", reply_markup=InlineKeyboardMarkup([HOME_ROW]))
                return
            text, keyboard = search_picker(uid, group=in_group)
            await safe_edit(msg, text, reply_markup=keyboard)
        elif value == "downloads":
            await query.answer()
            provider = provider_for(uid)
            text, keyboard = await torrents_list_view(provider, uid)
            await safe_edit(msg, text, reply_markup=keyboard)
        elif value == "library":
            await query.answer("Loading your library...")
            provider = provider_for(uid)
            session = LibrarySession(user_id=uid, slug=provider.slug, sort=store.get(uid, "lib_sort", "new"))
            await library_sync(session, provider)
            token = remember_library(session)
            await safe_edit(msg, library_text(session, provider.name), reply_markup=library_keyboard(token, session))
        elif value == "queue":
            await query.answer("Loading the queue...")
            provider = provider_for(uid)
            token = remember_queue(QueueView(user_id=uid, slug=provider.slug))
            text, keyboard, live = await queue_render(uid, provider, token)
            await safe_edit(msg, text, reply_markup=keyboard)
            old = queue_tasks.pop((msg.chat.id, uid), None)
            if old:
                old.cancel()
            if live:
                queue_tasks[(msg.chat.id, uid)] = asyncio.create_task(queue_autorefresh(msg, uid, provider, token))
        else:
            await query.answer()
    except DebridError as exc:
        await query.answer(f"❌ {str(exc)[:180]}", show_alert=True)
    except Exception:
        log.exception("Error in menu %s", query.data)
        await query.answer("❌ Unexpected error.", show_alert=True)


# ---------------------------------------------------------------- TMDB (optional)

@dataclass
class MediaSession:
    user_id: int
    slug: str
    media: "tmdb_mod.Media"
    have: dict = field(default_factory=dict)   # season -> episodes already in the library
    packs: set = field(default_factory=set)    # seasons held as a full pack


def remember_media(ms: MediaSession) -> str:
    if len(pending_media) > 100:
        for key in list(pending_media)[:25]:
            pending_media.pop(key, None)
    token = uuid.uuid4().hex[:12]
    pending_media[token] = ms
    return token


async def refresh_presence(ms: MediaSession) -> None:
    """Which episodes of this show are already in the debrid library (best effort)."""
    provider = scoped_provider(ms.slug, ms.user_id)  # only the user's own library counts as "present"
    if not provider or ms.media.kind != "tv":
        return
    try:
        items = library_mod.build(await provider.list_all_torrents())
    except Exception:
        log.debug("presence check failed", exc_info=True)
        return
    ms.have, ms.packs = library_mod.episodes_present(items, ms.media.title)


def media_caption(ms: MediaSession) -> str:
    m = ms.media
    icon = "📺" if m.kind == "tv" else "🎬"
    head = f"{icon} **{_md_safe(m.label)}**" + (f" · ★ {m.rating}" if m.rating else "")
    text = head + ("\n\n" + _md_safe(m.overview[:600]) + ("…" if len(m.overview) > 600 else "") if m.overview else "")
    if m.kind == "tv" and m.seasons:
        total = sum(n for _, n in m.seasons)
        got = sum(len(ms.have.get(season, ())) if season not in ms.packs else n for season, n in m.seasons)
        text += f"\n\n📺 {len(m.seasons)} season(s) · {got} of {total} episodes in your library"
    return text


def media_keyboard(token: str, ms: MediaSession) -> InlineKeyboardMarkup:
    m = ms.media
    rows: list[list[InlineKeyboardButton]] = []
    if m.kind == "tv":
        buttons = []
        for season, count in m.seasons[:24]:
            have = count if season in ms.packs else len(ms.have.get(season, ()))
            mark = "✅" if count and have >= count else ("◐" if have else "")
            buttons.append(InlineKeyboardButton(f"{mark}S{season}", callback_data=f"tms:{token}:{season}"))
        rows += [buttons[i : i + 4] for i in range(0, len(buttons), 4)]
        rows.append([InlineKeyboardButton("🔎 Search this show", callback_data=f"tmq:{token}:0")])
    else:
        rows.append([InlineKeyboardButton("🔎 Search releases", callback_data=f"tmq:{token}:0")])
    return InlineKeyboardMarkup(rows)


def season_view(token: str, ms: MediaSession, season: int) -> tuple[str, InlineKeyboardMarkup]:
    m = ms.media
    count = dict(m.seasons).get(season, 0)
    have = set(ms.have.get(season, set()))
    pack = season in ms.packs
    lines = [f"📺 **{_md_safe(m.title)}** · Season {season} · {count} episodes"]
    if pack:
        lines.append("✅ The whole season is in your library (season pack).")
    elif have:
        missing = [e for e in range(1, count + 1) if e not in have]
        lines.append(f"✅ In your library: {tmdb_mod.compress_ranges(sorted(have))}")
        if missing:
            lines.append(f"⬜ Missing: {tmdb_mod.compress_ranges(missing)}")
    else:
        lines.append("⬜ Nothing from this season in your library yet.")
    lines.append("\nSearch the whole season, or pick an episode:")
    buttons = [
        InlineKeyboardButton(("✅" if (pack or e in have) else "") + str(e), callback_data=f"tmx:{token}:{season}:{e}")
        for e in range(1, min(count, 40) + 1)
    ]
    rows = [buttons[i : i + 6] for i in range(0, len(buttons), 6)]
    rows.insert(0, [InlineKeyboardButton(f"📦 Search whole season {season}", callback_data=f"tmp:{token}:{season}")])
    rows.append([InlineKeyboardButton("⬅️ Back", callback_data=f"tmb:{token}:0")])
    return "\n".join(lines), InlineKeyboardMarkup(rows)


async def edit_card(message: Message, text: str, keyboard: InlineKeyboardMarkup) -> None:
    try:
        if getattr(message, "photo", None):
            await message.edit_caption(text[:1000], reply_markup=keyboard)
        else:
            await message.edit_text(text, reply_markup=keyboard)
    except MessageNotModified:
        pass
    except Exception:
        log.exception("Could not edit the card")


async def handle_media_callback(query: CallbackQuery, action: str, value: str):
    uid = query.from_user.id
    token, _, arg = value.partition(":")
    if not tmdb_client:
        await query.answer("TMDB is not configured.", show_alert=True)
        return
    try:
        if action == "tmi":  # from a search: open the title card in a new message
            session = pending_searches.get(token)
            # the button names the title it opens ("m603"); an old button without one means the top match
            media = None
            if session and arg:
                media = next((x for x in top_medias(session, 1000) if media_ref(x) == arg), None)
            elif session:
                media = top_media(session)
            if not media:
                await query.answer("These results have expired, search again.", show_alert=True)
                return
            if not await _session_is_yours(query, session.user_id):
                return
            await query.answer()
            media = await tmdb_client.with_seasons(media)
            provider = provider_for(uid)
            ms = MediaSession(user_id=uid, slug=provider.slug, media=media)
            await refresh_presence(ms)
            mtoken = remember_media(ms)
            caption, keyboard = media_caption(ms), media_keyboard(mtoken, ms)
            poster = media.poster_url()
            if poster:
                try:
                    await query.message.reply_photo(poster, caption=caption[:1000], reply_markup=keyboard)
                    return
                except Exception:
                    log.debug("poster failed", exc_info=True)
            await query.message.reply_text(caption, reply_markup=keyboard)
            return

        ms = pending_media.get(token)
        if not ms:
            await query.answer("This card expired. Search again.", show_alert=True)
            return
        if not await _session_is_yours(query, ms.user_id):
            return
        m = ms.media
        if action == "tms":
            season = int(arg)
            await query.answer()
            await refresh_presence(ms)
            text, keyboard = season_view(token, ms, season)
            await edit_card(query.message, text, keyboard)
        elif action == "tmb":
            await query.answer()
            await edit_card(query.message, media_caption(ms), media_keyboard(token, ms))
        elif action in ("tmq", "tmp", "tmx"):
            parts = value.split(":")
            if action == "tmq":
                search_q = m.title if m.kind == "tv" else f"{m.title} {m.year or ''}".strip()
            elif action == "tmp":
                search_q = f"{m.title} S{int(parts[1]):02d}"
            else:
                search_q = f"{m.title} S{int(parts[1]):02d}E{int(parts[2]):02d}"
            await query.answer("Searching...")
            status = await query.message.reply_text(f"🔍 Searching **{_md_safe(search_q)}**...")
            await show_search(status, uid, search_q, "All")
    except (ValueError, IndexError):
        await query.answer()
    except Exception:
        log.exception("Error in TMDB %s", query.data)
        await query.answer("❌ Unexpected error.", show_alert=True)


# ---------------------------------------------------------------- search

SEARCH_PAGE_SIZE = 6


@dataclass
class SearchSession:
    query: str
    results: list[search_mod.TorrentResult]
    page: int = 0
    user_id: int = 0
    category: str = "All"
    sort: str = "recommended"
    errors: dict = field(default_factory=dict)
    # group searches: who asked (a mention) and where, so every page says whose results they are and
    # a Mini App action posts its outcome back to that group, replying to the original message
    requester: str = ""
    chat_id: int | None = None
    reply_to: int | None = None


def remember_search(session: SearchSession) -> str:
    if len(pending_searches) > 100:
        for key in list(pending_searches)[:25]:
            pending_searches.pop(key, None)
    token = uuid.uuid4().hex[:12]
    pending_searches[token] = session
    return token


def _md_safe(text: str) -> str:
    """Torrent titles are full of markdown-special characters; neutralise them."""
    text = text.replace("[", "(").replace("]", ")")
    return re.sub(r"[*_~`|\\]", "", text)


def search_text(session: SearchSession, errors: dict[str, str] | None = None) -> str:
    errors = session.errors if errors is None else errors
    pages = max(1, -(-len(session.results) // SEARCH_PAGE_SIZE))
    start = session.page * SEARCH_PAGE_SIZE
    icon = release_mod.CATEGORY_ICONS.get(session.category, "🔎")
    lines = [
        f"🔍 **{_md_safe(session.query)}** · {icon} {session.category} · {len(session.results)} results"
        f" · page {session.page + 1}/{pages}"
        + (f"\n👤 Requested by {session.requester}" if session.requester else "")
        + "\n"
    ]
    for n, item in enumerate(session.results[start : start + SEARCH_PAGE_SIZE], start=1):
        size = human_size(item.size) if item.size else "? size"
        title = _md_safe(item.title)
        if len(title) > 110:
            title = title[:109] + "…"
        badge = "⭐ " if item.recommended else ""
        cached = "⚡ " if item.cached else ""
        lib = "📥 in library · " if item.in_library else ""
        kind = "/".join(item.exts) if item.exts else release_mod.format_of(item.title)
        kind = f" · 🗂 {kind}" if kind != "Unknown" else ""
        lines.append(
            f"**{n}.** {badge}{title}\n"
            f"      {cached}{lib}📦 {size}{kind} · 🌱 {item.seeders} · 🧲 {item.leechers} · {_md_safe(item.source)}"
            + (f"\n      🎞 {item.label}" if item.label else "")
        )
        if item.recommended and item.reason:
            lines.append(f"      💡 Recommended: {_md_safe(item.reason)}")
    if errors:
        failed = ", ".join(f"{name} ({_md_safe(err)[:40]})" for name, err in errors.items())
        lines.append(f"\n⚠️ Unavailable: {failed}")
    if any(item.cached for item in session.results):
        lines.append("\n⚡ = already cached, ready instantly.")
    lines.append("\nTap a number to add it to your debrid.")
    return "\n".join(lines)


def category_rows(prefix: str, current: str, token: str = "") -> list[list[InlineKeyboardButton]]:
    cats = ["All", *release_mod.CATEGORIES]
    buttons = [
        InlineKeyboardButton(
            ("✅" if cat == current else "") + release_mod.CATEGORY_ICONS[cat] + ("" if cat != "All" else " All"),
            callback_data=f"{prefix}:{token + ':' if token else ''}{cat}",
        )
        for cat in cats
    ]
    return [buttons[:4], buttons[4:]]


def search_keyboard(token: str, session: SearchSession) -> InlineKeyboardMarkup:
    pages = max(1, -(-len(session.results) // SEARCH_PAGE_SIZE))
    start = session.page * SEARCH_PAGE_SIZE
    shown = session.results[start : start + SEARCH_PAGE_SIZE]
    rows = [
        [
            InlineKeyboardButton(str(n), callback_data=f"ts:{token}:{start + n - 1}")
            for n in range(1, len(shown) + 1)
        ]
    ]
    if pages > 1:
        nav = []
        if session.page > 0:
            nav.append(InlineKeyboardButton("⬅️", callback_data=f"tsp:{token}:{session.page - 1}"))
        nav.append(InlineKeyboardButton(f"{session.page + 1}/{pages}", callback_data="noop:-"))
        if session.page < pages - 1:
            nav.append(InlineKeyboardButton("➡️", callback_data=f"tsp:{token}:{session.page + 1}"))
        rows.append(nav)
    rows.append(
        [
            InlineKeyboardButton(
                f"↕ Sort: {release_mod.SORT_LABELS[session.sort]}", callback_data=f"tso:{token}:next"
            )
        ]
    )
    rows.extend(category_rows("tcat", session.category, token))
    rows.extend(about_row(token, session))
    return InlineKeyboardMarkup(rows)


async def run_search(
    user_id: int, query: str, category: str
) -> tuple[list[search_mod.TorrentResult], dict[str, str]]:
    """One search: sources -> cache check -> scoring -> user's sort order. Shared by chat and Mini App."""
    users.begin_search(user_id, query)  # per-user rate limit + usage record (raises users.LimitError)
    provider = provider_for(user_id)
    results, errors = await search_mod.search_all(
        debrid_http,
        query,
        cfg,
        limit=100 if webapp_base_url else 40,
        category=None if category == "All" else category,
    )
    await mark_cached(results, provider)
    await mark_in_library(results, provider)
    if settings_mod.get(user_id, "cached_only") and getattr(provider, "supports_cache_check", False):
        results = [r for r in results if r.cached]
    release_mod.rank(results, cfg.score_weights, settings_mod.prefs_for_ranking(user_id))
    if not settings_mod.get(user_id, "recommend"):
        for r in results:
            r.recommended = False
    results = release_mod.sort_results(results, settings_mod.get(user_id, "sort"))
    await attach_media(results)
    store.add_history(user_id, query, category)
    return results, errors


async def attach_media(results: list[search_mod.TorrentResult]) -> None:
    """Optional TMDB identification of the first few distinct titles in the results."""
    if not tmdb_client or not results:
        return
    groups: dict[str, tuple[str, int | None, str | None]] = {}
    for r in results:
        if r.group_key and r.group_key not in groups and len(groups) < 8:
            rel = release_mod.parse_release(r.title)
            if len(rel.base) < 3:
                continue
            prefer = "tv" if (rel.season is not None or rel.episode is not None or rel.is_pack) else None
            groups[r.group_key] = (rel.base, rel.year, prefer)
    if not groups:
        return
    found = await tmdb_mod.identify_many(tmdb_client, list(groups.values()))
    info: dict[str, dict] = {}
    for key, media in zip(groups, found):
        if media:
            media_objs[(media.kind, media.id)] = media
            info[key] = {
                "kind": media.kind, "id": media.id, "title": media.title, "year": media.year,
                "poster": media.poster_url("w154"), "overview": media.overview[:240], "rating": media.rating,
            }
    for r in results:
        r.media = info.get(r.group_key)


ABOUT_MAX = 4  # most "About: ..." buttons under a search (the first match isn't always the one they meant)


def top_medias(session: "SearchSession", limit: int = ABOUT_MAX) -> list:
    """Distinct titles recognised in the results, best-ranked first (two releases can map to one title)."""
    out, seen = [], set()
    for r in session.results:
        if not r.media:
            continue
        key = (r.media["kind"], r.media["id"])
        media = media_objs.get(key)
        if media and key not in seen:
            seen.add(key)
            out.append(media)
            if len(out) >= limit:
                break
    return out


def top_media(session: "SearchSession"):
    found = top_medias(session, 1)
    return found[0] if found else None


def media_ref(media) -> str:
    return f"{media.kind[0]}{media.id}"  # "m603" / "t1396": short, and survives a re-sort of the results


def about_row(token: str, session: "SearchSession") -> list[list[InlineKeyboardButton]]:
    if not tmdb_client:
        return []
    return [
        [
            InlineKeyboardButton(
                f"{'📺' if media.kind == 'tv' else '🎬'} About: {media.label[:36]}",
                callback_data=f"tmi:{token}:{media_ref(media)}",
            )
        ]
        for media in top_medias(session)
    ]


def search_summary_keyboard(token: str, session: "SearchSession | None" = None) -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(
        [
            [
                InlineKeyboardButton(
                    "🔎 Open Results", web_app=WebAppInfo(url=f"{webapp_base_url}/app?t={token}")
                )
            ],
            [InlineKeyboardButton("💬 Show in chat", callback_data=f"tsp:{token}:0")],
            *(about_row(token, session) if session else []),
        ]
    )


async def show_search(status: Message, user_id: int, query: str, category: str):
    """Run a search and render it into `status` (an existing message that gets edited)."""
    await safe_edit(status, f"🔍 Searching **{_md_safe(query)}**...")
    try:
        results, errors = await run_search(user_id, query, category)
    except users.LimitError as exc:
        await safe_edit(status, f"⏳ {exc}")
        return
    except Exception as exc:
        log.exception("Error in /search %r", query)
        await safe_edit(status, f"❌ Search failed: {exc}")
        return
    if not results:
        detail = ""
        if errors:
            detail = "\n⚠️ " + ", ".join(f"{n}: {_md_safe(e)[:60]}" for n, e in errors.items())
        await safe_edit(
            status,
            f"No results for **{_md_safe(query)}**"
            f"{'' if category == 'All' else ' in ' + category}.{detail}\n"
            "Try another category or fewer words."
            + ("\n⚡ Cached-only is ON (see /settings)." if settings_mod.get(user_id, "cached_only") else ""),
            reply_markup=InlineKeyboardMarkup([*category_rows("tcd", category), HOME_ROW]),
        )
        return
    session = SearchSession(
        query=query,
        results=results,
        user_id=user_id,
        category=category,
        sort=store.get(user_id, "sort", "recommended"),
        errors=errors,
    )
    if groups_mod.is_group_chat(status.chat):
        session.requester = tag_for(status.chat, user_id)
        session.chat_id = status.chat.id
        origin = getattr(status, "reply_to_message", None)
        session.reply_to = getattr(origin, "id", None) or status.id
    token = remember_search(session)
    who = f"\n👤 Requested by {session.requester}" if session.requester else ""
    if webapp_base_url and webapp_direct_link and groups_mod.is_group_chat(status.chat):
        # groups: a Direct Link Mini App through a plain URL button (web_app buttons are private-chat only)
        failed = ("\n⚠️ Unavailable: " + ", ".join(errors)) if errors else ""
        await safe_edit(
            status,
            f"🔍 **{_md_safe(query)}** · {len(results)} results{who}{failed}",
            reply_markup=InlineKeyboardMarkup(
                [
                    [InlineKeyboardButton("🔎 Open Results", url=f"https://t.me/{webapp_direct_link}?startapp={token}")],
                    [InlineKeyboardButton("💬 Show in chat", callback_data=f"tsp:{token}:0")],
                    *(about_row(token, session)),
                ]
            ),
        )
        return
    if webapp_base_url and not groups_mod.is_group_chat(status.chat):
        # Mini App available: a short message + button; the chat list stays one tap away
        # (web_app buttons are rejected by Telegram outside private chats, so groups get the list)
        failed = ("\n⚠️ Unavailable: " + ", ".join(errors)) if errors else ""
        await safe_edit(
            status,
            f"🔍 **{_md_safe(query)}** · {len(results)} results{who}{failed}",
            reply_markup=search_summary_keyboard(token, session),
        )
        return
    await safe_edit(status, search_text(session), reply_markup=search_keyboard(token, session))


def search_picker(user_id: int, group: bool = False) -> tuple[str, InlineKeyboardMarkup]:
    category = store.get(user_id, "category", "All")
    rows = category_rows("tcd", category)
    recent = [] if group else store.history(user_id, 6)  # search history is personal: never in a group
    for n, entry in enumerate(recent):
        tag = "" if entry["c"] == "All" else f" · {release_mod.CATEGORY_ICONS.get(entry['c'], '')}"
        rows.append([InlineKeyboardButton(f"🕘 {entry['q'][:40]}{tag}", callback_data=f"tsh:{n}")])
    rows.append(HOME_ROW)
    text = (
        "🔍 **Search torrents**\n"
        f"Category: {release_mod.CATEGORY_ICONS[category]} **{category}** (tap to change)\n\n"
        "Send `/search your query`, e.g. `/search ubuntu 24.04`."
        + (" Or just type the title." if group and cfg.group_natural_search else "")
        + ("\n\nRecent searches:" if recent else "")
    )
    return text, InlineKeyboardMarkup(rows)


@app.on_message(filters.command("search") & chat_ok & auth)
async def cmd_search(_, message: Message):
    if not cfg.search_sources:
        await message.reply_text("❌ Torrent search is disabled (SEARCH_SOURCES=none).")
        return
    if not providers:
        await message.reply_text("❌ No debrid services configured.")
        return
    parts = message.text.split(maxsplit=1)
    query = parts[1].strip() if len(parts) > 1 else ""
    uid = message.from_user.id  # the member who wrote it, never the group id
    in_group = groups_mod.is_group_chat(message.chat)
    if not query:
        text, keyboard = search_picker(uid, group=in_group)
        await message.reply_text(text, reply_markup=keyboard)
        return
    await run_group_or_private_search(message, uid, query)


async def run_group_or_private_search(message: Message, uid: int, query: str):
    status = await message.reply_text(f"🔍 Searching for **{_md_safe(query)}**...")
    await show_search(status, uid, query, store.get(uid, "category", "All"))


async def handle_search_prefs(query: CallbackQuery, action: str, value: str):
    """Category picker (tcd) and recent searches (tsh) on the bare /search screen."""
    uid = query.from_user.id
    if action == "tcd":
        if value not in ("All", *release_mod.CATEGORIES):
            await query.answer()
            return
        store.put(uid, "category", value)
        await query.answer(f"Category: {value}")
        text, keyboard = search_picker(uid, group=groups_mod.is_group_chat(query.message.chat))
        await safe_edit(query.message, text, reply_markup=keyboard)
        return
    try:
        entry = store.history(uid)[int(value)]
    except (ValueError, IndexError):
        await query.answer("That search is no longer in your history.", show_alert=True)
        return
    await query.answer()
    await show_search(query.message, uid, entry["q"], entry["c"])


async def handle_search_switch(query: CallbackQuery, session: SearchSession, token: str, action: str, arg: str):
    """Change sort order (tso) or category (tcat) of an open result list, in the same message."""
    if action == "tso":
        modes = release_mod.SORT_MODES
        mode = modes[(modes.index(session.sort) + 1) % len(modes)] if arg == "next" else arg
        if mode not in modes:
            await query.answer()
            return
        session.sort, session.page = mode, 0
        session.results = release_mod.sort_results(session.results, mode)
        store.put(session.user_id, "sort", mode)
        await query.answer(release_mod.SORT_LABELS[mode])
        await safe_edit(query.message, search_text(session), reply_markup=search_keyboard(token, session))
        return
    if arg not in ("All", *release_mod.CATEGORIES):
        await query.answer()
        return
    await query.answer(f"Searching {arg}...")
    await safe_edit(query.message, f"🔍 Searching **{_md_safe(session.query)}** in {arg}...")
    try:
        results, errors = await run_search(session.user_id, session.query, arg)
    except users.LimitError as exc:
        await safe_edit(query.message, f"⏳ {exc}", reply_markup=search_keyboard(token, session))
        return
    except Exception as exc:
        log.exception("Error changing category")
        await safe_edit(query.message, f"❌ Search failed: {exc}", reply_markup=search_keyboard(token, session))
        return
    session.results, session.errors, session.category, session.page = results, errors, arg, 0
    if not results:
        await safe_edit(
            query.message,
            f"No results for **{_md_safe(session.query)}** in {arg}.",
            reply_markup=InlineKeyboardMarkup([*category_rows("tcat", arg, token), HOME_ROW]),
        )
        return
    await safe_edit(query.message, search_text(session), reply_markup=search_keyboard(token, session))


async def mark_in_library(results: list[search_mod.TorrentResult], provider: DebridProvider) -> None:
    """Flag results whose infohash is already in the user's debrid account. Best effort."""
    try:
        have = {t.hash for t in await asyncio.wait_for(provider.list_torrents(), timeout=8) if t.hash}
    except Exception:
        return
    for item in results:
        item.in_library = bool(item.info_hash and item.info_hash in have)


async def mark_cached(results: list[search_mod.TorrentResult], provider: DebridProvider) -> None:
    """Flag results the active debrid already has cached. Best effort: never fails the search."""
    if not getattr(provider, "supports_cache_check", False):
        return
    hashes = [r.info_hash for r in results if r.info_hash]
    if not hashes:
        return
    try:
        cached = await asyncio.wait_for(provider.check_cached(hashes), timeout=10)
    except Exception as exc:
        log.warning("Cache check failed (%s): %s", provider.name, exc)
        return
    file_types = getattr(provider, "cached_exts", {})
    for item in results:
        if item.info_hash:
            item.cached = item.info_hash in cached
            if item.cached and item.info_hash in file_types:
                item.exts = tuple(release_mod.exts_of(file_types[item.info_hash]))
    if len(file_types) > 2000:  # keep the provider's cache bounded
        for key in list(file_types)[:1000]:
            file_types.pop(key, None)


async def handle_search_callback(query: CallbackQuery, action: str, value: str):
    if action in ("tcd", "tsh"):
        await handle_search_prefs(query, action, value)
        return
    token, _, arg = value.partition(":")
    session = pending_searches.get(token)
    if not session:
        await query.answer("These results have expired, search again.", show_alert=True)
        return
    if not await _session_is_yours(query, session.user_id):
        return
    if action in ("tso", "tcat"):
        await handle_search_switch(query, session, token, action, arg)
        return
    try:
        idx = int(arg)
    except ValueError:
        await query.answer()
        return

    if action == "tsp":
        session.page = max(0, idx)
        await query.answer()
        await safe_edit(
            query.message, search_text(session), reply_markup=search_keyboard(token, session)
        )
        return

    if not 0 <= idx < len(session.results):
        await query.answer("Invalid result.", show_alert=True)
        return
    if not providers:
        await query.answer("No debrid services configured.", show_alert=True)
        return
    item = session.results[idx]
    provider = provider_for(query.from_user.id)
    await query.answer(f"Adding to {provider.name}...")
    await add_search_result(provider, query.message, item)


async def add_search_result(
    provider: DebridProvider, message: Message, item: search_mod.TorrentResult
) -> bool:
    """Send one search result to the debrid (magnet, Prowlarr link or .torrent URL).
    Used by the chat buttons and the Mini App. True if it was added."""
    uid = getattr(provider, "uid", None)
    if uid is not None:  # the indexer already told us the size: refuse before adding anything
        try:
            users.check_size(uid, getattr(item, "size", None))
        except users.LimitError as exc:
            await message.reply_text(f"❌ {exc}")
            return False
    if item.magnet:
        return await start_torrent(provider, message, magnet=item.magnet)
    if item.via_prowlarr:
        # Prowlarr proxy link (local, carries the API key): resolve it here, never share it
        try:
            magnet, raw = await search_mod.resolve_prowlarr(item, cfg)
        except Exception as exc:
            await message.reply_text(f"❌ Could not get this torrent from Prowlarr: {exc}")
            return False
        if magnet:
            return await start_torrent(provider, message, magnet=magnet)
        return await start_torrent(
            provider, message, raw=raw, filename=f"{item.title[:80]}.torrent"
        )
    # Torznab sometimes only offers a .torrent URL
    try:
        async with debrid_http.get(item.torrent_url) as resp:
            resp.raise_for_status()
            raw = await resp.read()
    except Exception as exc:
        await message.reply_text(f"❌ Could not fetch the .torrent file: {exc}")
        return False
    return await start_torrent(provider, message, raw=raw, filename=f"{item.title[:80]}.torrent")


WEBAPP_SEARCH_CACHE_TTL = 120  # seconds a Mini App search is reused when the same category is picked again
_webapp_search_cache: dict[tuple[int, str, str], tuple[float, list, dict]] = {}


async def webapp_search(user_id: int, session: SearchSession, query: str, category: str) -> None:
    """Mini App search box / category chips: re-run the search into the same session."""
    key = (user_id, query.casefold(), category)
    now = time.monotonic()
    for k in [k for k, v in _webapp_search_cache.items() if now - v[0] > WEBAPP_SEARCH_CACHE_TTL]:
        _webapp_search_cache.pop(k, None)
    hit = _webapp_search_cache.get(key)
    if hit is not None:  # same query + category a moment ago (e.g. switching back and forth): instant
        results, errors = list(hit[1]), dict(hit[2])
    else:
        results, errors = await run_search(user_id, query, category)
        _webapp_search_cache[key] = (now, results, errors)
        while len(_webapp_search_cache) > 40:
            _webapp_search_cache.pop(next(iter(_webapp_search_cache)))
    session.results, session.errors = results, errors
    session.query, session.category, session.page = query, category, 0


async def webapp_add(user_id: int, session: SearchSession, index: int) -> tuple[bool, str]:
    """Mini App 'Add': same flow as tapping a result in chat; progress arrives as chat messages."""
    if not providers:
        return False, "No debrid services configured."
    provider = provider_for(user_id)
    item = session.results[index]
    try:
        message = await send_for_user(user_id, f"🔎 From Mini App: **{_md_safe(item.title[:100])}**", session)
    except DebridError as exc:
        return False, str(exc)
    if await add_search_result(provider, message, item):
        return True, f"Added to {provider.name}. Progress is in the chat."
    return False, "Could not add it, see the chat for details."


# ---------------------------------------------------------------- mensajes

@app.on_message(filters.document & filters.private & auth)
async def handle_document(client: Client, message: Message):
    document = message.document
    if not document.file_name or not document.file_name.lower().endswith(".torrent"):
        await message.reply_text("I only accept `.torrent` files.")
        return
    await add_torrent_document(client, message)


async def add_torrent_document(client: Client, message: Message):
    """A .torrent file sent by `message.from_user`: added to THAT user's account."""
    if not providers:
        await message.reply_text("❌ No debrid services configured for torrents.")
        return
    buffer = await client.download_media(message, in_memory=True)
    raw = bytes(buffer.getbuffer())
    provider = provider_for(message.from_user.id)
    await start_torrent(provider, message, raw=raw, filename=message.document.file_name)


@app.on_message(filters.text & filters.private & auth)
async def handle_text(_, message: Message):
    await process_text(message, message.text.strip())


async def process_text(message: Message, body: str):
    """Links, magnets and pastes. `body` is the message text (in a group: without the @mention)."""
    parts = body.split()
    text = parts[0]
    if text.startswith("/"):
        return

    if text.startswith("magnet:"):
        if not providers:
            await message.reply_text("❌ No debrid services configured for torrents.")
            return
        provider = provider_for(message.from_user.id)
        await start_torrent(provider, message, magnet=body)
        return

    if not is_url(text):
        await message.reply_text("Send me a link, a magnet or a `.torrent` file ♿️")
        return

    if urlparse(text).netloc.endswith("controlc.com"):
        if not providers:
            await message.reply_text("❌ No debrid services configured.")
            return
        provider = provider_for(message.from_user.id)
        await handle_paste(provider, message, text)
        return

    if dripfiles_mod.is_share_url(text):
        await handle_dripfiles(message, text)
        return

    if is_filecrypt(text):
        if not providers:
            await message.reply_text("❌ No debrid services configured.")
            return
        urls, password = parse_filecrypt_jobs(body)
        if not urls:
            urls = [text]
            password = parts[1] if len(parts) > 1 else None
        if len(urls) > MAX_FILECRYPT_FOLDERS:
            extra = len(urls) - MAX_FILECRYPT_FOLDERS
            urls = urls[:MAX_FILECRYPT_FOLDERS]
            await message.reply_text(
                f"🔐 Taking the first {MAX_FILECRYPT_FOLDERS} folders "
                f"(leaving {extra} for another message)."
            )
        provider = provider_for(message.from_user.id)
        total = len(urls)
        for i, url in enumerate(urls, 1):
            spawn(
                handle_filecrypt(
                    provider, message, url, password, index=i, total=total
                )
            )
        return

    url = normalize_mirrors(text)
    status: Message | None = None

    # Recognized media sites: yt-dlp menu first (if enabled)
    if cfg.ytdlp and prefers_ytdlp_first(url):
        status = await message.reply_text("🎬 Looking for qualities with yt-dlp...")
        try:
            media = await ytdlp_mod.probe(url)
        except ytdlp_mod.YtDlpError as ytdlp_exc:
            log.info("yt-dlp (preferred) failed for %s: %s; trying debrid", url, ytdlp_exc)
            await safe_edit(
                status,
                f"🎬 yt-dlp failed (trying debrid)…\n`{ytdlp_exc}`",
            )
        else:
            if media.options:
                token = remember_ytdlp(media)
                await safe_edit(
                    status,
                    ytdlp_mod.describe_media(media),
                    reply_markup=quality_keyboard(token, media.options),
                )
                return
            await safe_edit(status, "🎬 yt-dlp found no formats; trying debrid…")

    if providers:
        first = providers_for_url(message.from_user.id, url)[0]
        status_text = f"🔎 Unlocking with {first.name}..."
    else:
        status_text = "🔎 Processing link..."
    if status is None:
        status = await message.reply_text(status_text)
    else:
        await safe_edit(status, status_text)

    try:
        # no automatic yt-dlp here: if debrid/direct fails, quality menu
        # (except recognized sites, already tried above)
        link, provider_name = await resolve_link(
            message.from_user.id, url, allow_ytdlp=False, auto_pick_stream=False
        )
    except NeedsStreamChoice as stream_exc:
        probe = stream_exc.probe
        token = remember_ad_streams(probe)
        await safe_edit(
            status,
            describe_ad_streams(probe),
            reply_markup=ad_stream_keyboard(token, probe),
        )
        return
    except DebridError as debrid_exc:
        if not cfg.ytdlp:
            await safe_edit(status, f"❌ {debrid_exc}")
            return
        if prefers_ytdlp_first(url):
            # yt-dlp was already tried at the start
            await safe_edit(status, f"❌ {debrid_exc}")
            return
        await safe_edit(status, "🎬 Looking for qualities with yt-dlp...")
        try:
            media = await ytdlp_mod.probe(url)
        except ytdlp_mod.YtDlpError as ytdlp_exc:
            await safe_edit(
                status,
                f"❌ {debrid_exc}\n\n🎬 yt-dlp: {ytdlp_exc}",
            )
            return
        if not media.options:
            await safe_edit(status, f"❌ {debrid_exc}\n\n🎬 yt-dlp: no formats")
            return
        token = remember_ytdlp(media)
        await safe_edit(
            status,
            ytdlp_mod.describe_media(media),
            reply_markup=quality_keyboard(token, media.options),
        )
        return

    if provider_name == DIRECT_PROVIDER:
        await safe_edit(status, "⬇️ Direct link detected...")
    token = remember(link, provider_name)
    await safe_edit(status, describe(link, provider_name), reply_markup=action_keyboard(token))


# ---------------------------------------------------------------- groups

async def _group_human(_, __, message) -> bool:
    return groups_mod.is_human(getattr(message, "from_user", None))


group_human = filters.create(_group_human)


@app.on_message(filters.text & group_scope & group_candidate & auth)
async def handle_group_text(_, message: Message):
    """Text in a group that is meant for the bot (see groups.classify_group_text). The member is
    `message.from_user`: searches, ownership, limits and the debrid account all follow that id,
    never the group's."""
    intent = getattr(message, "group_intent", None)
    if intent is None:
        return
    uid, chat_id = message.from_user.id, message.chat.id
    if intent.kind == "hint":
        await message.reply_text("👋 Tell me a title: `@%s dune part two`, or use /search." % (_bot_username() or "bot"))
        return
    if intent.kind == "search":
        if not cfg.search_sources or not providers:
            if intent.addressed:
                await message.reply_text("❌ Torrent search is not available.")
            return
        if not intent.addressed:  # unsolicited: rate limits so chatter can't hammer the indexers
            if not group_chat_gate.allow(chat_id) or not group_search_gate.allow((chat_id, uid)):
                return
            if not group_recent.fresh(chat_id, uid, intent.payload):
                return
        await run_group_or_private_search(message, uid, intent.payload)
        return
    if not providers:
        await message.reply_text("❌ No debrid services configured.")
        return
    if intent.kind == "magnet":
        await start_torrent(provider_for(uid), message, magnet=intent.payload)
    elif intent.kind == "url":
        await process_text(message, intent.payload)


@app.on_message(filters.document & group_scope & group_torrent_doc & auth)
async def handle_group_document(client: Client, message: Message):
    await add_torrent_document(client, message)


@app.on_message(
    group_scope & group_human & ~auth & (filters.command(ALL_CMDS) | (group_candidate & group_addressed))
)
async def group_gate(_, message: Message):
    """Someone without access addressed the bot in a group: one short answer with a Request access
    button (the admin gets the request with Approve / Reject buttons), then silence."""
    user = message.from_user
    users.note_profile(user.id, user.username, user.first_name)  # so an admin can find them by @username
    if not group_hint_gate.allow((message.chat.id, user.id)):
        return
    text, markup = adminbot._gate_message(user.id)
    await message.reply_text(f"{tag_for(message.chat, user.id, user.first_name)}\n{text}", reply_markup=markup)


MAX_CONTAINER_LINKS = 20
MAX_FILECRYPT_FOLDERS = 10


def parse_filecrypt_jobs(text: str) -> tuple[list[str], str | None]:
    """filecrypt URLs in the message + password (any token that isn't a URL)."""
    urls: list[str] = []
    password_parts: list[str] = []
    for token in text.split():
        if is_url(token) and is_filecrypt(token):
            urls.append(token)
        elif is_url(token):
            continue
        else:
            password_parts.append(token)
    password = " ".join(password_parts) if password_parts else None
    return urls, password


async def unlock_many(
    provider: DebridProvider,
    message: Message,
    status: Message,
    links: list[str],
    label: str,
    emoji: str,
):
    """Unlocks a list of links and sends each one with its buttons."""
    total = min(len(links), MAX_CONTAINER_LINKS)
    await safe_edit(status, f"{emoji} {total} link(s). Unlocking with {provider.name}...")
    unlocked = 0
    for raw_link in links[:MAX_CONTAINER_LINKS]:
        try:
            link, provider_name = await resolve_link(
                message.from_user.id, normalize_mirrors(raw_link)
            )
        except DebridError as exc:
            await message.reply_text(f"❌ `{raw_link}`\n{exc}")
            continue
        token = remember(link, provider_name)
        await message.reply_text(
            describe(link, provider_name), reply_markup=action_keyboard(token)
        )
        unlocked += 1
    summary = f"{emoji} {label}: {unlocked}/{total} link(s) unlocked."
    if len(links) > MAX_CONTAINER_LINKS:
        summary += f" (There were {len(links)}, processed the first {MAX_CONTAINER_LINKS}.)"
    await safe_edit(status, summary)


async def handle_dripfiles(message: Message, url: str):
    """DripFiles share: lists its files and offers link/file for each one."""
    status = await message.reply_text("💧 Reading the DripFiles share...")
    try:
        links, errors, total = await dripfiles_links(url)
    except dripfiles_mod.DripFilesError as exc:
        await safe_edit(status, f"❌ DripFiles: {exc}")
        return
    except Exception as exc:
        log.exception("Error reading DripFiles share %s", url)
        await safe_edit(status, f"❌ Could not read the DripFiles share: {exc}")
        return

    if not links:
        detail = "\n".join(errors) if errors else "no downloadable files."
        await safe_edit(status, f"❌ DripFiles: {detail}")
        return

    if total == 1:
        # a single file: the status message becomes the card
        token = remember(links[0], DRIPFILES_PROVIDER)
        await safe_edit(
            status,
            describe(links[0], DRIPFILES_PROVIDER),
            reply_markup=action_keyboard(token),
        )
        return

    for link in links:
        token = remember(link, DRIPFILES_PROVIDER)
        await message.reply_text(
            describe(link, DRIPFILES_PROVIDER), reply_markup=action_keyboard(token)
        )
    for error in errors:
        await message.reply_text(f"❌ {error}")

    summary = f"💧 DripFiles share: {len(links)}/{min(total, MAX_CONTAINER_LINKS)} file(s) ready."
    if total > MAX_CONTAINER_LINKS:
        summary += f" (It has {total}, processed the first {MAX_CONTAINER_LINKS}.)"
    await safe_edit(status, summary)


async def handle_paste(provider: DebridProvider, message: Message, url: str):
    status = await message.reply_text("📋 Reading the controlc paste...")
    try:
        paste_links = await get_paste_links(http, url)
    except Exception:
        log.exception("Error reading paste %s", url)
        await safe_edit(status, "❌ Could not read the controlc paste.")
        return
    if not paste_links:
        await safe_edit(status, "❌ The paste contains no links.")
        return
    await unlock_many(provider, message, status, paste_links, "Paste processed", "📋")


async def handle_filecrypt(
    provider: DebridProvider,
    message: Message,
    url: str,
    password: str | None,
    *,
    index: int = 1,
    total: int = 1,
):
    prefix = f"({index}/{total}) " if total > 1 else ""
    status = await message.reply_text(
        f"🔐 {prefix}Opening filecrypt folder...\n"
        "__(If there's a captcha, Chromium + uBlock opens; once solved, cookies are saved "
        "so you don't have to repeat it. May take a minute.)__"
    )
    try:
        folder_links = await get_folder_links(http, url, password)
    except PasswordRequired as exc:
        await safe_edit(
            status,
            f"🔑 {exc}.\nSend me the link again, followed by the password:\n"
            "`https://filecrypt.cc/Container/XXXX.html mypassword`",
        )
        return
    except CaptchaRequired as exc:
        await safe_edit(
            status,
            f"🤖 I couldn't get past the filecrypt captcha.\n{exc}\n\n"
            "Open it in your browser (with adblock) and send me the links.",
        )
        return
    except FilecryptError as exc:
        await safe_edit(status, f"❌ {exc}")
        return
    except Exception:
        log.exception("Error reading filecrypt %s", url)
        await safe_edit(status, "❌ Could not read the filecrypt folder.")
        return
    await unlock_many(provider, message, status, folder_links, "Folder processed", "🔐")


# ---------------------------------------------------------------- torrents

async def find_existing_torrent(provider: DebridProvider, magnet: str | None):
    """The torrent with this magnet's infohash if the service already has it (and it didn't fail)."""
    info_hash = search_mod._hash_from_magnet(magnet) if magnet else None
    if not info_hash:
        return None
    try:
        for info in await provider.list_torrents():
            if info.hash == info_hash and info.status != "error":
                return info
    except Exception:
        log.debug("Could not check for duplicates", exc_info=True)
    return None


async def start_torrent(
    provider: DebridProvider,
    message: Message,
    *,
    magnet: str | None = None,
    raw: bytes | None = None,
    filename: str | None = None,
) -> bool:
    status = await message.reply_text(f"🧲 Adding torrent to {provider.name}...")
    existing = await find_existing_torrent(provider, magnet)
    if existing:  # same infohash already in the account: reuse it instead of adding again
        if hasattr(provider, "claim_existing"):
            provider.claim_existing(existing.id, existing)  # admins may be reusing someone else's
        spawn(
            monitor_torrent(
                provider, status, existing.id, note=f"♻️ Already on {provider.name}, reusing it.\n"
            )
        )
        return True
    try:
        if magnet:
            torrent_id = await provider.add_magnet(magnet)
        else:
            torrent_id = await provider.add_torrent_file(raw, filename or "upload.torrent")
    except DebridError as exc:
        await safe_edit(status, f"❌ {exc}")
        return False
    except Exception:
        log.exception("Error adding torrent")
        await safe_edit(status, "❌ Unexpected error adding the torrent.")
        return False
    spawn(monitor_torrent(provider, status, torrent_id))
    return True


async def notify(status: Message, kind: str, name: str, uid: int | None = None) -> None:
    """Optional push notification (a new message pings the phone; edits don't). Off by default.
    The preference is the user's (`uid`); the chat id only stands in for it in a private chat."""
    try:
        if settings_mod.get(status.chat.id if uid is None else uid, f"notify_{kind}"):
            icon = "✅" if kind == "ready" else "❌"
            await status.reply_text(f"{icon} **{name[:120]}** is {'ready' if kind == 'ready' else 'not available (failed)'}.")
    except Exception:
        log.debug("notification failed", exc_info=True)


async def monitor_torrent(
    provider: DebridProvider,
    status: Message,
    torrent_id: str,
    *,
    skip_select: bool = False,
    note: str = "",
):
    last_text = ""
    # groups allow far fewer edits per minute: poll (and so edit) half as often there
    poll = 20 if groups_mod.is_group_chat(getattr(status, "chat", None)) else 10
    deadline = time.monotonic() + 3 * 3600
    while time.monotonic() < deadline:
        if (provider.slug, str(torrent_id)) in cancelled_torrents:
            await safe_edit(status, "🚫 Cancelled.")
            return
        try:
            info = await provider.torrent_info(torrent_id)
        except DebridError as exc:
            if (provider.slug, str(torrent_id)) in cancelled_torrents:
                await safe_edit(status, "🚫 Cancelled.")
            else:
                await safe_edit(status, f"❌ {exc}")
            return
        except Exception:
            log.exception("Error querying torrent %s", torrent_id)
            await asyncio.sleep(15)
            continue

        if info.status == "error":
            await safe_edit(status, f"❌ Torrent error: {info.detail or 'unknown'}")
            await notify(status, "failed", info.name, getattr(provider, "uid", None))
            return

        if info.needs_file_selection or info.status == "select":
            files = list(info.files or [])
            already_chosen = skip_select or any(item.selected for item in files)
            if already_chosen:
                text = (
                    f"🧲 **{info.name}**\n"
                    f"⬇️ Files selected, waiting for {provider.name}…"
                )
                if text != last_text:
                    await safe_edit(status, text)
                    last_text = text
                await asyncio.sleep(3)
                continue
            if not files:
                text = (
                    f"🧲 **{info.name}**\n"
                    "⏳ Converting magnet, waiting for the file list…\n"
                    f"{provider.name}"
                )
                if text != last_text:
                    await safe_edit(status, text)
                    last_text = text
                await asyncio.sleep(5)
                continue
            if len(files) == 1:
                try:
                    await provider.select_torrent_files(torrent_id, [files[0].id])
                except DebridError as exc:
                    await safe_edit(status, f"❌ {exc}")
                    return
                skip_select = True
                await asyncio.sleep(2)
                continue
            await show_select_picker(provider, status, torrent_id, info.name, files)
            return

        if info.status == "ready":
            await offer_ready_files(provider, status, torrent_id, info)
            await notify(status, "ready", info.name, getattr(provider, "uid", None))
            return

        text = (
            f"{note}"
            f"🧲 **{info.name}**\n"
            f"`[{progress_bar(info.progress)}]` {info.progress:.1f}%\n"
            f"Status: {info.detail or info.status} · {provider.name}"
        )
        speed_eta = " · ".join(
            part
            for part in (dlqueue.format_speed(info.speed), f"ETA {dlqueue.format_eta(info.eta)}" if info.eta else "")
            if part
        )
        if speed_eta:
            text += f"\n⚡ {speed_eta}"
        if text != last_text:
            await safe_edit(status, text)
            last_text = text
        await asyncio.sleep(poll)

    await safe_edit(status, "⏰ Timed out. Use /torrents to check the status.")


def smart_total(picker_token: str) -> list[TorrentFile]:
    picker = pending_pickers.get(picker_token)
    return picker.all_files if picker else []


def _cap_picker_files(files: list[TorrentFile]) -> list[TorrentFile]:
    return files[:MAX_PICKER_FILES]


async def show_select_picker(
    provider: DebridProvider,
    message: Message,
    torrent_id: str,
    name: str,
    files: list[TorrentFile],
):
    files = _cap_picker_files(files)
    picker = TorrentPicker(
        slug=provider.slug,
        torrent_id=torrent_id,
        name=name,
        files=files,
        mode="select",
        selected=default_selected(files),
    )
    token = remember_picker(picker)
    await safe_edit(
        message,
        picker_text(picker, provider.name),
        reply_markup=picker_keyboard(token, picker),
    )


async def offer_ready_files(
    provider: DebridProvider, status: Message, torrent_id: str, info
):
    files: list[TorrentFile] = []
    try:
        files = list(info.files) if info.files else await provider.torrent_files(torrent_id)
    except DebridError:
        files = []
    if any(item.selected for item in files):
        files = [item for item in files if item.selected]
    if any(item.url for item in files):
        files = [item for item in files if item.url] or files
    files = _cap_picker_files(files)
    smart = fileselect.select_main(files, info.name) if len(files) > 1 else None

    if not files:
        try:
            links = await provider.torrent_links(torrent_id)
        except DebridError as exc:
            await safe_edit(status, f"❌ {exc}")
            return
        if not links:
            await safe_edit(status, "❌ The torrent produced no links.")
            return
        if len(links) == 1:
            token = remember(links[0], provider)
            await safe_edit(
                status,
                describe(links[0], provider.name),
                reply_markup=action_keyboard(token),
            )
            return
        files = [
            TorrentFile(id=str(i), name=link.filename, size=link.size, url=link.url)
            for i, link in enumerate(links)
        ]
        picker = TorrentPicker(
            slug=provider.slug,
            torrent_id=torrent_id,
            name=info.name,
            files=_cap_picker_files(files),
            mode="ready",
        )
        picker.links = {item.id: link for item, link in zip(picker.files, links)}
        token = remember_picker(picker)
        await safe_edit(
            status,
            picker_text(picker, provider.name),
            reply_markup=picker_keyboard(token, picker),
        )
        return

    full_picker_token = ""
    note = ""
    if smart and smart.main:
        main = [files[i] for i in smart.main]
        full = TorrentPicker(
            slug=provider.slug,
            torrent_id=torrent_id,
            name=info.name,
            files=files,
            mode="ready",
            all_files=files,
            main_files=main,
            suggested={f.id for f in main},
        )
        if smart.single:
            # one clear main file: straight to its link; everything else stays one tap away
            full_picker_token = remember_picker(full)
            note = f"🎯 Main file picked automatically ({smart.reason})."
            files = main
        elif smart.confident:
            full.files, full.main_only = main, True
            full.note = f"🎯 {len(main)} main files picked automatically ({smart.reason})."
            full.suggested = set()
            token = remember_picker(full)
            await safe_edit(
                status, picker_text(full, provider.name), reply_markup=picker_keyboard(token, full)
            )
            return
        else:
            full.note = f"⚠️ Not sure which file is the main one ({smart.reason}). ⭐ = my suggestion."
            token = remember_picker(full)
            await safe_edit(
                status, picker_text(full, provider.name), reply_markup=picker_keyboard(token, full)
            )
            return

    if len(files) == 1:
        await safe_edit(status, f"✅ **{info.name}**\nCompleted, generating link...")
        try:
            link = await provider.torrent_file_link(torrent_id, files[0])
        except DebridError as exc:
            await safe_edit(status, f"❌ {exc}")
            return
        except Exception:
            log.exception("Error generating torrent link %s", torrent_id)
            await safe_edit(status, "❌ Could not generate the file link.")
            return
        token = remember(link, provider)
        keyboard = action_keyboard(token)
        if full_picker_token:
            keyboard.inline_keyboard.append(
                [
                    InlineKeyboardButton(
                        f"📂 Show all {len(smart_total(full_picker_token))} files",
                        callback_data=f"tf:{full_picker_token}:showall",
                    )
                ]
            )
        await safe_edit(
            status,
            describe(link, provider.name) + (f"\n\n{note}" if note else ""),
            reply_markup=keyboard,
        )
        return

    picker = TorrentPicker(
        slug=provider.slug,
        torrent_id=torrent_id,
        name=info.name,
        files=files,
        mode="ready",
    )
    token = remember_picker(picker)
    await safe_edit(
        status,
        picker_text(picker, provider.name),
        reply_markup=picker_keyboard(token, picker),
    )


async def present_torrent_picker(
    provider: DebridProvider, message: Message, torrent_id: str
):
    info = await provider.torrent_info(torrent_id)
    if info.needs_file_selection or info.status == "select":
        files = list(info.files or [])
        if not files:
            files = await provider.torrent_files(torrent_id)
        if not files:
            await safe_edit(
                message,
                f"⏳ **{info.name}**\nNo file list yet. Press refresh.",
            )
            return
        if len(files) == 1:
            await safe_edit(
                message,
                f"🧲 **{info.name}**\n1 file, starting download on {provider.name}...",
            )
            await provider.select_torrent_files(torrent_id, [files[0].id])
            spawn(monitor_torrent(provider, message, torrent_id, skip_select=True))
            return
        await show_select_picker(provider, message, torrent_id, info.name, files)
        return
    if info.status == "ready":
        await offer_ready_files(provider, message, torrent_id, info)
        return
    await safe_edit(
        message,
        f"🧲 **{info.name}** is not ready yet "
        f"({info.detail or info.status}, {info.progress:.0f}%).",
    )


async def send_link_cards(
    message: Message, provider: DebridProvider, links: list[UnrestrictedLink]
):
    for link in links[:MAX_TORRENT_FILES]:
        token = remember(link, provider)
        await message.reply_text(
            describe(link, provider.name), reply_markup=action_keyboard(token)
        )
    if len(links) > MAX_TORRENT_FILES:
        await message.reply_text(
            f"… and {len(links) - MAX_TORRENT_FILES} more file(s) on the {provider.name} website."
        )


async def send_torrent_file_card(
    message: Message,
    provider: DebridProvider,
    picker: TorrentPicker,
    torrent_file: TorrentFile,
):
    wait = await message.reply_text(f"⏳ Preparing **{torrent_file.name}**...")
    try:
        if torrent_file.id in picker.links:
            link = picker.links[torrent_file.id]
        else:
            link = await provider.torrent_file_link(picker.torrent_id, torrent_file)
            picker.links[torrent_file.id] = link
    except DebridError as exc:
        await safe_edit(wait, f"❌ **{torrent_file.name}**\n{exc}")
        return
    except Exception:
        log.exception("Error generating link for %s", torrent_file.name)
        await safe_edit(wait, f"❌ Could not generate the link for **{torrent_file.name}**.")
        return
    token = remember(link, provider)
    await safe_edit(
        wait, describe(link, provider.name), reply_markup=action_keyboard(token)
    )


# ---------------------------------------------------------------- callbacks

@app.on_callback_query()
async def on_callback(client: Client, query: CallbackQuery):
    action, _, value = query.data.partition(":")

    if action in accessctl.ACTIONS:  # confirm a username change / authorize or leave a group
        await accessctl.handle_callback(client, query, action, value)
        return

    if action in adminbot.ACCESS_ACTIONS:  # request access / approve / reject / admin panels
        await adminbot.handle_callback(client, query, action, value)
        return

    me = query.from_user
    chat = getattr(query.message, "chat", None)
    in_group = groups_mod.is_group_chat(chat)
    # Access is re-checked on EVERY button press, so a revocation applies to menus that are already open.
    if in_group:
        if not groups_mod.group_allowed(chat.id, cfg.group_support, users.group_authorized):
            await query.answer("This bot is not enabled in this group.", show_alert=True)
            return
        if not users.authorize_member(me.id, me.username, me.first_name):  # never bootstraps an admin
            await query.answer("You don't have access to DebriBot. Ask for it in the group.", show_alert=True)
            return
    elif not users.authorize_private(me.id, me.username, me.first_name):
        await query.answer("🔒 Private access is disabled. Please return to the official group.", show_alert=True)
        return
    if in_group:
        last_group[me.id] = (chat.id, query.message.id)

    if action == "xc":  # 🚫 Cancel on a running download/upload
        await handle_cancel_callback(query, value)
        return

    if action == "noop":  # page indicator, does nothing
        await query.answer()
        return

    # In a group every button belongs to the member its message was produced for.
    verdict = groups_mod.check_callback(action, value, me.id, query.message)
    if not verdict.ok:
        log.info("group callback %s refused for %s in %s: %s", action, me.id, chat.id, verdict.reason)
        await query.answer(verdict.text, show_alert=True)
        return

    if action == "tf":
        await handle_torrent_picker(query, value)
        return

    if action in ("ts", "tsp", "tso", "tcat", "tcd", "tsh"):
        await handle_search_callback(query, action, value)
        return

    if action in ("mn", "st"):
        await handle_menu_callback(query, action, value)
        return

    if action in ("tmi", "tms", "tmx", "tmp", "tmq", "tmb"):
        await handle_media_callback(query, action, value)
        return

    if action in ("lbp", "lbs", "lbc", "lbo", "lbb", "lbr"):
        await handle_library_callback(query, action, value)
        return

    if action in ("qx", "qxok", "qr", "qc", "qrf"):
        await handle_queue_callback(query, action, value)
        return

    if action in ("tor", "torlist", "torlinks", "torre", "tordel", "tordelok", "torfiles"):
        await handle_torrent_callback(query, action, value)
        return

    if action == "svc":
        if value not in providers:
            await query.answer("Service not available.", show_alert=True)
            return
        user_service[query.from_user.id] = value
        await query.answer(f"Active service: {providers[value].name}")
        try:
            await query.message.edit_reply_markup(service_keyboard(query.from_user.id))
        except MessageNotModified:
            pass
        return

    # yq:token:quality_key — yt-dlp quality menu
    if action == "yq":
        token, _, qkey = value.partition(":")
        media = pending_ytdlp.get(token)
        if not media:
            await query.answer("This menu has expired, send the link again.", show_alert=True)
            return
        option = next((o for o in media.options if o.key == qkey), None)
        if not option:
            await query.answer("Quality not available.", show_alert=True)
            return
        await query.answer(option.label)
        link = ytdlp_mod.link_from_probe(media, option)
        # keep the probe in case the user wants to go back… but simplify:
        # move on to Link/File and release the quality menu
        pending_ytdlp.pop(token, None)
        action_token = remember(link, YTDLP_PROVIDER)
        back_rows = action_keyboard(action_token).inline_keyboard
        # button to reopen qualities if the probe still… we already deleted it; re-probing is expensive
        await safe_edit(
            query.message,
            describe(link, YTDLP_PROVIDER) + f"\n\n✅ Quality: **{option.label}**",
            reply_markup=InlineKeyboardMarkup(back_rows),
        )
        return

    # aq:token:stream_id — AllDebrid streaming quality menu
    if action == "aq":
        token, _, stream_key = value.partition(":")
        probe = pending_ad_streams.get(token)
        if not probe:
            await query.answer(
                "This menu has expired, send the link again.", show_alert=True
            )
            return
        # restore the id in case ":" was substituted when creating the button
        option = next(
            (o for o in probe.streams if o.id == stream_key or o.id.replace(":", "_") == stream_key),
            None,
        )
        if not option:
            await query.answer("Quality not available.", show_alert=True)
            return
        ad = providers.get(AllDebrid.slug)
        if not isinstance(ad, AllDebrid):
            await query.answer("AllDebrid is not configured.", show_alert=True)
            return
        await query.answer(option.label)
        await safe_edit(
            query.message,
            describe_ad_streams(probe)
            + f"\n\n⏳ Generating **{option.label}**…",
        )
        try:
            link = await ad.select_stream(
                probe.unlock_id,
                option.id,
                filename=probe.filename,
                host=probe.host or "stream",
            )
        except DebridError as exc:
            await safe_edit(
                query.message,
                describe_ad_streams(probe) + f"\n\n❌ {exc}",
                reply_markup=ad_stream_keyboard(token, probe),
            )
            return
        pending_ad_streams.pop(token, None)
        action_token = remember(link, ad.name)
        await safe_edit(
            query.message,
            describe(link, ad.name) + f"\n\n✅ Quality: **{option.label}**",
            reply_markup=action_keyboard(action_token),
        )
        return

    if action in ("link", "file", "drip"):
        entry = pending.get(value)
        if not entry:
            await query.answer("This link has expired, send it again.", show_alert=True)
            return
        if pending_owner.get(value, query.from_user.id) != query.from_user.id:
            await query.answer("This link belongs to another user.", show_alert=True)
            return
        link, provider_name = entry
        is_ytdlp = provider_name == YTDLP_PROVIDER or link.via == "ytdlp"

        if action == "link":
            await query.answer()
            # In a group the link is posted right there, tagging the member it was made for.
            head = describe(link, provider_name) + for_line(query.message.chat, query.from_user)
            if is_ytdlp:
                if link_proxy:
                    await safe_edit(
                        query.message,
                        head
                        + f"\n\n🔗 [Download]({public_url(link)})\n\n"
                        "__The relay resolves the temporary URL when the download starts. "
                        "For HLS/DASH use 📤 File or 💧 DripFiles.__",
                    )
                    return
                await safe_edit(query.message, head + "\n\n🎬 Getting direct URL...")
                try:
                    direct = await ytdlp_mod.stream_url(
                        link.url, ytdlp_format(link)
                    )
                except ytdlp_mod.YtDlpError as exc:
                    await safe_edit(
                        query.message,
                        head
                        + f"\n\n❌ No usable direct URL: {exc}\n"
                        "Try the **📤 File** or **💧 DripFiles** option.",
                    )
                    return
                await safe_edit(
                    query.message,
                    head
                    + f"\n\n🔗 [Download]({direct})\n\n"
                    "__Temporary platform URL; it may expire. "
                    "For HLS/DASH use 📤 File or 💧 DripFiles.__",
                )
                return
            await safe_edit(query.message, head + f"\n\n🔗 [Download]({public_url(link)})")
            return

        if action == "drip":
            if not cfg.dripfiles:
                await query.answer("DripFiles is disabled.", show_alert=True)
                return
            if link.size and link.size > dripfiles_mod.MAX_SIZE:
                await query.answer()
                await safe_edit(
                    query.message,
                    describe(link, provider_name)
                    + f"\n\n❌ The estimated size ({human_size(link.size)}) exceeds "
                    "the DripFiles free limit (2 GB).",
                )
                return
            await query.answer("Uploading to DripFiles...")
            try:
                await query.message.edit_reply_markup(None)
            except Exception:
                pass
            spawn(
                transfer_to_dripfiles(
                    query.message,
                    link,
                    session=session_for(provider_name),
                    via_ytdlp=is_ytdlp,
                    owner_id=query.from_user.id,
                )
            )
            return

        # action == "file"
        if not is_ytdlp:  # buttons from before it was removed
            await query.answer(
                "📤 File was removed. Use 🔗 Link: your browser downloads straight from the service.",
                show_alert=True,
            )
            return
        if link.size and link.size > MAX_TG_SIZE:
            await query.answer()
            size_note = (
                f"\n\n❌ Exceeds Telegram's 2 GB limit."
                if not is_ytdlp
                else f"\n\n❌ The estimated size ({human_size(link.size)}) exceeds the "
                "Telegram 2 GB limit."
            )
            if is_ytdlp:
                await safe_edit(query.message, describe(link, provider_name) + size_note)
            else:
                await safe_edit(
                    query.message,
                    describe(link, provider_name)
                    + size_note
                    + f"\n🔗 [Download]({public_url(link)})",
                )
            return

        await query.answer("Preparing the transfer...")
        try:
            await query.message.edit_reply_markup(None)
        except Exception:
            pass
        spawn(
            transfer(
                client,
                query.message,
                link,
                session=session_for(provider_name),
                via_ytdlp=is_ytdlp,
                owner_id=query.from_user.id,
            )
        )


async def handle_torrent_callback(query: CallbackQuery, action: str, value: str):
    slug, _, torrent_id = value.partition(":")
    provider = scoped_provider(slug, query.from_user.id)  # every torrent id is ownership-checked
    if not provider:
        await query.answer("That service is no longer configured.", show_alert=True)
        return

    chat_id = query.from_user.id  # view state is per member (a group chat is shared by many)
    try:
        if action == "torlist":
            await query.answer()
            # torlist:slug[:page:filter]; without them ("Back") restores the latest ones
            page_s, _, flt = torrent_id.partition(":")
            if page_s:
                page, flt = int(page_s), flt or "all"
            else:
                page, flt = torrents_view_state.get(chat_id, (0, "all"))
            text, keyboard = await torrents_list_view(provider, chat_id, page, flt)
            await safe_edit(query.message, text, reply_markup=keyboard)

        elif action == "tor":
            await query.answer()
            text, keyboard = await torrent_detail_view(provider, torrent_id)
            await safe_edit(query.message, text, reply_markup=keyboard)

        elif action == "torfiles":
            await query.answer()
            await present_torrent_picker(provider, query.message, torrent_id)

        elif action == "torlinks":
            # old buttons: same flow as the ready picker
            await query.answer()
            await present_torrent_picker(provider, query.message, torrent_id)

        elif action == "torre":
            new_id = await retry_torrent(provider, await provider.torrent_info(torrent_id))
            await query.answer("♻️ Torrent restarted.")
            if new_id != torrent_id:  # re-added under a new id: follow it
                spawn(monitor_torrent(provider, query.message, new_id))
                return
            text, keyboard = await torrent_detail_view(provider, torrent_id)
            await safe_edit(query.message, text, reply_markup=keyboard)

        elif action == "tordel":
            await query.answer()
            keyboard = InlineKeyboardMarkup(
                [
                    [
                        InlineKeyboardButton(
                            "⚠️ Yes, delete", callback_data=f"tordelok:{slug}:{torrent_id}"
                        ),
                        InlineKeyboardButton(
                            "Cancel", callback_data=f"tor:{slug}:{torrent_id}"
                        ),
                    ]
                ]
            )
            try:
                await query.message.edit_reply_markup(keyboard)
            except MessageNotModified:
                pass

        elif action == "tordelok":
            await provider.delete_torrent(torrent_id)
            await query.answer("🗑 Torrent deleted.")
            page, flt = torrents_view_state.get(chat_id, (0, "all"))
            text, keyboard = await torrents_list_view(provider, chat_id, page, flt)
            await safe_edit(query.message, text, reply_markup=keyboard)

    except DebridError as exc:
        await query.answer(str(exc)[:190], show_alert=True)
    except Exception:
        log.exception("Error in torrent callback %s", query.data)
        await query.answer("❌ Unexpected error.", show_alert=True)


async def handle_torrent_picker(query: CallbackQuery, value: str):
    token, _, rest = value.partition(":")
    picker = pending_pickers.get(token)
    if not picker:
        await query.answer(
            "This menu has expired. Use /torrents or send the torrent again.",
            show_alert=True,
        )
        return
    provider = scoped_provider(picker.slug, query.from_user.id)
    if not provider:
        await query.answer("That service is no longer configured.", show_alert=True)
        return

    cmd, _, arg = rest.partition(":")

    async def refresh():
        await safe_edit(
            query.message,
            picker_text(picker, provider.name),
            reply_markup=picker_keyboard(token, picker),
        )

    try:
        if cmd == "t":
            idx = int(arg)
            if not 0 <= idx < len(picker.files):
                await query.answer()
                return
            if idx in picker.selected:
                picker.selected.discard(idx)
            else:
                picker.selected.add(idx)
            await query.answer()
            await refresh()
            return

        if cmd == "p":
            picker.page = int(arg)
            await query.answer()
            await refresh()
            return

        if cmd in ("showall", "main") and picker.mode == "ready":
            if cmd == "showall":
                picker.files, picker.main_only = picker.all_files, False
                if not picker.suggested:
                    picker.suggested = {f.id for f in picker.main_files}
                picker.note = "⭐ = auto-detected main file(s)." if picker.suggested else ""
            else:
                picker.files, picker.main_only, picker.suggested = picker.main_files, True, set()
                picker.note = f"🎯 {len(picker.main_files)} main file(s)."
            picker.page = 0
            await query.answer()
            await refresh()
            return

        if cmd == "all":
            picker.selected = set(range(len(picker.files)))
            await query.answer("All")
            await refresh()
            return

        if cmd == "vid":
            videos = {i for i, f in enumerate(picker.files) if _is_main_video(f)}
            if not videos:
                await query.answer("There are no videos in this torrent.", show_alert=True)
                return
            picker.selected = videos
            await query.answer("Videos")
            await refresh()
            return

        if cmd == "none":
            picker.selected.clear()
            await query.answer("None")
            await refresh()
            return

        if cmd == "go":
            if picker.mode != "select":
                await query.answer()
                return
            if not picker.selected:
                await query.answer("Pick at least one file.", show_alert=True)
                return
            ids = [picker.files[i].id for i in sorted(picker.selected)]
            n = len(ids)
            size = sum((picker.files[i].size or 0) for i in picker.selected)
            size_s = f" · {human_size(size)}" if size else ""
            await query.answer("Downloading...")
            await safe_edit(
                query.message,
                f"🧲 **{picker.name}**\n"
                f"⬇️ {n} file(s) selected{size_s}\n"
                f"Starting download on {provider.name}...",
            )
            try:
                await provider.select_torrent_files(picker.torrent_id, ids)
            except DebridError as exc:
                await safe_edit(query.message, f"❌ {exc}")
                return
            spawn(monitor_torrent(provider, query.message, picker.torrent_id, skip_select=True))
            return

        if cmd == "f":
            if picker.mode != "ready":
                await query.answer()
                return
            idx = int(arg)
            if not 0 <= idx < len(picker.files):
                await query.answer("Invalid file.", show_alert=True)
                return
            torrent_file = picker.files[idx]
            await query.answer(torrent_file.name[:180])
            await send_torrent_file_card(query.message, provider, picker, torrent_file)
            return

        if cmd == "dump":
            await query.answer("Generating links...")
            await safe_edit(query.message, f"📂 Generating links for **{picker.name}**...")
            try:
                if picker.main_only:  # only the auto-detected main files, not NFO/samples
                    links = [
                        await provider.torrent_file_link(picker.torrent_id, f)
                        for f in picker.files[:MAX_TORRENT_FILES]
                    ]
                else:
                    links = await provider.torrent_links(picker.torrent_id)
            except DebridError as exc:
                await safe_edit(
                    query.message,
                    picker_text(picker, provider.name) + f"\n\n❌ {exc}",
                    reply_markup=picker_keyboard(token, picker),
                )
                return
            if not links:
                await safe_edit(
                    query.message,
                    picker_text(picker, provider.name)
                    + "\n\n❌ The torrent produced no links.",
                    reply_markup=picker_keyboard(token, picker),
                )
                return
            await send_link_cards(query.message, provider, links)
            extra = (
                f" (first {MAX_TORRENT_FILES})"
                if len(links) > MAX_TORRENT_FILES
                else ""
            )
            await safe_edit(
                query.message,
                picker_text(picker, provider.name)
                + f"\n\n📦 {len(links)} file(s){extra} sent below.",
                reply_markup=picker_keyboard(token, picker),
            )
            return

        await query.answer()
    except ValueError:
        await query.answer()
    except Exception:
        log.exception("Error in torrent picker %s", query.data)
        await query.answer("❌ Unexpected error.", show_alert=True)


# ---------------------------------------------------------------- transferencia

async def begin_job(progress: Message, user_id: int) -> str:
    """Make the running transfer cancellable: a 🚫 Cancel button on its progress message."""
    token = uuid.uuid4().hex[:10]
    xfer_jobs[token] = (asyncio.current_task(), user_id)
    xfer_chat[token] = progress.chat.id
    markup = InlineKeyboardMarkup([[InlineKeyboardButton("🚫 Cancel", callback_data=f"xc:{token}")]])
    progress_markup[(progress.chat.id, progress.id)] = markup
    try:
        await progress.edit_reply_markup(markup)
    except Exception:
        log.debug("could not attach the cancel button", exc_info=True)
    return token


def end_job(progress: Message, token: str | None) -> None:
    """Call before the final message so it is not edited back into having a Cancel button."""
    if token:
        xfer_jobs.pop(token, None)
        xfer_chat.pop(token, None)
    progress_markup.pop((progress.chat.id, progress.id), None)


async def handle_cancel_callback(query: CallbackQuery, token: str) -> None:
    job = xfer_jobs.get(token)
    if not job or job[0].done():
        await query.answer("Nothing to cancel: it already finished.", show_alert=True)
        return
    task, owner = job
    if query.from_user.id != owner and not users.is_admin(query.from_user.id):
        await query.answer("This download belongs to another user.", show_alert=True)
        return
    await query.answer("Cancelling…")
    task.cancel()


async def transfer(
    client: Client,
    message: Message,
    link: UnrestrictedLink,
    session: aiohttp.ClientSession | None = None,
    via_ytdlp: bool = False,
    raw: bool = False,
    autoname: bool = False,
    owner_id: int | None = None,
):
    progress = await message.reply_text("⬇️ Downloading...")
    # The owner is the user, not the chat: in a group the chat id belongs to nobody in particular.
    owner_id = message.chat.id if owner_id is None else owner_id
    # yt-dlp runs in a worker thread that a cancel could not stop, so it gets no Cancel button
    job = None if via_ytdlp else await begin_job(progress, owner_id)
    path = None
    try:
        path, link = await materialize_download(
            link, progress, session=session, via_ytdlp=via_ytdlp, raw=raw, autoname=autoname
        )
        await upload_to_telegram(client, message.chat.id, path, link, progress, tag_for(message.chat, owner_id))
        end_job(progress, job)
        await progress.delete()
    except asyncio.CancelledError:
        end_job(progress, job)
        await safe_edit(progress, "🚫 Cancelled. Nothing was kept.")
    except FileTooLarge as exc:
        end_job(progress, job)
        extra = ""
        if not via_ytdlp:
            extra = f"\n🔗 [Download]({public_url(link)})"
            tag = tag_for(message.chat, owner_id)
            if tag:
                extra += f"\n👤 For {tag}"
        await safe_edit(
            progress,
            f"❌ The file is {human_size(exc.size)} and exceeds the 2 GB limit."
            + extra,
        )
    except ytdlp_mod.YtDlpError as exc:
        end_job(progress, job)
        await safe_edit(progress, f"❌ yt-dlp: {exc}")
    except aiohttp.ClientResponseError as exc:
        end_job(progress, job)
        log.info("The server responded %s while downloading %s", exc.status, link.filename)
        await safe_edit(progress, f"❌ The server responded with HTTP {exc.status}")
    except aiohttp.ClientError as exc:
        end_job(progress, job)
        log.info("Network failure downloading %s: %s", link.filename, exc)
        await safe_edit(progress, f"❌ Network error: {exc}")
    except Exception as exc:
        end_job(progress, job)
        log.exception("Error transferring %s", link.filename)
        await safe_edit(progress, f"❌ Transfer error: {exc}")
    finally:
        end_job(progress, job)
        if path and os.path.exists(path):
            os.remove(path)


async def materialize_download(
    link: UnrestrictedLink,
    progress: Message,
    *,
    session: aiohttp.ClientSession | None = None,
    via_ytdlp: bool = False,
    raw: bool = False,
    autoname: bool = False,
) -> tuple[str, UnrestrictedLink]:
    """Downloads the file to disk (debrid/direct or yt-dlp) and adjusts the name."""
    if via_ytdlp:
        path = await download_with_ytdlp(link, progress)
    else:
        path = await download_file(
            link,
            progress,
            session=session or debrid_http,
            allow_html=raw,
            # wget mode identifies as wget when downloading too, not just when probing
            user_agent=WGET_USER_AGENT if raw else None,
            name_from_response=autoname,
        )
    final_name = os.path.basename(path)
    if (via_ytdlp or autoname) and final_name and final_name != link.filename:
        display = re.sub(r"^[0-9a-f]{8}_", "", final_name, count=1)
        link = UnrestrictedLink(
            url=link.url,
            filename=display or link.filename,
            host=link.host,
            size=link.size,
            via=link.via,
            format_selector=link.format_selector,
        )
    return path, link


def _dripfiles_message(link: UnrestrictedLink, size: int | None = None) -> str:
    """Builds the message/description for the DripFiles free API."""
    template = cfg.dripfiles_message or "{filename}"
    try:
        return template.format(
            filename=link.filename or "file",
            host=link.host or "—",
            size=human_size(size if size is not None else (link.size or 0)),
        ).strip()
    except (KeyError, ValueError) as exc:
        log.warning("Invalid DRIPFILES_MESSAGE (%s); using only the name", exc)
        return link.filename or "file"


async def transfer_to_dripfiles(
    message: Message,
    link: UnrestrictedLink,
    session: aiohttp.ClientSession | None = None,
    via_ytdlp: bool = False,
    owner_id: int | None = None,
):
    """Downloads the file and uploads it to DripFiles; returns the public link."""
    progress = await message.reply_text("⬇️ Downloading for DripFiles...")
    owner_id = message.chat.id if owner_id is None else owner_id
    job = None if via_ytdlp else await begin_job(progress, owner_id)
    path = None
    try:
        path, link = await materialize_download(
            link, progress, session=session, via_ytdlp=via_ytdlp
        )
        size = os.path.getsize(path)
        if size > dripfiles_mod.MAX_SIZE:
            raise FileTooLarge(size)

        last_edit = [0.0]

        def on_progress(uploaded: int, total: int) -> None:
            now = time.monotonic()
            if now - last_edit[0] < 3 and uploaded < total:
                return
            last_edit[0] = now
            if total:
                pct = min(99.0, uploaded * 100 / total)
                text = (
                    f"💧 Uploading to **DripFiles** · {link.filename}\n"
                    f"`[{progress_bar(pct)}]` {pct:.1f}% "
                    f"({human_size(uploaded)}/{human_size(total)})"
                )
            else:
                text = (
                    f"💧 Uploading to **DripFiles** · {link.filename}\n"
                    f"Uploaded: {human_size(uploaded)}"
                )
            spawn(safe_edit(progress, text))

        await safe_edit(
            progress,
            f"💧 Uploading to **DripFiles** · {link.filename}\nPreparing...",
        )
        drip_message = _dripfiles_message(link, size)
        result = await dripfiles_mod.upload_path(
            http,
            path,
            link.filename,
            message=drip_message,
            on_progress=on_progress,
        )
        url = result.get("url") or ""
        expires = result.get("expires_at")
        expire_note = ""
        if isinstance(expires, (int, float)) and expires > 0:
            # expires_at comes as unix time; free = ~2 days
            expire_note = "\n⏱ Expires in ~2 days (free plan)."
        msg_note = f"\n💬 {drip_message}" if drip_message else ""
        end_job(progress, job)
        final_text = (
            describe(link, "DripFiles") + f"\n\n💧 [Download from DripFiles]({url})" + msg_note + expire_note
        )
        # in a group the share link is posted there, tagging the member it was made for
        tag = tag_for(message.chat, owner_id)
        await safe_edit(progress, final_text + (f"\n\n👤 For {tag}" if tag else ""))
    except asyncio.CancelledError:
        end_job(progress, job)
        await safe_edit(progress, "🚫 Cancelled. Nothing was uploaded to DripFiles.")
    except FileTooLarge as exc:
        end_job(progress, job)
        await safe_edit(
            progress,
            f"❌ The file is {human_size(exc.size)} and exceeds the DripFiles "
            "free limit (2 GB).",
        )
    except dripfiles_mod.DripFilesError as exc:
        end_job(progress, job)
        await safe_edit(progress, f"❌ DripFiles: {exc}")
    except ytdlp_mod.YtDlpError as exc:
        end_job(progress, job)
        await safe_edit(progress, f"❌ yt-dlp: {exc}")
    except Exception as exc:
        end_job(progress, job)
        log.exception("Error uploading to DripFiles %s", link.filename)
        await safe_edit(progress, f"❌ Error uploading to DripFiles: {exc}")
    finally:
        end_job(progress, job)
        if path and os.path.exists(path):
            os.remove(path)


async def download_with_ytdlp(link: UnrestrictedLink, progress: Message) -> str:
    """Downloads with yt-dlp (supports HLS/DASH and video+audio merging)."""
    loop = asyncio.get_running_loop()
    last_edit = [0.0]
    # the hook runs in a thread: queue edits onto the bot's loop
    pending_update: list[tuple[int, int] | None] = [None]
    update_scheduled = [False]

    async def flush_progress():
        update_scheduled[0] = False
        data = pending_update[0]
        if not data:
            return
        downloaded, total = data
        now = time.monotonic()
        if now - last_edit[0] < 3:
            return
        last_edit[0] = now
        if total:
            pct = min(99.0, downloaded * 100 / total)
            text = (
                f"⬇️ yt-dlp · **{link.filename}**\n"
                f"`[{progress_bar(pct)}]` {pct:.1f}% "
                f"({human_size(downloaded)}/{human_size(total)})"
            )
        else:
            text = (
                f"⬇️ yt-dlp · **{link.filename}**\n"
                f"Downloaded: {human_size(downloaded)}"
            )
        await safe_edit(progress, text)

    def on_progress(downloaded: int, total: int) -> None:
        pending_update[0] = (downloaded, total)
        if update_scheduled[0]:
            return
        update_scheduled[0] = True
        loop.call_soon_threadsafe(lambda: spawn(flush_progress()))

    await safe_edit(progress, f"⬇️ yt-dlp · **{link.filename}**\nPreparing...")
    path = await ytdlp_mod.download(
        link.url,
        cfg.download_dir,
        format_selector=ytdlp_format(link),
        on_progress=on_progress,
        max_filesize=MAX_TG_SIZE,
    )
    if cfg.ytdlp_reencode_h264:
        try:
            if ytdlp_mod.needs_h264_reencode(path):
                await safe_edit(
                    progress,
                    f"🎬 Re-encoding to H.264 · **{link.filename}**\n"
                    "This may take a while (QuickTime/Mac compatible)…",
                )
            path = await ytdlp_mod.ensure_h264_aac(path)
        except ytdlp_mod.YtDlpError:
            if path and os.path.exists(path):
                try:
                    os.remove(path)
                except OSError:
                    pass
            raise
    size = os.path.getsize(path)
    if size > MAX_TG_SIZE:
        os.remove(path)
        raise FileTooLarge(size)
    return path


async def download_file(
    link: UnrestrictedLink,
    progress: Message,
    session: aiohttp.ClientSession | None = None,
    allow_html: bool = False,
    user_agent: str | None = None,
    name_from_response: bool = False,
) -> str:
    session = session or debrid_http
    os.makedirs(cfg.download_dir, exist_ok=True)
    last_edit = 0.0
    # with debrid_http the session decides (proxy and the service's own headers)
    headers = (
        {"User-Agent": user_agent or DIRECT_USER_AGENT} if session is http else None
    )
    async with session.get(link.url, headers=headers) as resp:
        resp.raise_for_status()
        # if the server serves HTML when downloading (anti-hotlink), abort;
        # in wget mode (allow_html) whatever arrives is saved, like wget would
        ctype = (resp.headers.get("Content-Type") or "").split(";")[0].strip().lower()
        if ctype in _PAGE_CONTENT_TYPES and not allow_html:
            raise DirectDownloadError(
                f"The server returned HTML instead of the file ({ctype})"
            )
        filename = link.filename
        if name_from_response:
            # the probe may have seen something different from the GET (HEAD ≠ GET on
            # some hosters): the one that delivers the bytes decides the file name
            filename = (
                filename_from_content_disposition(resp.headers.get("Content-Disposition"))
                or filename_from_url(str(resp.url))
                or link.filename
            )
            if "." not in filename:
                filename += extension_for(ctype)
        path = os.path.join(
            cfg.download_dir, f"{uuid.uuid4().hex[:8]}_{safe_filename(filename)}"
        )
        total = int(resp.headers.get("Content-Length") or 0) or (link.size or 0)
        if total > MAX_TG_SIZE:
            raise FileTooLarge(total)
        downloaded = 0
        try:
            with open(path, "wb") as fh:
                async for chunk in resp.content.iter_chunked(256 * 1024):
                    fh.write(chunk)
                    downloaded += len(chunk)
                    if downloaded > MAX_TG_SIZE:
                        raise FileTooLarge(downloaded)
                    now = time.monotonic()
                    if total and now - last_edit >= 3:
                        last_edit = now
                        pct = downloaded * 100 / total
                        await safe_edit(
                            progress,
                            f"⬇️ Downloading **{filename}**\n"
                            f"`[{progress_bar(pct)}]` {pct:.1f}% "
                            f"({human_size(downloaded)}/{human_size(total)})",
                        )
        except BaseException:  # cancelled, network error, too large: don't leave a partial file behind
            try:
                os.remove(path)
            except OSError:
                pass
            raise
    return path


async def upload_progress(current: int, total: int, progress: Message, last_edit: list):
    now = time.monotonic()
    if not total or now - last_edit[0] < 3:
        return
    last_edit[0] = now
    pct = current * 100 / total
    await safe_edit(
        progress,
        f"⬆️ Uploading...\n`[{progress_bar(pct)}]` {pct:.1f}% "
        f"({human_size(current)}/{human_size(total)})",
    )


async def upload_to_telegram(
    client: Client, chat_id: int, path: str, link: UnrestrictedLink, progress: Message, tag: str = ""
):
    await safe_edit(progress, "⬆️ Uploading to Telegram...")
    caption = f"📄 **{link.filename}**\n🌐 {link.host}" + (f"\n👤 For {tag}" if tag else "")
    last_edit = [0.0]
    kwargs = dict(caption=caption, progress=upload_progress, progress_args=(progress, last_edit))
    if path.lower().endswith((".mp4", ".mkv", ".mov", ".webm")):
        await client.send_video(chat_id, path, **kwargs)
    else:
        await client.send_document(chat_id, path, **kwargs)


# ---------------------------------------------------------------- arranque

def _masked_proxy(url: str) -> str:
    parsed = urlparse(url)
    if parsed.username or parsed.password:
        host = parsed.hostname + (f":{parsed.port}" if parsed.port else "")
        return f"{parsed.scheme}://***@{host}"
    return url


async def main():
    global http, debrid_http, providers
    timeout = aiohttp.ClientTimeout(total=None, connect=30, sock_read=300)
    http = aiohttp.ClientSession(timeout=timeout)
    if cfg.debrid_proxy:
        try:
            from aiohttp_socks import ProxyConnector
        except ImportError:
            raise SystemExit(
                "DEBRID_PROXY needs the aiohttp-socks package: pip install aiohttp-socks"
            )
        proxy_url = cfg.debrid_proxy
        if proxy_url.startswith("socks5h://"):
            # the library doesn't know the socks5h scheme: it's socks5 with remote DNS
            connector = ProxyConnector.from_url("socks5://" + proxy_url[10:], rdns=True)
        else:
            connector = ProxyConnector.from_url(proxy_url)
        debrid_http = aiohttp.ClientSession(connector=connector, timeout=timeout)
        log.info("Proxy for debrid services: %s", _masked_proxy(cfg.debrid_proxy))
    else:
        debrid_http = http
    global link_proxy
    if cfg.link_proxy:
        base_url = cfg.link_proxy_url
        if not base_url:
            # with no public URL configured, use the server's public IP
            base_url = f"http://{await detect_public_ip(http)}:{cfg.link_proxy_port}"
        link_proxy = LinkProxy(debrid_http, base_url)
        await link_proxy.start("0.0.0.0", cfg.link_proxy_port)
        log.info(
            "Link relay active on %s (port %d is open to the outside, keep that in mind)",
            link_proxy.base_url,
            cfg.link_proxy_port,
        )

    global webapp_server, webapp_tunnel_proc, webapp_base_url, webapp_direct_link
    webapp_direct_link = cfg.webapp_direct_link
    store.configure(cfg.state_file)
    users.configure(
        cfg.db_file,
        admins=cfg.admin_users,
        allowed=cfg.allowed_users,
        defaults={"active": cfg.limit_active, "daily": cfg.limit_daily,
                  "size": cfg.limit_size_gb, "search": cfg.limit_search_per_min},
        private=cfg.private_users,
        private_open=cfg.private_open,
        groups=cfg.group_allowed_chats,
    )
    imported = users.import_legacy(store.legacy_users())  # people who used the bot before multi-user
    if imported:
        log.info("Imported %d existing user(s) from %s", imported, cfg.state_file or "state.json")
    if cfg.search_sources and (cfg.webapp_url or cfg.webapp_tunnel):
        try:
            webapp_server = webapp_mod.WebApp(
                cfg.bot_token, pending_searches.get, webapp_add, webapp_search,
                queue_list=webapp_queue, queue_act=webapp_queue_action,
                allowed_users=cfg.allowed_users,
                is_authorized=users.may_use,
                library_list=webapp_library, library_open=webapp_library_open,
            )
            await webapp_server.start(cfg.webapp_host, cfg.webapp_port)
            if cfg.webapp_url:
                webapp_base_url = cfg.webapp_url
            else:
                webapp_tunnel_proc, webapp_base_url = await webapp_mod.start_tunnel(
                    cfg.webapp_port, cfg.cloudflared_path
                )
            if not webapp_base_url.startswith("https://"):
                raise webapp_mod.WebAppError("Telegram Mini Apps need an https:// URL")
            log.info("/search Mini App active at %s", webapp_base_url)
        except Exception as exc:  # the bot works fine without it
            log.warning("Mini App disabled: %s", exc)
            webapp_base_url = None
            if webapp_server:
                await webapp_server.stop()
                webapp_server = None

    global tmdb_client
    if cfg.tmdb_key:
        tmdb_client = tmdb_mod.Tmdb(http, cfg.tmdb_key, cfg.tmdb_base_url, cfg.tmdb_language)
        log.info("TMDB active (movie and series identification)")

    providers = build_providers(cfg, debrid_http)
    for rule_host, slug in cfg.host_rules:
        if slug not in providers:
            log.warning(
                "HOST_RULES: rule '%s:%s' points to an unconfigured service; ignored",
                rule_host,
                slug,
            )
    if cfg.ytdlp:
        if not ytdlp_mod.available():
            raise SystemExit(
                "YTDLP=true but yt-dlp is not installed. "
                "Install it with: pip install yt-dlp"
            )
        log.info(
            "yt-dlp active (format: %s, reencode_h264: %s)",
            cfg.ytdlp_format,
            cfg.ytdlp_reencode_h264,
        )
        if cfg.ytdlp_reencode_h264 and not ytdlp_mod.ffmpeg_available():
            log.warning(
                "YTDLP_REENCODE_H264=true but ffmpeg/ffprobe is not in PATH; "
                "re-encoding will fail when downloading. Install ffmpeg."
            )
    if cfg.dripfiles:
        log.info("DripFiles active (free API, no key)")
    if not providers and not cfg.ytdlp:
        raise SystemExit(
            "Configure at least one debrid API key "
            "(REALDEBRID_API_KEY, ALLDEBRID_API_KEY, …) or enable YTDLP=true"
        )
    # Torrents already in the shared account before multi-user support belong to the first admin
    # (the only person who could have added them); done once per service.
    first_admin = users.primary_admin()
    for slug, raw in providers.items():
        try:
            if first_admin is not None:
                claimed = users.claim_legacy(slug, await raw.list_all_torrents(), first_admin)
                if claimed:
                    log.info("%s: %d existing torrent(s) assigned to admin %s", slug, claimed, first_admin)
        except Exception as exc:  # retried on the next start (the flag is only set on success)
            log.warning("Could not assign existing %s torrents to the admin: %s", slug, exc)
    await app.start()
    # Telegram command menu (autocomplete when typing "/")
    base_commands = (
        [
            BotCommand("service", "Choose the active debrid service"),
            BotCommand("wget", "Download a URL as is and upload it here"),
            BotCommand("torrents", "Manage your torrents"),
            BotCommand("queue", "Active, queued, completed and failed downloads"),
            BotCommand("library", "Browse and search everything in your debrid"),
            BotCommand("settings", "Preferences: quality, size, cached only, notifications"),
            BotCommand("usage", "Your limits and usage"),
            BotCommand("menu", "Main menu"),
            *(
                [BotCommand("search", "Search torrents and add one to your debrid")]
                if cfg.search_sources
                else []
            ),
            BotCommand("help", "How to use the bot"),
        ]
    )
    await app.set_bot_commands(base_commands)
    if cfg.group_support:  # groups are the main interface: the same commands as a private chat
        try:
            await app.set_bot_commands(
                [BotCommand("start", "Open the menu"), *base_commands], scope=BotCommandScopeAllGroupChats()
            )
        except Exception as exc:
            log.warning("Could not set the group command menu: %s", exc)
    for admin_id in users.admin_ids():  # admins also get the admin commands in their "/" menu
        try:
            await app.set_bot_commands(
                [*base_commands, BotCommand("indexers", "Admin: indexer health"),
                 *adminbot.ADMIN_BOT_COMMANDS, *accessctl.BOT_COMMANDS],
                scope=BotCommandScopeChat(chat_id=admin_id),
            )
        except Exception as exc:  # e.g. the admin never opened the chat with the bot yet
            log.debug("admin command menu for %s skipped: %s", admin_id, exc)
    if cfg.group_support:  # admins keep /indexers in the "/" menu inside the authorized groups too
        for g in users.list_groups():
            if g["status"] != "approved":
                continue
            for admin_id in users.admin_ids():
                try:
                    await app.set_bot_commands(
                        [BotCommand("start", "Open the menu"), *base_commands,
                         BotCommand("indexers", "Admin: indexer health")],
                        scope=BotCommandScopeChatMember(chat_id=g["chat_id"], user_id=admin_id),
                    )
                except Exception as exc:
                    log.debug("group command menu for admin %s in %s skipped: %s", admin_id, g["chat_id"], exc)
    me = await app.get_me()
    services = ", ".join(p.name for p in providers.values()) or "(ninguno)"
    if cfg.ytdlp:
        services = f"{services}, yt-dlp" if providers else "yt-dlp"
    log.info("Bot @%s started. Services: %s", me.username, services)
    if cfg.group_support:
        log.info(
            "Groups enabled (natural-text search %s). Only administrator-approved groups are served "
            "(%d authorized now); others get a notice and the bot leaves after %ss. Private chats are "
            "open to admins and %d explicitly allowed user(s). Plain-text searches also need privacy "
            "mode OFF in BotFather.",
            "on" if cfg.group_natural_search else "off",
            sum(1 for g in users.list_groups() if g["status"] == "approved"),
            cfg.group_leave_after,
            len(users.private_users()),
        )
    await idle()
    await app.stop()
    if webapp_server:
        await webapp_server.stop()
    if webapp_tunnel_proc and webapp_tunnel_proc.returncode is None:
        webapp_tunnel_proc.terminate()
    if link_proxy:
        await link_proxy.stop()
    if debrid_http is not http:
        await debrid_http.close()
    await http.close()


if __name__ == "__main__":
    # kurigram >= 2.2.28 no longer exposes app.loop: the Client binds to the loop that
    # runs start(), so asyncio.run() is safe.
    asyncio.run(main())
