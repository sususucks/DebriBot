"""Multi-user tests: registration, roles, isolation, limits, migration, Mini App auth.

Run from the project folder:
    PYTHONIOENCODING=utf-8 .venv/Scripts/python.exe tests/test_multiuser.py
Uses an in-memory/temporary SQLite database and a fake debrid provider: no network, no Telegram,
no real TorBox account is touched.
"""

import asyncio
import hashlib
import hmac
import json
import os
import socket
import sqlite3
import sys
import tempfile
import time
from urllib.parse import urlencode

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)
os.environ.update(TELEGRAM_API_ID="1", TELEGRAM_API_HASH="x", TELEGRAM_BOT_TOKEN="123:TESTTOKEN")
os.environ["SEARCH_SOURCES"] = "none"

import aiohttp  # noqa: E402

import scoped  # noqa: E402
import store  # noqa: E402
import users  # noqa: E402
import webapp as webapp_mod  # noqa: E402
from debrid.base import DebridError, DebridProvider, TorrentInfo, UnrestrictedLink  # noqa: E402

PASS = FAIL = 0


def check(name, cond, extra=""):
    global PASS, FAIL
    if cond:
        PASS += 1
    else:
        FAIL += 1
        print(f"  FAIL: {name} {extra}")


def raises(coro_or_fn, exc=Exception, contains=None):
    try:
        r = coro_or_fn()
        if asyncio.iscoroutine(r):
            asyncio.get_event_loop().run_until_complete(r)
    except exc as e:
        return contains is None or contains.lower() in str(e).lower()
    return False


ADMIN, ALICE, BOB, EVE = 1000, 2001, 2002, 3003
GB = 1024 ** 3


class FakeTorBox(DebridProvider):
    """In-memory stand-in for the shared account. Dedupes by infohash like TorBox does."""
    name, slug, supports_delete, supports_cache_check = "FakeBox", "torbox", True, False

    def __init__(self):
        super().__init__("key", None)
        self.items: dict[str, TorrentInfo] = {}
        self.n = 0
        self.size_for = {}
        self.delay = 0.0

    async def unrestrict(self, link):
        return UnrestrictedLink(url=link, filename="f", host="h")

    async def add_magnet(self, magnet):
        await asyncio.sleep(self.delay)
        h = magnet.split("btih:")[1][:40].lower()
        for t in self.items.values():
            if t.hash == h:
                return t.id
        self.n += 1
        tid = str(self.n)
        self.items[tid] = TorrentInfo(id=tid, name=f"T-{h[:6]}", status="downloading", progress=10, hash=h,
                                      size=self.size_for.get(h, 1 * GB), created=f"2026-01-{self.n:02d}T00:00:00Z")
        return tid

    async def add_torrent_file(self, raw, filename):
        self.n += 1
        tid = str(self.n)
        self.items[tid] = TorrentInfo(id=tid, name=filename, status="downloading", progress=1, size=GB)
        return tid

    async def torrent_info(self, tid):
        if tid not in self.items:
            raise DebridError("gone")
        return self.items[tid]

    async def torrent_links(self, tid):
        if tid not in self.items:
            raise DebridError("gone")
        return [UnrestrictedLink(url=f"https://dl/{tid}", filename="x.mkv", host="torbox")]

    async def list_torrents(self):
        return [TorrentInfo(**vars(t)) for t in self.items.values()]

    async def delete_torrent(self, tid):
        if tid not in self.items:
            raise DebridError("gone")
        del self.items[tid]


def magnet(n: int) -> str:
    return "magnet:?xt=urn:btih:" + f"{n:040x}"


def run(coro):
    return asyncio.get_event_loop().run_until_complete(coro)


def fresh(**kw):
    users.configure(":memory:", admins=kw.get("admins", [ADMIN]), allowed=kw.get("allowed", []),
                    defaults=kw.get("defaults", {"active": 2, "daily": 3, "size": 0, "search": 3}))
    users.add_user(ALICE, ADMIN)
    users.add_user(BOB, ADMIN)


asyncio.set_event_loop(asyncio.new_event_loop())

# ------------------------------------------------------------------ 1. registration & approval
print("1. registration and approval")
fresh()
check("unknown user not authorized", not users.authorize(EVE, "eve", "Eve"))
check("first request created", users.request_access(EVE, "eve", "Eve") == "created")
check("duplicate request refused", users.request_access(EVE, "eve", "Eve") == "pending")
check("still not authorized while pending", not users.is_authorized(EVE))
check("pending listed", [u["id"] for u in users.pending_requests()] == [EVE])
check("approve works", users.decide(EVE, True, ADMIN))
check("second decision refused", not users.decide(EVE, False, ADMIN))
check("approved user authorized", users.authorize(EVE, "eve", "Eve"))
check("approved user asking again -> approved", users.request_access(EVE, "eve", "Eve") == "approved")
# reject + cooldown
MALLORY = 4004
users.request_access(MALLORY, "mal", "Mal")
check("reject works", users.decide(MALLORY, False, ADMIN))
check("rejected user not authorized", not users.is_authorized(MALLORY))
check("re-request inside cooldown refused", users.request_access(MALLORY, "mal", "Mal") == "cooldown")
users._db().execute("UPDATE users SET decided_at=? WHERE id=?", (int(time.time()) - users.REREQUEST_COOLDOWN - 5, MALLORY))
check("re-request after cooldown allowed", users.request_access(MALLORY, "mal", "Mal") == "created")
# adduser / removeuser
check("adduser new", users.add_user(5005, ADMIN) == "added")
check("adduser again -> already", users.add_user(5005, ADMIN) == "already")
check("authorized after adduser", users.is_authorized(5005))
check("removeuser", users.remove_user(5005, ADMIN) == "removed")
check("removed user blocked", not users.authorize(5005))
check("removed user cannot self re-request", users.request_access(5005, None, None) == "cooldown")
check("admin can restore", users.add_user(5005, ADMIN) == "added" and users.is_authorized(5005))
check("cannot remove admin", users.remove_user(ADMIN, ADMIN) == "config")
check("remove unknown", users.remove_user(999999, ADMIN) == "unknown")

# ------------------------------------------------------------------ 2. roles & ALLOWED_USER_IDS compat
print("2. roles and ALLOWED_USER_IDS compatibility")
fresh()
check("config admin is admin", users.is_admin(ADMIN))
check("regular user is not admin", not users.is_admin(ALICE))
check("admin authorized", users.authorize(ADMIN, "a", "A"))
users.configure(":memory:", admins=[7], allowed=[7, 8, 9])
check("ALLOWED ids authorized", users.authorize(8) and users.authorize(9))
check("others not", not users.authorize(10))
check("ALLOWED user is not admin", not users.is_admin(8))
check("cannot remove an ALLOWED id from the bot", users.remove_user(8, 7) == "config")
users.configure(":memory:", admins=[], allowed=[])
check("fresh install: first user becomes admin", users.authorize(42, "first", "First") and users.is_admin(42))
check("fresh install: second user is not authorized", not users.authorize(43, "second", "Second"))
check("second user is not admin", not users.is_admin(43))

# ------------------------------------------------------------------ 3-5. ownership, isolation, simultaneous
print("3. two users downloading simultaneously")
fresh()
box = FakeTorBox()
box.delay = 0.05
A, B, AD = (scoped.ScopedProvider(box, u) for u in (ALICE, BOB, ADMIN))
ida, idb = run(asyncio.gather(A.add_magnet(magnet(1)), B.add_magnet(magnet(2))))
check("both added", ida != idb and len(box.items) == 2)
check("alice owns hers only", users.owns("torbox", ida, ALICE) and not users.owns("torbox", ida, BOB))
check("bob owns his only", users.owns("torbox", idb, BOB) and not users.owns("torbox", idb, ALICE))
check("alice sees only hers", [t.id for t in run(A.list_torrents())] == [ida])
check("bob sees only his", [t.id for t in run(B.list_torrents())] == [idb])
check("alice library = hers", [t.id for t in run(A.list_all_torrents())] == [ida])

print("4. isolation and unauthorized access")
NF = "Torrent not found."
check("bob cannot read alice's info", raises(lambda: B.torrent_info(ida), DebridError, NF))
check("bob cannot get alice's links", raises(lambda: B.torrent_links(ida), DebridError, NF))
check("bob cannot list alice's files", raises(lambda: B.torrent_files(ida), DebridError, NF))
check("bob cannot restart alice's", raises(lambda: B.restart_torrent(ida), DebridError, NF))
check("bob cannot delete alice's", raises(lambda: B.delete_torrent(ida), DebridError, NF))
check("alice's torrent still exists", ida in box.items)
check("nonexistent id looks identical", raises(lambda: B.torrent_info("99999"), DebridError, NF))
check("alice can read her own", run(A.torrent_info(ida)).id == ida)
check("alice can get her links", len(run(A.torrent_links(ida))) == 1)
check("outsider (no ownership at all) sees nothing", run(scoped.ScopedProvider(box, EVE).list_torrents()) == [])
users.set_limit(ALICE, "size", 0)
# admin
al = run(AD.list_torrents())
check("admin sees every torrent", {t.id for t in al} == {ida, idb})
check("admin sees owner labels", {t.owner for t in al} == {users.display_name(ALICE), users.display_name(BOB)})
check("admin can read anyone's info", run(AD.torrent_info(ida)).id == ida)
run(AD.delete_torrent(idb))
check("admin delete removes it from the account", idb not in box.items)
check("bob lost it too", run(B.list_torrents()) == [])
# shared infohash: both own it, delete by one keeps it for the other
s1, s2 = run(A.add_magnet(magnet(77))), run(B.add_magnet(magnet(77)))
check("same infohash -> same torrent", s1 == s2)
check("both own it", users.owns("torbox", s1, ALICE) and users.owns("torbox", s1, BOB))
run(A.delete_torrent(s1))
check("alice's delete keeps it in the account for bob", s1 in box.items)
check("alice lost access", raises(lambda: A.torrent_info(s1), DebridError, NF))
check("bob still sees it", [t.id for t in run(B.list_torrents())] == [s1])
run(B.delete_torrent(s1))
check("last owner's delete removes it from the account", s1 not in box.items)
# unowned (legacy / external) torrents are admin-only
box.items["900"] = TorrentInfo(id="900", name="old", status="ready", progress=100, hash="ab" * 20, size=GB)
check("users cannot see unassigned torrents", all(t.id != "900" for t in run(A.list_torrents())))
check("users cannot open unassigned torrents", raises(lambda: A.torrent_info("900"), DebridError, NF))
check("admin sees unassigned", any(t.id == "900" and t.owner == "unassigned" for t in run(AD.list_torrents())))
check("legacy claim assigns to admin", users.claim_legacy("torbox", run(box.list_torrents()), ADMIN) >= 1)
check("legacy claim runs once", users.claim_legacy("torbox", run(box.list_torrents()), ADMIN) == 0)
check("legacy torrent now owned by admin", users.owns("torbox", "900", ADMIN))
check("...and still hidden from users", all(t.id != "900" for t in run(A.list_torrents())))

print("5. limits")
fresh(defaults={"active": 2, "daily": 3, "size": 0, "search": 3})
box = FakeTorBox()
A, B, AD = (scoped.ScopedProvider(box, u) for u in (ALICE, BOB, ADMIN))
run(A.add_magnet(magnet(11)))
run(A.add_magnet(magnet(12)))
check("active limit blocks the 3rd", raises(lambda: A.add_magnet(magnet(13)), DebridError, "active download"))
check("bob unaffected by alice's limit", bool(run(B.add_magnet(magnet(14)))))
check("admin is not limited", all(run(AD.add_magnet(magnet(20 + i))) for i in range(5)))
users.set_limit(ALICE, "active", 5)
run(A.add_magnet(magnet(13)))  # active 3 < 5 ; daily now 3
check("daily limit blocks the 4th", raises(lambda: A.add_magnet(magnet(15)), DebridError, "daily"))
check("an already-owned infohash does not burn the daily quota", users.check_add(ALICE, 0, already_owned=True) is None and raises(lambda: users.check_add(ALICE, 0), users.LimitError, "daily"))
users.set_limit(ALICE, "daily", 0)
run(A.add_magnet(magnet(15)))
check("per-user override (daily=0 unlimited) works", users.limits(ALICE)["daily"] == 0)
users.set_limit(ALICE, "daily", None)
check("reset to default restores the default", users.limits(ALICE)["daily"] == 3)
check("limits are per user", users.limits(BOB)["active"] == 2 and users.limits(ALICE)["active"] == 5)
check("admin limits are all unlimited", set(users.limits(ADMIN).values()) == {0})
# size limit
users.set_limit(BOB, "size", 2)
h = f"{99:040x}"
box.size_for[h] = 5 * GB
bid = run(B.add_magnet(magnet(99)))
check("oversize torrent rejected once its size is known", raises(lambda: B.torrent_info(bid), DebridError, "limit"))
check("...and removed from the account", bid not in box.items)
check("...and from bob's ownership", not users.owns("torbox", bid, BOB))
check("pre-add size check", raises(lambda: users.check_size(BOB, 3 * GB), users.LimitError))
check("size within limit passes", users.check_size(BOB, 1 * GB) is None)
done_id = next(iter(users.owned_ids("torbox", ALICE)))
box.items[done_id].status = "ready"
run(A.list_torrents())  # sync marks it completed
users.set_limit(ALICE, "size", 0.0001)
check("completed torrents are never retro-removed", run(A.torrent_info(done_id)).id == done_id and done_id in box.items)
users.set_limit(ALICE, "size", 0)
# search rate
for i in range(3):
    users.begin_search(ALICE, f"q{i}")
check("search rate limit blocks the 4th/min", raises(lambda: users.begin_search(ALICE, "q4"), users.LimitError, "search limit"))
users.begin_search(BOB, "other")
check("search limit is per user", users.searches_since(BOB, int(time.time()) - 60) == 1)
for i in range(30):
    users.begin_search(ADMIN, f"a{i}")
check("admin search unlimited", users.searches_since(ADMIN, int(time.time()) - 60) == 30)
users.set_limit(ALICE, "search", 0)
users.begin_search(ALICE, "now ok")
check("admin raised alice's search limit", users.limits(ALICE)["search"] == 0)
check("set_limit validates key", raises(lambda: users.set_limit(ALICE, "bogus", 1), ValueError))
check("set_limit validates sign", raises(lambda: users.set_limit(ALICE, "active", -1), ValueError))

print("6. stats and per-user records")
fresh()
box = FakeTorBox()
A, B = scoped.ScopedProvider(box, ALICE), scoped.ScopedProvider(box, BOB)
ia, ib = run(A.add_magnet(magnet(1))), run(B.add_magnet(magnet(2)))
users.begin_search(ALICE, "ubuntu")
users.begin_search(ALICE, "dune")
users.begin_search(BOB, "severance")
box.items[ia].status = "ready"
box.items[ib].status = "error"
run(A.list_torrents()); run(B.list_torrents())
sa, sb, so = users.user_stats(ALICE), users.user_stats(BOB), users.overall_stats()
check("alice stats", (sa["searches"], sa["downloads"], sa["completed"], sa["failed"]) == (2, 1, 1, 0), str(sa))
check("bob stats", (sb["searches"], sb["downloads"], sb["completed"], sb["failed"]) == (1, 1, 0, 1), str(sb))
check("overall totals", (so["searches"], so["completed"], so["failed"], so["active"]) == (3, 1, 1, 0), str(so))
check("users counted", so["users_total"] == 3 and so["pending"] == 0)  # admin + alice + bob
users.request_access(EVE, "eve", "Eve")
check("pending counted", users.overall_stats()["pending"] == 1)
check("per-user download history is separate", [d["owner_id"] for d in users.user_downloads(ALICE)] == [ALICE])
check("top_users lists everyone", {u["id"] for u in users.top_users()} >= {ALICE, BOB})
run(A.delete_torrent(ia))
check("deleted download stays in history counts", users.user_stats(ALICE)["completed"] == 1)
check("...but is no longer owned", ia not in users.owned_ids("torbox", ALICE))
box.items["500"] = TorrentInfo(id="500", name="x", status="downloading", progress=5)
users.claim("torbox", "500", ALICE)
users.sync("torbox", run(box.list_torrents()), full=True)
check("full sync closes rows that vanished from the account", users.row_status("torbox", "500", ALICE) == "active")
del box.items["500"]
users.sync("torbox", run(box.list_torrents()), full=True)
check("...once they are really gone", users.row_status("torbox", "500", ALICE) == "failed")

print("7. database migration")
tmp = tempfile.mkdtemp()
dbp = os.path.join(tmp, "t.db")
users.configure(dbp, admins=[ADMIN])
check("schema at latest version", users.schema_version() == len(users.MIGRATIONS))
users.add_user(ALICE, ADMIN)
users.claim("torbox", "7", ALICE, name="keep me")
users.begin_search(ALICE, "kept")
users.configure(dbp, admins=[ADMIN])  # reopen = migrations are a no-op, data survives
check("reopen keeps users", users.is_authorized(ALICE))
check("reopen keeps ownership", users.owns("torbox", "7", ALICE))
check("reopen keeps searches", users.user_stats(ALICE)["searches"] == 1)
# legacy state.json import
sj = os.path.join(tmp, "state.json")
with open(sj, "w", encoding="utf-8") as fh:
    json.dump({"users": {"111": {"category": "All", "history": [{"q": "old search", "c": "All", "t": 1700000000}]},
                         "222": {"history": []}}}, fh)
store.configure(sj)
legacy = store.legacy_users()
check("store exposes legacy users", set(legacy) == {111, 222})
users.configure(os.path.join(tmp, "fresh.db"), admins=[])
check("legacy import returns count", users.import_legacy(legacy) == 2)
check("legacy users approved", users.is_authorized(111) and users.is_authorized(222))
check("first legacy user became admin (none configured)", users.is_admin(111) and not users.is_admin(222))
check("legacy search history counted", users.user_stats(111)["searches"] == 1)
check("legacy import runs once", users.import_legacy(legacy) == 0)
check("state.json untouched", json.load(open(sj, encoding="utf-8"))["users"]["111"]["history"][0]["q"] == "old search")
check("prefs/history still served by store", store.history(111)[0]["q"] == "old search")
# an old v0 file (no tables at all) migrates
v0 = os.path.join(tmp, "v0.db")
sqlite3.connect(v0).close()
users.configure(v0, admins=[ADMIN])
check("empty file migrates to latest", users.schema_version() == len(users.MIGRATIONS))

# ------------------------------------------------------------------ 8. Mini App authentication
print("8. Mini App authentication")
BOT_TOKEN = os.environ["TELEGRAM_BOT_TOKEN"]


def init_data(uid, token=BOT_TOKEN, age=0, tamper=None):
    user = json.dumps({"id": uid, "first_name": "T"}, separators=(",", ":"))
    fields = {"auth_date": str(int(time.time()) - age), "user": user, "query_id": "q"}
    check_str = "\n".join(f"{k}={v}" for k, v in sorted(fields.items()))
    secret = hmac.new(b"WebAppData", token.encode(), hashlib.sha256).digest()
    fields["hash"] = hmac.new(secret, check_str.encode(), hashlib.sha256).hexdigest()
    if tamper:
        fields["user"] = json.dumps({"id": tamper, "first_name": "T"}, separators=(",", ":"))
    return urlencode(fields)


class Session:
    def __init__(self, uid, results=3):
        import torrentsearch as ts
        self.user_id, self.results, self.query, self.category, self.page, self.sort = uid, [ts.TorrentResult(title=f"Movie {i} 1080p", source="x") for i in range(results)], "q", "All", 0, "recommended"
        self.errors = {}


async def webapp_tests():
    fresh()
    box = FakeTorBox()
    A, B, AD = (scoped.ScopedProvider(box, u) for u in (ALICE, BOB, ADMIN))
    ia, ib = await A.add_magnet(magnet(1)), await B.add_magnet(magnet(2))
    box.items[ia].status = "ready"
    sessions = {"ta": Session(ALICE), "tb": Session(BOB)}
    calls = []

    import dlqueue
    import library as library_mod

    async def queue_list(uid):
        prov = scoped.ScopedProvider(box, uid)
        groups = dlqueue.build(await prov.list_torrents(), set())
        return {"groups": {g: [dlqueue.serialize(i) for i in groups[g]] for g in dlqueue.GROUPS},
                "counts": {g: len(groups[g]) for g in dlqueue.GROUPS}, "provider": "x", "cleared": 0, "can_retry": True}

    async def queue_act(uid, action, tid):
        prov = scoped.ScopedProvider(box, uid)
        try:
            if action == "cancel":
                await prov.delete_torrent(tid)
                return True, "Cancelled and removed."
        except DebridError as exc:
            return False, str(exc)
        return False, "Unknown action."

    async def library_list(uid):
        items = library_mod.build(await scoped.ScopedProvider(box, uid).list_all_torrents())
        return {"provider": "x", "categories": ["All"], "items": [library_mod.serialize(i) for i in items]}

    async def library_open(uid, tid):
        try:
            await scoped.ScopedProvider(box, uid).torrent_links(tid)
        except DebridError as exc:
            return False, str(exc)
        calls.append((uid, tid))
        return True, "Opened in the chat."

    async def add(uid, session, index):
        calls.append(("add", uid, index))
        return True, "ok"

    async def search(uid, session, q, c):
        users.begin_search(uid, q)

    s = socket.socket(); s.bind(("127.0.0.1", 0)); port = s.getsockname()[1]; s.close()
    app = webapp_mod.WebApp(BOT_TOKEN, sessions.get, add, search, queue_list=queue_list, queue_act=queue_act,
                            library_list=library_list, library_open=library_open, is_authorized=users.is_authorized)
    await app.start("127.0.0.1", port)
    base = f"http://127.0.0.1:{port}"

    async def req(method, path, uid=None, body=None, raw_header=None, **kw):
        headers = {}
        if raw_header is not None:
            headers["Authorization"] = raw_header
        elif uid is not None:
            headers["Authorization"] = "tma " + init_data(uid, **kw)
        async with aiohttp.ClientSession() as http:
            async with http.request(method, base + path, headers=headers, json=body) as r:
                try:
                    return r.status, await r.json()
                except Exception:
                    return r.status, None

    st, _ = await req("GET", "/api/queue")
    check("no credentials -> 401", st == 401)
    st, _ = await req("GET", "/api/queue", raw_header="tma hash=abc&user=%7B%22id%22%3A1000%7D")
    check("forged initData -> 401", st == 401)
    st, _ = await req("GET", "/api/queue", ALICE, token="999:WRONG")
    check("initData signed with another bot token -> 401", st == 401)
    st, _ = await req("GET", "/api/queue", ALICE, age=3 * 24 * 3600)
    check("stale initData -> 401", st == 401)
    st, _ = await req("GET", "/api/queue", ALICE, tamper=ADMIN)
    check("initData with the user swapped for the admin -> 401", st == 401)
    st, _ = await req("GET", "/api/queue", EVE)
    check("valid Telegram user who is not authorized -> 403", st == 403)
    st, d = await req("GET", "/api/queue", ALICE)
    names = [i["name"] for g in d["groups"].values() for i in g]
    check("alice queue has only hers", st == 200 and len(names) == 1, str(d))
    check("regular users get no owner labels", not any("owner" in i for g in d["groups"].values() for i in g))
    st, d = await req("GET", "/api/queue", BOB)
    check("bob queue has only his", st == 200 and sum(len(g) for g in d["groups"].values()) == 1)
    st, d = await req("GET", "/api/queue", ADMIN)
    allitems = [i for g in d["groups"].values() for i in g]
    check("admin queue has everything, labelled", len(allitems) == 2 and all(i.get("owner") for i in allitems))
    # library
    st, d = await req("GET", "/api/library", ALICE)
    check("alice library = hers", st == 200 and [i["id"] for i in d["items"]] == [ia])
    st, d = await req("GET", "/api/library", ADMIN)
    check("admin library = all", {i["id"] for i in d["items"]} == {ia, ib})
    # URL/body tampering
    st, d = await req("GET", f"/api/library?user_id={BOB}&uid={BOB}", ALICE)
    check("user id in the query string is ignored", [i["id"] for i in d["items"]] == [ia])
    st, d = await req("POST", "/api/library/open", ALICE, {"id": ib, "user_id": BOB})
    check("alice cannot open bob's torrent (body user_id ignored)", st == 200 and d["ok"] is False and not calls)
    st, d = await req("POST", "/api/library/open", ALICE, {"id": ia})
    check("alice can open her own", d["ok"] is True and calls == [(ALICE, ia)])
    st, d = await req("POST", "/api/queue/act", ALICE, {"action": "cancel", "id": ib})
    check("alice cannot cancel bob's download", d["ok"] is False and ib in box.items)
    st, d = await req("POST", "/api/queue/act", ALICE, {"action": "cancel", "id": "nope"})
    check("cancel of unknown id gives the same answer", d["ok"] is False and d["message"] == NF)
    st, d = await req("POST", "/api/queue/act", ADMIN, {"action": "cancel", "id": ib})
    check("admin can cancel anyone's", d["ok"] is True and ib not in box.items)
    # search sessions
    st, d = await req("GET", "/api/results?t=tb", ALICE)
    check("alice cannot read bob's results", st == 403)
    st, d = await req("POST", "/api/add", ALICE, {"t": "tb", "i": 0})
    check("alice cannot add from bob's session", st == 403 and not [c for c in calls if c[0] == "add"])
    st, d = await req("POST", "/api/add", ALICE, {"t": "ta", "i": 0})
    check("alice can add from hers (as herself)", st == 200 and ("add", ALICE, 0) in calls)
    st, d = await req("POST", "/api/search", ALICE, {"t": "ta", "q": "x"})
    check("search ok within the rate limit", st == 200)
    for _ in range(3):
        st, d = await req("POST", "/api/search", ALICE, {"t": "ta", "q": "x"})
    check("search over the rate limit -> 429", st == 429 and "limit" in d["error"].lower(), f"{st} {d}")
    # revoke access mid-session
    users.remove_user(BOB, ADMIN)
    st, _ = await req("GET", "/api/queue", BOB)
    check("revoked user loses Mini App access immediately", st == 403)
    st, _ = await req("GET", "/api/results?t=tb", BOB)
    check("...including their old search session", st == 403)
    # secrets
    st, d = await req("GET", "/api/queue", ALICE)
    blob = json.dumps(d)
    check("no API keys or tokens in responses", "TESTTOKEN" not in blob and "key" not in blob.lower().replace("keyword", ""))
    await app.stop()


run(webapp_tests())

# ------------------------------------------------------------------ 9. bot wiring (imports main with dummy env)
print("9. bot wiring")
os.environ["STATE_FILE"] = os.path.join(tempfile.mkdtemp(), "s.json")
import importlib  # noqa: E402

os.chdir(tempfile.mkdtemp())  # so pyrogram never touches the real session file
main = importlib.import_module("main")
fresh()
box = FakeTorBox()
main.providers.clear()
main.providers["torbox"] = box
p = main.provider_for(ALICE)
check("provider_for returns a scoped provider", isinstance(p, scoped.ScopedProvider) and p.uid == ALICE)
check("scoped provider delegates attributes", p.name == "FakeBox" and p.slug == "torbox")
check("hoster unlocking keeps the raw provider", main.providers_for_url(ALICE, "https://x.com/f")[0] is box)
ia = run(p.add_magnet(magnet(1)))
ib = run(main.provider_for(BOB).add_magnet(magnet(2)))
q = run(main.webapp_queue(ALICE))
check("webapp_queue(alice) only hers", q["counts"]["active"] == 1 and q["groups"]["active"][0]["id"] == ia)
lib = run(main.webapp_library(BOB))
check("webapp_library(bob) only his", [i["id"] for i in lib["items"]] == [ib])
ok, msg = run(main.webapp_queue_action(BOB, "cancel", ia))
check("webapp_queue_action cannot cancel others'", ok is False and ia in box.items)
ok, msg = run(main.webapp_queue_action(ALICE, "cancel", ia))
check("webapp_queue_action cancels own", ok is True and ia not in box.items)
PRIV = type("C", (), {"id": 1, "type": "private"})()
GRP = type("C", (), {"id": -100, "type": "supergroup"})()
_upd = lambda uid, chat: type("U", (), {"from_user": type("F", (), {"id": uid, "username": "u", "first_name": "N", "is_bot": False})(), "chat": chat})()  # noqa: E731
check("_auth rejects an unknown user", not main._auth(None, None, _upd(EVE, PRIV)))
check("_auth: approved for the GROUP is not enough for a private chat", not main._auth(None, None, _upd(ALICE, PRIV)))
users.grant_private(ALICE, ADMIN)
check("_auth accepts a user the admin granted private access", main._auth(None, None, _upd(ALICE, PRIV)))
users.authorize_group(-100, ADMIN)
check("_auth accepts an approved member in an authorized group", main._auth(None, None, _upd(ALICE, GRP)))
users.revoke_group(-100, ADMIN)
check("_auth refuses the same member once the group is revoked", not main._auth(None, None, _upd(ALICE, GRP)))
check("_auth rejects updates without a user", not main._auth(None, None, type("U", (), {"from_user": None})()))
check("link tokens remember their owner", (lambda t: main.pending_owner.get(t) == ALICE)(
    main.remember(UnrestrictedLink(url="u", filename="f", host="h"), main.provider_for(ALICE))))
check("run_search enforces the search limit", raises(
    lambda: (users.set_limit(BOB, "search", 1), main.users.begin_search(BOB, "a"), main.users.begin_search(BOB, "b")),
    users.LimitError))
order = [h.callback.__name__ for h in main.app.dispatcher.groups[0]]
check("gate + admin handlers run before the catch-all text handler", order.index("gate") < order.index("handle_text") and order.index("cmd_users") < order.index("handle_text") and order.index("cmd_stats") < order.index("handle_text"), str(order[:12]))
check("all admin commands registered", all(n in order for n in ("cmd_users","cmd_user","cmd_group","cmd_groups","cmd_userinfo","cmd_stats","cmd_downloads","cmd_setlimit","cmd_usage","not_admin")))

# ------------------------------------------------------------------ 10. access-request flow & admin panels
print("10. access requests and admin panels")
import adminbot  # noqa: E402


class FakeApp:
    def __init__(self):
        self.sent = []

    async def send_message(self, uid, text, **kw):
        self.sent.append((uid, text, kw.get("reply_markup")))


class FakeMsg:
    def __init__(self, text="orig", chat=None):
        self.text, self.edits, self.markups = text, [], []
        # access is requested inside the (authorized) group
        self.id = 77
        self.chat = chat or type("C", (), {"id": -100, "type": "supergroup", "title": "Movie night"})()

    async def edit_text(self, text, **kw):
        self.edits.append(text)

    async def edit_reply_markup(self, markup):
        self.markups.append(markup)


class FakeQuery:
    def __init__(self, uid, data, username=None, name="N"):
        self.from_user = type("F", (), {"id": uid, "username": username, "first_name": name})()
        # access requests happen in the group; the admin panels only work in a private chat
        private = type("C", (), {"id": uid, "type": "private", "title": None})()
        self.data, self.message, self.answers = data, FakeMsg(chat=None if data.startswith("rq:") else private), []

    async def answer(self, text=None, show_alert=False):
        self.answers.append((text, show_alert))


fake = FakeApp()
box = FakeTorBox()
adminbot._app, adminbot._providers = fake, (lambda: {"torbox": box})
cancelled = []


async def _cancel(provider, tid):
    cancelled.append(tid)
    await provider.delete_torrent(tid)


adminbot._cancel = _cancel
OTHER_ADMIN = 1001
users.configure(":memory:", admins=[ADMIN, OTHER_ADMIN], allowed=[],
                defaults={"active": 2, "daily": 3, "size": 0, "search": 3})
users.add_user(ALICE, ADMIN)
users.authorize_group(-100, ADMIN, "Movie night")
q = FakeQuery(EVE, "rq:req", "eve", "Eve")
run(adminbot.handle_callback(None, q, "rq", "req"))
check("request: user told it was sent", q.answers[0][0] == "Request sent.")
notified = [(u, t) for u, t, m in fake.sent]
check("request: every admin notified", {u for u, _ in notified} == {ADMIN, OTHER_ADMIN})
check("request: notification names the user", all("@eve" in t and str(EVE) in t for _, t in notified))
btn = fake.sent[0][2].inline_keyboard[0]
check("request: approve/reject inline buttons", [b.callback_data for b in btn] == [f"ra:ok:{EVE}", f"ra:no:{EVE}"])
n_before = len(fake.sent)
q2 = FakeQuery(EVE, "rq:req", "eve", "Eve")
run(adminbot.handle_callback(None, q2, "rq", "req"))
check("duplicate request: alert, no second notification", q2.answers[0][1] is True and len(fake.sent) == n_before)
q3 = FakeQuery(ALICE, f"ra:ok:{EVE}")
run(adminbot.handle_callback(None, q3, "ra", f"ok:{EVE}"))
check("regular user cannot approve", q3.answers[0][0] == "Admins only." and not users.is_authorized(EVE))
q4 = FakeQuery(ADMIN, f"ra:ok:{EVE}")
run(adminbot.handle_callback(None, q4, "ra", f"ok:{EVE}"))
check("admin approval authorizes the user", users.is_authorized(EVE))
check("approved user is told IN THE GROUP they asked in, tagged by id",
      any(u == -100 and "approved" in t and f"tg://user?id={EVE}" in t for u, t, _ in fake.sent))
check("approval message edited", "Approved" in q4.message.edits[0])
q5 = FakeQuery(OTHER_ADMIN, f"ra:no:{EVE}")
run(adminbot.handle_callback(None, q5, "ra", f"no:{EVE}"))
check("second admin clicking later is told it was decided",
      "already" in q5.answers[0][0].lower() and users.is_authorized(EVE))
FRANK = 6006
run(adminbot.handle_callback(None, FakeQuery(FRANK, "rq:req", "frank"), "rq", "req"))
run(adminbot.handle_callback(None, FakeQuery(ADMIN, f"ra:no:{FRANK}"), "ra", f"no:{FRANK}"))
check("rejection keeps user out and notifies them",
      not users.is_authorized(FRANK) and any(u == -100 and "declined" in t and f"tg://user?id={FRANK}" in t for u, t, _ in fake.sent))
text, markup = adminbot._gate_message(FRANK)
check("rejected user sees a declined notice, no button", "declined" in text and markup is None)
check("new user sees the Request access button",
      adminbot._gate_message(777)[1].inline_keyboard[0][0].callback_data == "rq:req")
users.request_access(888, None, None)
check("pending user sees the waiting notice", "waiting" in adminbot._gate_message(888)[0])
# reports
box.items.clear()
A = scoped.ScopedProvider(box, ALICE)
ida = run(A.add_magnet(magnet(1)))
users.begin_search(ALICE, "ubuntu")
users.set_limit(ALICE, "daily", 9)
rep, mk = adminbot.user_report(ALICE)
check("userinfo shows limits, usage and activity",
      "Downloads / 24 h: 9 (custom)" in rep and "Searches: 1" in rep and "Active downloads: 2 (default)" in rep, rep)
check("userinfo has downloads + remove buttons",
      [b.callback_data for b in mk.inline_keyboard[0]] == [f"adm:dl:{ALICE}", f"adm:rm:{ALICE}"])
check("userinfo for unknown id", adminbot.user_report(123456789)[0].startswith("No user"))
check("admin userinfo has no remove button", len(adminbot.user_report(ADMIN)[1].inline_keyboard[0]) == 1)
st = adminbot.stats_text()
check("stats text has totals and per-user lines",
      "Users:" in st and "Searches:" in st and "Downloads:" in st and str(ALICE) in st, st)
rows = run(adminbot.collect_downloads(ADMIN))
check("admin monitor lists all downloads with owners", len(rows) == 1 and rows[0]["owners"] == [ALICE] and rows[0]["owner"])
check("monitor filter by user",
      run(adminbot.collect_downloads(ADMIN, BOB)) == [] and len(run(adminbot.collect_downloads(ADMIN, ALICE))) == 1)
qd = FakeQuery(ADMIN, "adm:dl:0")
run(adminbot.handle_callback(None, qd, "adm", "dl:0"))
token = next(k for k in adminbot._views if not k.endswith("u"))
run(adminbot.handle_callback(None, FakeQuery(ADMIN, ""), "adm", f"cx:{token}:0"))
check("cancel asks for confirmation first", ida in box.items and not cancelled)
run(adminbot.handle_callback(None, FakeQuery(ADMIN, ""), "adm", f"cy:{token}:0"))
check("admin cancelled another user's download", ida not in box.items and cancelled == [ida])
check("owner told about the admin cancellation", any(u == ALICE and "cancelled" in t for u, t, _ in fake.sent))
qn = FakeQuery(ALICE, "")
run(adminbot.handle_callback(None, qn, "adm", f"cy:{token}:0"))
check("regular user cannot use admin panels", qn.answers[0][0] == "Admins only.")
run(adminbot.handle_callback(None, FakeQuery(ADMIN, ""), "adm", f"rmy:{ALICE}"))
check("remove via panel revokes access and notifies",
      not users.is_authorized(ALICE) and any(u == ALICE and "revoked" in t for u, t, _ in fake.sent))
check("removed user sees the revoked notice", "revoked" in adminbot._gate_message(ALICE)[0])
check("config admin can't be removed via panel", users.remove_user(OTHER_ADMIN, ADMIN) == "config")


# ------------------------------------------------------------------ 11. main menu and admin panel
print("11. menu and admin panel")
def _datas(markup):
    return [b.callback_data for row in markup.inline_keyboard for b in row]
check("menu for a user has no admin button", "adm:p" not in _datas(main.menu_keyboard(BOB)))
check("menu for an admin has the admin button", "adm:p" in _datas(main.menu_keyboard(ADMIN)))
check("menu has Help; Indexers only for admins", "mn:help" in _datas(main.menu_keyboard(BOB)) and "mn:indexers" not in _datas(main.menu_keyboard(BOB))
      and "mn:indexers" in _datas(main.menu_keyboard(ADMIN)))
check("settings: Indexer health only for admins", "mn:indexers" not in _datas(main.settings_view(BOB)[1]) and "mn:indexers" in _datas(main.settings_view(ADMIN)[1]))
check("help text lists /indexers for admins only", "/indexers" not in main.build_help_text() and "/indexers" in main.build_help_text(admin=True))
check("menu text shows the service", "FakeBox" in main.menu_text(ADMIN) and "admin" in main.menu_text(ADMIN))
check("menu text for a user has no admin tag", "admin" not in main.menu_text(BOB))
check("service picker has a Menu button", "mn:home" in _datas(main.service_keyboard(BOB)))
users.add_user(EVE, ADMIN)  # pending-free approved user for the panel
ptext, pmk = adminbot.panel_view()
check("panel summarises users", "Admin Panel" in ptext and "users" in ptext)
check("panel buttons", {"adm:ul", "adm:dl:0", "adm:st", "adm:lm", "mn:home"} <= set(_datas(pmk)))
for verb in ("p", "ul", "st", "lm", "dl:0"):
    qv = FakeQuery(ADMIN, "")
    run(adminbot.handle_callback(None, qv, "adm", verb))
    check(f"admin panel view {verb} renders", qv.message.edits, verb)
qv = FakeQuery(BOB, "")
run(adminbot.handle_callback(None, qv, "adm", "p"))
check("non-admin cannot open the panel", qv.answers[0][0] == "Admins only." and not qv.message.edits)
users.request_access(GRACE := 4004, "grace", "Grace")
t, mk = adminbot.users_view()
check("users view lists pending with approve/reject", f"adm:ok:{GRACE}" in _datas(mk) and f"adm:no:{GRACE}" in _datas(mk))
qv = FakeQuery(ADMIN, "")
run(adminbot.handle_callback(None, qv, "adm", f"ok:{GRACE}"))
check("approve from panel authorizes and refreshes the list",
      users.is_authorized(GRACE) and qv.message.edits and f"adm:ok:{GRACE}" not in _datas(adminbot.users_view()[1]))
check("approved user was notified", any(u == GRACE and "approved" in t for u, t, _ in fake.sent))
check("user report links back to the panel", "adm:p" in _datas(adminbot.user_report(EVE)[1]))

print(f"\n{PASS} checks passed, {FAIL} failed")
sys.exit(1 if FAIL else 0)
