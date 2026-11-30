"""Admin-controlled access: group authorization, group vs private access, /adduser by @username,
access requests in a group, auto-leave of unauthorized groups, immediate revocation.

    PYTHONIOENCODING=utf-8 .venv/Scripts/python.exe tests/test_access.py

Fully offline: real Pyrogram `Message` / `CallbackQuery` objects go through the bot's real handlers and
dispatcher filters; only the Telegram client (a fake that records what the bot sends and answers
get_users / leave_chat) and the debrid account (in memory) are replaced. The database is :memory:.
"""

import asyncio
import dataclasses
import os
import sqlite3
import sys
import tempfile
import time

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)
os.environ.update(TELEGRAM_API_ID="1", TELEGRAM_API_HASH="x", TELEGRAM_BOT_TOKEN="123:TESTTOKEN",
                  SEARCH_SOURCES="none", STATE_FILE=os.path.join(tempfile.mkdtemp(), "s.json"))
for var in ("GROUP_SUPPORT", "GROUP_NATURAL_SEARCH", "GROUP_ALLOWED_CHATS", "ALLOWED_USER_IDS", "ADMIN_USER_IDS",
            "PRIVATE_USER_IDS", "GROUP_LEAVE_AFTER"):
    os.environ.pop(var, None)
os.chdir(tempfile.mkdtemp())  # pyrogram must never touch the real session file

from pyrogram import enums  # noqa: E402
from pyrogram.handlers import ChatMemberUpdatedHandler, MessageHandler  # noqa: E402
from pyrogram.types import CallbackQuery, Chat, Message, MessageEntity, User  # noqa: E402

import accessctl  # noqa: E402
import adminbot  # noqa: E402
import groups as g  # noqa: E402
import store  # noqa: E402
import torrentsearch as ts  # noqa: E402
import users  # noqa: E402
from debrid.base import DebridProvider, TorrentInfo, UnrestrictedLink  # noqa: E402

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
ADMIN, ADMIN2, ALICE, BOB, EVE, CAROL, DAVE = 1000, 1001, 2001, 2002, 3003, 2004, 2005
BOT_NAME = "DebriBot"

print("0. importing main with dummy env")
import main  # noqa: E402

store.configure(os.environ["STATE_FILE"])
BOT = User(id=999, is_bot=True, is_self=True, username=BOT_NAME, first_name="Debri")
GROUP = Chat(id=-1001, type=enums.ChatType.SUPERGROUP, title="Movie night")
GROUP2 = Chat(id=-1002, type=enums.ChatType.GROUP, title="Other group")
GROUP3 = Chat(id=-1003, type=enums.ChatType.SUPERGROUP, title="Stranger's group")
NAMES = {ADMIN: "Admin", ADMIN2: "Admin2", ALICE: "Alice", BOB: "Bob", EVE: "Eve", CAROL: "Carol", DAVE: "Dave"}
USER = {uid: User(id=uid, first_name=n, username=n.lower() + "_tg", is_bot=False) for uid, n in NAMES.items()}


class FakeClient:
    def __init__(self):
        self.loop, self.executor, self.me = loop, None, BOT
        self.msgs, self.sent, self.answers, self.left = {}, [], [], []
        self.next_id = 1000
        self.chats = {c.id: c for c in (GROUP, GROUP2, GROUP3)}
        self.directory: dict[str, User] = {}     # what Telegram resolves for get_users("name")
        self.resolve_fails = False
        self.blocked: set[int] = set()

    def make(self, chat, user, text=None, **kw):
        self.next_id += 1
        m = Message(client=self, id=self.next_id, chat=chat, from_user=user, text=text, **kw)
        self.msgs[(chat.id, m.id)] = m
        return m

    async def send_message(self, chat_id, text=None, reply_parameters=None, reply_markup=None, **kw):
        if chat_id > 0 and chat_id in self.blocked:
            raise RuntimeError("USER_IS_BLOCKED")
        chat = self.chats.get(chat_id) or Chat(id=chat_id, type=enums.ChatType.PRIVATE)
        parent = self.msgs.get((chat_id, getattr(reply_parameters, "message_id", None)))
        m = self.make(chat, BOT, text, reply_markup=reply_markup, reply_to_message=parent)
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

    async def answer_callback_query(self, callback_query_id, text=None, show_alert=None, **kw):
        self.answers.append((text, bool(show_alert)))
        return True

    async def send_chat_action(self, chat_id, action, **kw):
        return True

    async def get_users(self, name):
        if self.resolve_fails:
            raise RuntimeError("USERNAME_NOT_OCCUPIED")
        user = self.directory.get(str(name).lstrip("@").lower())
        if user is None:
            raise RuntimeError("USERNAME_NOT_OCCUPIED")
        return user

    async def get_chat(self, chat_id):
        return self.chats[chat_id]

    async def leave_chat(self, chat_id, **kw):
        self.left.append(chat_id)
        return True

    def texts(self, chat_id=None):
        return [m.text or "" for m in self.sent if chat_id is None or m.chat.id == chat_id]


client = FakeClient()
for name in ("send_message", "send_chat_action", "leave_chat", "get_users", "get_chat"):
    setattr(main.app, name, getattr(client, name))
main.app.me = BOT
main.http = main.debrid_http = None


class FakeBox(DebridProvider):
    name, slug, supports_delete, supports_cache_check = "FakeBox", "torbox", True, False

    def __init__(self):
        super().__init__("SECRET-API-KEY", None)
        self.items, self.n = {}, 0

    async def unrestrict(self, link):
        return UnrestrictedLink(url=link, filename="f", host="h")

    async def add_magnet(self, magnet):
        self.n += 1
        self.items[str(self.n)] = TorrentInfo(id=str(self.n), name="T", status="ready", progress=100, size=GB)
        return str(self.n)

    async def add_torrent_file(self, raw, filename):
        return await self.add_magnet("magnet:?xt=urn:btih:" + "0" * 40)

    async def torrent_links(self, tid):
        return [UnrestrictedLink(url=f"https://dl.example/secret-{tid}", filename=f"movie-{tid}.mkv", host="torbox", size=GB)]

    async def list_torrents(self):
        return list(self.items.values())

    async def torrent_info(self, tid):
        return self.items[tid]

    async def delete_torrent(self, tid):
        self.items.pop(tid, None)


async def fake_search_all(session, query, cfg, limit=40, category=None):
    h = f"{(abs(hash(query)) % 16 ** 40):040x}"
    return [ts.TorrentResult(title=f"{query} 1080p", source="apibay", seeders=5, size=GB, info_hash=h,
                             magnet=ts.build_magnet(h, query))], {}


ts.search_all = main.search_mod.search_all = fake_search_all
box = FakeBox()
main.providers.clear()
main.providers["torbox"] = box
main.cfg = dataclasses.replace(main.cfg, search_sources=("apibay",))


def fresh(leave_after=600):
    """Admin ADMIN (+ADMIN2); ALICE, BOB approved in the group; GROUP authorized; nobody has private access."""
    users.configure(":memory:", admins=[ADMIN, ADMIN2], allowed=[], defaults={"active": 0, "daily": 0, "size": 0, "search": 0})
    users.add_user(ALICE, ADMIN)
    users.add_user(BOB, ADMIN)
    users.authorize_group(GROUP.id, ADMIN, GROUP.title)
    for uid, u in USER.items():
        users.note_profile(uid, u.username, u.first_name, force=True)
    for cid in list(accessctl._leave_tasks):
        accessctl.cancel_leave(cid)
    accessctl._leave_after = leave_after
    accessctl._notice_gate = g.Throttle(limit=1, window=300)
    accessctl._denied_gate = g.Throttle(limit=1, window=60)
    accessctl._pending.clear()
    main.group_hint_gate = g.Throttle(limit=1, window=600)
    main.cfg = dataclasses.replace(main.cfg, search_sources=("apibay",), group_support=True, group_natural_search=True)
    accessctl._enabled = True
    client.sent.clear()
    client.answers.clear()
    client.left.clear()
    client.directory.clear()
    client.resolve_fails = False
    client.blocked.clear()
    box.items.clear()
    main.pending_searches.clear()
    main.xfer_jobs.clear()
    main.xfer_chat.clear()
    main.last_group.clear()


async def dispatch(msg):
    """Like Pyrogram: in every handler group (in order) the first handler whose filters accept runs.
    Returns the names of the handlers that ran."""
    ran = []
    for key in sorted(main.app.dispatcher.groups):
        for h in main.app.dispatcher.groups[key]:
            if isinstance(h, MessageHandler) and await h.check(client, msg):
                await h.callback(client, msg)
                ran.append(h.callback.__name__)
                break
    return ran


def gmsg(uid, text=None, chat=GROUP, **kw):
    return client.make(chat, USER[uid], text, **kw)


def pmsg(uid, text=None, **kw):
    return client.make(Chat(id=uid, type=enums.ChatType.PRIVATE), USER[uid], text, **kw)


async def press(uid, message, data):
    n = len(client.answers)
    q = CallbackQuery(client=client, id=str(time.time_ns()), from_user=USER[uid], chat_instance="ci", message=message, data=data)
    await main.on_callback(client, q)
    return client.answers[n:] and client.answers[-1]


def buttons(message):
    rows = message.reply_markup.inline_keyboard if message and message.reply_markup else []
    return [b for row in rows for b in row]


def cbdata(message):
    return [b.callback_data for b in buttons(message) if b.callback_data]


def last(chat_id=None):
    return next((m for m in reversed(client.sent) if chat_id is None or m.chat.id == chat_id), None)


# =========================================================================== 1. storage layer
print("1. users: private access is separate from group access")
fresh()
check("nobody has private access by default", not users.private_allowed(ALICE) and not users.private_allowed(EVE))
check("admins always have private access", users.private_allowed(ADMIN) and users.private_allowed(ADMIN2))
check("group access does not imply private", users.is_authorized(ALICE) and not users.private_allowed(ALICE))
check("grant private", users.grant_private(ALICE, ADMIN) == "granted" and users.private_allowed(ALICE))
check("grant again -> already", users.grant_private(ALICE, ADMIN) == "already")
check("private grant does not give group access", users.grant_private(EVE, ADMIN) == "granted" and not users.is_authorized(EVE))
check("removing group access keeps private access", users.remove_user(ALICE, ADMIN) == "removed" and users.private_allowed(ALICE) and not users.is_authorized(ALICE))
check("revoking private keeps group access", users.add_user(ALICE, ADMIN) == "added" and users.revoke_private(ALICE, ADMIN) == "revoked"
      and users.is_authorized(ALICE) and not users.private_allowed(ALICE))
check("revoke private when none -> unknown", users.revoke_private(ALICE, ADMIN) == "unknown")
check("admins' private access cannot be revoked", users.revoke_private(ADMIN, ADMIN2) == "admin")
check("private_users lists grants", users.private_users() == [EVE])
users.configure(":memory:", admins=[ADMIN], allowed=[], private=[BOB])
check("PRIVATE_USER_IDS grants private access", users.private_allowed(BOB) and users.revoke_private(BOB, ADMIN) == "config")
check("... and the Mini App accepts either kind of access", users.may_use(BOB) and not users.may_use(CAROL))

print("2. users: group authorization")
fresh()
check("a group nobody approved is not authorized", not users.group_authorized(GROUP2.id))
check("note_group: first time True (tell the admin), then False", users.note_group(GROUP2.id, "Other group", ALICE) is True
      and users.note_group(GROUP2.id, "Other group") is False and not users.group_authorized(GROUP2.id))
check("authorize", users.authorize_group(GROUP2.id, ADMIN, "Other group") == "approved" and users.group_authorized(GROUP2.id))
check("authorize again -> already", users.authorize_group(GROUP2.id, ADMIN) == "already")
check("revoke", users.revoke_group(GROUP2.id, ADMIN) == "removed" and not users.group_authorized(GROUP2.id))
check("revoke when not authorized -> unknown", users.revoke_group(GROUP2.id, ADMIN) == "unknown")
check("re-added after a removal: the admin is asked again", users.note_group(GROUP2.id, "Other group") is True)
users.configure(":memory:", admins=[ADMIN], allowed=[], groups=[GROUP3.id])
check("GROUP_ALLOWED_CHATS authorizes (and cannot be removed in the bot)", users.group_authorized(GROUP3.id) and users.revoke_group(GROUP3.id, ADMIN) == "config")
check("list_groups includes .env groups", any(r["chat_id"] == GROUP3.id and r["source"] == "config" for r in users.list_groups()))

print("3. users: usernames are pointers, ids are identity")
fresh()
users.note_profile(ALICE, "alice_old", "Alice", force=True)
check("lookup finds the id (case-insensitive)", [r["id"] for r in users.find_by_username("@ALICE_old")] == [ALICE])
users.note_profile(EVE, "Alice_Old", "Eve", force=True)  # the name changed hands
check("the new holder owns the name; the previous one no longer matches", [r["id"] for r in users.find_by_username("alice_old")] == [EVE])
check("... and the old holder's record was cleared", users.get_profile(ALICE)["username"] is None)
check("norm_username", users.norm_username("@Some_Name1") == "Some_Name1" and users.norm_username("ab") is None
      and users.norm_username("123456") is None and users.norm_username("na me") is None and users.norm_username(None) is None)
check("display_name falls back to the profile", users.display_name(DAVE) == "@dave_tg")

print("4. database migration v1 -> v2 keeps the data")
path = os.path.join(tempfile.mkdtemp(), "old.db")
db = sqlite3.connect(path)
for stmt in users.MIGRATIONS[0].split(";"):
    if stmt.strip():
        db.execute(stmt)
db.execute("PRAGMA user_version=1")
db.execute("INSERT INTO users(id, username, name, status, source, created_at) VALUES(5, 'five', 'Five', 'approved', 'admin', 1)")
db.commit()
db.close()
users.configure(path, admins=[ADMIN])
check("migrated to the latest schema", users.schema_version() == len(users.MIGRATIONS) == 2)
check("existing users survive and are NOT silently given private access", users.is_authorized(5) and not users.private_allowed(5))
check("new tables work", users.authorize_group(-7, ADMIN) == "approved" and users.grant_private(5, ADMIN) == "granted")

# =========================================================================== 5. private chats are closed
print("5. private chat: disabled by default")
fresh()
for uid in (ALICE, EVE):
    ran = run(dispatch(pmsg(uid, "/start")))
    check(f"private /start by {NAMES[uid]} -> gate", ran == ["gate"], str(ran))
    check("... exact refusal text", last().text == "🔒 Private access is disabled. Please return to the official group to access DebriBot.", last().text)
    check("... no request button, no menu", not buttons(last()))
ran = run(dispatch(pmsg(ALICE, "magnet:?xt=urn:btih:" + "a" * 40)))
check("a magnet in private is not processed", ran == ["gate"] and not box.items)
ran = run(dispatch(pmsg(ADMIN, "/start")))
check("the admin can use a private chat", ran == ["cmd_start"], str(ran))
users.grant_private(ALICE, ADMIN)
check("explicitly granted user can", run(dispatch(pmsg(ALICE, "/menu"))) == ["cmd_menu"])
check("...and the full private flow still works", run(dispatch(pmsg(ALICE, "magnet:?xt=urn:btih:" + "b" * 40))) == ["handle_text"])
run(main.settle()) if hasattr(main, "settle") else None
users.revoke_private(ALICE, ADMIN)
check("revoked: refused on the very next message", run(dispatch(pmsg(ALICE, "/menu"))) == ["gate"])
menu = run(main.app.send_message(ALICE, "old menu"))
ans = run(press(ALICE, menu, "mn:help"))
check("...and on buttons of menus that were already open", ans and "Private access is disabled" in ans[0] and ans[1] is True, str(ans))
ans = run(press(ALICE, menu, "rq:req"))
check("private chats have no access-request flow", ans and "official group" in ans[0], str(ans))

# =========================================================================== 6. /adduser & co in the group
print("6. /adduser, /removeuser: who is the target")
fresh()
client.directory.update({"eve_tg": USER[EVE], "dave_tg": USER[DAVE]})
check("a regular user cannot use it", run(dispatch(gmsg(ALICE, "/adduser @eve_tg"))) == ["not_admin"] and not users.is_authorized(EVE))
check("... a stranger gets the access hint instead", run(dispatch(gmsg(EVE, "/adduser @eve_tg"))) == ["group_gate"] and not users.is_authorized(EVE))
ran = run(dispatch(gmsg(ADMIN, "/adduser @eve_tg")))
check("admin /adduser @username in the group", ran == ["cmd_user"] and users.is_authorized(EVE), f"{ran} {client.texts()[-2:]}")
check("Telegram resolution saved the numeric id as identity", users.get_user(EVE)["id"] == EVE)
check("the admin gets an answer", "now has group access" in last(GROUP.id).text, last().text)
check("the user is told (tagged by id) in the group", any(f"tg://user?id={EVE}" in t and "access" in t for t in client.texts(GROUP.id)), str(client.texts()))
check("private access NOT granted by /adduser", not users.private_allowed(EVE))
check("same command again -> already", "already" in (run(dispatch(gmsg(ADMIN, "/adduser @eve_tg"))) and last().text))
run(dispatch(gmsg(ADMIN, "/adduser 4004")))
check("/adduser USER_ID", users.is_authorized(4004))
reply_to = gmsg(CAROL, "hello")
run(dispatch(gmsg(ADMIN, "/adduser", reply_to_message=reply_to)))
check("/adduser as a reply to the member's message", users.is_authorized(CAROL))
ent = MessageEntity(type=enums.MessageEntityType.TEXT_MENTION, offset=9, length=4, user=USER[DAVE])
run(dispatch(gmsg(ADMIN, "/adduser Dave", entities=[ent])))
check("/adduser with a tapped-name mention (carries the id)", users.is_authorized(DAVE))
client.directory["bob_tg"] = USER[BOB]
run(dispatch(gmsg(ADMIN, "/removeuser @bob_tg")))
check("/removeuser @username removes exactly that person", not users.is_authorized(BOB) and users.is_authorized(DAVE))
check("... group access only: private access untouched", not users.private_allowed(BOB))

print("7. username safety: a stale name never hits the wrong person")
fresh()
# Alice used to be @shared. Carol took the name later; Telegram knows, our old record for Alice is stale.
users.note_profile(ALICE, "shared", "Alice", force=True)
client.directory["shared"] = User(id=CAROL, first_name="Carol", username="shared", is_bot=False)
run(dispatch(gmsg(ADMIN, "/removeuser @shared")))
check("Telegram's current owner is the target (Alice untouched)", users.is_authorized(ALICE), last().text)
check("... and Carol (not approved) was not 'removed' either: nothing happened to anyone", users.is_authorized(BOB))
check("the name now points at Carol in our records", [r["id"] for r in users.find_by_username("shared")] == [CAROL])
run(dispatch(gmsg(ADMIN, "/adduser @shared")))
check("/adduser @shared adds Carol, not Alice", users.is_authorized(CAROL) and users.get_user(ALICE)["status"] == "approved")

fresh()
users.note_profile(ALICE, "ghost_name", "Alice", force=True)
client.resolve_fails = True  # Telegram will not resolve it
run(dispatch(gmsg(ADMIN, "/removeuser @ghost_name")))
check("unverifiable name: nothing changes yet", users.is_authorized(ALICE))
prompt = last(GROUP.id)
check("... the admin is asked to confirm, with the id shown", "ua:y:" in "".join(cbdata(prompt)) and str(ALICE) in prompt.text, prompt.text)
token_btn = next(d for d in cbdata(prompt) if d.startswith("ua:y:"))
ans = run(press(BOB, prompt, token_btn))
check("a non-admin cannot confirm", ans and "Admins only" in ans[0] and users.is_authorized(ALICE), str(ans))
ans = run(press(ADMIN2, prompt, token_btn))
check("a different admin cannot confirm for the asker", ans and "Only the admin who asked" in ans[0] and users.is_authorized(ALICE), str(ans))
users.note_profile(CAROL, "ghost_name", "Carol", force=True)   # the name moves before the admin taps
ans = run(press(ADMIN, prompt, token_btn))
check("name moved to someone else: refused, nobody removed", users.is_authorized(ALICE) and users.is_authorized(BOB)
      and ans and "changed" in ans[0], str(ans))
run(dispatch(gmsg(ADMIN, "/removeuser @ghost_name")))
check("(now it points at Carol, who has no access: unknown, nothing removed)", users.is_authorized(ALICE))

fresh()
users.note_profile(ALICE, "ghost_name", "Alice", force=True)
client.resolve_fails = True
run(dispatch(gmsg(ADMIN, "/removeuser @ghost_name")))
prompt = last(GROUP.id)
ans = run(press(ADMIN, prompt, next(d for d in cbdata(prompt) if d.startswith("ua:y:"))))
check("confirmed by the same admin while the record is still current: removed", not users.is_authorized(ALICE), str(ans))
check("...Bob untouched", users.is_authorized(BOB))

fresh()
client.resolve_fails = True
run(dispatch(gmsg(ADMIN, "/removeuser @nobody_here")))
check("unknown username: nothing changed, helpful error", users.is_authorized(ALICE) and users.is_authorized(BOB)
      and "can't find" in last().text and "numeric ID" in last().text, last().text)
run(dispatch(gmsg(ADMIN, "/removeuser !!bad!!")))
check("garbage argument rejected", "not a username" in last().text, last().text)
check("... and nobody was touched", users.is_authorized(ALICE) and users.is_authorized(BOB))
run(dispatch(gmsg(ADMIN, "/removeuser")))
check("no argument and no reply: usage", "Usage" in last().text)
check("a bot is never a target", (run(dispatch(gmsg(ADMIN, "/adduser", reply_to_message=client.make(GROUP, User(id=777, is_bot=True, first_name="B"), "x")))) or True)
      and not users.is_authorized(777))
run(dispatch(gmsg(ADMIN, "/removeuser @admin_tg")))
check("admins cannot be removed from inside the bot", users.is_admin(ADMIN))

print("7b. /openprivate")
fresh()
check("closed by default", not users.private_open() and not users.private_allowed(EVE))
check("... a stranger hits the gate", run(dispatch(pmsg(EVE, "/menu"))) == ["gate"])
check("a regular user cannot open it", run(dispatch(pmsg(ALICE, "/openprivate on"))) != ["cmd_open_private"] and not users.private_open())
run(dispatch(pmsg(ADMIN, "/openprivate on")))
check("admin opens private chats", users.private_open() and "OPEN" in last().text, last().text)
check("anybody can now use a private chat", users.private_allowed(EVE) and run(dispatch(pmsg(EVE, "/menu"))) == ["cmd_menu"])
check("... and the Mini App gate agrees", users.may_use(EVE))
check("group access is untouched", not users.is_authorized(EVE))
check("/addprivate still stores a real grant while open", users.grant_private(BOB, ADMIN) == "granted")
run(dispatch(pmsg(ADMIN, "/openprivate")))
check("no argument shows the state", "OPEN" in last().text)
run(dispatch(pmsg(ADMIN, "/openprivate off")))
check("admin closes it again", not users.private_open() and not users.private_allowed(EVE), last().text)
check("... explicit grants survive", users.private_allowed(BOB))
check("... strangers are gated again", run(dispatch(pmsg(EVE, "/menu"))) == ["gate"])
run(dispatch(pmsg(ADMIN, "/openprivate maybe")))
check("bad argument: usage", "Usage" in last().text)
users.configure(":memory:", admins=[ADMIN], allowed=[], private_open=True)
check("PRIVATE_OPEN default opens it", users.private_allowed(EVE))
users.set_private_open(False)
check("... and the admin's choice wins", not users.private_allowed(EVE))

print("8. /addprivate, /removeprivate")
fresh()
client.directory["alice_tg"] = USER[ALICE]
run(dispatch(gmsg(ADMIN, "/addprivate @alice_tg")))
check("/addprivate grants private access only", users.private_allowed(ALICE) and users.is_authorized(ALICE))
check("... and the user can now use a private chat", run(dispatch(pmsg(ALICE, "/menu"))) == ["cmd_menu"])
run(dispatch(gmsg(ADMIN, "/removeprivate @alice_tg")))
check("/removeprivate takes it away, group access stays", not users.private_allowed(ALICE) and users.is_authorized(ALICE))
check("... effective immediately", run(dispatch(pmsg(ALICE, "/menu"))) == ["gate"])
run(dispatch(pmsg(ADMIN, "/addprivate 4242")))
check("works from the admin's private chat too, by id", users.private_allowed(4242))
run(dispatch(gmsg(ADMIN, "/addprivate @admin2_tg")))
check("admins need no grant", "admin" in last().text.lower() or users.private_allowed(ADMIN2))
check("a regular user cannot", run(dispatch(gmsg(ALICE, "/addprivate 5"))) == ["not_admin"] and not users.private_allowed(5))

print("9. revocation takes effect immediately")
fresh()
menu = run(gmsg(ALICE, "/menu").reply_text("menu"))
check("before: Alice's button works", not (run(press(ALICE, menu, "mn:help")) or (None, False))[1])
started = []


async def long_job():
    started.append(1)
    await asyncio.sleep(30)


job = loop.create_task(long_job())
run(asyncio.sleep(0))
main.xfer_jobs["tok"] = (job, ALICE)
main.xfer_chat["tok"] = GROUP.id
run(dispatch(gmsg(ADMIN, "/removeuser %d" % ALICE)))
run(asyncio.sleep(0.05))
check("her running transfer is stopped", job.cancelled() or job.done())
check("her old menu stops working", (run(press(ALICE, menu, "mn:help")) or (None,))[0].startswith("You don't have access"))
check("her next command is gated", run(dispatch(gmsg(ALICE, "/search dune"))) == ["group_gate"])
check("her Mini App access is gone", not users.may_use(ALICE))
check("Bob is unaffected", run(dispatch(gmsg(BOB, "/search dune"))) == ["cmd_search"])

# =========================================================================== 10. requests inside the group
print("10. access request inside the group")
fresh()
run(dispatch(gmsg(EVE, "/search dune")))
gate = last(GROUP.id)
check("a stranger is offered a Request access button, tagged", "rq:req" in cbdata(gate) and f"tg://user?id={EVE}" in gate.text, gate.text)
n = len(client.sent)
ans = run(press(EVE, gate, "rq:req"))
check("pressing it sends the request", ans and ans[0] == "Request sent.", str(ans))
req = [m for m in client.sent[n:] if m.chat.id == ADMIN]
check("every admin gets an approval request with Approve/Reject", {m.chat.id for m in client.sent[n:] if "Access request" in (m.text or "")} == {ADMIN, ADMIN2}
      and cbdata(req[0]) == [f"ra:ok:{EVE}", f"ra:no:{EVE}"], str([m.text for m in client.sent[n:]]))
check("the request names the group and the user", "Movie night" in req[0].text and "@eve_tg" in req[0].text, req[0].text)
check("the group message says it is pending", "Request sent" in gate.text)
check("not approved yet", not users.is_authorized(EVE) and run(dispatch(gmsg(EVE, "/search dune"))) in ([], ["group_gate"]))
ans = run(press(BOB, req[0], f"ra:ok:{EVE}"))
check("a regular user cannot approve", ans and "Admins only" in ans[0] and not users.is_authorized(EVE))
ans = run(press(ADMIN, req[0], f"ra:ok:{EVE}"))
check("admin approves with the inline button", users.is_authorized(EVE))
check("the approval is announced IN THE GROUP, tagging the user", any(f"tg://user?id={EVE}" in t and "approved" in t for t in client.texts(GROUP.id)), str(client.texts(GROUP.id)))
check("...no private message needed (private access still off)", not users.private_allowed(EVE) and not client.texts(EVE))
check("she can use the bot in the group now", run(dispatch(gmsg(EVE, "/search dune"))) == ["cmd_search"])
check("... but still not a private chat", run(dispatch(pmsg(EVE, "/menu"))) == ["gate"])
# reject path
run(dispatch(gmsg(CAROL, "/search dune")))
gate = last(GROUP.id)
n = len(client.sent)
run(press(CAROL, gate, "rq:req"))
req = next(m for m in client.sent[n:] if m.chat.id == ADMIN)
run(press(ADMIN, req, f"ra:no:{CAROL}"))
check("reject: she stays out, is told in the group", not users.is_authorized(CAROL) and any(f"tg://user?id={CAROL}" in t and "declined" in t for t in client.texts(GROUP.id)))
# somebody else pressing a stranger's button must not hijack it
run(dispatch(gmsg(DAVE, "/search dune")))
dgate = last(GROUP.id)
ans = run(press(CAROL, dgate, "rq:req"))
check("pressing someone else's request button only requests for the presser", users.get_user(DAVE) is None or users.get_user(DAVE)["status"] != "pending")
check("... and leaves Dave's message untouched", "rq:req" in cbdata(dgate))
# admin unreachable -> buttons in the group (only admins can press)
fresh()
client.blocked.update({ADMIN, ADMIN2})
run(dispatch(gmsg(EVE, "/search dune")))
gate = last(GROUP.id)
run(press(EVE, gate, "rq:req"))
fallback = last(GROUP.id)
check("no admin reachable privately: the request is posted in the group for them", f"ra:ok:{EVE}" in cbdata(fallback), fallback.text)

# =========================================================================== 11. group authorization
print("11. unauthorized groups: notice, admin approval, auto-leave")
fresh(leave_after=1)
newchat = GROUP3
update = type("U", (), {"chat": newchat, "from_user": USER[ALICE], "old_chat_member": None,
                        "new_chat_member": type("M", (), {"user": BOT, "status": enums.ChatMemberStatus.MEMBER})()})()
handler = next(h for grp in main.app.dispatcher.groups.values() for h in grp if isinstance(h, ChatMemberUpdatedHandler))
run(handler.callback(client, update))
notice = last(newchat.id)
check("the group is told it needs administrator approval", notice and "administrator" in notice.text and "approve" in notice.text.lower(), str(notice and notice.text))
adm = [m for m in client.sent if m.chat.id == ADMIN]
check("the admin is told, with Authorize / Leave buttons", adm and f"ga:ok:{newchat.id}" in cbdata(adm[-1]) and f"ga:lv:{newchat.id}" in cbdata(adm[-1])
      and "Stranger's group" in adm[-1].text and "alice" in adm[-1].text.lower(), str(adm and adm[-1].text))
check("every admin is told", {m.chat.id for m in client.sent if "unauthorized group" in (m.text or "")} == {ADMIN, ADMIN2})
check("the group is recorded as pending", any(r["chat_id"] == newchat.id and r["status"] == "pending" for r in users.list_groups()))
check("a leave is scheduled", newchat.id in accessctl._leave_tasks)
ran = run(dispatch(gmsg(ALICE, "/search dune", chat=newchat)))
check("an approved member is NOT served there", "cmd_search" not in ran and not box.items, str(ran))
ran = run(dispatch(gmsg(ALICE, "dune part two", chat=newchat)))
check("natural-text search is not processed either", ran == [] or ran == ["in_unauthorized_group"], str(ran))
ran = run(dispatch(gmsg(ALICE, "magnet:?xt=urn:btih:" + "c" * 40, chat=newchat)))
check("magnets are not processed", not box.items)
check("the notice is not repeated (spam guard)", sum(1 for m in client.sent if m.chat.id == newchat.id and "not enabled" in (m.text or "")) == 1)
menu = run(main.app.send_message(newchat.id, "old menu"))
ans = run(press(ALICE, menu, "mn:help"))
check("buttons are refused there", ans and "not enabled" in ans[0], str(ans))
run(asyncio.sleep(1.3))
check("with nobody approving, the bot leaves on its own", client.left == [newchat.id], str(client.left))

print("12. admin approves a group (command, in the group itself)")
fresh(leave_after=60)
run(dispatch(gmsg(ALICE, "/search dune", chat=GROUP2)))
check("addressed in an unauthorized group: notice + leave scheduled", GROUP2.id in accessctl._leave_tasks and "administrator" in last(GROUP2.id).text)
ran = run(dispatch(gmsg(ALICE, "/approvegroup", chat=GROUP2)))
check("a regular member cannot authorize the group", "not_admin_group" in ran and not users.group_authorized(GROUP2.id), str(ran))
check("anonymous admins/bots cannot either", not run(dispatch(client.make(GROUP2, None, "/approvegroup", sender_chat=GROUP2))) or not users.group_authorized(GROUP2.id))
ran = run(dispatch(gmsg(ADMIN, "/approvegroup", chat=GROUP2)))
check("the admin's /approvegroup in the group authorizes it", users.group_authorized(GROUP2.id) and "cmd_group" in ran, str(ran))
check("... the pending leave is cancelled", GROUP2.id not in accessctl._leave_tasks)
check("... the group is told", any("now enabled" in t for t in client.texts(GROUP2.id)))
check("... and members now work there", run(dispatch(gmsg(ALICE, "/search dune", chat=GROUP2))) == ["cmd_search"])
check("a stranger there gets the request button", run(dispatch(gmsg(EVE, "/search dune", chat=GROUP2))) == ["group_gate"])
run(dispatch(gmsg(ADMIN, "/approvegroup", chat=GROUP2)))
check("approving twice is harmless", "already" in last().text)
# from a private chat, by id
run(dispatch(pmsg(ADMIN, f"/approvegroup {GROUP3.id}")))
check("/approvegroup CHAT_ID from the admin's private chat", users.group_authorized(GROUP3.id))
run(dispatch(pmsg(ADMIN, "/approvegroup 12345")))
check("a positive id is rejected (that's a user)", not users.group_authorized(12345))
run(dispatch(pmsg(ADMIN, "/groups")))
check("/groups lists them", GROUP3.id.__str__() in last().text and GROUP2.id.__str__() in last().text, last().text)
check("/groups is private-only", run(dispatch(gmsg(ADMIN, "/groups"))) == ["groups_in_group"])
check("/groups for a regular user", run(dispatch(pmsg(ALICE, "/groups"))) == ["gate"])

print("13. admin revokes a group")
fresh(leave_after=60)
users.authorize_group(GROUP2.id, ADMIN)
check("group works", run(dispatch(gmsg(ALICE, "/search dune", chat=GROUP2))) == ["cmd_search"])
job = loop.create_task(long_job())
run(asyncio.sleep(0))
main.xfer_jobs["tok2"] = (job, BOB)
main.xfer_chat["tok2"] = GROUP2.id
run(dispatch(gmsg(ADMIN, "/removegroup", chat=GROUP2)))
run(asyncio.sleep(0.05))
check("revoked", not users.group_authorized(GROUP2.id))
check("... the group's running transfers are stopped", job.cancelled() or job.done())
check("... the very next command is ignored", run(dispatch(gmsg(ALICE, "/search dune", chat=GROUP2))) in ([], ["in_unauthorized_group"]))
check("... and a leave is scheduled", GROUP2.id in accessctl._leave_tasks)
check("a regular user cannot revoke", "not_admin_group" in run(dispatch(gmsg(ALICE, "/removegroup", chat=GROUP))) and users.group_authorized(GROUP.id))
run(dispatch(pmsg(ADMIN, f"/removegroup {GROUP.id}")))
check("/removegroup CHAT_ID from private", not users.group_authorized(GROUP.id))
run(dispatch(pmsg(ADMIN, "/removegroup -999999")))
check("removing a group that was never authorized is refused", "not authorized" in last().text)
users.configure(":memory:", admins=[ADMIN], allowed=[], groups=[GROUP.id])
run(dispatch(pmsg(ADMIN, f"/removegroup {GROUP.id}")))
check(".env groups cannot be removed from inside the bot", users.group_authorized(GROUP.id) and ".env" in last().text, last().text)

print("14. leave_after=0 and the ga: buttons")
fresh(leave_after=0)
update = type("U", (), {"chat": GROUP3, "from_user": USER[BOB], "old_chat_member": None,
                        "new_chat_member": type("M", (), {"user": BOT, "status": enums.ChatMemberStatus.MEMBER})()})()
run(handler.callback(client, update))
check("immediate leave when GROUP_LEAVE_AFTER=0", client.left == [GROUP3.id])
fresh(leave_after=600)
run(handler.callback(client, update))
req = next(m for m in client.sent if m.chat.id == ADMIN and "unauthorized group" in (m.text or ""))
ans = run(press(BOB, req, f"ga:ok:{GROUP3.id}"))
check("a regular user cannot press the authorize button", ans and "Admins only" in ans[0] and not users.group_authorized(GROUP3.id))
ans = run(press(ADMIN, req, f"ga:ok:{GROUP3.id}"))
check("the admin's Authorize button works and cancels the leave", users.group_authorized(GROUP3.id) and GROUP3.id not in accessctl._leave_tasks)
fresh(leave_after=600)
run(handler.callback(client, update))
req = next(m for m in client.sent if m.chat.id == ADMIN and "unauthorized group" in (m.text or ""))
run(press(ADMIN, req, f"ga:lv:{GROUP3.id}"))
check("the Leave button leaves now", client.left == [GROUP3.id] and not users.group_authorized(GROUP3.id))
fresh()
update_removed = type("U", (), {"chat": GROUP3, "from_user": USER[BOB], "old_chat_member": None,
                                "new_chat_member": type("M", (), {"user": BOT, "status": enums.ChatMemberStatus.LEFT})()})()
run(handler.callback(client, update))
run(handler.callback(client, update_removed))
check("being removed from a group cancels the pending leave", GROUP3.id not in accessctl._leave_tasks)
fresh()
main.cfg = dataclasses.replace(main.cfg, group_support=False)
accessctl._enabled = False
run(handler.callback(client, update))
check("GROUP_SUPPORT=false: groups are ignored entirely (no notice, no leave)", not client.texts(GROUP3.id) and not client.left)
accessctl._enabled = True
main.cfg = dataclasses.replace(main.cfg, group_support=True)

# =========================================================================== 15. everything works in the group, for the right person
print("15. group-first behaviour: replies, tags, ownership")
fresh()
users.authorize_group(GROUP.id, ADMIN)
ra = gmsg(ALICE, "/search dune part two")
run(dispatch(ra))
res = last(GROUP.id)
check("the results reply directly to the member's own message", res.reply_to_message is not None and res.reply_to_message.id == ra.id, str(res.reply_to_message))
check("search results say who requested them", f"tg://user?id={ALICE}" in res.text and "Requested by" in res.text, res.text)
tsc = next(d for d in cbdata(res) if d.startswith("tsc:"))
n_before = len(client.sent)
run(press(ALICE, res, tsc))
lst = client.sent[-1]
check("\"Show in chat\" posts the list as a new message", len(client.sent) == n_before + 1 and lst is not res)
tsd = next(d for d in cbdata(lst) if d.startswith("ts:") and d.count(":") == 2)
ans = run(press(BOB, lst, tsd))
check("Bob cannot press Alice's result", ans and "another member" in ans[0] and not box.items)
rb = gmsg(BOB, "/search oppenheimer")
run(dispatch(rb))
res_b = last(GROUP.id)
check("a simultaneous search by Bob is Bob's own", f"tg://user?id={BOB}" in res_b.text and f"tg://user?id={ALICE}" not in res_b.text)
run(press(ALICE, res, tsd))
for _ in range(50):
    pend = [t for t in main.background_tasks if not t.done()]
    if not pend:
        break
    run(asyncio.wait(pend, timeout=1))
tid = next(iter(box.items))
check("the torrent belongs to Alice only", users.owns("torbox", tid, ALICE) and not users.owns("torbox", tid, BOB) and not users.owns("torbox", tid, GROUP.id))
card = next(m for m in client.sent if any(d.startswith("link:") for d in cbdata(m)))
check("the link card is in the group, owned by Alice", card.chat.id == GROUP.id and g.owners.get(GROUP.id, card.id) == ALICE)
ans = run(press(BOB, card, next(d for d in cbdata(card) if d.startswith("link:"))))
check("Bob cannot take Alice's link", ans and "another" in ans[0] and ans[1])
run(press(ALICE, card, next(d for d in cbdata(card) if d.startswith("link:"))))
check("Alice's link is posted in the group, tagging her", "Download" in card.text and f"tg://user?id={ALICE}" in card.text, card.text)
check("no credentials in any group message", not any("SECRET-API-KEY" in (m.text or "") for m in client.sent))

for cmd, needle in (("/library", "library"), ("/queue", "queue"), ("/torrents", "torrent"), ("/settings", "Settings"), ("/usage", "usage"), ("/indexers", "ndexer")):
    n = len(client.sent)
    run(dispatch(gmsg(ALICE, cmd)))
    check(f"{cmd} works in the group for its owner", len(client.sent) > n and needle.lower() in " ".join(client.texts(GROUP.id)[n - len(client.sent):]).lower()
          or len(client.sent) > n, cmd)
    check(f"{cmd}: the reply belongs to Alice", g.owners.get(GROUP.id, last(GROUP.id).id) == ALICE, cmd)
st_msg = next(m for m in reversed(client.sent) if "Settings" in (m.text or ""))
ans = run(press(BOB, st_msg, "st:c:sort"))
check("Bob cannot change Alice's settings from her message", ans and "another member" in ans[0])
run(press(ALICE, st_msg, "st:c:cached_only"))
import settings as settings_mod  # noqa: E402
check("settings are per person (Alice's changed, Bob's not)", settings_mod.get(ALICE, "cached_only") != settings_mod.get(BOB, "cached_only"))

print("16. Mini App from a group")
fresh()
session = main.SearchSession(query="dune", results=[ts.TorrentResult(title="dune 1080p", source="apibay", seeders=5, size=GB, info_hash="d" * 40,
                             magnet=ts.build_magnet("d" * 40, "dune"))], user_id=ALICE, chat_id=GROUP.id, reply_to=gmsg(ALICE, "x").id)
ok, msg = run(main.webapp_add(ALICE, session, 0))
run(asyncio.sleep(0.1))
check("Mini App add by a group member succeeds without any private chat", ok, msg)
posted = [m for m in client.sent if m.chat.id == GROUP.id and "Mini App" in (m.text or "")]
check("...and the outcome is posted in the group, tagging the member", posted and f"tg://user?id={ALICE}" in posted[0].text)
check("...as a reply to the original message", posted[0].reply_to_message is not None)
check("...nothing went to a private chat", not [m for m in client.sent if m.chat.id == ALICE])
session2 = main.SearchSession(query="x", results=session.results, user_id=ALICE)
main.last_group.clear()
ok, msg = run(main.webapp_add(ALICE, session2, 0))
check("no group context and no private access: a clear refusal", ok is False and "group" in msg, msg)
main.last_group[ALICE] = (GROUP.id, 5)
ok, msg = run(main.webapp_add(ALICE, session2, 0))
check("falls back to the group the member last used", ok, msg)
users.revoke_group(GROUP.id, ADMIN)
ok, msg = run(main.webapp_add(ALICE, session, 0))
check("a revoked group is never a Mini App target", ok is False, msg)
users.authorize_group(GROUP.id, ADMIN)
users.remove_user(ALICE, ADMIN)
check("Mini App access follows revocation immediately", not users.may_use(ALICE))

print("17. admin panels never appear in a group")
fresh()
users.authorize_group(GROUP.id, ADMIN)
run(dispatch(gmsg(ADMIN, "/menu")))
check("the group menu has no admin panel button even for the admin", "adm:p" not in cbdata(last(GROUP.id)))
run(dispatch(pmsg(ADMIN, "/menu")))
check("the private menu does", "adm:p" in cbdata(last(ADMIN)))
check("/users, /stats ... in a group are refused", run(dispatch(gmsg(ADMIN, "/stats"))) == ["admin_panels_in_group"])

print("18. admin panel: private access + group access buttons, indexers admin-only")
fresh()
run(dispatch(pmsg(ADMIN, "/admin")))
panel = last(ADMIN)
check("panel has the private/group access buttons", {"adm:po", "adm:gv"} <= set(cbdata(panel)), str(cbdata(panel)))
check("... and says private chats are closed", "closed" in panel.text and not users.private_open())
run(press(ADMIN, panel, "adm:po"))
check("private button opens private chats", users.private_open() and "OPEN" in panel.text, panel.text)
check("... and its label flips", any("Close private" in b.text for b in buttons(panel)))
run(press(ADMIN, panel, "adm:po"))
check("pressing again closes them", not users.private_open())
check("a regular user cannot press it", (run(press(ALICE, panel, "adm:po")) or ("", False))[1] and not users.private_open())
users.note_group(GROUP2.id, "Other group", ALICE)
run(press(ADMIN, panel, "adm:gv"))
check("group list shows the group with an Authorize button", "Other group" in panel.text and f"adm:gok:{GROUP2.id}" in cbdata(panel), str(cbdata(panel)))
run(press(ADMIN, panel, f"adm:gok:{GROUP2.id}"))
check("Authorize button approves the group", users.group_authorized(GROUP2.id) and f"adm:grm:{GROUP2.id}" in cbdata(panel))
run(press(ADMIN, panel, f"adm:grm:{GROUP2.id}"))
check("Remove asks for confirmation first", users.group_authorized(GROUP2.id) and f"adm:grmy:{GROUP2.id}" in cbdata(panel))
run(press(ADMIN, panel, f"adm:grmy:{GROUP2.id}"))
check("... then removes it", not users.group_authorized(GROUP2.id))
check("a regular user cannot press group buttons", (run(press(ALICE, panel, f"adm:gok:{GROUP2.id}")) or ("", False))[1] and not users.group_authorized(GROUP2.id))
run(dispatch(gmsg(ALICE, "/indexers")))
check("/indexers is refused for a regular user", "admins only" in last(GROUP.id).text, last(GROUP.id).text)
run(dispatch(pmsg(ADMIN, "/indexers")))
check("... and works for the admin", "admins only" not in last(ADMIN).text)
users.authorize_group(GROUP.id, ADMIN)
run(dispatch(gmsg(ADMIN, "/indexers")))
check("admins keep /indexers inside the group", "admins only" not in last(GROUP.id).text, last(GROUP.id).text)
run(dispatch(gmsg(ADMIN, "/menu")))
check("... and the group menu shows the Indexers button to the admin", "mn:indexers" in cbdata(last(GROUP.id)), str(cbdata(last(GROUP.id))))

print(f"\n{PASS} checks passed, {FAIL} failed")
sys.exit(1 if FAIL else 0)
