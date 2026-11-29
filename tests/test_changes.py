"""Tests for: file-type badges, Mini App filters, group-versions setting, removed File button,
cancellable DripFiles/wget transfers.

    PYTHONIOENCODING=utf-8 .venv/Scripts/python.exe tests/test_changes.py
Offline: fake messages, fake TorBox responses. Nothing touches Telegram or a debrid account.
"""

import asyncio
import importlib
import os
import re
import sys
import tempfile

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)
os.environ.update(TELEGRAM_API_ID="1", TELEGRAM_API_HASH="x", TELEGRAM_BOT_TOKEN="123:TESTTOKEN",
                  SEARCH_SOURCES="none", STATE_FILE=os.path.join(tempfile.mkdtemp(), "s.json"))
html_path = os.path.join(ROOT, "webapp", "index.html")

import release  # noqa: E402
import settings  # noqa: E402
import store  # noqa: E402
import torrentsearch as ts  # noqa: E402
import users  # noqa: E402
import webapp as webapp_mod  # noqa: E402
from debrid.base import UnrestrictedLink  # noqa: E402
from debrid.torbox import TorBox  # noqa: E402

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

print("1. file types per result")
check("exts_of: biggest first", release.exts_of({"mkv": 5_000_000_000, "srt": 90_000, "nfo": 10}) == ["MKV"])
check("exts_of: sidecars ignored when real files exist", release.exts_of({"iso": 10, "txt": 99}) == ["ISO"])
check("exts_of: only sidecars -> shown anyway", release.exts_of({"txt": 99}) == ["TXT"])
check("exts_of: mixed content, 2 main types", release.exts_of({"flac": 300, "mp3": 200, "jpg": 5}) == ["FLAC", "MP3"])
for title, want in [("Some.Movie.2020.1080p.x264.mkv", "MKV"), ("Photoshop 2024 setup.exe", "EXE"),
                    ("Artist - Album [FLAC]", "FLAC"), ("Artist - Album 320kbps MP3", "MP3"),
                    ("Big Pack RAR", "RAR"), ("Archive 7z", "7Z"), ("Ebook EPUB", "EPUB"),
                    ("Song.m4a", "M4A"), ("Movie.WEBM", "WEBM"), ("Plain Title 2020 1080p", "Unknown")]:
    check(f"title guess: {title}", release.format_of(title) == want, release.format_of(title))


class FakeTorBox(TorBox):
    def __init__(self):
        super().__init__("k", None)

    async def _request(self, method, path, **kw):
        assert path == "/torrents/checkcached" and kw["params"]["list_files"] == "true"
        return {
            "aa" * 20: {"hash": "aa" * 20, "name": "Movie", "files": [
                {"name": "Movie/Movie.mkv", "short_name": "Movie.mkv", "size": 4_000_000_000},
                {"name": "Movie/Movie.srt", "short_name": "Movie.srt", "size": 50_000}]},
            "bb" * 20: {"hash": "bb" * 20, "name": "Setup", "files": [
                {"name": "Setup/setup.exe", "short_name": "setup.exe", "size": 9_000},
                {"name": "Setup/data.zip", "short_name": "data.zip", "size": 90_000}]},
        }


tb = FakeTorBox()
found = run(tb.check_cached(["aa" * 20, "bb" * 20, "cc" * 20]))
check("check_cached still returns the cached set", found == {"aa" * 20, "bb" * 20})
check("check_cached records file types", tb.cached_exts["aa" * 20] == {"mkv": 4_000_000_000, "srt": 50_000})

main = importlib.import_module("main")
os.chdir(tempfile.mkdtemp())
results = [ts.TorrentResult(title="Movie 2020 1080p", source="x", info_hash="aa" * 20),
           ts.TorrentResult(title="Tool 2024", source="x", info_hash="bb" * 20),
           ts.TorrentResult(title="Uncached 2020", source="x", info_hash="cc" * 20)]
run(main.mark_cached(results, tb))
check("cached result gets real types", results[0].exts == ("MKV",) and results[1].exts == ("ZIP", "EXE"), str([r.exts for r in results]))
check("uncached result has none", results[2].exts == ())
sess = main.SearchSession(query="q", results=results, user_id=1)
txt = main.search_text(sess)
check("Telegram list shows 🗂 MKV for cached", "🗂 MKV" in txt and "🗂 ZIP/EXE" in txt, txt)
check("no badge when unknown", "Uncached 2020" in txt and txt.count("🗂") == 2)
ser = webapp_mod.serialize(0, results[0])
check("Mini App payload: exts + fmt", ser["exts"] == ["MKV"] and ser["fmt"] == "MKV")
check("Mini App: falls back to the title guess", webapp_mod.serialize(2, ts.TorrentResult(title="X Album FLAC", source="x"))["fmt"] == "FLAC")

print("2. Mini App filters")
page = open(html_path, encoding="utf-8").read()
check("seeders dropdown removed", 'id="seeders"' not in page and '$("seeders")' not in page and "minSeed" not in page)
check("'Most seeders' is still a sort option", 'value="seeders"' in page)
check("cached is a checkbox", re.search(r'<input type="checkbox" id="cachedf"', page) is not None and '<select id="cachedf"' not in page)
check("cached checkbox drives the filter", '$("cachedf").checked' in page)
check("group checkbox not checked by default", re.search(r'id="group"[^>]*checked', page) is None)
check("group default comes from the server setting", 'payload.group' in page)

print("3. group-versions setting")
store.configure(os.environ["STATE_FILE"])
check("setting exists, default off", "group_versions" in settings.SETTINGS and settings.get(5, "group_versions") is False)
check("shown on the /settings screen", any(k == "group_versions" for k, _ in settings.rows(5)))
check("label reads Off", [t for k, t in settings.rows(5) if k == "group_versions"][0].endswith("Off"))
settings.cycle(5, "group_versions")
check("toggle on", settings.get(5, "group_versions") is True and [t for k, t in settings.rows(5) if k == "group_versions"][0].endswith("On"))
check("per user: another user still off", settings.get(6, "group_versions") is False)
users.configure(":memory:", admins=[1], allowed=[5, 6])


class Sess:
    user_id, query, category, sort, results, errors = 5, "q", "All", "recommended", [], {}


payload = webapp_mod.WebApp._payload(Sess)
check("Mini App payload carries the user's setting", payload["group"] is True)
Sess.user_id = 6
check("...and it is per user", webapp_mod.WebApp._payload(Sess)["group"] is False)

print("4. File button removed, cancel buttons")


class Msg:
    _n = [100]

    def __init__(self, chat=7):
        Msg._n[0] += 1
        self.id, self.chat = Msg._n[0], type("C", (), {"id": chat})()
        self.texts, self.markups, self.deleted = [], [], False

    async def reply_text(self, text, **kw):
        m = Msg(self.chat.id)
        m.texts.append(text)
        return m

    async def edit_text(self, text, reply_markup=None, **kw):
        self.texts.append(text)
        self.markups.append(reply_markup)

    async def edit_reply_markup(self, markup=None):
        self.markups.append(markup)

    async def delete(self):
        self.deleted = True


def labels(kb):
    return [b.text for row in kb.inline_keyboard for b in row]


plain = UnrestrictedLink(url="https://x/f.bin", filename="f.bin", host="h")
t1 = main.remember(plain, "TorBox")
kb = labels(main.action_keyboard(t1))
check("service links: no File button", not any("📤" in l for l in kb), str(kb))
check("service links: Link and DripFiles remain", "🔗 Link" in kb and any("DripFiles" in l for l in kb), str(kb))
yt = UnrestrictedLink(url="https://youtu.be/x", filename="v.mp4", host="youtube", via="ytdlp")
t2 = main.remember(yt, main.YTDLP_PROVIDER)
check("yt-dlp media keeps File (no direct URL exists)", any("📤" in l for l in labels(main.action_keyboard(t2))))


class Q:
    def __init__(self, uid, data="x"):
        self.from_user = type("F", (), {"id": uid, "username": None, "first_name": "N"})()
        self.message, self.answers, self.data = Msg(), [], data

    async def answer(self, text=None, show_alert=False):
        self.answers.append((text, show_alert))


# an old File button on a normal link
main.pending_owner[t1] = 5
q = Q(5)
run(main.on_callback(None, type("QQ", (Q,), {})(5, f"file:{t1}")))
q = Q(5, f"file:{t1}")
run(main.on_callback(None, q))
check("old File button explains instead of downloading", q.answers and "File was removed" in q.answers[0][0], str(q.answers))

# --- cancel a DripFiles transfer in progress (real download_file against a slow local server)
import aiohttp  # noqa: E402
from aiohttp import web  # noqa: E402

DL = tempfile.mkdtemp()
import dataclasses  # noqa: E402
main.cfg = dataclasses.replace(main.cfg, download_dir=DL)
started = asyncio.Event()
real_exists = os.path.exists


async def slow(request):
    resp = web.StreamResponse(headers={"Content-Length": "100000000", "Content-Type": "application/octet-stream"})
    await resp.prepare(request)
    try:
        for _ in range(1000):
            await resp.write(b"x" * 100_000)
            started.set()
            await asyncio.sleep(0.05)
    except (ConnectionResetError, asyncio.CancelledError):
        pass
    return resp


async def serve():
    app = web.Application()
    app.router.add_get("/big", slow)
    runner = web.AppRunner(app)
    await runner.setup()
    site = web.TCPSite(runner, "127.0.0.1", 0)
    await site.start()
    return runner, site._server.sockets[0].getsockname()[1]


runner, port = run(serve())
async def _mk():
    return aiohttp.ClientSession()


main.http = main.debrid_http = run(_mk())
plain = UnrestrictedLink(url=f"http://127.0.0.1:{port}/big", filename="big.bin", host="local")


def partials():
    return [f for f in os.listdir(DL)] if os.path.isdir(DL) else []


async def scenario(_):
    base = Msg(chat=5)
    started.clear()
    task = main.spawn(main.transfer_to_dripfiles(base, plain, session=main.http))
    await asyncio.wait_for(started.wait(), 5)
    await asyncio.sleep(0.3)
    key = [k for k in main.progress_markup][-1]
    token = next(iter(main.xfer_jobs))
    return base, task, key, token


async def drip_cancel():
    base, task, key, token = await scenario(5)
    check("Cancel button is registered while running", key in main.progress_markup and token in main.xfer_jobs)
    check("button callback is xc:<token>", main.progress_markup[key].inline_keyboard[0][0].callback_data == f"xc:{token}")
    prog_msg = None
    # another user cannot cancel it
    other = Q(6, f"xc:{token}")
    await main.on_callback(None, other)
    check("another user can't cancel it", "another user" in other.answers[0][0] and not task.done())
    # the owner can
    mine = Q(5, f"xc:{token}")
    await main.on_callback(None, mine)
    await asyncio.wait([task], timeout=3)
    check("owner cancel ends the transfer", task.done() and not task.cancelled())
    check("progress button removed afterwards", key not in main.progress_markup and token not in main.xfer_jobs)
    check("partial file deleted from the download folder", partials() == [], str(partials()))
    again = Q(5, f"xc:{token}")
    await main.on_callback(None, again)
    check("cancelling twice is harmless", "already finished" in again.answers[0][0])


run(drip_cancel())

# the final message says cancelled and carries no button; capture via a fresh scenario
async def drip_cancel_message():
    base = Msg(chat=5)
    box = {}
    orig_reply = Msg.reply_text

    async def reply(self, text, **kw):
        m = await orig_reply(self, text, **kw)
        box.setdefault("m", m)
        return m

    Msg.reply_text = reply
    try:
        started.clear()
        task = main.spawn(main.transfer_to_dripfiles(base, plain, session=main.http))
        await asyncio.wait_for(started.wait(), 5)
        m = box["m"]
        check("progress message got the Cancel button", any(mk is not None and labels(mk) == ["🚫 Cancel"] for mk in m.markups))
        task.cancel()
        await asyncio.wait([task], timeout=3)
        check("final text says cancelled", "Cancelled" in m.texts[-1], m.texts[-1])
        check("final edit has no Cancel button", m.markups[-1] is None)
    finally:
        Msg.reply_text = orig_reply


run(drip_cancel_message())

# --- progress edits keep the button; /wget style transfer is cancellable too
async def wget_cancel():
    box = {}
    orig_reply = Msg.reply_text

    async def reply(self, text, **kw):
        m = await orig_reply(self, text, **kw)
        box.setdefault("m", m)
        return m

    Msg.reply_text = reply
    try:
        started.clear()
        task = main.spawn(main.transfer(None, Msg(chat=5), plain, session=main.http, raw=True))
        await asyncio.wait_for(started.wait(), 5)
        m = box["m"]
        await main.safe_edit(m, "⬇️ 40%")
        check("a progress edit keeps the Cancel button", labels(m.markups[-1]) == ["🚫 Cancel"])
        token = next(iter(main.xfer_jobs))
        await main.on_callback(None, Q(5, f"xc:{token}"))
        await asyncio.wait([task], timeout=3)
        check("/wget transfer cancelled", task.done() and "Cancelled" in m.texts[-1] and m.markups[-1] is None)
        check("no leftover registrations", not main.xfer_jobs and not main.progress_markup)
        check("/wget cancel leaves no partial file", partials() == [], str(partials()))
    finally:
        Msg.reply_text = orig_reply


run(wget_cancel())

# --- success path still clears the button
async def ok_path():
    async def quick(link, progress, **kw):
        return None, link

    main.materialize_download = quick

    async def fake_drip_upload(http_, path, name, **kw):
        return {"url": "https://drip/x"}

    main.dripfiles_mod.upload_path = fake_drip_upload
    main.os.path.getsize = lambda p: 10
    base = Msg(chat=5)
    box = {}
    orig = Msg.reply_text

    async def reply(self, text, **kw):
        m = await orig(self, text, **kw)
        box.setdefault("m", m)
        return m

    Msg.reply_text = reply
    try:
        await main.transfer_to_dripfiles(base, plain)
    finally:
        Msg.reply_text = orig
    m = box["m"]
    check("success: link shown, button gone", "https://drip/x" in m.texts[-1] and m.markups[-1] is None, str(m.texts[-1:]))
    check("success: nothing left registered", not main.xfer_jobs and not main.progress_markup)


run(ok_path())

print(f"\n{PASS} checks passed, {FAIL} failed")
sys.exit(1 if FAIL else 0)
