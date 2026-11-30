"""Tests for the chat search UI: summary first, list on demand, in-chat filters, Mini App off by default.

    PYTHONIOENCODING=utf-8 .venv/Scripts/python.exe tests/test_search_ui.py
Offline: fake messages, no Telegram, no debrid account.
"""

import asyncio
import dataclasses
import importlib
import os
import sys
import tempfile
import types

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)
os.environ.update(TELEGRAM_API_ID="1", TELEGRAM_API_HASH="x", TELEGRAM_BOT_TOKEN="123:TESTTOKEN",
                  SEARCH_SOURCES="none", STATE_FILE=os.path.join(tempfile.mkdtemp(), "s.json"))
os.environ.pop("WEBAPP_ENABLED", None)

import config as config_mod  # noqa: E402
import release  # noqa: E402
import store  # noqa: E402
import torrentsearch as ts  # noqa: E402

main = importlib.import_module("main")
os.chdir(tempfile.mkdtemp())
store.configure(os.path.join(tempfile.mkdtemp(), "s.json"))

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

GB = 1024**3


def res(title, size_gb, cached=None, seeders=10, exts=(), source="TSP"):
    return ts.TorrentResult(title=title, source=source, seeders=seeders, size=int(size_gb * GB), cached=cached,
                            exts=exts, info_hash=(title[:8].encode().hex() * 5)[:40])


RESULTS = [
    res("Fleabag S01 2160p WEB-DL x265", 16, cached=True, exts=("MKV",)),
    res("Fleabag S01 1080p BluRay x264", 13, cached=False, exts=("MKV",)),
    res("Fleabag S02 1080p WEB-DL x264 mp4", 4, cached=True, exts=("MP4",)),
    res("Fleabag S01E06 720p WEB-DL", 0.8, cached=None),
    res("Fleabag Remux 2160p", 40, cached=True, exts=("MKV",)),
    res("Fleabag unknown size 1080p", 0, cached=False),
]
RESULTS[5].size = None


def new_session(**kw):
    return main.SearchSession(query="fleabag", results=list(RESULTS), user_id=1, can_cache=True, **kw)


def cb(markup):
    return [b.callback_data for row in markup.inline_keyboard for b in row if b.callback_data]


def labels(markup):
    return [b.text for row in markup.inline_keyboard for b in row]


print("1. Mini App is off unless WEBAPP_ENABLED")
check("config flag defaults to off", config_mod.load_config().webapp_enabled is False)
os.environ["WEBAPP_ENABLED"] = "true"
check("WEBAPP_ENABLED=true turns it on", config_mod.load_config().webapp_enabled is True)
os.environ.pop("WEBAPP_ENABLED")

print("2. summary keyboard")
main.webapp_base_url = None
main.about_row = lambda token, session: [[main.InlineKeyboardButton("🎬 About: X", callback_data=f"tmi:{token}:m1")]]
s = new_session()
summary = main.search_summary_keyboard("tok", s)
check("summary: Show in chat is a new-message action", "tsc:tok" in cb(summary))
check("summary: no Open Results while the Mini App is off", not any("Open Results" in t for t in labels(summary)))
check("summary: keeps the About buttons", "tmi:tok:m1" in cb(summary))
main.webapp_base_url = "https://example.test"
check("summary: Open Results is back when the Mini App is on", any("Open Results" in t for t in labels(main.search_summary_keyboard("tok", s))))
check("summary: group without a direct link has no Open Results",
      not any("Open Results" in t for t in labels(main.search_summary_keyboard("tok", s, group=True))))
main.webapp_base_url = None

print("3. filters")
check("no filter shows everything", main.session_view(s) == list(range(6)))
s.cached_only = True
check("cached only keeps cached results", main.session_view(s) == [0, 2, 4], str(main.session_view(s)))
s.cached_only = False
s.quality = "1080p"
check("quality filter", main.session_view(s) == [1, 2, 5], str(main.session_view(s)))
s.quality = "Remux"
check("Remux is its own quality", main.session_view(s) == [4], str(main.session_view(s)))
s.quality = "Any"
s.fmt = "MP4"
check("format filter uses real file types first", main.session_view(s) == [2], str(main.session_view(s)))
s.fmt = "Any"
s.size = "1–5 GB"
check("size bucket", main.session_view(s) == [2], str(main.session_view(s)))
s.size = "> 20 GB"
check("size bucket, open ended", main.session_view(s) == [4], str(main.session_view(s)))
s.size = "< 1 GB"
check("unknown size never matches a size filter", 5 not in main.session_view(s) and main.session_view(s) == [3])
s.size = "Any"
check("quality options only list what is present",
      main.quality_options(s) == ["Any", "Remux", "2160p", "1080p", "720p"], str(main.quality_options(s)))
check("format options list real types", main.format_options(s)[0] == "Any" and "MKV" in main.format_options(s) and "MP4" in main.format_options(s))
s.cached_only, s.quality, s.fmt = True, "2160p", "MKV"
main.reset_filters(s)
check("reset clears every filter", main.active_filters(s) == [] and main.session_view(s) == list(range(6)))

print("4. result message + keyboard")
s = new_session()
text = main.search_text(s)
check("list is compact: title line + detail line per result", "**1.**" in text and "🌱" in text and "🧲" not in text, text)
check("legend is one line", text.count("⚡ cached") == 1)
check("no About button in the results keyboard", not any(d.startswith("tmi:") for d in cb(main.search_keyboard("tok", s))))
kb = main.search_keyboard("tok", s)
check("number buttons carry the real result index", cb(kb)[:6] == [f"ts:tok:{i}" for i in range(6)], str(cb(kb)))
check("sort, cached toggle and filters are on the list", {"tso:tok:next", "tsf:tok:cached", "tsf:tok:open"} <= set(cb(kb)), str(cb(kb)))
check("cached toggle shows its state", "⚡ Cached only: Off" in labels(kb))
s.cached_only = True
text, kb = main.search_text(s), main.search_keyboard("tok", s)
check("filtered list says how many match", "3 of 6" in text and "⚡ Cached only" in text, text)
check("numbers keep their original index after filtering", cb(kb)[:3] == ["ts:tok:0", "ts:tok:2", "ts:tok:4"], str(cb(kb)))
check("reset shows while a filter is active", "tsf:tok:reset" in cb(kb) and any("Filters (1)" in t for t in labels(kb)))
s.cached_only, s.quality = False, "480p"
check("nothing matches -> clear message and still a way out",
      "No results match" in main.search_text(s) and "tsf:tok:reset" in cb(main.search_keyboard("tok", s)))
s = new_session()
s.can_cache = False
check("no cached toggle when the debrid cannot check its cache", "tsf:tok:cached" not in cb(main.search_keyboard("tok", s)))

print("5. filter panel + callbacks")


class Msg:
    def __init__(self):
        self.chat = types.SimpleNamespace(id=5)
        self.id = 9
        self.text = ""
        self.markup = None

    async def edit_text(self, text, **kw):
        self.text, self.markup = text, kw.get("reply_markup")


class Query:
    def __init__(self, message):
        self.message = message
        self.answers = []

    async def answer(self, text=None, show_alert=False):
        self.answers.append(text)


s = new_session()
msg, q = Msg(), None
q = Query(msg)
run(main.handle_search_filters(q, s, "tok", "open"))
check("panel opens in the same message", msg.text.startswith("🎛 **Filters**") and "tsf:tok:q" in cb(msg.markup), msg.text)
check("panel has quality / format / size / category / back",
      {"tsf:tok:q", "tsf:tok:f", "tsf:tok:z", "tsf:tok:back", "tsf:tok:pcached", "tsf:tok:preset"} <= set(cb(msg.markup))
      and any(d.startswith("tcat:tok:") for d in cb(msg.markup)), str(cb(msg.markup)))
run(main.handle_search_filters(q, s, "tok", "q"))
check("quality cycles", s.quality == "Remux", s.quality)
run(main.handle_search_filters(q, s, "tok", "z"))
check("size cycles", s.size == "< 1 GB", s.size)
check("panel stays open and shows the live count", msg.text.startswith("🎛") and "of 6 results match" in msg.text)
run(main.handle_search_filters(q, s, "tok", "preset"))
check("panel reset clears filters and stays on the panel", main.active_filters(s) == [] and msg.text.startswith("🎛"))
run(main.handle_search_filters(q, s, "tok", "pcached"))
check("cached toggle in the panel flips it and stays on the panel", s.cached_only is True and msg.text.startswith("🎛"))
check("...and uses the same switch as /settings", main.settings_mod.get(1, "cached_only") is True)
run(main.handle_search_filters(q, s, "tok", "back"))
check("back returns to the list", msg.text.startswith("🔍") and "3 of 6" in msg.text, msg.text)
run(main.handle_search_filters(q, s, "tok", "cached"))
check("cached toggle on the list re-renders the list", s.cached_only is False and msg.text.startswith("🔍"))
s.can_cache = False
q2 = Query(Msg())
run(main.handle_search_filters(q2, s, "tok", "cached"))
check("cached toggle is refused when the debrid cannot check", s.cached_only is False and q2.answers)

print(f"{PASS} checks passed, {FAIL} failed")
sys.exit(1 if FAIL else 0)
