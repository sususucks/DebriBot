"""Telegram side of multi-user support: access requests, admin commands and /usage.

`setup()` registers the handlers on the bot's Client. main.py calls it right after the `auth`
filter exists (before the other handlers), because Pyrogram runs the first matching handler and
the catch-all text handler would otherwise swallow the admin commands.
"""

from __future__ import annotations

import logging
import time
import uuid

from pyrogram import enums, filters
from pyrogram.errors import MessageNotModified
from pyrogram.types import BotCommand, CallbackQuery, InlineKeyboardButton, InlineKeyboardMarkup, Message

import groups as groups_mod
import scoped
import store
import users
from debrid.base import DebridError

log = logging.getLogger("bot.admin")

ACCESS_ACTIONS = frozenset({"rq", "ra", "adm"})
# Admin panels list other people's data, so they only work in a private chat. The commands that
# change who may use the bot (/adduser, /removeuser, /approvegroup ...) live in accessctl.py and
# also work inside groups.
ADMIN_COMMANDS = ["admin", "users", "userinfo", "stats", "downloads", "setlimit"]
ADMIN_BOT_COMMANDS = [
    BotCommand("admin", "Admin: open the admin panel"),
    BotCommand("users", "Admin: list users and pending requests"),
    BotCommand("userinfo", "Admin: details, limits and activity (/userinfo ID)"),
    BotCommand("stats", "Admin: bot statistics"),
    BotCommand("downloads", "Admin: every user's downloads, with cancel"),
    BotCommand("setlimit", "Admin: per-user limits (/setlimit ID key value)"),
]
PLAIN = enums.ParseMode.DISABLED  # names/usernames/titles are user data: never interpret them as markdown

revoke_hook = None                 # set by accessctl.setup(): async fn(user_id=None, chat_id=None)
_providers = lambda: {}            # set by setup(): the configured debrid providers
_cancel = None                     # set by setup(): main.cancel_torrent (also silences the chat monitor)
_app = None
_views: dict[str, list[dict]] = {}  # token -> rows behind the numbered cancel buttons of /downloads


# ---------------------------------------------------------------- helpers

def human(n: float | None) -> str:
    n = float(n or 0)
    for unit in ("B", "KB", "MB", "GB", "TB"):
        if n < 1024 or unit == "TB":
            return f"{n:.0f} B" if unit == "B" else f"{n:.1f} {unit}"
        n /= 1024
    return "0 B"


def when(ts: int | None) -> str:
    return time.strftime("%Y-%m-%d %H:%M", time.localtime(ts)) if ts else "never"


def who(row: dict) -> str:
    """Readable label: @username (id) or name (id)."""
    uid = row.get("id", row.get("user_id"))
    if row.get("username"):
        return f"@{row['username']} ({uid})"
    return f"{(row.get('name') or 'unknown')[:30]} ({uid})"


def _parse_uid(message: Message) -> int | None:
    parts = (message.text or "").split()
    if len(parts) < 2:
        return None
    try:
        return int(parts[1])
    except ValueError:
        return None


async def _send_chunks(message: Message, text: str, markup=None) -> None:
    chunks, cur = [], ""
    for line in text.split("\n"):
        if len(cur) + len(line) + 1 > 3800:
            chunks.append(cur)
            cur = ""
        cur += line + "\n"
    chunks.append(cur)
    for i, chunk in enumerate(chunks):
        await message.reply_text(chunk.rstrip(), parse_mode=PLAIN, reply_markup=markup if i == len(chunks) - 1 else None)


async def _safe_edit(message: Message, text: str, markup=None) -> None:
    try:
        await message.edit_text(text, parse_mode=PLAIN, reply_markup=markup)
    except MessageNotModified:
        pass
    except Exception:
        log.debug("edit failed", exc_info=True)


async def _tell(uid: int, text: str, markup=None) -> bool:
    try:
        await _app.send_message(uid, text, parse_mode=PLAIN, reply_markup=markup)
        return True
    except Exception as exc:  # user blocked the bot / never started it
        log.info("Could not message %s: %s", uid, exc)
        return False


async def notify_admins(text: str, markup=None) -> int:
    sent = 0
    for admin in users.admin_ids():
        sent += await _tell(admin, text, markup)
    return sent


async def announce(uid: int, group_text: str, dm_text: str) -> bool:
    """Tell a person about a decision. People now live in the group, so the message goes to the group
    where they asked (tagging them; `{tag}` in group_text), else to them privately (they may never
    have started the bot, so that can fail)."""
    row = users.get_user(uid) or {}
    chat = row.get("request_chat")
    if chat and users.group_authorized(chat):
        name = (row.get("name") or (users.get_profile(uid) or {}).get("name"))
        try:
            await _app.send_message(chat, group_text.format(tag=groups_mod.mention(uid, name)))
            return True
        except Exception as exc:
            log.info("Could not announce in %s: %s", chat, exc)
    return await _tell(uid, dm_text)


# ---------------------------------------------------------------- not authorized: request access

def _request_keyboard() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup([[InlineKeyboardButton("🔑 Request access", callback_data="rq:req")]])


def _gate_message(uid: int) -> tuple[str, InlineKeyboardMarkup | None]:
    row = users.get_user(uid)
    status = row["status"] if row else None
    if status == "pending":
        return "⏳ Your access request is waiting for an admin. You'll get a message when it is decided.", None
    if status == "removed":
        return "🚫 Your access to this bot was revoked. Contact the admin if this is a mistake.", None
    if status == "rejected" and time.time() - (row.get("decided_at") or 0) < users.REREQUEST_COOLDOWN:
        return "❌ Your last request was declined. You can ask again later.", None
    return "🔒 You don't have access to DebriBot yet. Tap below to ask the admin.", _request_keyboard()


async def _handle_request(query: CallbackQuery) -> None:
    me = query.from_user
    chat = getattr(query.message, "chat", None)
    in_group = groups_mod.is_group_chat(chat)
    if in_group and not users.group_authorized(chat.id):
        await query.answer("DebriBot is not enabled in this group.", show_alert=True)
        return
    if not in_group:  # a private chat has no request flow any more: people ask in the group
        await query.answer("Please ask for access in the official group.", show_alert=True)
        return
    result = users.request_access(me.id, me.username, me.first_name, chat.id)
    if result == "approved":
        await query.answer("You already have access. Send /start.", show_alert=True)
        return
    if result == "pending":
        await query.answer("Your request is already pending.", show_alert=True)  # no duplicate notification
        return
    if result == "cooldown":
        text, _ = _gate_message(me.id)
        await query.answer(text, show_alert=True)
        return
    await query.answer("Request sent.")
    owner = groups_mod.owners.owner_of(query.message)
    if owner in (None, me.id):  # somebody else's gate message keeps its button for its owner
        await _safe_edit(query.message, "⏳ Request sent. You'll get a message here when an admin decides.")
    approval = InlineKeyboardMarkup([[
        InlineKeyboardButton("✅ Approve", callback_data=f"ra:ok:{me.id}"),
        InlineKeyboardButton("❌ Reject", callback_data=f"ra:no:{me.id}"),
    ]])
    where = f" in {(chat.title or 'a group')[:40]}" if chat.title else ""
    delivered = await notify_admins(
        f"🔑 Access request{where}\n{who({'id': me.id, 'username': me.username, 'name': me.first_name})}",
        approval,
    )
    if not delivered:
        # no admin could be messaged privately: put the buttons in the group (only admins can press them)
        log.warning("Access request from %s could not be delivered to any admin", me.id)
        try:
            await _app.send_message(
                chat.id, f"🔑 Access request from {groups_mod.mention(me.id, me.first_name)}: waiting for an admin.",
                reply_markup=approval)
        except Exception:
            log.debug("could not post the request in the group", exc_info=True)


async def _handle_decision(query: CallbackQuery, value: str) -> None:
    verb, _, raw = value.partition(":")
    try:
        target = int(raw)
    except ValueError:
        await query.answer()
        return
    approve = verb == "ok"
    if not users.decide(target, approve, query.from_user.id):
        await query.answer("This request was already decided.", show_alert=True)
        await _safe_edit(query.message, f"{query.message.text or 'Access request'}\n\n(already decided)")
        return
    admin = query.from_user.first_name or query.from_user.id
    await query.answer("Approved." if approve else "Rejected.")
    await _safe_edit(query.message, f"{'✅ Approved' if approve else '❌ Rejected'} by {admin}\n"
                                    f"{users.display_name(target)} ({target})")
    await _announce_decision(target, approve)


async def _announce_decision(target: int, approve: bool) -> None:
    if approve:
        await announce(target, "✅ {tag}, your access to DebriBot was approved. Send /start to begin.",
                       "✅ Your access to DebriBot was approved. Use it in the official group.")
    else:
        await announce(target, "❌ {tag}, your access request was declined.",
                       "❌ Your access request was declined.")


# ---------------------------------------------------------------- views

def _limit_lines(uid: int, row: dict) -> list[str]:
    eff = users.limits(uid)
    admin = users.is_admin(uid)
    out = []
    for key, col in users.LIMIT_COLUMNS.items():
        val = eff[key]
        shown = "unlimited" if not val else f"{val:g}"
        tag = "" if admin else (" (default)" if row.get(col) is None else " (custom)")
        out.append(f"  {users.LIMIT_LABELS[key]}: {shown}{'' if admin else tag}")
    if admin:
        out.append("  (admins are never limited)")
    return out


def user_report(uid: int) -> tuple[str, InlineKeyboardMarkup | None]:
    row = users.get_user(uid)
    if row is None and users.private_allowed(uid) and users.get_profile(uid):
        prof = users.get_profile(uid)  # private-only user: no group record yet
        row = {"id": uid, "username": prof["username"], "name": prof["name"], "role": "user",
               "status": "none", "source": "private", "created_at": prof["seen_at"],
               "last_seen": prof["seen_at"], "lim_active": None, "lim_daily": None,
               "lim_size_gb": None, "lim_search": None}
    if row is None:
        return f"No user with id {uid}.", None
    st = users.user_stats(uid)
    role = "admin" if users.is_admin(uid) else "user"
    status = "approved" if users.is_authorized(uid) else row["status"]
    lines = [
        f"👤 {who(row)}",
        f"Role: {role} · Status: {status} · Source: {row['source']}",
        f"Group access: {'yes' if users.is_authorized(uid) else 'no'} · "
        f"Private chat: {'yes' if users.private_allowed(uid) else 'no'}",
        f"Joined: {when(row['created_at'])} · Last seen: {when(row['last_seen'])}",
        "",
        "Limits:", *_limit_lines(uid, row),
        "",
        "Usage:",
        f"  Searches: {st['searches']} ({st['searches_24h']} in 24 h)",
        f"  Downloads: {st['downloads']} total · {st['active']} active · {st['completed']} completed · "
        f"{st['failed']} failed · {st['cancelled']} cancelled",
        f"  Today: {st['downloads_24h']} · Data completed: {human(st['bytes'])}",
    ]
    hist = store.history(uid, 5)
    if hist:
        lines += ["", "Recent searches:", *[f"  • {h['q']}" + (f" [{h['c']}]" if h.get("c") != "All" else "") for h in hist]]
    recent = users.user_downloads(uid, limit=5)
    if recent:
        lines += ["", "Recent downloads:",
                  *[f"  • {(d['name'] or d['torrent_id'])[:50]} — {d['status']}" for d in recent]]
    buttons = [[InlineKeyboardButton("⬇️ Downloads", callback_data=f"adm:dl:{uid}")]]
    if status == "approved" and not users.is_admin(uid):
        buttons[0].append(InlineKeyboardButton("🚫 Remove access", callback_data=f"adm:rm:{uid}"))
    buttons.append(_PANEL_NAV)
    return "\n".join(lines), InlineKeyboardMarkup(buttons)


# ---------------------------------------------------------------- admin panel

_PANEL_NAV = [InlineKeyboardButton("⬅️ Users", callback_data="adm:ul"),
              InlineKeyboardButton("🛡 Panel", callback_data="adm:p")]
_PANEL_BACK = [InlineKeyboardButton("⬅️ Panel", callback_data="adm:p"),
               InlineKeyboardButton("🏠 Menu", callback_data="mn:home")]
ADMIN_BUTTON = InlineKeyboardButton("🛡 Admin Panel", callback_data="adm:p")


def panel_view() -> tuple[str, InlineKeyboardMarkup]:
    s = users.overall_stats()
    text = (
        "🛡 Admin Panel\n\n"
        f"👥 {s['users_total']} users · {s['users_active_7d']} active in 7 days\n"
        f"⏳ {s['pending']} pending request(s)\n"
        f"⬇️ {s['active']} active download(s) · ✅ {s['completed']} completed · ❌ {s['failed']} failed\n"
        f"🔎 {s['searches_24h']} searches in 24 h\n"
        f"💬 Private chats: {'OPEN to everybody' if users.private_open() else 'closed (admins + granted users)'}\n"
        f"👥 {sum(1 for g in users.list_groups() if g['status'] == 'approved')} authorized group(s)"
    )
    pending = f" ({s['pending']})" if s["pending"] else ""
    private_label = "🔒 Close private access" if users.private_open() else "🔓 Open private access"
    kb = InlineKeyboardMarkup([
        [InlineKeyboardButton("👥 Users", callback_data="adm:ul"),
         InlineKeyboardButton(f"⏳ Requests{pending}", callback_data="adm:ul")],
        [InlineKeyboardButton("⬇️ Downloads", callback_data="adm:dl:0"),
         InlineKeyboardButton("📈 Stats", callback_data="adm:st")],
        [InlineKeyboardButton("🎚 Limits", callback_data="adm:lm"),
         InlineKeyboardButton("🛰 Indexers", callback_data="mn:indexers")],
        [InlineKeyboardButton(private_label, callback_data="adm:po"),
         InlineKeyboardButton("👥 Group access", callback_data="adm:gv")],
        [InlineKeyboardButton("🏠 Menu", callback_data="mn:home")],
    ])
    return text, kb


def users_view() -> tuple[str, InlineKeyboardMarkup]:
    rows = users.list_users()
    pending = [u for u in rows if u["status"] == "pending"]
    approved = [u for u in rows if u["status"] == "approved"]
    lines = [f"👥 Users — {len(approved)} approved, {len(pending)} pending"]
    kb = []
    if pending:
        lines.append("\n⏳ Waiting for approval:")
        for u in pending[:8]:
            lines.append(f"  • {who(u)}")
            kb.append([InlineKeyboardButton(f"✅ {(u['username'] and '@' + u['username']) or u['id']}"[:30],
                                            callback_data=f"adm:ok:{u['id']}"),
                       InlineKeyboardButton("❌ Reject", callback_data=f"adm:no:{u['id']}")])
    lines.append("\nTap a user for details, limits and downloads:")
    icon = {"approved": "✅", "rejected": "❌", "removed": "🚫"}
    shown = [u for u in rows if u["status"] != "pending"][:20]
    btns = [InlineKeyboardButton(
        f"{'👑' if u['effective_role'] == 'admin' else icon.get(u['status'], '•')} {who(u)}"[:28],
        callback_data=f"adm:u:{u['id']}") for u in shown]
    kb.extend(btns[i:i + 2] for i in range(0, len(btns), 2))
    lines.append("Add someone directly: /adduser @username or ID (also works in the group)")
    kb.append(_PANEL_BACK)
    return "\n".join(lines), InlineKeyboardMarkup(kb)


def limits_view() -> tuple[str, InlineKeyboardMarkup]:
    d = users.global_defaults()
    fmt = lambda v: "unlimited" if not v else f"{v:g}"
    text = (
        "🎚 Limits (defaults for every non-admin user)\n\n"
        f"Active downloads: {fmt(d['active'])}\n"
        f"Downloads per day: {fmt(d['daily'])}\n"
        f"Max torrent size: {fmt(d['size'])} GB\n"
        f"Searches per minute: {fmt(d['search'])}\n\n"
        "Defaults come from .env (USER_MAX_ACTIVE_DOWNLOADS, USER_DAILY_DOWNLOADS, USER_MAX_SIZE_GB, "
        "USER_SEARCHES_PER_MINUTE).\n"
        "Per-user override: /setlimit ID active|daily|size|search VALUE (0 = unlimited, 'default' resets).\n"
        "Admins are never limited."
    )
    return text, InlineKeyboardMarkup([_PANEL_BACK])


async def _decide_from_panel(query: CallbackQuery, approve: bool, raw: str) -> None:
    target = int(raw)
    if not users.decide(target, approve, query.from_user.id):
        await query.answer("This request was already decided.", show_alert=True)
    else:
        await query.answer("Approved." if approve else "Rejected.")
        await _announce_decision(target, approve)
    text, markup = users_view()
    await _safe_edit(query.message, text, markup)


async def collect_downloads(admin_id: int, only_uid: int | None = None) -> list[dict]:
    """Live downloads across the shared account(s): in progress and failed, with their owners."""
    rows = []
    for slug, raw in _providers().items():
        try:
            infos = await scoped.ScopedProvider(raw, admin_id).list_torrents()
        except DebridError as exc:
            log.warning("downloads: %s unavailable (%s)", slug, exc)
            continue
        owners = users.owner_map(slug)
        for info in infos:
            if info.status not in ("queued", "downloading", "select", "error"):
                continue
            ids = owners.get(str(info.id), [])
            if only_uid is not None and only_uid not in ids:
                continue
            rows.append({"slug": slug, "id": str(info.id), "name": info.name, "status": info.status,
                         "progress": info.progress, "owners": ids, "owner": getattr(info, "owner", "")})
    rows.sort(key=lambda r: (r["status"] == "error", r["owner"]))
    return rows


def _downloads_text(rows: list[dict], who_label: str) -> str:
    if not rows:
        return f"⬇️ Downloads ({who_label}): nothing in progress."
    lines = [f"⬇️ Downloads ({who_label}) — {len(rows)}"]
    for n, r in enumerate(rows, 1):
        state = "❌ failed" if r["status"] == "error" else f"{r['progress']:.0f}% · {r['status']}"
        lines.append(f"{n}. {r['name'][:55]}\n   👤 {r['owner'] or 'unassigned'} · {state}")
    return "\n".join(lines)


def _downloads_keyboard(token: str, rows: list[dict]) -> InlineKeyboardMarkup:
    btns = [InlineKeyboardButton(f"✖ {n}", callback_data=f"adm:cx:{token}:{n - 1}") for n in range(1, min(len(rows), 16) + 1)]
    kb = [btns[i:i + 4] for i in range(0, len(btns), 4)]
    kb.append([InlineKeyboardButton("🔄 Refresh", callback_data=f"adm:dlr:{token}")])
    kb.append(_PANEL_BACK)
    return InlineKeyboardMarkup(kb)


async def _show_downloads(target: Message, admin_id: int, only_uid: int | None, edit: bool) -> None:
    rows = await collect_downloads(admin_id, only_uid)
    token = uuid.uuid4().hex[:10]
    if len(_views) > 50:
        for key in list(_views)[:20]:
            _views.pop(key, None)
    _views[token] = rows
    _views[token + "u"] = [{"only": only_uid}]
    label = "all users" if only_uid is None else users.display_name(only_uid)
    text = _downloads_text(rows, label)
    markup = _downloads_keyboard(token, rows) if rows else InlineKeyboardMarkup([_PANEL_BACK])
    if edit:
        await _safe_edit(target, text, markup)
    else:
        await target.reply_text(text, parse_mode=PLAIN, reply_markup=markup)


def stats_text() -> str:
    s = users.overall_stats()
    lines = [
        "📈 Bot statistics",
        "",
        f"Users: {s['users_total']} registered · {s['users_active_7d']} active in 7 days · {s['pending']} pending request(s)",
        f"Searches: {s['searches']} total · {s['searches_24h']} in 24 h",
        f"Downloads: {s['active']} active · {s['completed']} completed · {s['failed']} failed · {s['cancelled']} cancelled",
        "",
        "Per user (downloads / completed / failed / active · searches):",
    ]
    for u in users.top_users(15):
        label = f"@{u['username']}" if u["username"] else (u["name"] or str(u["id"]))
        lines.append(f"• {label[:28]} ({u['id']}): {u['downloads']} / {u['completed']} / {u['failed']} / {u['active']} · {u['searches']} searches")
    return "\n".join(lines)


async def _sync_live() -> None:
    """Bring stored statuses up to date with the real account before reporting."""
    for slug, raw in _providers().items():
        try:
            users.sync(slug, await raw.list_all_torrents(), full=True)
        except Exception as exc:
            log.warning("stats: could not sync %s (%s)", slug, exc)


# ---------------------------------------------------------------- callbacks

async def handle_callback(client, query: CallbackQuery, action: str, value: str) -> None:
    uid = query.from_user.id
    if action == "rq":
        await _handle_request(query)
        return
    if not users.is_admin(uid):
        await query.answer("Admins only.", show_alert=True)
        return
    if action == "adm" and groups_mod.is_group_chat(getattr(query.message, "chat", None)):
        # the panels list other people's accounts and downloads: never in a shared chat
        await query.answer("The admin panel only works in a private chat with the bot.", show_alert=True)
        return
    try:
        if action == "ra":
            await _handle_decision(query, value)
            return
        verb, _, arg = value.partition(":")
        if verb == "p":
            await query.answer()
            text, markup = panel_view()
            await _safe_edit(query.message, text, markup)
        elif verb == "po":  # toggle: private chats open to everybody / closed
            now_open = not users.private_open()
            users.set_private_open(now_open)
            await query.answer("🔓 Private chats are now OPEN to everybody." if now_open
                               else "🔒 Private chats are closed again.", show_alert=True)
            text, markup = panel_view()
            await _safe_edit(query.message, text, markup)
        elif verb in ("gv", "gok", "grm", "grmy"):  # group access: list / authorize / remove (confirm)
            import accessctl  # late import: accessctl imports this module
            await accessctl.panel_groups(query, verb, arg)
        elif verb == "ul":
            await query.answer()
            text, markup = users_view()
            await _safe_edit(query.message, text, markup)
        elif verb in ("ok", "no"):
            await _decide_from_panel(query, verb == "ok", arg)
        elif verb == "st":
            await query.answer("Loading stats...")
            await _sync_live()
            await _safe_edit(query.message, stats_text(), InlineKeyboardMarkup([_PANEL_BACK]))
        elif verb == "lm":
            await query.answer()
            text, markup = limits_view()
            await _safe_edit(query.message, text, markup)
        elif verb == "u":
            text, markup = user_report(int(arg))
            await query.answer()
            await _safe_edit(query.message, text, markup)
        elif verb == "dl":
            await query.answer()
            target = int(arg)
            await _show_downloads(query.message, uid, target or None, edit=True)
        elif verb == "dlr":
            only = (_views.get(arg + "u") or [{}])[0].get("only")
            await query.answer()
            await _show_downloads(query.message, uid, only, edit=True)
        elif verb in ("cx", "cy"):
            token, _, idx_s = arg.partition(":")
            rows = _views.get(token)
            idx = int(idx_s)
            if rows is None or not 0 <= idx < len(rows):
                await query.answer("That list expired. Run /downloads again.", show_alert=True)
                return
            row = rows[idx]
            if verb == "cx":
                await query.answer()
                await query.message.edit_reply_markup(InlineKeyboardMarkup([
                    [InlineKeyboardButton(f"⚠️ Yes, cancel #{idx + 1} for {row['owner'] or 'its owner'}",
                                          callback_data=f"adm:cy:{token}:{idx}")],
                    [InlineKeyboardButton("⬅️ Back", callback_data=f"adm:dlr:{token}")],
                ]))
                return
            raw = _providers().get(row["slug"])
            if raw is None:
                await query.answer("That service is no longer configured.", show_alert=True)
                return
            admin_view = scoped.ScopedProvider(raw, uid)
            await _cancel(admin_view, row["id"])
            await query.answer("🚫 Cancelled and removed.")
            for owner in row["owners"]:
                if owner != uid:
                    await _tell(owner, f"🚫 An admin cancelled your download: {row['name'][:80]}")
            only = (_views.get(token + "u") or [{}])[0].get("only")
            await _show_downloads(query.message, uid, only, edit=True)
        elif verb == "rm":
            target = int(arg)
            await query.answer()
            await query.message.edit_reply_markup(InlineKeyboardMarkup([
                [InlineKeyboardButton(f"⚠️ Yes, remove {users.display_name(target)}", callback_data=f"adm:rmy:{target}")],
                [InlineKeyboardButton("⬅️ Back", callback_data=f"adm:u:{target}")],
            ]))
        elif verb == "rmy":
            target = int(arg)
            res = users.remove_user(target, uid)
            await query.answer("Access removed." if res == "removed" else _remove_reason(res), show_alert=res != "removed")
            if res == "removed":
                if revoke_hook is not None and not users.may_use(target):
                    await revoke_hook(user_id=target)  # stop their running transfers right away
                await _tell(target, "🚫 Your access to this bot was revoked.")
            text, markup = user_report(target)
            await _safe_edit(query.message, text, markup)
        else:
            await query.answer()
    except (ValueError, IndexError):
        await query.answer()
    except DebridError as exc:
        await query.answer(str(exc)[:190], show_alert=True)
    except Exception:
        log.exception("admin callback %s:%s", action, value)
        await query.answer("❌ Unexpected error.", show_alert=True)


def _remove_reason(res: str) -> str:
    return {
        "config": "That user is set in ADMIN_USER_IDS / ALLOWED_USER_IDS (.env). Remove them there.",
        "admin": "Admins can't be removed from inside the bot.",
        "unknown": "That user is not currently authorized.",
    }.get(res, res)


# ---------------------------------------------------------------- handlers

PRIVATE_DISABLED = "🔒 Private access is disabled. Please return to the official group to access DebriBot."


def setup(app, auth, providers_getter, cancel_fn, group_scope=None) -> None:
    global _app, _providers, _cancel
    _app, _providers, _cancel = app, providers_getter, cancel_fn

    def _is_admin(_, __, update) -> bool:
        user = update.from_user
        if not user or user.is_bot:
            return False
        if groups_mod.is_group_chat(getattr(update, "chat", None)):
            return users.is_admin(user.id)  # never the first-run bootstrap from a group
        return users.authorize_private(user.id, user.username, user.first_name) and users.is_admin(user.id)

    admin_f = filters.create(_is_admin)

    # Private chats are closed by default (unless an admin ran /openprivate on): only admins and people
    # an admin granted private access (/addprivate) get in. Everybody else is sent back to the group; there is no request flow here.
    @app.on_message(filters.private & ~auth)
    async def gate(_, message: Message):
        if not message.from_user:
            return
        await message.reply_text(PRIVATE_DISABLED)

    # A user with access typing an admin command gets a clear answer instead of a "send a link" hint.
    @app.on_message(filters.command(ADMIN_COMMANDS) & filters.private & auth & ~admin_f)
    async def not_admin(_, message: Message):
        await message.reply_text("🔒 Admins only.")

    # The panels show other people's data: in a group they are refused (for everybody).
    if group_scope is not None:
        @app.on_message(filters.command(ADMIN_COMMANDS) & group_scope & auth)
        async def admin_panels_in_group(_, message: Message):
            if users.is_admin(message.from_user.id):
                await message.reply_text("🛡 Admin panels list other people's accounts, so they only work "
                                         "in a private chat with the bot.")
            else:
                await message.reply_text("🔒 Admins only.")

    @app.on_message(filters.command("admin") & filters.private & admin_f)
    async def cmd_admin(_, message: Message):
        text, markup = panel_view()
        await message.reply_text(text, parse_mode=PLAIN, reply_markup=markup)

    @app.on_message(filters.command("users") & filters.private & admin_f)
    async def cmd_users(_, message: Message):
        rows = users.list_users()
        pending = [u for u in rows if u["status"] == "pending"]
        lines = [f"👥 Users ({sum(1 for u in rows if u['status'] == 'approved')} approved, {len(pending)} pending)"]
        icon = {"approved": "✅", "pending": "⏳", "rejected": "❌", "removed": "🚫"}
        for u in rows:
            lines.append(f"{icon.get(u['status'], '•')} {who(u)} · {u['effective_role']} · "
                         f"{u['downloads']} downloads · {u['searches']} searches · seen {when(u['last_seen'])}")
        lines.append("\nDetails: /userinfo ID")
        markup = None
        if pending:
            kb = []
            for u in pending[:8]:
                kb.append([InlineKeyboardButton(f"✅ {(u['username'] and '@' + u['username']) or u['id']}", callback_data=f"ra:ok:{u['id']}"),
                           InlineKeyboardButton("❌ Reject", callback_data=f"ra:no:{u['id']}")])
            markup = InlineKeyboardMarkup(kb)
        await _send_chunks(message, "\n".join(lines), markup)

    @app.on_message(filters.command("userinfo") & filters.private & admin_f)
    async def cmd_userinfo(_, message: Message):
        target = _parse_uid(message)
        if target is None:
            await message.reply_text("Usage: /userinfo USER_ID")
            return
        text, markup = user_report(target)
        await message.reply_text(text, parse_mode=PLAIN, reply_markup=markup)

    @app.on_message(filters.command("stats") & filters.private & admin_f)
    async def cmd_stats(_, message: Message):
        await _sync_live()
        await message.reply_text(stats_text(), parse_mode=PLAIN)

    @app.on_message(filters.command("downloads") & filters.private & admin_f)
    async def cmd_downloads(_, message: Message):
        target = _parse_uid(message)
        await _show_downloads(message, message.from_user.id, target, edit=False)

    @app.on_message(filters.command("setlimit") & filters.private & admin_f)
    async def cmd_setlimit(_, message: Message):
        parts = (message.text or "").split()
        usage = ("Usage: /setlimit USER_ID active|daily|size|search VALUE\n"
                 "VALUE: a number (0 = unlimited) or 'default' to use the global default.\n"
                 f"Defaults now: active {users.global_defaults()['active']}, daily {users.global_defaults()['daily']}, "
                 f"size {users.global_defaults()['size']} GB, search {users.global_defaults()['search']}/min "
                 "(set in .env: USER_MAX_ACTIVE_DOWNLOADS, USER_DAILY_DOWNLOADS, USER_MAX_SIZE_GB, USER_SEARCHES_PER_MINUTE).")
        if len(parts) != 4:
            await message.reply_text(usage)
            return
        try:
            target = int(parts[1])
            key = parts[2].lower()
            value = None if parts[3].lower() == "default" else float(parts[3])
            users.set_limit(target, key, value)
        except ValueError as exc:
            await message.reply_text(f"❌ {exc}\n\n{usage}")
            return
        text, markup = user_report(target)
        await message.reply_text("✅ Limit updated.\n\n" + text, parse_mode=PLAIN, reply_markup=markup)

    chat_ok = filters.private if group_scope is None else (filters.private | group_scope)

    @app.on_message(filters.command("usage") & chat_ok & auth)
    async def cmd_usage(_, message: Message):
        uid = message.from_user.id
        st = users.user_stats(uid)
        lim = users.limits(uid)

        def of(used, cap):
            return f"{used} / {cap:g}" if cap else f"{used} (no limit)"

        active_now = 0
        for slug, raw in _providers().items():
            try:
                active_now += sum(1 for i in await scoped.ScopedProvider(raw, uid).list_torrents()
                                  if i.status in ("queued", "downloading", "select"))
            except DebridError:
                pass
        lines = [
            "📊 Your usage",
            f"Active downloads: {of(active_now, lim['active'])}",
            f"Downloads in the last 24 h: {of(st['downloads_24h'], lim['daily'])}",
            f"Searches in the last minute: {of(users.searches_since(uid, int(time.time()) - 60), lim['search'])}",
            f"Max torrent size: {'no limit' if not lim['size'] else str(lim['size']) + ' GB'}",
            "",
            f"All time: {st['searches']} searches · {st['downloads']} downloads "
            f"({st['completed']} completed, {st['failed']} failed) · {human(st['bytes'])}",
        ]
        await message.reply_text("\n".join(lines))
