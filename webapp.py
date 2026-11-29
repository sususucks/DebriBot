"""Telegram Mini App (Web App) for /search results.

A tiny aiohttp server that:
  GET  /app           -> webapp/index.html (the whole UI, one static file)
  GET  /api/results   -> the user's stored search results as JSON (+ quality/format/category)
  POST /api/add       -> adds one result through the bot's existing debrid flow

Security: every /api call must carry Telegram's signed `initData` (Authorization: tma <initData>),
validated with an HMAC derived from the bot token. A search token only works for the Telegram
user who ran that search. The browser only sends the result *index*; magnets, download URLs
and API keys never leave the backend.

Telegram requires an https:// address for Mini Apps: either WEBAPP_URL (your own domain /
tunnel) or WEBAPP_TUNNEL=true, which starts a Cloudflare quick tunnel (`cloudflared`).
"""

from __future__ import annotations

import asyncio
import hashlib
import hmac
import json
import logging
import re
import time
from collections.abc import Awaitable, Callable
from pathlib import Path
from urllib.parse import parse_qsl

from aiohttp import web

import settings as settings_mod
import store
import users
from release import (
    _QUALITY_RANK, CATEGORIES, SORT_MODES, category_of, format_of, parse_release, quality_of,
)

log = logging.getLogger("bot.webapp")

INDEX_HTML = Path(__file__).with_name("webapp") / "index.html"
INITDATA_MAX_AGE = 24 * 3600
_TUNNEL_RE = re.compile(r"https://[a-z0-9-]+\.trycloudflare\.com")


class WebAppError(Exception):
    pass


# ---------------------------------------------------------------- Telegram auth

def validate_init_data(init_data: str, bot_token: str, max_age: int = INITDATA_MAX_AGE) -> dict | None:
    """Return the Telegram user dict if `init_data` is genuine and fresh, else None.

    https://core.telegram.org/bots/webapps#validating-data-received-via-the-mini-app
    """
    if not init_data or len(init_data) > 4096:
        return None
    try:
        fields = dict(parse_qsl(init_data, keep_blank_values=True, strict_parsing=True))
    except ValueError:
        return None
    received = fields.pop("hash", None)
    if not received:
        return None
    check = "\n".join(f"{k}={v}" for k, v in sorted(fields.items()))
    secret = hmac.new(b"WebAppData", bot_token.encode(), hashlib.sha256).digest()
    expected = hmac.new(secret, check.encode(), hashlib.sha256).hexdigest()
    if not hmac.compare_digest(expected, received):
        return None
    try:
        if time.time() - int(fields.get("auth_date", "0")) > max_age:
            return None
        user = json.loads(fields.get("user", ""))
    except (ValueError, TypeError):
        return None
    return user if isinstance(user, dict) and isinstance(user.get("id"), int) else None


# ---------------------------------------------------------------- classification
# (parsing, categories and scoring live in release.py)


def _season_label(title: str) -> str:
    """"S02E03" for an episode, "Season 2 pack" for a season pack, "" otherwise."""
    rel = parse_release(title)
    if rel.season is not None and rel.episode is not None:
        return f"S{rel.season:02d}E{rel.episode:02d}"
    if rel.is_pack:
        return f"Season {rel.season} pack" if rel.season else "Complete pack"
    return ""


def serialize(index: int, item) -> dict:
    quality = quality_of(item.title)
    return {
        "i": index,
        "title": item.title,
        "size": item.size or 0,
        "seeders": item.seeders,
        "leechers": item.leechers,
        "source": item.source,
        "cached": item.cached,
        "quality": quality,
        "qrank": _QUALITY_RANK[quality],
        "fmt": (item.exts[0] if getattr(item, "exts", ()) else format_of(item.title)),
        "exts": list(getattr(item, "exts", ()) or ()),
        "cat": category_of(item.title, tuple(getattr(item, "category_ids", ()) or ()), item.source),
        "score": item.score,
        "qscore": item.qscore,
        "rec": bool(item.recommended),
        "reason": item.reason,
        "label": item.label,
        "group": item.group_key,
        "inlib": item.in_library,
        "tmdb": item.media,
        "season": _season_label(item.title),
    }


# ---------------------------------------------------------------- server

class WebApp:
    """`lookup(token)` -> a search session (.user_id, .results) or None.
    `add(user_id, session, index)` -> (ok, message); it must reuse the bot's own add flow."""

    def __init__(
        self,
        bot_token: str,
        lookup: Callable[[str], object | None],
        add: Callable[[int, object, int], Awaitable[tuple[bool, str]]],
        search: Callable[[int, object, str, str], Awaitable[None]],
        queue_list: Callable[[int], Awaitable[dict]] | None = None,
        queue_act: Callable[[int, str, str], Awaitable[tuple[bool, str]]] | None = None,
        allowed_users: frozenset = frozenset(),
        library_list: Callable[[int], Awaitable[dict]] | None = None,
        library_open: Callable[[int, str], Awaitable[tuple[bool, str]]] | None = None,
        is_authorized: Callable[[int], bool] | None = None,
    ):
        self._bot_token = bot_token
        self._lookup = lookup
        self._add = add
        self._search = search
        self._queue_list = queue_list
        self._queue_act = queue_act
        self._allowed = allowed_users
        self._is_authorized = is_authorized  # the bot's own access check (roles, approvals, whitelist)
        self._library_list = library_list
        self._library_open = library_open
        self._runner: web.AppRunner | None = None
        self._busy: set[tuple[str, int]] = set()

    async def start(self, host: str, port: int) -> None:
        app = web.Application()
        app.router.add_get("/app", self._index)
        app.router.add_get("/", self._index)  # Direct Link Mini Apps are often registered with the bare domain
        app.router.add_get("/api/results", self._results)
        app.router.add_post("/api/add", self._add_handler)
        app.router.add_post("/api/search", self._search_handler)
        if self._library_list and self._library_open:
            app.router.add_get("/api/library", self._library_handler)
            app.router.add_post("/api/library/open", self._library_open_handler)
        if self._queue_list and self._queue_act:
            app.router.add_get("/api/queue", self._queue_handler)
            app.router.add_post("/api/queue/act", self._queue_act_handler)
        self._runner = web.AppRunner(app, access_log=None)
        await self._runner.setup()
        await web.TCPSite(self._runner, host, port).start()

    async def stop(self) -> None:
        if self._runner:
            await self._runner.cleanup()

    @staticmethod
    def _json(data, status: int = 200) -> web.Response:
        return web.json_response(data, status=status, headers={"Cache-Control": "no-store"})

    def _authorize(self, request: web.Request, token: str):
        """Return (user_id, session) or an error Response."""
        header = request.headers.get("Authorization", "")
        user = validate_init_data(header[4:] if header.startswith("tma ") else "", self._bot_token)
        if not user:
            return self._json({"error": "Open this page from the Telegram bot."}, 401)
        if not self._permitted(user["id"]):  # access may have been revoked after the search was opened
            return self._json({"error": "Not allowed."}, 403)
        session = self._lookup(token) if token else None
        if session is None:
            return self._json({"error": "These results have expired, search again."}, 404)
        if session.user_id != user["id"]:
            return self._json({"error": "These results belong to another user."}, 403)
        return user["id"], session

    def _user(self, request: web.Request):
        """Telegram-signed login only (the queue is per user, not tied to one search)."""
        header = request.headers.get("Authorization", "")
        user = validate_init_data(header[4:] if header.startswith("tma ") else "", self._bot_token)
        if not user:
            return self._json({"error": "Open this page from the Telegram bot."}, 401)
        if not self._permitted(user["id"]):
            return self._json({"error": "Not allowed."}, 403)
        return user["id"]  # always the id from the signed initData, never one sent by the page

    def _permitted(self, uid: int) -> bool:
        if self._is_authorized is not None:
            return bool(self._is_authorized(uid))
        return not self._allowed or uid in self._allowed

    async def _library_handler(self, request: web.Request) -> web.Response:
        uid = self._user(request)
        if isinstance(uid, web.Response):
            return uid
        try:
            return self._json(await self._library_list(uid))
        except Exception as exc:
            log.warning("Mini App library failed: %s", exc)
            return self._json({"error": "Could not load your library."}, 502)

    async def _library_open_handler(self, request: web.Request) -> web.Response:
        uid = self._user(request)
        if isinstance(uid, web.Response):
            return uid
        try:
            tid = str((await request.json())["id"])
        except (ValueError, KeyError, TypeError):
            return self._json({"error": "Bad request."}, 400)
        if not tid or len(tid) > 40:
            return self._json({"error": "Bad request."}, 400)
        try:
            ok, message = await self._library_open(uid, tid)
        except Exception:
            log.exception("Mini App library open failed")
            ok, message = False, "Unexpected error."
        return self._json({"ok": ok, "message": message})

    async def _queue_handler(self, request: web.Request) -> web.Response:
        uid = self._user(request)
        if isinstance(uid, web.Response):
            return uid
        try:
            return self._json(await self._queue_list(uid))
        except Exception as exc:
            log.warning("Mini App queue failed: %s", exc)
            return self._json({"error": "Could not load the queue."}, 502)

    async def _queue_act_handler(self, request: web.Request) -> web.Response:
        uid = self._user(request)
        if isinstance(uid, web.Response):
            return uid
        try:
            body = await request.json()
            action, tid = str(body["action"]), str(body.get("id") or "")
        except (ValueError, KeyError, TypeError):
            return self._json({"error": "Bad request."}, 400)
        if action not in ("cancel", "retry", "clear") or (action != "clear" and not tid):
            return self._json({"error": "Bad request."}, 400)
        try:
            ok, message = await self._queue_act(uid, action, tid)
        except Exception:
            log.exception("Mini App queue action failed")
            ok, message = False, "Unexpected error."
        return self._json({"ok": ok, "message": message})

    async def _index(self, request: web.Request) -> web.Response:
        return web.Response(
            body=INDEX_HTML.read_bytes(),
            content_type="text/html",
            charset="utf-8",
            headers={"Cache-Control": "no-store", "X-Content-Type-Options": "nosniff"},
        )

    @staticmethod
    def _payload(session) -> dict:
        return {
            "query": session.query,
            "category": session.category,
            "categories": ["All", *CATEGORIES],
            "sort": session.sort,
            "sorts": list(SORT_MODES),
            "group": bool(settings_mod.get(session.user_id, "group_versions")),  # /settings default
            "errors": [f"{name}: {err}" for name, err in session.errors.items()],
            "history": [{"q": h["q"], "c": h["c"]} for h in store.history(session.user_id, 10)],
            "results": [serialize(i, r) for i, r in enumerate(session.results)],
        }

    async def _results(self, request: web.Request) -> web.Response:
        auth = self._authorize(request, request.query.get("t", ""))
        if isinstance(auth, web.Response):
            return auth
        _, session = auth
        return self._json(self._payload(session))

    async def _search_handler(self, request: web.Request) -> web.Response:
        """New query and/or category for an existing session (Mini App search box and chips)."""
        try:
            body = await request.json()
            token = str(body["t"])
            query = str(body.get("q") or "").strip()
            category = str(body.get("c") or "All")
        except (ValueError, KeyError, TypeError):
            return self._json({"error": "Bad request."}, 400)
        auth = self._authorize(request, token)
        if isinstance(auth, web.Response):
            return auth
        user_id, session = auth
        if category not in ("All", *CATEGORIES) or len(query) > 120:
            return self._json({"error": "Bad request."}, 400)
        query = query or session.query
        key = (token, -1)
        if key in self._busy:
            return self._json({"error": "A search is already running."}, 429)
        self._busy.add(key)
        try:
            await self._search(user_id, session, query, category)
        except users.LimitError as exc:
            return self._json({"error": str(exc)}, 429)
        except Exception:
            log.exception("Mini App search failed")
            return self._json({"error": "Search failed, try again."}, 502)
        finally:
            self._busy.discard(key)
        return self._json(self._payload(session))

    async def _add_handler(self, request: web.Request) -> web.Response:
        try:
            body = await request.json()
            token, index = str(body["t"]), int(body["i"])
        except (ValueError, KeyError, TypeError):
            return self._json({"error": "Bad request."}, 400)
        auth = self._authorize(request, token)
        if isinstance(auth, web.Response):
            return auth
        user_id, session = auth
        if not 0 <= index < len(session.results):
            return self._json({"error": "Invalid result."}, 400)
        key = (token, index)
        if key in self._busy:
            return self._json({"ok": False, "message": "Already being added…"})
        self._busy.add(key)
        try:
            ok, message = await self._add(user_id, session, index)
        except Exception:
            log.exception("Mini App add failed")
            ok, message = False, "Unexpected error."
        finally:
            self._busy.discard(key)
        return self._json({"ok": ok, "message": message})


# ---------------------------------------------------------------- Cloudflare quick tunnel

async def start_tunnel(port: int, binary: str = "cloudflared", timeout: float = 45):
    """Start `cloudflared` and return (process, https_url)."""
    try:
        proc = await asyncio.create_subprocess_exec(
            binary, "tunnel", "--url", f"http://127.0.0.1:{port}", "--no-autoupdate",
            stdout=asyncio.subprocess.DEVNULL, stderr=asyncio.subprocess.PIPE,
        )
    except FileNotFoundError as exc:
        raise WebAppError(
            f"'{binary}' not found. Install cloudflared or set CLOUDFLARED_PATH / WEBAPP_URL."
        ) from exc

    async def find_url() -> str:
        while True:
            line = await proc.stderr.readline()
            if not line:
                raise WebAppError("cloudflared exited before giving a URL")
            match = _TUNNEL_RE.search(line.decode("utf-8", "ignore"))
            if match:
                return match.group(0)

    try:
        url = await asyncio.wait_for(find_url(), timeout)
    except (asyncio.TimeoutError, WebAppError) as exc:
        proc.kill()
        raise WebAppError(f"could not start the tunnel: {exc or 'timed out'}") from exc

    async def drain():  # keep the pipe empty so cloudflared never blocks on logging
        while await proc.stderr.readline():
            pass

    proc.drain_task = asyncio.create_task(drain())  # keep a reference so it isn't collected
    return proc, url
