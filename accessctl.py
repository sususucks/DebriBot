"""Access control for the group-first setup: who may use the bot, and where.

Three independent permissions, all decided by the administrator and all re-checked on every update
(so revoking one takes effect on the very next message or button press):

  * the GROUP must be authorized      (/approvegroup, /removegroup, users.group_authorized)
  * the MEMBER must have access       (/adduser, /removeuser, access requests; users.is_authorized)
  * a PRIVATE chat needs its own grant (/addprivate, /removeprivate; users.private_allowed),
    unless an admin opened private chats to everybody (/openprivate on, or PRIVATE_OPEN in the .env)

Telegram cannot stop people from adding a bot to a group (BotFather's /setjoingroups is all or
nothing), so the bot learns it was added, answers once that the group needs approval, tells the
admin (one tap to approve) and leaves on its own when nobody approves it.

Users are always identified by their numeric Telegram id. A @username is only a pointer that Telegram
resolves (or that we saw earlier), see `resolve_target`.
"""

from __future__ import annotations

import asyncio
import logging
import re
import secrets
import time
from dataclasses import dataclass

from pyrogram import enums, filters
from pyrogram.types import BotCommand, CallbackQuery, InlineKeyboardButton, InlineKeyboardMarkup, Message, User

import adminbot
import groups as groups_mod
import users

log = logging.getLogger("bot.access")

ACTIONS = frozenset({"ua", "ga"})                      # inline-button actions handled here
USER_COMMANDS = ["adduser", "removeuser", "addprivate", "removeprivate"]
GROUP_COMMANDS = ["approvegroup", "removegroup"]       # also usable in a group that is NOT authorized yet
PRIVATE_COMMANDS = ["groups"]                          # lists chats: private chat only
OPEN_COMMANDS = ["openprivate"]                        # switch: private chats open to everybody
ACCESS_COMMANDS = [*USER_COMMANDS, *GROUP_COMMANDS, *PRIVATE_COMMANDS, *OPEN_COMMANDS]
BOT_COMMANDS = [
    BotCommand("adduser", "Admin: give group access (@username, ID or reply)"),
    BotCommand("removeuser", "Admin: revoke group access (@username, ID or reply)"),
    BotCommand("addprivate", "Admin: allow private chat (@username, ID or reply)"),
    BotCommand("removeprivate", "Admin: revoke private chat access"),
    BotCommand("openprivate", "Admin: let anybody use the bot in private (on/off)"),
    BotCommand("approvegroup", "Admin: authorize this group (or /approvegroup ID)"),
    BotCommand("removegroup", "Admin: revoke a group (or /removegroup ID)"),
    BotCommand("groups", "Admin: list authorized groups"),
]
PRIVATE_DISABLED = "🔒 Private access is disabled. Please return to the official group to access DebriBot."
PLAIN = adminbot.PLAIN
CONFIRM_TTL = 600

_app = None
_enabled = True
_leave_after = 600
_on_revoke = None             # callable(user_id=None, chat_id=None): stop that person's / group's running jobs
_bot_username = lambda: ""
_leave_tasks: dict[int, asyncio.Task] = {}
_notice_gate = groups_mod.Throttle(limit=1, window=300)        # unauthorized-group notice, per group
_denied_gate = groups_mod.Throttle(limit=1, window=60)         # "admins only" answer, per member
_pending: dict[str, dict] = {}                                  # confirmation token -> pending change


# ---------------------------------------------------------------- who is the target of a command

@dataclass
class Target:
    uid: int | None = None
    via: str = ""                 # id | reply | mention | telegram | local
    username: str | None = None
    name: str | None = None
    confirm: bool = False         # only known from our own (possibly stale) records: ask first
    error: str = ""


def _arg(message: Message) -> str:
    parts = (message.text or "").split()
    return parts[1].strip() if len(parts) > 1 else ""


def _text_mention(message: Message):
    for entity in (message.entities or []):
        user = getattr(entity, "user", None)
        if user is not None and getattr(entity, "type", None) == enums.MessageEntityType.TEXT_MENTION:
            return user
    return None


async def resolve_target(client, message: Message) -> Target:
    """Work out WHO an admin command is about, as a numeric user id.

    In order of trust:
      1. a Telegram text-mention (tap on a member's name), or a reply to the member's message:
         Telegram itself gives us the id;
      2. a numeric id;
      3. a @username, resolved by Telegram right now (always the current owner of the name);
      4. a @username Telegram could not resolve: only when exactly one person was last seen with
         it, and then the admin must confirm (usernames change hands, ids never do).
    Nothing is ever changed for an ambiguous or unknown name."""
    arg = _arg(message)
    mentioned = _text_mention(message)
    if mentioned is not None:
        if mentioned.is_bot:
            return Target(error="That is a bot, not a person.")
        users.note_profile(mentioned.id, mentioned.username, mentioned.first_name, force=True)
        return Target(mentioned.id, "mention", mentioned.username, mentioned.first_name)

    if not arg:
        parent = getattr(message, "reply_to_message", None)
        user = getattr(parent, "from_user", None)
        if user is not None and not user.is_bot:
            users.note_profile(user.id, user.username, user.first_name, force=True)
            return Target(user.id, "reply", user.username, user.first_name)
        return Target(error="Tell me who: @username, a numeric ID, or reply to one of their messages.")

    if re.fullmatch(r"\d{1,15}", arg):  # a username always starts with a letter: no ambiguity
        prof = users.get_profile(int(arg)) or {}
        return Target(int(arg), "id", prof.get("username"), prof.get("name"))

    name = users.norm_username(arg)
    if not name:
        return Target(error=f"'{arg[:40]}' is not a username or an ID. Use @username, the numeric ID, "
                            "or reply to one of their messages.")
    try:
        found = await client.get_users(name)
    except Exception as exc:  # unknown name, or Telegram does not resolve it for bots
        log.info("Telegram could not resolve @%s: %s", name, exc)
        found = None
    if isinstance(found, User):
        if found.is_bot:
            return Target(error=f"@{name} is a bot, not a person.")
        users.note_profile(found.id, found.username, found.first_name, force=True)
        return Target(found.id, "telegram", found.username or name, found.first_name)

    matches = users.find_by_username(name)
    if len(matches) == 1:
        m = matches[0]
        return Target(m["id"], "local", m["username"], m["name"], confirm=True)
    if matches:
        return Target(error=f"More than one person was seen as @{name}: use the numeric ID.")
    return Target(error=f"I can't find @{name}: Telegram would not resolve it and I have not seen them. "
                        "Reply to one of their messages with the command, tap their name to mention them, "
                        "or use their numeric ID.")


def _label(uid: int, username: str | None = None, name: str | None = None) -> str:
    prof = users.get_profile(uid) or {}
    username = username or prof.get("username")
    name = name or prof.get("name")
    return adminbot.who({"id": uid, "username": username, "name": name})


# ---------------------------------------------------------------- applying a change

async def _revoked(uid: int | None = None, chat_id: int | None = None) -> None:
    if _on_revoke is not None:
        try:
            await _on_revoke(user_id=uid, chat_id=chat_id)
        except Exception:
            log.debug("revoke hook failed", exc_info=True)


async def apply_user_change(verb: str, uid: int, by: int, shown: str) -> str:
    """verb: add | rm (group access) | addp | rmp (private access). Returns the admin's answer."""
    if verb == "add":
        if users.add_user(uid, by) == "already":
            return f"{shown} already has group access."
        await adminbot.announce(
            uid, "✅ {tag}, you now have access to DebriBot. Send /start to begin.",
            "✅ You've been given access to DebriBot. Use it in the official group.")
        return f"✅ {shown} now has group access."
    if verb == "rm":
        res = users.remove_user(uid, by)
        if res != "removed":
            return "❌ " + adminbot._remove_reason(res)
        if not users.may_use(uid):
            await _revoked(uid=uid)
        await adminbot.announce(uid, "🚫 {tag}, your access to DebriBot was revoked.",
                                "🚫 Your access to DebriBot was revoked.")
        return (f"🚫 Group access removed for {shown}. Their data is kept and /adduser restores it. "
                "Private access is managed separately (/removeprivate).")
    if verb == "addp":
        if users.is_admin(uid):
            return f"{shown} is an admin: admins always have private access."
        if users.grant_private(uid, by) == "already":
            return f"{shown} already has private access."
        await adminbot._tell(uid, "✅ You can now also use DebriBot in a private chat. Send /start.")
        return (f"✅ {shown} can now use the bot in a private chat. "
                "(Group access is separate: /adduser.)")
    if verb == "rmp":
        res = users.revoke_private(uid, by)
        if res == "revoked":
            if not users.may_use(uid):
                await _revoked(uid=uid)
            await adminbot._tell(uid, "🚫 Your private access to DebriBot was revoked.")
            return f"🚫 Private access removed for {shown}. Their group access is unchanged."
        return "❌ " + {
            "unknown": f"{shown} has no private access.",
            "config": "That user is listed in PRIVATE_USER_IDS (.env). Remove them there.",
            "admin": "Admins always have private access.",
        }.get(res, res)
    return "❌ Unknown action."


_VERBS = {"adduser": "add", "removeuser": "rm", "addprivate": "addp", "removeprivate": "rmp"}
_VERB_TEXT = {"add": "give GROUP access to", "rm": "REMOVE group access from",
              "addp": "give PRIVATE access to", "rmp": "REMOVE private access from"}


async def _cmd_user(client, message: Message) -> None:
    command = (message.command or [""])[0].lower()
    verb = _VERBS[command]
    target = await resolve_target(client, message)
    if target.error:
        await message.reply_text(f"{target.error}\nUsage: /{command} @username | ID | (reply)", parse_mode=PLAIN)
        return
    shown = _label(target.uid, target.username, target.name)
    if target.confirm:
        _prune()
        token = secrets.token_hex(5)
        _pending[token] = {"verb": verb, "uid": target.uid, "username": target.username,
                           "by": message.from_user.id, "ts": time.time()}
        prof = users.get_profile(target.uid) or {}
        await message.reply_text(
            f"⚠️ Telegram would not resolve @{target.username}. The last person I saw using that name is "
            f"{shown} (last seen {adminbot.when(prof.get('seen_at'))}).\n"
            f"Only continue if that really is who you mean: usernames can change hands.\n\n"
            f"{_VERB_TEXT[verb]} {shown}?",
            parse_mode=PLAIN,
            reply_markup=InlineKeyboardMarkup([[
                InlineKeyboardButton("✅ Yes, that's them", callback_data=f"ua:y:{token}"),
                InlineKeyboardButton("Cancel", callback_data=f"ua:n:{token}"),
            ]]),
        )
        return
    await message.reply_text(await apply_user_change(verb, target.uid, message.from_user.id, shown),
                             parse_mode=PLAIN)


def _open_private_answer(args: list[str]) -> str:
    """/openprivate [on|off]: let anybody (not only approved users) use the bot in a private chat."""
    word = (args[0].lower() if args else "")
    if word in ("on", "off"):
        changed = users.set_private_open(word == "on")
        if word == "on":
            head = ("🔓 Private chats are now OPEN: anybody who messages the bot can use it "
                    "(default limits apply, admins are never limited)." if changed
                    else "🔓 Private chats were already open.")
        else:
            head = ("🔒 Private chats are closed again: only admins and people with private access can use "
                    "it. Downloads already running are not stopped." if changed
                    else "🔒 Private chats were already closed.")
    elif word:
        return "Usage: /openprivate on | off (no argument shows the current state)"
    else:
        head = "🔓 Private chats are OPEN to everybody." if users.private_open() else "🔒 Private chats are CLOSED."
    return head + "\n\n/openprivate on · /openprivate off"


def _prune() -> None:
    now = time.time()
    for key in [k for k, v in _pending.items() if now - v["ts"] > CONFIRM_TTL]:
        _pending.pop(key, None)


async def _handle_user_confirm(query: CallbackQuery, value: str) -> None:
    answer, _, token = value.partition(":")
    _prune()
    item = _pending.pop(token, None)
    if item is None:
        await query.answer("This confirmation expired. Run the command again.", show_alert=True)
        return
    if item["by"] != query.from_user.id:
        _pending[token] = item
        await query.answer("Only the admin who asked can confirm this.", show_alert=True)
        return
    if answer != "y":
        await query.answer("Cancelled.")
        await adminbot._safe_edit(query.message, "Cancelled. Nothing was changed.")
        return
    prof = users.get_profile(item["uid"]) or {}
    if (prof.get("username") or "").lower() != (item["username"] or "").lower():
        await query.answer("That username changed in the meantime.", show_alert=True)
        await adminbot._safe_edit(query.message, "Nothing was changed: the username no longer belongs to that "
                                                  "person. Use their numeric ID or reply to their message.")
        return
    await query.answer()
    shown = _label(item["uid"])
    text = await apply_user_change(item["verb"], item["uid"], query.from_user.id, shown)
    await adminbot._safe_edit(query.message, text)


# ---------------------------------------------------------------- groups: authorize / revoke / leave

def _chat_arg(message: Message) -> int | None:
    arg = _arg(message)
    if re.fullmatch(r"-?\d{1,20}", arg):
        return int(arg)
    return None


def _group_line(row: dict) -> str:
    icon = {"approved": "✅", "pending": "⏳", "removed": "🚫"}.get(row["status"], "•")
    extra = " (.env)" if row["source"] == "config" else ""
    return f"{icon} {(row.get('title') or 'unknown')[:40]} · {row['chat_id']}{extra}"


async def _say(chat_id: int, text: str, **kwargs) -> bool:
    try:
        await _app.send_message(chat_id, text, **kwargs)
        return True
    except Exception as exc:
        log.info("Could not post in %s: %s", chat_id, exc)
        return False


def cancel_leave(chat_id: int) -> None:
    task = _leave_tasks.pop(chat_id, None)
    if task and not task.done():
        task.cancel()


async def _leave(chat_id: int) -> None:
    try:
        await _app.leave_chat(chat_id)
        log.info("Left group %s", chat_id)
    except Exception as exc:
        log.warning("Could not leave group %s: %s", chat_id, exc)


async def _leave_later(chat_id: int) -> None:
    try:
        await asyncio.sleep(_leave_after)
        if not users.group_authorized(chat_id):
            await _leave(chat_id)
    except asyncio.CancelledError:
        raise
    finally:
        if _leave_tasks.get(chat_id) is asyncio.current_task():
            _leave_tasks.pop(chat_id, None)


def schedule_leave(chat_id: int) -> None:
    if chat_id in _leave_tasks and not _leave_tasks[chat_id].done():
        return
    _leave_tasks[chat_id] = asyncio.ensure_future(_leave_later(chat_id))


def _addressed(message: Message) -> bool:
    text = (message.text or message.caption or "")
    if text.startswith("/"):
        return True
    name = _bot_username()
    return bool(name and f"@{name.lower()}" in text.lower())


async def handle_unauthorized(chat, message: Message | None = None, adder: int | None = None) -> None:
    """The bot is somewhere nobody approved: remember it, say so once, tell the admin, leave later."""
    if not _enabled or not groups_mod.is_group_chat(chat) or users.group_authorized(chat.id):
        return
    first = users.note_group(chat.id, chat.title, adder)
    waits = (f"I will leave in {max(1, _leave_after // 60)} min unless an administrator approves this group."
             if _leave_after else "I am leaving now.")
    if message is None or _addressed(message):
        if _notice_gate.allow(chat.id):
            await _say(chat.id, f"🔒 DebriBot is not enabled in this group yet. The bot administrator has to "
                                f"approve it first. {waits}")
    if first:
        added = f" (added by {users.display_name(adder)})" if adder else ""
        await adminbot.notify_admins(
            f"🔒 DebriBot was added to an unauthorized group{added}:\n"
            f"{(chat.title or 'untitled')[:60]} · {chat.id}\n"
            + (f"It leaves in {max(1, _leave_after // 60)} min unless you approve it."
               if _leave_after else "It has already left: add it again after /approvegroup."),
            InlineKeyboardMarkup([[
                InlineKeyboardButton("✅ Authorize group", callback_data=f"ga:ok:{chat.id}"),
                InlineKeyboardButton("🚪 Leave", callback_data=f"ga:lv:{chat.id}"),
            ]]),
        )
    if _leave_after:
        schedule_leave(chat.id)
    else:
        await _leave(chat.id)


async def _approve_group(chat_id: int, by: int, title: str | None) -> str:
    res = users.authorize_group(chat_id, by, title)
    cancel_leave(chat_id)
    row = next((g for g in users.list_groups() if g["chat_id"] == chat_id), {})
    shown = _group_line({"chat_id": chat_id, "title": title or row.get("title"), "status": "approved",
                         "source": row.get("source", "admin")})
    if res == "already":
        return f"{shown}\nThis group is already authorized."
    await _say(chat_id, "✅ DebriBot is now enabled in this group. Members who have access can use it here: "
                        "send /start. Everyone else can request access when they try it.")
    return f"✅ Group authorized: {shown}"


async def _revoke_group(chat_id: int, by: int) -> str:
    res = users.revoke_group(chat_id, by)
    if res == "config":
        return "❌ That group is listed in GROUP_ALLOWED_CHATS (.env). Remove it there."
    if res == "unknown":
        return "❌ That group is not authorized."
    await _revoked(chat_id=chat_id)
    await _say(chat_id, "🔒 DebriBot was disabled in this group by the administrator."
                        + (" Leaving." if not _leave_after else ""))
    if _leave_after:
        schedule_leave(chat_id)
    else:
        await _leave(chat_id)
    return f"🚫 Group access removed for {chat_id}. The bot leaves the group" + (
        f" in {max(1, _leave_after // 60)} min." if _leave_after else ".")


def groups_panel_view() -> tuple[str, InlineKeyboardMarkup]:
    """Admin panel > Group access: every known group with a button to authorize / remove it."""
    rows = users.list_groups()
    approved = sum(1 for g in rows if g["status"] == "approved")
    text = [f"👥 Group access ({approved} authorized)", ""]
    text += [_group_line(g) for g in rows] or ["(no groups yet: add the bot to a group and it shows up here)"]
    text.append("\nTap a group to authorize or remove it. Groups from GROUP_ALLOWED_CHATS (.env) can only "
                "be changed there.")
    kb = []
    for g in rows[:12]:
        if g["source"] == "config" and g["status"] == "approved":
            continue
        name = (g.get("title") or str(g["chat_id"]))[:24]
        if g["status"] == "approved":
            kb.append([InlineKeyboardButton(f"🚫 Remove · {name}", callback_data=f"adm:grm:{g['chat_id']}")])
        else:
            kb.append([InlineKeyboardButton(f"✅ Authorize · {name}", callback_data=f"adm:gok:{g['chat_id']}")])
    kb.append([InlineKeyboardButton("🔄 Refresh", callback_data="adm:gv"), *adminbot._PANEL_BACK])
    return "\n".join(text), InlineKeyboardMarkup(kb)


async def panel_groups(query: CallbackQuery, verb: str, arg: str) -> None:
    """Callbacks of the admin panel's group buttons (adm:gv | gok | grm | grmy). Admin + private chat
    are already checked by adminbot.handle_callback."""
    by = query.from_user.id
    if verb != "gv":
        try:
            chat_id = int(arg)
        except ValueError:
            await query.answer()
            return
        if verb == "grm":  # ask first: removing a group makes the bot leave it
            await query.answer()
            await query.message.edit_reply_markup(InlineKeyboardMarkup([
                [InlineKeyboardButton("⚠️ Yes, remove this group", callback_data=f"adm:grmy:{chat_id}")],
                [InlineKeyboardButton("⬅️ Back", callback_data="adm:gv")],
            ]))
            return
        if verb == "gok":
            title = (next((g for g in users.list_groups() if g["chat_id"] == chat_id), {}) or {}).get("title")
            result = await _approve_group(chat_id, by, title)
        else:
            result = await _revoke_group(chat_id, by)
        await query.answer(result.splitlines()[-1][:190], show_alert=True)
    else:
        await query.answer()
    text, markup = groups_panel_view()
    await adminbot._safe_edit(query.message, text, markup)


async def _cmd_group(client, message: Message) -> None:
    command = (message.command or [""])[0].lower()
    chat_id = _chat_arg(message)
    title = None
    if chat_id is None:
        if groups_mod.is_group_chat(message.chat):
            chat_id, title = message.chat.id, message.chat.title
        else:
            pending = [g for g in users.list_groups() if g["status"] != "approved"]
            lines = [f"Usage: /{command} CHAT_ID  (or send it inside the group)"]
            if pending:
                lines += ["", "Groups waiting / removed:", *[_group_line(g) for g in pending]]
            await message.reply_text("\n".join(lines), parse_mode=PLAIN)
            return
    elif chat_id > 0:
        await message.reply_text("That looks like a user id, not a group. Group ids are negative "
                                 "(like -1001234567890).", parse_mode=PLAIN)
        return
    if command == "approvegroup":
        if title is None:
            try:
                title = (await client.get_chat(chat_id)).title
            except Exception:
                title = (next((g for g in users.list_groups() if g["chat_id"] == chat_id), {}) or {}).get("title")
        text = await _approve_group(chat_id, message.from_user.id, title)
    else:
        text = await _revoke_group(chat_id, message.from_user.id)
    await message.reply_text(text, parse_mode=PLAIN)


async def _handle_group_button(query: CallbackQuery, value: str) -> None:
    verb, _, raw = value.partition(":")
    try:
        chat_id = int(raw)
    except ValueError:
        await query.answer()
        return
    if verb == "ok":
        title = (next((g for g in users.list_groups() if g["chat_id"] == chat_id), {}) or {}).get("title")
        text = await _approve_group(chat_id, query.from_user.id, title)
        await query.answer("Authorized.")
        await adminbot._safe_edit(query.message, text)
    elif verb == "lv":
        cancel_leave(chat_id)
        await _leave(chat_id)
        await query.answer("Leaving.")
        await adminbot._safe_edit(query.message, f"🚪 Left {chat_id}. It stays unauthorized.")
    else:
        await query.answer()


async def handle_callback(client, query: CallbackQuery, action: str, value: str) -> None:
    if not users.is_admin(query.from_user.id):
        await query.answer("Admins only.", show_alert=True)
        return
    try:
        if action == "ua":
            await _handle_user_confirm(query, value)
        else:
            await _handle_group_button(query, value)
    except Exception:
        log.exception("access callback %s:%s", action, value)
        await query.answer("❌ Unexpected error.", show_alert=True)


# ---------------------------------------------------------------- handlers

def setup(app, auth, group_scope, *, enabled: bool = True, leave_after: int = 600,
          bot_username=None, on_revoke=None) -> None:
    """Register the access-control handlers. Call right after adminbot.setup (before the generic
    handlers: Pyrogram runs the first match)."""
    global _app, _enabled, _leave_after, _on_revoke, _bot_username
    _app, _enabled, _leave_after = app, enabled, leave_after
    _on_revoke = on_revoke
    adminbot.revoke_hook = on_revoke
    if bot_username is not None:
        _bot_username = bot_username

    async def _is_admin(_, __, m) -> bool:
        user = getattr(m, "from_user", None)
        if user is None or user.is_bot:
            return False
        if groups_mod.is_group_chat(m.chat):  # never the first-run bootstrap from a group
            return users.is_admin(user.id)
        return users.authorize_private(user.id, user.username, user.first_name) and users.is_admin(user.id)

    async def _any_group(_, __, m) -> bool:
        return groups_mod.is_group_chat(getattr(m, "chat", None)) and groups_mod.is_human(getattr(m, "from_user", None))

    async def _unauthorized(_, __, m) -> bool:
        chat = getattr(m, "chat", None)
        return _enabled and groups_mod.is_group_chat(chat) and not users.group_authorized(chat.id)

    admin_f = filters.create(_is_admin)
    any_group = filters.create(_any_group)
    unauthorized = filters.create(_unauthorized)
    where = filters.private | group_scope

    @app.on_message(filters.command(USER_COMMANDS) & where & admin_f)
    async def cmd_user(client, message: Message):
        await _cmd_user(client, message)

    @app.on_message(filters.command(GROUP_COMMANDS) & (filters.private | any_group) & admin_f)
    async def cmd_group(client, message: Message):
        await _cmd_group(client, message)

    @app.on_message(filters.command(OPEN_COMMANDS) & filters.private & admin_f)
    async def cmd_open_private(_, message: Message):
        await message.reply_text(_open_private_answer(message.command[1:]), parse_mode=PLAIN)

    @app.on_message(filters.command("groups") & filters.private & admin_f)
    async def cmd_groups(_, message: Message):
        rows = users.list_groups()
        lines = [f"👥 Groups ({sum(1 for g in rows if g['status'] == 'approved')} authorized)"]
        lines += [_group_line(g) for g in rows] or ["(none yet)"]
        lines.append("\n/approvegroup ID · /removegroup ID (or send them inside the group)")
        await message.reply_text("\n".join(lines), parse_mode=PLAIN)

    @app.on_message(filters.command("groups") & group_scope & admin_f)
    async def groups_in_group(_, message: Message):
        await message.reply_text("🛡 /groups only works in a private chat.")

    # Typed by somebody who is not an admin: say so (once in a while) instead of ignoring it.
    @app.on_message(filters.command([*USER_COMMANDS, *PRIVATE_COMMANDS]) & where & auth & ~admin_f)
    async def not_admin(_, message: Message):
        if _denied_gate.allow((message.chat.id, message.from_user.id)):
            await message.reply_text("🔒 Admins only.")

    @app.on_message(filters.command(GROUP_COMMANDS) & any_group & ~admin_f)
    async def not_admin_group(_, message: Message):
        if _denied_gate.allow((message.chat.id, message.from_user.id)):
            await message.reply_text("🔒 Only the bot administrator can authorize or remove groups.")

    # The bot was added to (or removed from) a chat.
    @app.on_chat_member_updated()
    async def member_updated(client, update):
        new = getattr(update, "new_chat_member", None)
        me = getattr(client, "me", None) or await client.get_me()
        if new is None or getattr(new, "user", None) is None or new.user.id != me.id:
            return
        chat = update.chat
        if not groups_mod.is_group_chat(chat):
            return
        status = getattr(new, "status", None)
        if status in (enums.ChatMemberStatus.MEMBER, enums.ChatMemberStatus.ADMINISTRATOR,
                      enums.ChatMemberStatus.OWNER):
            adder = getattr(getattr(update, "from_user", None), "id", None)
            await handle_unauthorized(chat, None, adder)
        else:
            cancel_leave(chat.id)

    @app.on_message(filters.new_chat_members & any_group & unauthorized)
    async def joined_message(client, message: Message):
        me = getattr(client, "me", None) or await client.get_me()
        if any(getattr(u, "id", None) == me.id for u in (message.new_chat_members or [])):
            await handle_unauthorized(message.chat, None, getattr(message.from_user, "id", None))

    # Anything else said in an unauthorized group: never served; the bot answers a command or mention
    # once, tells the admin, and leaves. Lowest priority (handler group 1): approving runs first.
    @app.on_message(unauthorized & ~filters.service, group=1)
    async def in_unauthorized_group(_, message: Message):
        await handle_unauthorized(message.chat, message)
