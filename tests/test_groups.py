"""Telegram group support: routing, natural-language search, member isolation, private delivery of
links, authorization, and private-chat regressions.

    PYTHONIOENCODING=utf-8 .venv/Scripts/python.exe tests/test_groups.py

Fully offline. Real Pyrogram `Message` / `CallbackQuery` objects run through the bot's real handlers
and its real dispatcher filters; only the Telegram client (a fake that records what the bot sends),
the torrent indexers and the TorBox account (in-memory) are replaced. No production file, session or
account is touched (the working directory is a temp folder, the database is :memory:).
"""

import asyncio
import dataclasses
import importlib
import io
import os
import sys
import tempfile
import time

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)
os.environ.update(TELEGRAM_API_ID="1", TELEGRAM_API_HASH="x", TELEGRAM_BOT_TOKEN="123:TESTTOKEN",
                  SEARCH_SOURCES="none", STATE_FILE=os.path.join(tempfile.mkdtemp(), "s.json"))
for var in ("GROUP_SUPPORT", "GROUP_NATURAL_SEARCH", "GROUP_ALLOWED_CHATS", "ALLOWED_USER_IDS", "ADMIN_USER_IDS"):
    os.environ.pop(var, None)
os.chdir(tempfile.mkdtemp())  # pyrogram must never touch the real session file

from pyrogram import enums  # noqa: E402
from pyrogram.handlers import MessageHandler  # noqa: E402
from pyrogram.types import CallbackQuery, Chat, Document, Message, User  # noqa: E402

import accessctl  # noqa: E402
import groups as g  # noqa: E402
import scoped  # noqa: E402
import store  # noqa: E402
import torrentsearch as ts  # noqa: E402
import users  # noqa: E402
from debrid.base import DebridError, DebridProvider, TorrentInfo, UnrestrictedLink  # noqa: E402

PASS = FAIL = 0


def check(name, cond, extra=""):
    global PASS, FAIL
    if cond:
        PASS += 1
    else:
        FAIL += 1
        print(f"  FAIL: {name} {extra}")


loop = asyncio.new_event_loop()
asyncio.set_event_loop(loop)
run = loop.run_until_complete
GB = 1024 ** 3
ADMIN, ALICE, BOB, EVE, CAROL = 1000, 2001, 2002, 3003, 2004
BOT_NAME = "DebriBot"

# =========================================================================== 1. pure logic (groups.py)
print("1. chat classification")


class T:  # a chat/user-like object
    def __init__(self, **kw):
        self.__dict__.update(kw)


check("enum private", g.chat_kind(T(type=enums.ChatType.PRIVATE)) == "private")
check("enum bot-chat counts as private", g.chat_kind(T(type=enums.ChatType.BOT)) == "private")
check("enum group", g.chat_kind(T(type=enums.ChatType.GROUP)) == "group")
check("enum supergroup", g.chat_kind(T(type=enums.ChatType.SUPERGROUP)) == "group")
check("enum channel is neither", g.chat_kind(T(type=enums.ChatType.CHANNEL)) == "other")
check("plain strings work", g.chat_kind(T(type="supergroup")) == "group" and g.chat_kind(T(type="private")) == "private")
check("missing chat is neither", g.chat_kind(None) == "other" and not g.is_group_chat(None))
check("bots are not human", not g.is_human(T(is_bot=True)) and g.is_human(T(is_bot=False)) and not g.is_human(None))
check("group authorization: nothing authorized = no group served", not g.group_allowed(-5, True, frozenset()))
check("group authorization: listed", g.group_allowed(-5, True, frozenset({-5})) and not g.group_allowed(-6, True, frozenset({-5})))
check("group authorization: callable", g.group_allowed(-5, True, lambda c: c == -5) and not g.group_allowed(-6, True, lambda c: c == -5))
check("group support off", not g.group_allowed(-5, False, frozenset({-5})))
check("mention is built from the id and sanitised", g.mention(42, "Al [x](y)*_") == "[Al xy](tg://user?id=42)")
check("mention without a name", g.mention(42, None) == "[member](tg://user?id=42)")

print("2. natural-language filter")
TITLES = ["dune part two", "Breaking Bad S01", "the matrix 1999", "Oppenheimer", "Game of Thrones",
          "john wick chapter 4", "interstellar 2014 1080p", "Spider-Man: No Way Home", "Se7en",
          "The Lord of the Rings The Fellowship of the Ring", "ubuntu 24.04", "Airplane!", "House of the Dragon season 2",
          "Better Call Saul", "Inception"]
for t in TITLES:
    check(f"title accepted: {t}", g.looks_like_title(t) is not None, str(g.looks_like_title(t)))
CHATTER = ["hi", "lol", "ok thanks", "what time is the meeting?", "I think we should go tomorrow", "good morning everyone",
           "https://youtu.be/abc", "😂😂😂", "@bob check this", "yes", "can you send me the link", "see you tomorrow",
           "brb", "haha that was funny", "a", "1917", "who is coming tonight", "thanks!!", "does anyone know a good movie?",
           "line one\nline two", "x" * 200, "ok so I just watched it and it was really good honestly", "wow nice",
           "t.me/somechannel", "I'm going home now", "gm", "magnet:?xt=urn:btih:abc"]
for t in CHATTER:
    check(f"chatter ignored: {t[:30]!r}", g.looks_like_title(t) is None, str(g.looks_like_title(t)))
check("year + chatter is still chatter", g.looks_like_title("I think 2012 was good") is None)
check("whitespace is collapsed", g.looks_like_title("  dune    part   two ") == "dune part two")

check("mention stripped (any case)", g.strip_mention("@DEBRIBOT dune", BOT_NAME) == ("dune", True))
check("mention in the middle", g.strip_mention("dune @debribot please", BOT_NAME) == ("dune please", True))
check("other bots' mentions untouched", g.strip_mention("@OtherBot dune", BOT_NAME) == ("@OtherBot dune", False))
check("no username known", g.strip_mention("@x dune", None) == ("@x dune", False))
check("prefix of another username is not me", g.strip_mention("@DebriBotXL dune", BOT_NAME)[1] is False)

C = lambda text, **kw: g.classify_group_text(text, bot_username=BOT_NAME, **kw)  # noqa: E731
check("title -> search", C("dune part two") == g.Intent("search", "dune part two", False))
check("chatter -> ignore", C("lol ok").kind == "ignore")
check("empty -> ignore", C("").kind == "ignore" and C(None).kind == "ignore")
check("command is not text", C("/search dune").kind == "ignore")
check("command for another bot is not text", C("/search@OtherBot dune").kind == "ignore")
check("mention + title -> addressed search", C("@DebriBot what we do in the shadows") == g.Intent("search", "what we do in the shadows", True))
check("mention alone -> hint", C("@DebriBot").kind == "hint")
check("magnet unaddressed -> magnet", C("magnet:?xt=urn:btih:" + "a" * 40).kind == "magnet")
check("URL unaddressed is ignored (links are everywhere)", C("https://example.com/file.zip").kind == "ignore")
check("URL with mention -> url", C("@DebriBot https://example.com/f.zip").kind == "url" and C("@DebriBot https://example.com/f.zip").payload == "https://example.com/f.zip")
check("URL as a reply to the bot -> url", C("https://example.com/f.zip", reply_to_bot=True).kind == "url")
check("reply to the bot + title -> search", C("severance", reply_to_bot=True).addressed)
check("natural search switched off", C("dune part two", natural=False).kind == "ignore")
check("...but a mention still searches", C("@DebriBot dune part two", natural=False).kind == "search")
check("explicit text too long is ignored", C("@DebriBot " + "word " * 60).kind == "ignore")
check("multi-line explicit text is ignored", C("@DebriBot dune\npart two").kind == "ignore")

print("3. throttles, de-duplication, ownership registry")
th = g.Throttle(limit=3, window=10, min_gap=1)
check("first hit allowed", th.allow("k", now=0))
check("min gap enforced", not th.allow("k", now=0.5))
check("after the gap", th.allow("k", now=2))
check("third", th.allow("k", now=4))
check("limit per window", not th.allow("k", now=6))
check("window slides", th.allow("k", now=13))
check("keys are independent", th.allow("other", now=6))
rq = g.RecentQueries(ttl=60)
check("first query fresh", rq.fresh(1, 2, "Dune", now=0))
check("same query again is a duplicate (case-insensitive)", not rq.fresh(1, 2, "dune", now=10))
check("other member same query is fresh", rq.fresh(1, 3, "dune", now=10))
check("other chat same query is fresh", rq.fresh(9, 2, "dune", now=10))
check("expires", rq.fresh(1, 2, "dune", now=100))
reg = g.MessageOwners(limit=2)
reg.set(1, 1, 10)
reg.set(1, 2, 11)
reg.set(1, 3, 12)
check("registry is bounded", reg.get(1, 1) is None and reg.get(1, 3) == 12)
GCHAT = T(id=-1, type=enums.ChatType.SUPERGROUP)
PCHAT = T(id=5, type=enums.ChatType.PRIVATE)
reg = g.MessageOwners()
parent = T(chat=GCHAT, id=1, from_user=T(id=ALICE, is_bot=False))
reg.record_reply(parent, T(id=2))
check("reply to a member's message belongs to that member", reg.get(-1, 2) == ALICE)
reg.record_reply(T(chat=GCHAT, id=2, from_user=T(id=999, is_bot=True)), T(id=3))
check("reply to a bot message inherits its owner", reg.get(-1, 3) == ALICE)
reg.record_reply(T(chat=PCHAT, id=1, from_user=T(id=ALICE, is_bot=False)), T(id=9))
check("private chats are not tracked", reg.get(5, 9) is None)
check("owner falls back to the human replied to", reg.owner_of(T(chat=GCHAT, id=77, reply_to_message=parent)) == ALICE)
check("unknown owner", reg.owner_of(T(chat=GCHAT, id=78)) is None)
check("callback policy: private chat always ok", g.check_callback("ts", "x:1", BOB, T(chat=PCHAT, id=1), reg).ok)
check("callback policy: owner ok", g.check_callback("ts", "x:1", ALICE, T(chat=GCHAT, id=2), reg).ok)
v = g.check_callback("ts", "x:1", BOB, T(chat=GCHAT, id=2), reg)
check("callback policy: other member refused", not v.ok and v.reason == "not_yours")
v = g.check_callback("ts", "x:1", ALICE, T(chat=GCHAT, id=404), reg)
check("callback policy: unknown owner refused", not v.ok and v.reason == "unknown_owner")
for act, val in [("lbp", "t:0"), ("qrf", "t"), ("st", "c:sort"), ("tsh", "0"), ("torlist", "torbox"), ("mn", "library"), ("mn", "queue"),
                 ("mn", "settings"), ("mn", "downloads")]:
    # personal screens work in groups now: for their owner only
    check(f"callback policy: {act}:{val} ok for its owner", g.check_callback(act, val, ALICE, T(chat=GCHAT, id=2), reg).ok)
    v = g.check_callback(act, val, BOB, T(chat=GCHAT, id=2), reg)
    check(f"callback policy: {act}:{val} refused for another member", not v.ok and v.reason == "not_yours")
check("callback policy: noop always fine", g.check_callback("noop", "", EVE, T(chat=GCHAT, id=2), reg).ok)
check("callback policy: menu home/help/search ok for owner", all(g.check_callback("mn", x, ALICE, T(chat=GCHAT, id=2), reg).ok for x in ("home", "help", "search", "service")))

# =========================================================================== harness: real handlers, fake Telegram
print("4. harness (importing main with dummy env)")
import main  # noqa: E402

store.configure(os.environ["STATE_FILE"])
BOT = User(id=999, is_bot=True, is_self=True, username=BOT_NAME, first_name="Debri")
GROUP = Chat(id=-1001, type=enums.ChatType.SUPERGROUP, title="Movie night")
GROUP2 = Chat(id=-1002, type=enums.ChatType.GROUP, title="Other group")
name_of = {ADMIN: "Admin", ALICE: "Alice", BOB: "Bob", EVE: "Eve", CAROL: "Carol"}
USER = {uid: User(id=uid, first_name=n, username=n.lower(), is_bot=False) for uid, n in name_of.items()}


class FakeClient:
    """Records what the bot sends; edits mutate the stored Message like Telegram would."""

    def __init__(self):
        self.loop, self.executor, self.me = loop, None, BOT
        self.msgs, self.sent, self.answers, self.actions = {}, [], [], []
        self.blocked: set[int] = set()  # users who never pressed Start: the bot cannot DM them
        self.next_id = 1000
        self.chats = {GROUP.id: GROUP, GROUP2.id: GROUP2}

    def chat_for(self, chat_id):
        return self.chats.get(chat_id) or Chat(id=chat_id, type=enums.ChatType.PRIVATE)

    def make(self, chat, user, text=None, **kw):
        self.next_id += 1
        m = Message(client=self, id=self.next_id, chat=chat, from_user=user, text=text, **kw)
        self.msgs[(chat.id, m.id)] = m
        return m

    async def send_message(self, chat_id, text=None, reply_parameters=None, reply_markup=None, **kw):
        if chat_id > 0 and chat_id in self.blocked:
            raise RuntimeError("USER_IS_BLOCKED / PEER_ID_INVALID")
        parent = self.msgs.get((chat_id, getattr(reply_parameters, "message_id", None)))
        m = self.make(self.chat_for(chat_id), BOT, text, reply_markup=reply_markup, reply_to_message=parent)
        self.sent.append(m)
        return m

    async def send_photo(self, chat_id, photo, caption=None, reply_parameters=None, reply_markup=None, **kw):
        parent = self.msgs.get((chat_id, getattr(reply_parameters, "message_id", None)))
        m = self.make(self.chat_for(chat_id), BOT, None, caption=caption, reply_markup=reply_markup, reply_to_message=parent)
        self.sent.append(m)
        return m

    async def edit_message_text(self, chat_id, message_id, text, reply_markup=None, **kw):
        m = self.msgs[(chat_id, message_id)]
        m.text, m.reply_markup = text, reply_markup
        return m

    async def edit_message_reply_markup(self, chat_id, message_id, reply_markup=None, **kw):
        m = self.msgs[(chat_id, message_id)]
        m.reply_markup = reply_markup
        return m

    async def delete_messages(self, chat_id, message_ids, **kw):
        for i in ([message_ids] if isinstance(message_ids, int) else message_ids):
            self.msgs.pop((chat_id, i), None)
        return 1

    async def answer_callback_query(self, callback_query_id, text=None, show_alert=None, url=None, cache_time=0, **kw):
        self.answers.append((text, bool(show_alert)))
        return True

    async def send_chat_action(self, chat_id, action, **kw):
        if chat_id in self.blocked:
            raise RuntimeError("USER_IS_BLOCKED")
        self.actions.append(chat_id)
        return True

    async def download_media(self, message, in_memory=False, **kw):
        return io.BytesIO(b"d8:announce3:x:e")

    # helpers for the tests
    def texts(self, chat_id=None):
        return [m.text or "" for m in self.sent if chat_id is None or m.chat.id == chat_id]


client = FakeClient()
main.app.send_message = client.send_message
main.app.send_chat_action = client.send_chat_action
main.app.me = BOT
main.http = main.debrid_http = None


class FakeTorBox(DebridProvider):
    """The shared account, in memory. Dedupes by infohash like TorBox; torrents are ready at once."""
    name, slug, supports_delete, supports_cache_check = "FakeBox", "torbox", True, False

    def __init__(self):
        super().__init__("SECRET-API-KEY", None)
        self.items, self.n = {}, 0

    async def unrestrict(self, link):
        return UnrestrictedLink(url=link, filename="f", host="h")

    async def add_magnet(self, magnet):
        h = magnet.split("btih:")[1][:40].lower()
        for t in self.items.values():
            if t.hash == h:
                return t.id
        self.n += 1
        tid = str(self.n)
        self.items[tid] = TorrentInfo(id=tid, name=f"Torrent {h[:6]}", status="ready", progress=100, hash=h, size=GB)
        return tid

    async def add_torrent_file(self, raw, filename):
        self.n += 1
        tid = str(self.n)
        self.items[tid] = TorrentInfo(id=tid, name=filename, status="ready", progress=100, size=GB)
        return tid

    async def torrent_info(self, tid):
        if tid not in self.items:
            raise DebridError("gone")
        return self.items[tid]

    async def torrent_links(self, tid):
        return [UnrestrictedLink(url=f"https://dl.example/secret-{tid}", filename=f"movie-{tid}.mkv", host="torbox", size=GB)]

    async def list_torrents(self):
        return [TorrentInfo(**vars(t)) for t in self.items.values()]

    async def delete_torrent(self, tid):
        self.items.pop(tid, None)


SEARCH_CALLS: list[str] = []


async def fake_search_all(session, query, cfg, limit=40, category=None):
    SEARCH_CALLS.append(query)
    await asyncio.sleep(0)  # yield: concurrent searches interleave
    h = f"{(abs(hash(query)) % 16 ** 40):040x}"
    return [ts.TorrentResult(title=f"{query} 1080p WEB-DL", source="apibay", seeders=50, size=GB, info_hash=h,
                             magnet=ts.build_magnet(h, query))], {}


ts.search_all = fake_search_all
main.search_mod.search_all = fake_search_all
box = FakeTorBox()
main.providers.clear()
main.providers["torbox"] = box
main.cfg = dataclasses.replace(main.cfg, search_sources=("apibay",))


def fresh(admins=(ADMIN,)):
    users.configure(":memory:", admins=list(admins), allowed=[], defaults={"active": 0, "daily": 0, "size": 0, "search": 0})
    for uid in (ALICE, BOB, CAROL):
        users.add_user(uid, ADMIN)            # group access
        users.grant_private(uid, ADMIN)       # ... and (separately) private access, for the private regressions
    users.authorize_group(GROUP.id, ADMIN, GROUP.title)  # the admin-approved group; GROUP2 is NOT authorized
    accessctl.cancel_leave(GROUP.id)
    box.items.clear()
    box.n = 0
    client.sent.clear()
    client.answers.clear()
    client.blocked.clear()
    client.actions.clear()
    main.pending_searches.clear()
    main.pending.clear()
    main.pending_owner.clear()
    main.xfer_jobs.clear()
    main.group_search_gate = g.Throttle(limit=6, window=60, min_gap=3)
    main.group_chat_gate = g.Throttle(limit=20, window=60)
    main.group_recent = g.RecentQueries(ttl=60)
    main.group_hint_gate = g.Throttle(limit=1, window=600)
    main.webapp_base_url = None
    main.cfg = dataclasses.replace(main.cfg, search_sources=("apibay",), group_support=True, group_natural_search=True,
                                   group_allowed_chats=frozenset())
    SEARCH_CALLS.clear()


async def route(msg):
    """Name of the first real handler whose filters accept this message (None = the bot stays silent)."""
    for h in main.app.dispatcher.groups[0]:
        if isinstance(h, MessageHandler) and await h.check(client, msg):
            return h.callback.__name__
    return None


async def dispatch(msg):
    """Like Pyrogram: the first handler whose filters accept the message runs. Returns its name."""
    for h in main.app.dispatcher.groups[0]:
        if isinstance(h, MessageHandler) and await h.check(client, msg):
            await h.callback(client, msg)
            return h.callback.__name__
    return None


def gmsg(uid, text=None, chat=GROUP, **kw):
    return client.make(chat, USER[uid] if uid else None, text, **kw)


def pmsg(uid, text=None, **kw):
    return client.make(Chat(id=uid, type=enums.ChatType.PRIVATE), USER[uid], text, **kw)


async def press(uid, message, data):
    """A member presses an inline button. Returns (alert text, is_alert) of the answer, or None."""
    n = len(client.answers)
    q = CallbackQuery(client=client, id=str(time.time_ns()), from_user=USER[uid], chat_instance="ci", message=message, data=data)
    await main.on_callback(client, q)
    return client.answers[n:] and client.answers[-1]


async def settle():
    """Let the spawned background monitors finish."""
    for _ in range(50):
        pending = [t for t in main.background_tasks if not t.done()]
        if not pending:
            return
        await asyncio.wait(pending, timeout=1)


def buttons(message):
    rows = message.reply_markup.inline_keyboard if message and message.reply_markup else []
    return [b for row in rows for b in row]


def cbdata(message):
    return [b.callback_data for b in buttons(message) if b.callback_data]


def find_cb(message, prefix):
    return next((d for d in cbdata(message) if d.startswith(prefix)), None)


def expand(message):
    """A search reply is a short summary first; "Show in chat" sends the list as a new message. Returns that list."""
    tsc = next((d for d in cbdata(message) if d.startswith("tsc:")), None)
    if not tsc:
        return message
    sess = main.pending_searches[tsc.split(":")[1]]
    n = len(client.sent)
    run(press(sess.user_id, message, tsc))
    return client.sent[-1] if len(client.sent) > n else message


# =========================================================================== 5. routing through the real dispatcher
print("5. group commands (real dispatcher)")
fresh()
CMD = [("/start", "cmd_start"), ("/start@DebriBot", "cmd_start"), ("/help", "cmd_help"), ("/menu@debribot", "cmd_menu"),
       ("/search dune", "cmd_search"), ("/search@DebriBot dune part two", "cmd_search"), ("/SEARCH@DEBRIBOT dune", "cmd_search"),
       ("/search", "cmd_search"), ("/service", "cmd_service"), ("/wget@DebriBot https://x.example/f.zip", "cmd_wget")]
for text, want in CMD:
    for uid in (ALICE, BOB):
        got = run(route(gmsg(uid, text)))
        check(f"group {text!r} by {name_of[uid]} -> {want}", got == want, str(got))
check("a command for ANOTHER bot is ignored", run(route(gmsg(ALICE, "/search@OtherBot dune"))) is None)
check("an unknown command is ignored", run(route(gmsg(ALICE, "/nonsense"))) is None)
for cmd, want in (("library", "cmd_library"), ("queue", "cmd_queue"), ("torrents", "cmd_torrents"), ("settings", "cmd_settings"),
                  ("usage", "cmd_usage"), ("indexers", "cmd_indexers")):
    # the whole bot works in a group: the very same handlers as in a private chat
    check(f"group /{cmd} -> {want}", run(route(gmsg(ALICE, f"/{cmd}"))) == want)
    check(f"group /{cmd}@DebriBot -> {want}", run(route(gmsg(BOB, f"/{cmd}@DebriBot"))) == want)
check("group admin PANEL command -> private-only notice", run(route(gmsg(ADMIN, "/users"))) == "admin_panels_in_group")
check("group admin command by a regular user -> admins only", run(route(gmsg(ALICE, "/adduser 5"))) == "not_admin")
check("group /adduser by the admin -> the access handler", run(route(gmsg(ADMIN, "/adduser 5"))) == "cmd_user")
check("group /approvegroup by a regular user -> admins only", run(route(gmsg(ALICE, "/approvegroup"))) == "not_admin_group")

print("6. natural-language routing")
for text in ("dune part two", "Breaking Bad S01E01", "oppenheimer"):
    check(f"group text {text!r} -> search", run(route(gmsg(ALICE, text))) == "handle_group_text")
for text in ("lol ok", "what time are we meeting?", "good morning everyone", "https://example.com/video", "😂", "I think so"):
    check(f"group chatter {text!r} -> silence", run(route(gmsg(ALICE, text))) is None)
check("group magnet -> handled", run(route(gmsg(ALICE, "magnet:?xt=urn:btih:" + "a" * 40))) == "handle_group_text")
check("mention + link -> handled", run(route(gmsg(ALICE, "@DebriBot https://example.com/f.zip"))) == "handle_group_text")
check("mention of ANOTHER bot + title is still a natural title? no: '@' is noise", run(route(gmsg(ALICE, "@OtherBot dune"))) is None)
check(".torrent document -> handled", run(route(gmsg(ALICE, None, document=Document(file_id="f", file_unique_id="u", file_name="x.torrent")))) == "handle_group_document")
check("other documents are ignored silently", run(route(gmsg(ALICE, None, document=Document(file_id="f", file_unique_id="u", file_name="x.pdf")))) is None)
check("forwarded text is ignored", run(route(gmsg(ALICE, "dune part two", forward_origin="forwarded"))) is None)
check("messages from bots are ignored", run(route(client.make(GROUP, User(id=777, is_bot=True, first_name="B"), "dune part two"))) is None)
check("anonymous admin (no user) is ignored", run(route(client.make(GROUP, None, "dune part two", sender_chat=GROUP))) is None)
reply_to_bot = client.make(GROUP, BOT, "results")
check("reply to the bot's message + a link", run(route(gmsg(ALICE, "https://example.com/f.zip", reply_to_message=reply_to_bot))) == "handle_group_text")
check("reply to somebody else + a link is ignored", run(route(gmsg(ALICE, "https://example.com/f.zip", reply_to_message=gmsg(BOB, "hi")))) is None)
main.cfg = dataclasses.replace(main.cfg, group_natural_search=False)
check("natural search OFF: plain title ignored", run(route(gmsg(ALICE, "dune part two"))) is None)
check("natural search OFF: /search still works", run(route(gmsg(ALICE, "/search dune"))) == "cmd_search")
check("natural search OFF: mention still works", run(route(gmsg(ALICE, "@DebriBot dune part two"))) == "handle_group_text")
fresh()
main.cfg = dataclasses.replace(main.cfg, search_sources=())
check("search disabled: plain title ignored", run(route(gmsg(ALICE, "dune part two"))) is None)
fresh()

print("7. unauthorized access attempts (routing)")
check("stranger /search in a group -> access hint", run(route(gmsg(EVE, "/search dune"))) == "group_gate")
check("stranger /library -> access hint", run(route(gmsg(EVE, "/library"))) == "group_gate")
check("stranger @mention -> access hint", run(route(gmsg(EVE, "@DebriBot dune"))) == "group_gate")
check("stranger chatting: silence", run(route(gmsg(EVE, "dune part two"))) is None)
check("stranger magnet: silence", run(route(gmsg(EVE, "magnet:?xt=urn:btih:" + "b" * 40))) is None)
check("stranger .torrent: silence", run(route(gmsg(EVE, None, document=Document(file_id="f", file_unique_id="u", file_name="x.torrent")))) is None)
check("a bot typing a command gets nothing", run(route(client.make(GROUP, User(id=778, is_bot=True, first_name="B"), "/search dune"))) is None)
check("anonymous admin command gets nothing", run(route(client.make(GROUP, None, "/search dune", sender_chat=GROUP))) is None)
users.request_access(EVE, "eve", "Eve")
check("pending user is still a stranger", run(route(gmsg(EVE, "/search dune"))) == "group_gate")
check("a group nobody approved is not served (members, commands)", run(route(gmsg(ALICE, "/search dune", chat=GROUP2))) is None)
check("... nor natural text", run(route(gmsg(ALICE, "dune part two", chat=GROUP2))) is None)
check("... nor strangers' hints", run(route(gmsg(EVE, "/search dune", chat=GROUP2))) is None)
users.authorize_group(GROUP2.id, ADMIN, GROUP2.title)
check("approving the other group enables it", run(route(gmsg(ALICE, "/search dune", chat=GROUP2))) == "cmd_search")
users.revoke_group(GROUP.id, ADMIN)
check("revoking a group stops it AT ONCE (command)", run(route(gmsg(ALICE, "/search dune"))) is None)
check("... natural text", run(route(gmsg(ALICE, "dune part two"))) is None)
check("... strangers get no hint either", run(route(gmsg(EVE, "/search dune"))) is None)
check("private chat unaffected by group authorization", run(route(pmsg(ALICE, "/search dune"))) == "cmd_search")
main.cfg = dataclasses.replace(main.cfg, group_support=False)
check("GROUP_SUPPORT=false: group silent", run(route(gmsg(ALICE, "/search dune", chat=GROUP2))) is None)
check("GROUP_SUPPORT=false: group silent", run(route(gmsg(ALICE, "/search dune"))) is None)
check("GROUP_SUPPORT=false: private still works", run(route(pmsg(ALICE, "/search dune"))) == "cmd_search")
fresh()

print("8. private chat regression (routing)")
for text, want in [("/start", "cmd_start"), ("/help", "cmd_help"), ("/menu", "cmd_menu"), ("/service", "cmd_service"),
                   ("/search dune", "cmd_search"), ("/library", "cmd_library"), ("/queue", "cmd_queue"), ("/torrents", "cmd_torrents"),
                   ("/settings", "cmd_settings"), ("/indexers", "cmd_indexers"), ("/usage", "cmd_usage"), ("/wget https://x.example/f", "cmd_wget"),
                   ("magnet:?xt=urn:btih:" + "c" * 40, "handle_text"), ("https://example.com/f.zip", "handle_text"),
                   ("hello there", "handle_text"), ("dune part two", "handle_text")]:
    check(f"private {text[:30]!r} -> {want}", run(route(pmsg(ALICE, text))) == want)
check("private /start@DebriBot", run(route(pmsg(ALICE, "/start@DebriBot"))) == "cmd_start")
check("private .torrent -> handle_document", run(route(pmsg(ALICE, None, document=Document(file_id="f", file_unique_id="u", file_name="a.torrent")))) == "handle_document")
check("private admin command (admin)", run(route(pmsg(ADMIN, "/users"))) == "cmd_users")
check("private admin command (regular user)", run(route(pmsg(ALICE, "/users"))) == "not_admin")
check("private stranger -> gate", run(route(pmsg(EVE, "hello"))) == "gate")
check("private stranger command -> gate", run(route(pmsg(EVE, "/search dune"))) == "gate")
users.add_user(EVE, ADMIN)  # group access ONLY (no private grant)
check("group access alone does not open a private chat", run(route(pmsg(EVE, "/search dune"))) == "gate")
check("... but the group works for them", run(route(gmsg(EVE, "/search dune"))) == "cmd_search")
users.revoke_private(ALICE, ADMIN)
check("private access revoked: gate at once", run(route(pmsg(ALICE, "/search dune"))) == "gate")
check("... while ALICE's group access is untouched", run(route(gmsg(ALICE, "/search dune"))) == "cmd_search")
users.grant_private(ALICE, ADMIN)
users.remove_user(ALICE, ADMIN)
check("group access removed: private (separate grant) still works", run(route(pmsg(ALICE, "/search dune"))) == "cmd_search")
check("... and the group is closed to them", run(route(gmsg(ALICE, "/search dune"))) == "group_gate")
fresh()
order = [h.callback.__name__ for h in main.app.dispatcher.groups[0] if isinstance(h, MessageHandler)]
check("gate + admin handlers still run before handle_text", order.index("gate") < order.index("handle_text") and order.index("cmd_users") < order.index("handle_text"))

# =========================================================================== 9. behaviour
print("9. /search and natural search inside a group")
fresh()
m = gmsg(ALICE, "/search@DebriBot dune part two")
run(dispatch(m))
status = client.sent[-1]
check("reply is in the group, threaded to the request", status.chat.id == GROUP.id and status.reply_to_message.id == m.id)
check("search used the query without the @botname", SEARCH_CALLS == ["dune part two"], str(SEARCH_CALLS))
check("summary rendered into the same message, list one tap away", "dune part two" in (status.text or "") and find_cb(status, "tsc:") is not None and find_cb(status, "ts:") is None, str(status.text)[:100])
sess = next(iter(main.pending_searches.values()))
check("the session belongs to the MEMBER, not the group", sess.user_id == ALICE and sess.user_id != GROUP.id)
check("the results message is owned by the member", g.owners.get(GROUP.id, status.id) == ALICE)
check("search rate/usage recorded for the member", users.searches_since(ALICE, 0) == 1 and users.searches_since(GROUP.id, 0) == 0)

fresh()
run(dispatch(gmsg(BOB, "oppenheimer")))
check("natural text searches", SEARCH_CALLS == ["oppenheimer"])
check("and answers in the group", client.sent[-1].chat.id == GROUP.id and find_cb(client.sent[-1], "tsc:") is not None)

fresh()
run(dispatch(gmsg(ALICE, "@DebriBot")))
check("a bare mention gets a hint, no search", SEARCH_CALLS == [] and "/search" in client.sent[-1].text)

print("10. Mini App button is never used in a group")
fresh()
main.webapp_base_url = "https://example.test"
mg = gmsg(ALICE, "/search dune")
run(main.cmd_search(client, mg))
gstatus = client.sent[-1]
check("group: no web_app button (Telegram would reject it)", all(getattr(b, "web_app", None) is None for b in buttons(gstatus)))
check("group: summary first, the list follows as its own message", find_cb(gstatus, "ts:") is None and find_cb(expand(gstatus), "ts:") is not None)
mp = pmsg(ALICE, "/search dune")
run(main.cmd_search(client, mp))
pstatus = client.sent[-1]
check("private: Mini App button unchanged", any(getattr(b, "web_app", None) is not None for b in buttons(pstatus)))

fresh()
main.webapp_base_url = "https://example.test"
main.webapp_direct_link = "DebriBot/results"
run(main.cmd_search(client, gmsg(ALICE, "/search dune")))
dstatus = client.sent[-1]
urls = [getattr(b, "url", None) for b in buttons(dstatus) if getattr(b, "url", None)]
tok = next(iter(main.pending_searches))
check("group + direct link: URL button to t.me (allowed in groups)", urls == [f"https://t.me/DebriBot/results?startapp={tok}"], str(urls))
check("group + direct link: still no web_app button", all(getattr(b, "web_app", None) is None for b in buttons(dstatus)))
check("group + direct link: chat list stays one tap away", any(d.startswith("tsc:") for d in cbdata(dstatus)))
import config as config_mod
check("direct link parsing", [config_mod._direct_link(v) for v in ("@Bot/app", "https://t.me/Bot/app?startapp=x", "Bot", "", None)] == ["Bot/app", "Bot/app", None, None, None])
main.webapp_direct_link = None
main.webapp_base_url = None

print("11. bare /search in a group does not reveal history")
fresh()
store.add_history(ALICE, "my secret query", "All")
run(main.cmd_search(client, gmsg(ALICE, "/search")))
check("group: no history buttons", not any(d.startswith("tsh:") for d in cbdata(client.sent[-1])) and "secret" not in str(client.sent[-1].text))
run(main.cmd_search(client, pmsg(ALICE, "/search")))
check("private: history still offered", any(d.startswith("tsh:") for d in cbdata(client.sent[-1])))

print("12. several members, same group, same time")
fresh()
ma, mb, mc = gmsg(ALICE, "dune part two"), gmsg(BOB, "oppenheimer"), gmsg(CAROL, "/search@DebriBot severance")
run(asyncio.gather(dispatch(ma), dispatch(mb), dispatch(mc)))
check("three searches ran", sorted(SEARCH_CALLS) == ["dune part two", "oppenheimer", "severance"], str(SEARCH_CALLS))
owners_by_query = {s.query: s.user_id for s in main.pending_searches.values()}
check("each session has its own member", owners_by_query == {"dune part two": ALICE, "oppenheimer": BOB, "severance": CAROL}, str(owners_by_query))
replies = {m.reply_to_message.id: m for m in client.sent if m.reply_to_message}
check("each result message is threaded to its own request", set(replies) == {ma.id, mb.id, mc.id})
check("each result message is owned by its own member",
      [g.owners.get(GROUP.id, replies[x.id].id) for x in (ma, mb, mc)] == [ALICE, BOB, CAROL])
check("tokens are all different", len(main.pending_searches) == 3)
ra = replies[ma.id]
check("a result message only lists its own query", "oppenheimer" not in (ra.text or "") and "severance" not in (ra.text or ""))

burst = [gmsg(uid, "/help") for uid in (ALICE, BOB, CAROL, EVE) * 10]
names = run(asyncio.gather(*[route(x) for x in burst]))
check("40 simultaneous updates: auth runs in worker threads and stays correct",
      names == ["cmd_help", "cmd_help", "cmd_help", "group_gate"] * 10, str(names[:8]))

print("13. unsolicited-search throttling")
fresh()
run(dispatch(gmsg(ALICE, "dune part two")))
run(dispatch(gmsg(ALICE, "oppenheimer")))
check("a second unsolicited search 1 s later from the same member is dropped", SEARCH_CALLS == ["dune part two"], str(SEARCH_CALLS))
run(dispatch(gmsg(BOB, "oppenheimer")))
check("another member is not affected", SEARCH_CALLS == ["dune part two", "oppenheimer"])
fresh()
for i in range(4):
    run(dispatch(gmsg(ALICE, "dune part two")))
check("an identical repeat is dropped", SEARCH_CALLS == ["dune part two"], str(SEARCH_CALLS))
fresh()
main.group_chat_gate = g.Throttle(limit=2, window=60)
for uid, q in ((ALICE, "dune"), (BOB, "oppenheimer"), (CAROL, "severance")):
    run(dispatch(gmsg(uid, q)))
check("per-group cap on unsolicited searches", len(SEARCH_CALLS) == 2, str(SEARCH_CALLS))
fresh()
for q in ("dune", "oppenheimer", "severance"):
    run(dispatch(gmsg(ALICE, f"@DebriBot {q}")))
check("explicitly addressed searches are not throttled", len(SEARCH_CALLS) == 3, str(SEARCH_CALLS))

# =========================================================================== search -> TorBox -> link
print("14. search -> add to TorBox -> link, in a group")
fresh()
run(main.cmd_search(client, gmsg(ALICE, "/search dune part two")))
ra = client.sent[-1]
rb = None
run(main.cmd_search(client, gmsg(BOB, "/search oppenheimer")))
rb = client.sent[-1]
ra, rb = expand(ra), expand(rb)  # summary -> the list message
# the "add" button of a result is ts:<token>:<idx>
add_a = next(d for d in cbdata(ra) if d.count(":") == 2 and d.startswith("ts:"))
add_b = next(d for d in cbdata(rb) if d.count(":") == 2 and d.startswith("ts:"))
n_sent = len(client.sent)
ans = run(press(BOB, ra, add_a))
check("Bob cannot press Alice's result button", ans and "another member" in ans[0] and ans[1] is True, str(ans))
check("...and nothing was added", not box.items and len(client.sent) == n_sent)
ans = run(press(EVE, ra, add_a))
check("a stranger cannot press it either", ans and "don't have access" in ans[0], str(ans))
check("...nothing added", not box.items)
ans = run(press(ALICE, ra, add_a))
run(settle())
check("Alice's own press adds the torrent", len(box.items) == 1, str(ans))
tid_a = next(iter(box.items))
check("ownership recorded for ALICE (the sender), not the group", users.owns("torbox", tid_a, ALICE) and not users.owns("torbox", tid_a, GROUP.id)
      and not users.owns("torbox", tid_a, BOB))
check("a user-scoped provider was used (limits/ownership per member)", users.owned_ids("torbox", ALICE) == {tid_a} and users.owned_ids("torbox", BOB) == set())
card = next((m for m in client.sent if find_cb(m, "link:")), None)
check("a link card appears in the group", card is not None and card.chat.id == GROUP.id, [m.text[:40] for m in client.sent][-3:])
check("the card is owned by Alice", g.owners.get(GROUP.id, card.id) == ALICE)
tok = find_cb(card, "link:")[5:]
check("the link token remembers its owner", main.pending_owner.get(tok) == ALICE)
ans = run(press(BOB, card, f"link:{tok}"))
check("Bob cannot reveal Alice's link", ans and "another" in ans[0] and "dl.example" not in str(card.text), str(ans))
client.sent_before = len(client.sent)
ans = run(press(ALICE, card, f"link:{tok}"))
check("the link is posted in the GROUP, on the card", "dl.example/secret-" in (card.text or "") or "/dl/" in (card.text or "") or "Download" in (card.text or ""), str(card.text))
check("...tagging Alice (a mention built from her id)", f"tg://user?id={ALICE}" in card.text, str(card.text))
check("...not Bob", f"tg://user?id={BOB}" not in card.text)
check("nothing was sent to Alice privately", not [m for m in client.sent if m.chat.id == ALICE])
check("no API key anywhere in anything the bot sent", not any("SECRET-API-KEY" in (m.text or "") for m in client.sent))

print("15. link delivery works for a member who never opened a private chat")
fresh()
client.blocked.add(ALICE)  # the bot can't DM her: it does not need to
run(main.cmd_search(client, gmsg(ALICE, "/search dune part two")))
ra = expand(client.sent[-1])
run(press(ALICE, ra, next(d for d in cbdata(ra) if d.count(":") == 2 and d.startswith("ts:"))))
run(settle())
card = next(m for m in client.sent if find_cb(m, "link:"))
tok = find_cb(card, "link:")[5:]
ans = run(press(ALICE, card, f"link:{tok}"))
check("no 'open a private chat' roadblock", not (ans and ans[1] is True), str(ans))
check("the link is in the group, tagged", "Download" in (card.text or "") and f"tg://user?id={ALICE}" in (card.text or ""), str(card.text))

print("16. members cannot reach each other's torrents")
fresh()
ida = run(main.provider_for(ALICE).add_magnet("magnet:?xt=urn:btih:" + "1" * 40))
idb = run(main.provider_for(BOB).add_magnet("magnet:?xt=urn:btih:" + "2" * 40))
bobs = gmsg(BOB, "/start")
bobs_msg = run(bobs.reply_text("Bob's card"))
check("reply in a group is attributed to the member (real Message.reply patched)", g.owners.get(GROUP.id, bobs_msg.id) == BOB)
ans = run(press(BOB, bobs_msg, f"tor:torbox:{ida}"))
check("Bob cannot open Alice's torrent by id", ans and "not found" in ans[0].lower(), str(ans))
ans = run(press(BOB, bobs_msg, f"torfiles:torbox:{ida}"))
check("...nor list its files", ans and "not found" in ans[0].lower(), str(ans))
ans = run(press(BOB, bobs_msg, f"tordelok:torbox:{ida}"))
check("...nor delete it", ida in box.items and ans and "not found" in ans[0].lower(), str(ans))
run(press(BOB, bobs_msg, f"tor:torbox:{idb}"))
check("his own is fine: the detail view has its actions", "tordel:torbox:" + idb in cbdata(bobs_msg), str(cbdata(bobs_msg)))
check("a member's library is invisible to others", {i.id for i in run(main.provider_for(BOB).list_torrents())} == {idb})
ans = run(press(BOB, bobs_msg, "tordelok:torbox:" + idb))
check("after deleting, Bob's own (now empty) list is shown, never Alice's", idb not in box.items and ida in box.items
      and "Torrent" not in (bobs_msg.text or "").replace("torrents", "") or "no torrents" in (bobs_msg.text or "").lower(), str(bobs_msg.text))

print("17. personal screens work in a group, for their owner only")
fresh()
amsg = run(gmsg(ALICE, "/start").reply_text("menu"))
for data in ("mn:library", "mn:queue", "mn:settings", "mn:downloads", "mn:indexers", "torlist:torbox", "st:c:sort"):
    ans = run(press(BOB, amsg, data))
    check(f"{data}: another member is refused", ans and ans[1] is True and "another member" in ans[0], str(ans))
    ans = run(press(ALICE, amsg, data))
    if data == "mn:indexers":  # indexer health is for admins only
        check(f"{data}: a regular owner is refused", ans and ans[1] is True and "admins only" in ans[0], str(ans))
        continue
    check(f"{data}: the owner is served", not (ans and ans[1] is True), str(ans))
    run(press(ALICE, amsg, "mn:home"))
run(main.cmd_start(client, gmsg(ALICE, "/start")))
welcome = client.sent[-1]
check("group /start has the FULL menu", {"mn:library", "mn:queue", "mn:settings", "mn:downloads"} <= set(cbdata(welcome)) and "mn:indexers" not in cbdata(welcome), str(cbdata(welcome)))
check("group menu has no admin panel button (even for admins)", "adm:p" not in cbdata(main.menu_keyboard(ADMIN, group=True).inline_keyboard[0] and
      type("M", (), {"reply_markup": main.menu_keyboard(ADMIN, group=True)})()) and "adm:p" in cbdata(type("M", (), {"reply_markup": main.menu_keyboard(ADMIN)})()))
check("group /start names the member (mention by id)", f"tg://user?id={ALICE}" in welcome.text, welcome.text)
run(main.cmd_start(client, pmsg(ALICE, "/start")))
check("private /start unchanged: full menu", {"mn:library", "mn:queue", "mn:settings"} <= set(cbdata(client.sent[-1])))
run(main.cmd_help(client, gmsg(ALICE, "/help")))
check("group /help lists every command", all(c in client.sent[-1].text for c in ("/library", "/queue", "/torrents", "/settings", "/usage")), client.sent[-1].text)
run(main.cmd_help(client, pmsg(ALICE, "/help")))
check("private /help unchanged", client.sent[-1].text == main.build_help_text())
run(dispatch(gmsg(ALICE, "/library")))
check("/library in a group works and replies to the member's message", "library" in client.sent[-1].text.lower() and client.sent[-2].reply_to_message is not None
      or client.sent[-1].reply_to_message is not None, client.sent[-1].text)
run(dispatch(gmsg(ALICE, "/users")))
check("admin panel command by a regular user", client.sent[-1].text.startswith("🔒 Admins only"))
run(dispatch(gmsg(ADMIN, "/users")))
check("admin panels (other people's data) still not served in a group", "private chat" in client.sent[-1].text)
ans = run(press(ALICE, amsg, "mn:home"))
check("menu 'home' in a group is the full menu again", {"mn:library", "mn:queue"} <= set(cbdata(amsg)), str(cbdata(amsg)))
ans = run(press(ADMIN, amsg, "adm:p"))
check("the admin panel button is refused inside a group", ans and ans[1] is True and "private chat" in ans[0], str(ans))

print("18. unauthorized access attempts (behaviour)")
fresh()
run(dispatch(gmsg(EVE, "/search dune")))
check("stranger gets one short hint with no data", len(client.sent) == 1 and "access" in client.sent[-1].text.lower() and "dune" not in client.sent[-1].text, client.sent[-1].text)
check("...with a Request access button", "rq:req" in cbdata(client.sent[-1]))
run(main.group_gate(client, gmsg(EVE, "/search dune")))
check("...and then silence (no spam)", len(client.sent) == 1)
check("no search ran, nothing added", SEARCH_CALLS == [] and not box.items)
check("a stranger never became a user", users.get_user(EVE) is None or users.get_user(EVE)["status"] != "approved")
fresh(admins=())
users.configure(":memory:", admins=[], allowed=[], defaults={"active": 0, "daily": 0, "size": 0, "search": 0})
check("fresh install: no admin yet", not users.has_admin())
check("a stranger in a GROUP does not become admin", not main._auth(None, None, gmsg(EVE, "/search x")) and not users.has_admin())
check("(existing behaviour) first writer in PRIVATE does", main._auth(None, None, pmsg(EVE, "hi")) and users.is_admin(EVE))
fresh()
check("_auth: a bot in a group", not main._auth(None, None, client.make(GROUP, User(id=ALICE, is_bot=True, first_name="x"), "x")))
check("_auth: no user", not main._auth(None, None, client.make(GROUP, None, "x", sender_chat=GROUP)))
check("_auth: approved member in a group", main._auth(None, None, gmsg(ALICE, "x")))
card = run(gmsg(ALICE, "dune").reply_text("results"))
ans = run(press(EVE, card, "ts:abc:0"))
check("stranger pressing a button in a group", ans and "don't have access" in ans[0] and ans[1] is True, str(ans))
users.revoke_group(GROUP.id, ADMIN)
ans = run(press(ALICE, card, "mn:help"))
check("buttons in a revoked group are refused at once", ans and "not enabled" in ans[0], str(ans))
fresh()
old = run(main.app.send_message(GROUP.id, "old menu from before a restart"))  # not tracked in the registry
ans = run(press(ALICE, old, "mn:help"))
check("a menu the bot cannot attribute (e.g. after a restart) is refused", ans and "expired" in ans[0], str(ans))

print("19. TorBox / debrid actions use the member, not the group")
fresh()
box.items.clear()
seen = []
orig = main.provider_for


def spy(uid):
    seen.append(uid)
    return orig(uid)


main.provider_for = spy
mm = gmsg(CAROL, "magnet:?xt=urn:btih:" + "d" * 40)
run(dispatch(mm))
run(settle())
check("magnet in a group: provider scoped to the sender", seen and set(seen) == {CAROL}, str(seen))
check("the torrent belongs to the sender", len(box.items) == 1 and users.owned_ids("torbox", CAROL) == set(box.items) and not users.owned_ids("torbox", ALICE))
reply = next(m for m in client.sent if m.reply_to_message and m.reply_to_message.id == mm.id)
check("progress/result message is threaded to the magnet and owned by the sender", g.owners.get(GROUP.id, reply.id) == CAROL)
seen.clear()
doc = gmsg(BOB, None, document=Document(file_id="f", file_unique_id="u", file_name="show.torrent"))
run(dispatch(doc))
run(settle())
check(".torrent in a group: added for the sender", set(seen) == {BOB} and len(users.owned_ids("torbox", BOB)) == 1)
main.provider_for = orig

print("20. per-member limits still apply in groups")
fresh()
users.set_limit(ALICE, "search", 1)
run(main.cmd_search(client, gmsg(ALICE, "/search dune")))
first = client.sent[-1]
run(main.cmd_search(client, gmsg(ALICE, "/search oppenheimer")))
check("second search by the limited member is refused", "Rate" in client.sent[-1].text or "limit" in client.sent[-1].text.lower() or "⏳" in client.sent[-1].text, client.sent[-1].text)
run(main.cmd_search(client, gmsg(BOB, "/search oppenheimer")))
check("another member in the same group is unaffected", find_cb(client.sent[-1], "tsc:") is not None)

print("21. cancelling transfers: the owner is the user, not the chat")
fresh()
started = asyncio.Event()


async def slow_materialize(link, progress, **kw):
    started.set()
    await asyncio.sleep(30)


orig_mat = main.materialize_download
main.materialize_download = slow_materialize
link = UnrestrictedLink(url="https://example.com/f.bin", filename="f.bin", host="example.com", size=10)
req = gmsg(ALICE, "/wget https://example.com/f.bin")
task = loop.create_task(main.transfer(client, req, link, owner_id=ALICE))
run(asyncio.sleep(0.05))
tokens = list(main.xfer_jobs)
check("transfer registered with the member as owner", len(tokens) == 1 and main.xfer_jobs[tokens[0]][1] == ALICE, str(main.xfer_jobs))
progress = client.sent[-1]
check("the progress message has a Cancel button", find_cb(progress, "xc:") == f"xc:{tokens[0]}")
ans = run(press(BOB, progress, f"xc:{tokens[0]}"))
check("another member cannot cancel it", ans and "another user" in ans[0] and not task.done(), str(ans))
ans = run(press(ALICE, progress, f"xc:{tokens[0]}"))
run(asyncio.wait([task], timeout=2))
check("the owner can cancel it (this failed when chat id was stored)", task.done() and "Cancelled" in progress.text, str(progress.text))
# admin override
task = loop.create_task(main.transfer(client, req, link, owner_id=ALICE))
run(asyncio.sleep(0.05))
tok = list(main.xfer_jobs)[0]
run(press(ADMIN, client.sent[-1], f"xc:{tok}"))
run(asyncio.wait([task], timeout=2))
check("an admin can cancel anybody's", task.done())
# legacy default: no owner passed -> chat id (== user id in a private chat)
task = loop.create_task(main.transfer(client, pmsg(ALICE, "x"), link))
run(asyncio.sleep(0.05))
check("private chat default unchanged (owner = chat id = user id)", list(main.xfer_jobs.values())[0][1] == ALICE)
task.cancel()
run(asyncio.wait([task], timeout=2))
main.materialize_download = orig_mat

print("22. /wget in a group")
recorded = {}


async def fake_probe(session, url):
    return UnrestrictedLink(url=url, filename="f.zip", host="x.example", size=5)


async def fake_transfer(client_, message, link_, **kw):
    recorded.update(kw, chat=message.chat.id)


orig_probe, orig_transfer = main.probe_raw_file, main.transfer
main.probe_raw_file, main.transfer = fake_probe, fake_transfer
run(main.cmd_wget(client, gmsg(BOB, "/wget@DebriBot https://x.example/f.zip")))
run(settle())
main.probe_raw_file, main.transfer = orig_probe, orig_transfer
check("owner passed to transfer is the member", recorded.get("owner_id") == BOB and recorded.get("chat") == GROUP.id, str(recorded))

print("23. DripFiles result is posted in the group, tagging the requester")
fresh()
tmpfile = os.path.join(tempfile.mkdtemp(), "f.bin")
open(tmpfile, "wb").write(b"x" * 10)


async def fake_mat(link_, progress, **kw):
    return tmpfile, link_


async def fake_upload(http_, path, filename, message=None, on_progress=None):
    return {"url": "https://drip.example/s/abc", "expires_at": 0}


orig_mat, orig_up = main.materialize_download, main.dripfiles_mod.upload_path
main.materialize_download, main.dripfiles_mod.upload_path = fake_mat, fake_upload
card = run(gmsg(ALICE, "x").reply_text("card"))
link = UnrestrictedLink(url="https://hoster.example/f.bin", filename="f.bin", host="hoster", size=10)
run(main.transfer_to_dripfiles(card, link, owner_id=ALICE))
group_texts = [m.text for m in client.sent if m.chat.id == GROUP.id]
check("DripFiles URL is posted in the group", any("drip.example" in (t or "") for t in group_texts), str(group_texts))
check("...tagging the requester", any(f"tg://user?id={ALICE}" in (t or "") for t in group_texts))
check("nothing sent to the requester privately", not [m for m in client.sent if m.chat.id == ALICE])
client.sent.clear()
client.blocked.add(ALICE)  # no private chat with the bot: irrelevant now
open(tmpfile, "wb").write(b"x" * 10)
run(main.transfer_to_dripfiles(card, link, owner_id=ALICE))
check("a member with no private chat still gets the DripFiles link in the group", any("drip.example" in (m.text or "") for m in client.sent if m.chat.id == GROUP.id))
open(tmpfile, "wb").write(b"x" * 10)
token = main.remember(link, main.provider_for(ALICE))
dcard = run(gmsg(ALICE, "y").reply_text("card"))
ans = run(press(ALICE, dcard, f"drip:{token}"))
check("drip button starts the upload (no private-chat precondition)", ans and ans[1] is False and "DripFiles" in ans[0], str(ans))
run(settle())
main.materialize_download, main.dripfiles_mod.upload_path = orig_mat, orig_up


async def too_big(link_, progress, **kw):
    raise main.FileTooLarge(3 * GB)


main.materialize_download = too_big
glink = UnrestrictedLink(url="https://hoster.example/big.bin", filename="big.bin", host="h", size=3 * GB)
run(main.transfer(client, gmsg(ALICE, "x"), glink, owner_id=ALICE))
check("too-large transfer in a group: error shown, link offered and the member tagged",
      "exceeds" in client.sent[-1].text and "Download" in client.sent[-1].text and f"tg://user?id={ALICE}" in client.sent[-1].text, client.sent[-1].text)
client.blocked.clear()
run(main.transfer(client, pmsg(ALICE, "x"), glink, owner_id=ALICE))
check("...in a private chat the link is still offered", "hoster.example" in client.sent[-1].text, client.sent[-1].text)
main.materialize_download = orig_mat

print("24. notifications use the member's own setting")
fresh()
import settings as settings_mod  # noqa: E402

settings_mod.cycle(ALICE, "notify_ready")  # Alice: on, Bob: off (default)
st = run(gmsg(ALICE, "x").reply_text("status"))
n0 = len(client.sent)
run(main.notify(st, "ready", "Dune", ALICE))
check("Alice (on) is notified in the group", len(client.sent) == n0 + 1)
run(main.notify(st, "ready", "Dune", BOB))
check("Bob (off) is not", len(client.sent) == n0 + 1)
run(main.notify(st, "ready", "Dune", None))
check("the group id has no setting: nothing", len(client.sent) == n0 + 1)
settings_mod.cycle(ALICE, "notify_ready")

print("25. torrent list view state is per member")
fresh()
run(main.provider_for(ALICE).add_magnet("magnet:?xt=urn:btih:" + "3" * 40))
amsg = run(gmsg(ALICE, "/start").reply_text("x"))
run(main.torrents_list_view(main.provider_for(ALICE), ALICE, 0, "ready"))
run(main.torrents_list_view(main.provider_for(BOB), BOB, 0, "error"))
check("two members in one chat keep their own page/filter", main.torrents_view_state[ALICE] == (0, "ready") and main.torrents_view_state[BOB] == (0, "error"))
run(main.cmd_torrents(client, pmsg(ALICE, "/torrents")))
check("private /torrents works and is keyed by the user", main.torrents_view_state[ALICE][1] == "all" and "Torrent" in client.sent[-1].text)

print("26. private chat regression: whole flow")
fresh()
main.webapp_base_url = None
run(main.cmd_search(client, pmsg(ALICE, "/search dune part two")))
pr = client.sent[-1]
check("private search shows a summary first", find_cb(pr, "tsc:") is not None and find_cb(pr, "ts:") is None and pr.chat.id == ALICE)
pr_summary = pr
pr = expand(pr)
check("\"Show in chat\" sends the list as a new message", pr is not pr_summary and find_cb(pr, "ts:") is not None)
check("nothing is attributed in private chats", g.owners.get(ALICE, pr.id) is None)
add = next(d for d in cbdata(pr) if d.count(":") == 2 and d.startswith("ts:"))
ans = run(press(BOB, pr, add))
check("another user still cannot press it (existing owner check)", ans and "another user" in ans[0], str(ans))
run(press(ALICE, pr, add))
run(settle())
check("private add works", len(box.items) == 1 and users.owned_ids("torbox", ALICE) == set(box.items))
card = next(m for m in client.sent if m.chat.id == ALICE and find_cb(m, "link:"))
tok = find_cb(card, "link:")[5:]
n_dm = len(client.sent)
ans = run(press(ALICE, card, f"link:{tok}"))
check("private Link: URL shown in the same message as before", "dl.example/secret-" in card.text and len(client.sent) == n_dm, str(card.text))
run(main.cmd_wget(client, pmsg(ALICE, "/wget")))
check("private /wget usage text unchanged", "Usage" in client.sent[-1].text)
run(main.handle_text(client, pmsg(ALICE, "hello there")))
check("private plain text still gets the hint", "Send me a link" in client.sent[-1].text)
run(main.handle_text(client, pmsg(ALICE, "magnet:?xt=urn:btih:" + "e" * 40)))
run(settle())
check("private magnet works", len(box.items) == 2)
dm = pmsg(BOB, None, document=Document(file_id="f", file_unique_id="u", file_name="b.pdf"))
run(main.handle_document(client, dm))
check("private non-torrent document still gets the message", "only accept" in client.sent[-1].text)

print("27. Mini App path untouched")
fresh()
sess = main.SearchSession(query="dune", results=[ts.TorrentResult(title="Dune 1080p", source="x", seeders=1, size=GB,
                          info_hash="f" * 40, magnet=ts.build_magnet("f" * 40, "Dune"))], user_id=ALICE)
ok, text = run(main.webapp_add(ALICE, sess, 0))
run(settle())
check("webapp_add still adds for the right user", ok is True and users.owned_ids("torbox", ALICE) and not users.owned_ids("torbox", BOB), text)
check("...and talks in the user's private chat", client.sent[0].chat.id == ALICE and "Mini App" in client.sent[0].text)

print("28. title cards in a group: the poster card and its buttons belong to the member")
fresh()
import tmdb as tmdb_mod  # noqa: E402


class FakeTmdb:
    async def with_seasons(self, media):
        if media.kind == "tv" and not media.seasons:
            media.seasons = [(1, 6), (2, 6)]
        return media


main.tmdb_client = FakeTmdb()
main.media_objs.clear()
titles = [("movie", 601, "The Terminator", 1984), ("movie", 602, "Terminator 2", 1991),
          ("tv", 603, "Terminator Zero", 2024), ("movie", 604, "Terminator Genisys", 2015),
          ("movie", 605, "Terminator Salvation", 2009)]
res = []
for kind, mid, name, year in titles:
    main.media_objs[(kind, mid)] = tmdb_mod.Media(kind=kind, id=mid, title=name, year=year, poster="/p.jpg", rating=7.0)
    for i in range(2):  # two releases of the same title must give one button
        r = ts.TorrentResult(title=f"{name} {year} 1080p v{i}", source="x", seeders=5 - i, size=GB,
                             info_hash=f"{mid}{i}".ljust(40, "a"), magnet=ts.build_magnet(f"{mid}{i}".ljust(40, "a"), name))
        r.media = {"kind": kind, "id": mid}
        res.append(r)
sess = main.SearchSession(query="terminator", results=res, user_id=ALICE)
stoken = main.remember_search(sess)
results_msg = run(gmsg(ALICE, "terminator").reply_text("results", reply_markup=main.search_summary_keyboard(stoken, sess)))
abouts = [d for d in cbdata(results_msg) if d.startswith("tmi:")]
check("several titles are offered, not just the first", len(abouts) == 4, str(abouts))
check("...capped so the message does not bloat", len(abouts) <= main.ABOUT_MAX, str(abouts))
check("...one button per title, best-ranked first", [b.text.split("About: ")[1] for b in buttons(results_msg) if "About:" in (b.text or "")][:2]
      == ["The Terminator (1984)", "Terminator 2 (1991)"], str([b.text for b in buttons(results_msg)]))
check("button data is short enough for Telegram", all(len(d.encode()) <= 64 for d in abouts))
run(press(ALICE, results_msg, next(d for d in abouts if d.endswith(":m602"))))
card = client.sent[-1]
check("the chosen title opens, not the first", "Terminator 2" in (card.caption or ""), str(card.caption))
check("a poster card sent with reply_photo is attributed to the member", g.owners.get(GROUP.id, card.id) == ALICE or g.owners.owner_of(card) == ALICE)
qdata = find_cb(card, "tmq:")
ans = run(press(BOB, card, qdata))
check("another member cannot use Alice's card", ans and ans[1] is True and "another member" in ans[0], str(ans))
n = len(client.sent)
ans = run(press(ALICE, card, qdata))
check("Alice's 'Search releases' button works in the group (no 'menu expired')", not (ans and "expired" in (ans[0] or "")), str(ans))
check("...and starts a search in the group", len(client.sent) > n)
run(press(ALICE, results_msg, next(d for d in cbdata(results_msg) if d.startswith("tmi:") and d.endswith(":t603"))))
tv = client.sent[-1]
check("a TV card has season buttons", find_cb(tv, "tms:") is not None, str(cbdata(tv)))
season_cb = find_cb(tv, "tms:")
ans = run(press(BOB, tv, season_cb))
check("...and are refused for others", ans and "another member" in ans[0], str(ans))
ans = run(press(ALICE, tv, season_cb))
check("season buttons work for the owner in a group (no 'menu expired')", not (ans and "expired" in (ans[0] or "")), str(ans))
check("...the card now shows the season", find_cb(tv, "tmx:") is not None, str(cbdata(tv)))
ans = run(press(BOB, tv, find_cb(tv, "tmx:")))
check("...and are refused for others", ans and "another member" in ans[0], str(ans))
run(press(ALICE, results_msg, "tmi:" + stoken))
check("an old button without a title still opens the top match", "The Terminator" in (client.sent[-1].caption or ""))
run(settle())
main.tmdb_client = None

# =========================================================================== wrap up
print(f"\n{PASS} checks passed, {FAIL} failed")
sys.exit(1 if FAIL else 0)
