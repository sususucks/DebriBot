"""Telegram group / supergroup support.

Everything here is plain logic with no network and no database, so it can be tested offline:

  * chat classification (private / group) that works with Pyrogram enums and with plain strings;
  * `classify_group_text`: decides whether a message in a group is meant for the bot. Natural
    language ("dune part two") is only treated as a search when it looks like a title, so normal
    conversation never triggers an indexer query;
  * `MessageOwners`: remembers which member each bot message was produced for. In a group every
    inline button is checked against it, so nobody can press somebody else's buttons;
  * `Throttle`: per-member / per-chat rate limits for unsolicited (natural-text) searches.

main.py wires these into the Pyrogram handlers.
"""

from __future__ import annotations

import re
import time
from collections import OrderedDict, deque
from dataclasses import dataclass
from urllib.parse import urlparse

# ------------------------------------------------------------------ commands

# Groups are the main interface: every user command works there exactly as in a private chat. Each
# one always acts for the member who typed it (never for the group), and its buttons are theirs.
GROUP_COMMANDS = ("start", "help", "menu", "search", "service", "wget",
                  "library", "queue", "torrents", "settings", "usage", "indexers")
# Kept for callers that still import them: nothing is private-only any more.
PRIVATE_ONLY_COMMANDS: tuple = ()
PRIVATE_ONLY_ACTIONS: frozenset = frozenset()
PRIVATE_ONLY_MENU_VALUES: frozenset = frozenset()


# ------------------------------------------------------------------ chat classification

def chat_kind(chat) -> str:
    """'private', 'group' (group, supergroup, forum) or 'other' (channel, unknown...)."""
    if chat is None:
        return "other"
    value = getattr(chat, "type", None)
    name = str(getattr(value, "name", value) or "").lower()
    if name in ("private", "bot"):
        return "private"
    if name in ("group", "supergroup", "forum"):
        return "group"
    return "other"


def is_group_chat(chat) -> bool:
    return chat_kind(chat) == "group"


def is_private_chat(chat) -> bool:
    return chat_kind(chat) == "private"


def is_human(user) -> bool:
    return user is not None and not getattr(user, "is_bot", False)


def group_allowed(chat_id: int, enabled: bool, is_authorized) -> bool:
    """GROUP_SUPPORT on AND the group was authorized by the administrator. `is_authorized` is a
    callable (users.group_authorized) or a collection of chat ids. A group nobody approved is
    never served: there is no "any group" mode."""
    if not enabled:
        return False
    if callable(is_authorized):
        return bool(is_authorized(chat_id))
    return chat_id in (is_authorized or ())


_MD_SPECIAL = str.maketrans({c: "" for c in "[]()*_~`|\\<>"})


def mention(user_id: int, name: str | None = None) -> str:
    """A clickable, notifying mention of a member for a (markdown) message. It is built from the
    numeric id, so it always points at that exact person, whatever their @username is now."""
    label = (name or "").translate(_MD_SPECIAL).strip() or "member"
    return f"[{label[:40]}](tg://user?id={int(user_id)})"


# ------------------------------------------------------------------ natural-language filter

MAX_QUERY_LEN = 80          # natural-text titles
MAX_QUERY_WORDS = 10
MAX_EXPLICIT_LEN = 120      # when the bot is addressed explicitly (mention / reply)

# Whole message made only of these: greetings, acknowledgements, laughter...
CHAT_WORDS = frozenset(
    "hi hii hello hey heyy yo sup ok okay k kk yes yeah yep yup no nope nah thanks thank thx ty tysm "
    "lol lmao lmfao rofl haha hahaha hehe omg wow nice cool great good bad fine sure maybe please pls plz "
    "morning night evening afternoon bye cya brb gm gn welcome sorry np nvm idk btw "
    "everyone everybody guys all bro dude man sir you u me my we us they them it so very much "
    "and or but the a an to of in on at is are was were am be been".split()
)
# Words that make a message read like a sentence rather than a title.
CONVERSATIONAL = frozenset(
    "i im i'm i'll i've i'd you your you're youre we we're they he she it's its me my mine us our "
    "am is are was were be been being do does did done doing dont don't doesn't didn't can can't cant "
    "could would should will won't shall may might must have has had having gonna wanna gotta "
    "think thought know knew feel felt want need needs like likes love hate see saw look looking "
    "send sent give gave tell told say said ask asked get got go going went come came "
    "today tomorrow yesterday tonight now later soon already still just really actually maybe "
    "because since though although however also too very much lot lots "
    "please pls plz thanks thank thx ok okay yeah yes yep nope nah lol lmao haha hahaha "
    "funny sorry sure right wrong true false".split()
)
STARTERS = frozenset(
    "i i'm im we you they he she it do does did can could would should will is are was were am "
    "what why how who when where which whose please pls plz anyone anybody someone somebody "
    "let lets let's gonna wanna hey hi hello ok okay yes yeah no nope thanks thank".split()
)
# Strong "this is a media query" signals: year, season/episode, quality tags.
MEDIA_SIGNAL = re.compile(
    r"\b(?:19|20)\d{2}\b|\bs\d{1,2}(?:e\d{1,3})?\b|\bseason\s*\d+|\b(?:480|576|720|1080|2160)p\b|"
    r"\b4k\b|\bbluray\b|\bweb-?dl\b|\bcomplete\b",
    re.IGNORECASE,
)
_NOISE = re.compile(r"https?://|www\.|magnet:|@\w|#\w|\bt\.me/", re.IGNORECASE)
_TOKEN = re.compile(r"[a-z0-9']+")


def collapse(text: str) -> str:
    return re.sub(r"\s+", " ", text or "").strip()


def is_url(text: str) -> bool:
    try:
        parsed = urlparse(text)
        return parsed.scheme in ("http", "https") and bool(parsed.netloc)
    except ValueError:
        return False


def looks_like_title(text: str) -> str | None:
    """The cleaned query when `text` plausibly names a movie / show, else None.

    Deliberately conservative: a missed natural-text search costs the member one `/search`, a false
    positive costs an indexer round-trip and noise in the group.
    """
    raw = (text or "").strip()
    if not raw or "\n" in raw:  # multi-line messages are conversation
        return None
    t = collapse(raw)
    words = t.split()
    if not 2 <= len(t) <= MAX_QUERY_LEN or len(words) > MAX_QUERY_WORDS:
        return None
    if _NOISE.search(t) or t.endswith("?") or "?" in t[:-1]:
        return None
    if t.count("!") > 1 or ("!" in t and (not t.endswith("!") or len(words) > 3)):
        return None
    if sum(c.isalpha() for c in t) < 2:  # emoji, digits only, punctuation only
        return None
    if sum(not (c.isalnum() or c.isspace() or c in ".:-'&,()+") for c in t) > len(t) * 0.2:
        return None
    lower = t.lower()
    tokens = _TOKEN.findall(lower)
    if not tokens or all(tok in CHAT_WORDS for tok in tokens):
        return None
    hits = sum(tok in CONVERSATIONAL for tok in tokens)
    if MEDIA_SIGNAL.search(lower) and hits <= 1:
        return t
    if hits >= 2 or (hits == 1 and len(words) >= 4):
        return None
    if tokens[0] in STARTERS and len(words) >= 3:
        return None
    return t


def strip_mention(text: str, bot_username: str | None) -> tuple[str, bool]:
    """Remove '@BotUsername' (any case) from the text. Returns (rest, was_mentioned)."""
    if not text or not bot_username:
        return (text or ""), False
    pattern = re.compile(rf"(?<![\w])@{re.escape(bot_username)}(?![\w])", re.IGNORECASE)
    rest, n = pattern.subn(" ", text)
    return collapse(rest), n > 0


@dataclass(frozen=True)
class Intent:
    kind: str                  # ignore | search | magnet | url | hint
    payload: str = ""          # query / magnet / link text
    addressed: bool = False    # the bot was mentioned, replied to, or this was a command


IGNORE = Intent("ignore")


def classify_group_text(
    text: str | None,
    *,
    bot_username: str | None,
    reply_to_bot: bool = False,
    natural: bool = True,
) -> Intent:
    """Decide what a message in a group means for the bot.

    * `/commands` are handled by command handlers, never here.
    * `@Bot something` or a reply to one of the bot's messages = addressed: searches, links and
      magnets are accepted (still length-capped).
    * Unaddressed: magnets are accepted (unambiguous), plain URLs are ignored (people share links
      all day), and free text only becomes a search when it looks like a title.
    """
    if not text:
        return IGNORE
    body, mentioned = strip_mention(text, bot_username)
    addressed = mentioned or reply_to_bot
    body = collapse(body) if mentioned else (text or "").strip()
    if not body:
        return Intent("hint", addressed=True) if mentioned else IGNORE
    if body.startswith("/"):
        return IGNORE
    first = body.split()[0]
    if first.lower().startswith("magnet:"):
        return Intent("magnet", body, addressed)
    if is_url(first):
        return Intent("url", body, True) if addressed else IGNORE
    if addressed:
        query = collapse(body)
        if not query or len(query) > MAX_EXPLICIT_LEN or "\n" in text.strip():
            return IGNORE
        return Intent("search", query, True)
    if not natural:
        return IGNORE
    query = looks_like_title(body)
    return Intent("search", query) if query else IGNORE


# ------------------------------------------------------------------ throttles

class Throttle:
    """Sliding-window limiter: at most `limit` hits per `window` seconds, at least `min_gap` apart."""

    def __init__(self, limit: int, window: float, min_gap: float = 0.0, max_keys: int = 4000):
        self.limit, self.window, self.min_gap, self.max_keys = limit, window, min_gap, max_keys
        self._hits: OrderedDict[object, deque] = OrderedDict()

    def allow(self, key, now: float | None = None) -> bool:
        now = time.monotonic() if now is None else now
        hits = self._hits.get(key)
        if hits is None:
            hits = self._hits[key] = deque()
            while len(self._hits) > self.max_keys:
                self._hits.popitem(last=False)
        while hits and now - hits[0] > self.window:
            hits.popleft()
        if hits and now - hits[-1] < self.min_gap:
            return False
        if len(hits) >= self.limit:
            return False
        hits.append(now)
        return True


class RecentQueries:
    """Drops the same (chat, member, query) repeated within `ttl` seconds (double sends, edits)."""

    def __init__(self, ttl: float = 60.0, max_keys: int = 2000):
        self.ttl, self.max_keys = ttl, max_keys
        self._seen: OrderedDict[tuple, float] = OrderedDict()

    def fresh(self, chat_id: int, user_id: int, query: str, now: float | None = None) -> bool:
        now = time.monotonic() if now is None else now
        key = (chat_id, user_id, query.lower())
        last = self._seen.get(key)
        if last is not None and now - last < self.ttl:
            return False
        self._seen[key] = now
        self._seen.move_to_end(key)
        while len(self._seen) > self.max_keys:
            self._seen.popitem(last=False)
        return True


# ------------------------------------------------------------------ message ownership

class MessageOwners:
    """(chat id, message id) -> member the bot message was produced for. In memory and bounded:
    after a restart the old inline menus are gone anyway (their tokens live in memory too)."""

    def __init__(self, limit: int = 20000):
        self.limit = limit
        self._owners: OrderedDict[tuple[int, int], int] = OrderedDict()

    def set(self, chat_id: int, message_id: int, user_id: int) -> None:
        key = (chat_id, message_id)
        self._owners[key] = user_id
        self._owners.move_to_end(key)
        while len(self._owners) > self.limit:
            self._owners.popitem(last=False)

    def get(self, chat_id: int, message_id: int) -> int | None:
        return self._owners.get((chat_id, message_id))

    def owner_of(self, message) -> int | None:
        """Owner of a message: the registry first, else the human it replies to."""
        if message is None:
            return None
        chat = getattr(message, "chat", None)
        known = self.get(getattr(chat, "id", None), getattr(message, "id", None))
        if known is not None:
            return known
        parent = getattr(message, "reply_to_message", None)
        user = getattr(parent, "from_user", None)
        if is_human(user):
            return user.id
        # a reply to one of the bot's own messages (a card opened from a search list, ...) belongs
        # to whoever that message belongs to
        if parent is not None:
            return self.get(getattr(getattr(parent, "chat", None), "id", None) or getattr(chat, "id", None),
                            getattr(parent, "id", None))
        return None

    def record_reply(self, parent, sent) -> None:
        """`sent` is the bot's reply to `parent`: it belongs to whoever `parent` belongs to."""
        chat = getattr(parent, "chat", None)
        if sent is None or not is_group_chat(chat):
            return
        user = getattr(parent, "from_user", None)
        owner = user.id if is_human(user) else self.owner_of(parent)
        if owner is not None:
            self.set(chat.id, sent.id, owner)


owners = MessageOwners()
_installed = False

REPLY_SENDERS = (
    "reply_photo", "reply_document", "reply_video", "reply_audio", "reply_animation", "reply_voice",
    "reply_video_note", "reply_sticker", "reply_media_group", "reply_cached_media",
)


def install_owner_tracking(registry: MessageOwners | None = None) -> None:
    """Wrap Message.reply / reply_text so every bot reply in a group is attributed to a member.
    Idempotent. Private chats are untouched (nothing is recorded there)."""
    global _installed
    if _installed:
        return
    from pyrogram.types import Message

    registry = registry or owners

    def wrap(original):
        async def reply(self, *args, **kwargs):
            sent = await original(self, *args, **kwargs)
            try:
                # reply_media_group returns a list of messages
                for one in sent if isinstance(sent, (list, tuple)) else (sent,):
                    registry.record_reply(self, one)
            except Exception:  # tracking must never break a reply
                pass
            return sent

        reply.__wrapped__ = original
        return reply

    wrapped = wrap(Message.reply)
    Message.reply = wrapped
    Message.reply_text = wrapped
    # reply_photo and friends send directly (they don't go through reply), so a poster card or a
    # file sent in a group would otherwise have no owner and its buttons would read "menu expired"
    for name in REPLY_SENDERS:
        method = getattr(Message, name, None)
        if method is not None:
            setattr(Message, name, wrap(method))
    _installed = True


# ------------------------------------------------------------------ callback policy

@dataclass(frozen=True)
class Verdict:
    ok: bool
    reason: str = ""      # not_yours | unknown_owner | private_only
    text: str = ""        # what to show the member


def check_callback(action: str, value: str, clicker_id: int, message, registry: MessageOwners | None = None) -> Verdict:
    """Policy for an inline-button press. Private chats: always fine (the per-token owner checks in
    main.py still apply). Groups: every button only works for the member the message was produced
    for, so people can't press (or read the effect of) each other's menus."""
    registry = registry or owners
    if not is_group_chat(getattr(message, "chat", None)):
        return Verdict(True)
    if action == "noop":
        return Verdict(True)
    owner = registry.owner_of(message)
    if owner is None:
        return Verdict(False, "unknown_owner", "This menu has expired, send your request again.")
    if owner != clicker_id:
        return Verdict(False, "not_yours", "This menu belongs to another member.")
    return Verdict(True)
