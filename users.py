"""Multi-user layer: roles, access requests, torrent ownership, limits and usage (SQLite, stdlib).

The bot keeps ONE shared debrid account (TorBox, ...). The service itself knows nothing about our
users, so ownership is tracked here: every torrent added through the bot is recorded with the
Telegram user that added it, and `scoped.ScopedProvider` checks that record before every listing,
view, link or delete. Nothing in this file talks to a debrid service or to Telegram.

Schema changes go through MIGRATIONS (PRAGMA user_version), applied once, in order, inside a
transaction; the existing state.json (settings + search history) is imported on first run.
"""

from __future__ import annotations

import logging
import os
import sqlite3
import threading
import time

log = logging.getLogger("bot.users")

REREQUEST_COOLDOWN = 24 * 3600  # a rejected user may ask again after this long

MIGRATIONS = [
    # v1
    """
    CREATE TABLE meta (key TEXT PRIMARY KEY, value TEXT);
    CREATE TABLE users (
        id INTEGER PRIMARY KEY,
        username TEXT,
        name TEXT,
        role TEXT NOT NULL DEFAULT 'user',          -- user | admin
        status TEXT NOT NULL DEFAULT 'pending',     -- pending | approved | rejected | removed
        source TEXT NOT NULL DEFAULT 'request',     -- config | admin | request | legacy
        created_at INTEGER NOT NULL,
        last_seen INTEGER,
        requested_at INTEGER,
        decided_at INTEGER,
        decided_by INTEGER,
        lim_active INTEGER,                         -- NULL = use the global default, 0 = unlimited
        lim_daily INTEGER,
        lim_size_gb REAL,
        lim_search INTEGER
    );
    CREATE TABLE torrents (
        provider TEXT NOT NULL,
        torrent_id TEXT NOT NULL,
        owner_id INTEGER NOT NULL,
        hash TEXT,
        name TEXT,
        size INTEGER,
        status TEXT NOT NULL DEFAULT 'active',      -- active | completed | failed | cancelled
        added_at INTEGER NOT NULL,
        finished_at INTEGER,
        removed_at INTEGER,                         -- set when the owner deleted/cancelled it
        PRIMARY KEY (provider, torrent_id, owner_id)
    );
    CREATE INDEX idx_torrents_owner ON torrents(owner_id, removed_at);
    CREATE TABLE searches (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        user_id INTEGER NOT NULL,
        query TEXT,
        ts INTEGER NOT NULL
    );
    CREATE INDEX idx_searches_user ON searches(user_id, ts);
    """,
]

LIMIT_COLUMNS = {
    "active": "lim_active",   # max simultaneous downloads
    "daily": "lim_daily",     # max new downloads in any rolling 24 h
    "size": "lim_size_gb",    # max torrent size in GB
    "search": "lim_search",   # max searches per minute
}
LIMIT_LABELS = {
    "active": "Active downloads",
    "daily": "Downloads / 24 h",
    "size": "Max size (GB)",
    "search": "Searches / minute",
}


class LimitError(Exception):
    """A per-user limit was hit; the message is safe to show to the user."""


_lock = threading.RLock()
_conn: sqlite3.Connection | None = None
_cfg = {
    "admins": frozenset(),
    "allowed": frozenset(),
    "defaults": {"active": 3, "daily": 20, "size": 0, "search": 10},
}
_seen_cache: dict[int, float] = {}


# ---------------------------------------------------------------- setup / migrations

def configure(path: str, admins=(), allowed=(), defaults: dict | None = None) -> None:
    """Open (and migrate) the database. Call once at startup, before any other function."""
    global _conn
    with _lock:
        if _conn is not None:
            _conn.close()
        if path != ":memory:":
            os.makedirs(os.path.dirname(path) or ".", exist_ok=True)
        _conn = sqlite3.connect(path, check_same_thread=False, isolation_level=None)
        _conn.row_factory = sqlite3.Row
        _conn.execute("PRAGMA journal_mode=WAL")
        _conn.execute("PRAGMA foreign_keys=ON")
        _cfg["admins"] = frozenset(admins)
        _cfg["allowed"] = frozenset(allowed)
        _cfg["defaults"] = {**_cfg["defaults"], **(defaults or {})}
        _seen_cache.clear()
        _migrate()
        for uid in _cfg["admins"] | _cfg["allowed"]:
            _ensure(uid, source="config", role="admin" if uid in _cfg["admins"] else "user")


def _db() -> sqlite3.Connection:
    if _conn is None:
        raise RuntimeError("users.configure() was not called")
    return _conn


def schema_version() -> int:
    return _db().execute("PRAGMA user_version").fetchone()[0]


def _migrate() -> None:
    db = _db()
    version = db.execute("PRAGMA user_version").fetchone()[0]
    for target in range(version, len(MIGRATIONS)):
        try:
            db.execute("BEGIN")
            for stmt in MIGRATIONS[target].split(";"):
                if stmt.strip():
                    db.execute(stmt)
            db.execute(f"PRAGMA user_version={target + 1}")
            db.execute("COMMIT")
        except Exception:
            db.execute("ROLLBACK")
            raise
        log.info("Database migrated to schema v%d", target + 1)


def _meta_get(key: str) -> str | None:
    row = _db().execute("SELECT value FROM meta WHERE key=?", (key,)).fetchone()
    return row["value"] if row else None


def _meta_set(key: str, value: str) -> None:
    _db().execute("INSERT OR REPLACE INTO meta(key, value) VALUES(?, ?)", (key, value))


def import_legacy(legacy: dict[int, list[dict]]) -> int:
    """One-time import of the pre-multi-user state.json: {user_id: [history entries]}.

    Those people were already using the bot, so they become approved users (source 'legacy'),
    and their search history counts toward their usage. If no admin is configured, the first
    one becomes the admin. Returns the number of users imported."""
    with _lock:
        if _meta_get("legacy_imported"):
            return 0
        n = 0
        for uid, history in legacy.items():
            _ensure(uid, source="legacy")
            for h in history or []:
                _db().execute(
                    "INSERT INTO searches(user_id, query, ts) VALUES(?,?,?)",
                    (uid, str(h.get("q", ""))[:120], int(h.get("t") or time.time())),
                )
            n += 1
        _meta_set("legacy_imported", "1")
        if n and not has_admin():
            first = next(iter(legacy))
            _db().execute("UPDATE users SET role='admin' WHERE id=?", (first,))
            log.warning("No admin configured: user %s (first existing user) is now admin. "
                        "Set ADMIN_USER_IDS in .env to make this explicit.", first)
        return n


# ---------------------------------------------------------------- users, roles, access

def _ensure(uid: int, *, source: str, role: str = "user", username: str | None = None,
            name: str | None = None) -> None:
    now = int(time.time())
    db = _db()
    row = db.execute("SELECT id, role, status FROM users WHERE id=?", (uid,)).fetchone()
    if row is None:
        db.execute(
            "INSERT INTO users(id, username, name, role, status, source, created_at, last_seen) "
            "VALUES(?,?,?,?, 'approved', ?, ?, ?)",
            (uid, username, name, role, source, now, now),
        )
    else:
        if role == "admin" and row["role"] != "admin":
            db.execute("UPDATE users SET role='admin' WHERE id=?", (uid,))
        if row["status"] != "approved":  # listed in the .env: always approved
            db.execute("UPDATE users SET status='approved', source=?, decided_at=? WHERE id=?",
                       (source, now, uid))


def has_admin() -> bool:
    if _cfg["admins"]:
        return True
    return _db().execute("SELECT 1 FROM users WHERE role='admin' AND status='approved'").fetchone() is not None


def get_user(uid: int) -> dict | None:
    row = _db().execute("SELECT * FROM users WHERE id=?", (uid,)).fetchone()
    return dict(row) if row else None


def is_admin(uid: int) -> bool:
    if uid in _cfg["admins"]:
        return True
    row = _db().execute("SELECT role, status FROM users WHERE id=?", (uid,)).fetchone()
    return bool(row and row["role"] == "admin" and row["status"] == "approved")


def is_authorized(uid: int) -> bool:
    if uid in _cfg["admins"] or uid in _cfg["allowed"]:  # ALLOWED_USER_IDS keeps working as before
        return True
    row = _db().execute("SELECT status FROM users WHERE id=?", (uid,)).fetchone()
    return bool(row and row["status"] == "approved")


def authorize(uid: int, username: str | None = None, name: str | None = None) -> bool:
    """The auth check used by every handler. Also records the user's profile / last activity and
    does the one-time bootstrap (a brand-new install with no admin: the first user becomes admin)."""
    with _lock:
        if not has_admin() and not _cfg["allowed"]:
            _ensure(uid, source="admin", role="admin", username=username, name=name)
            log.warning("No admin configured: user %s (first to write) is now admin. "
                        "Set ADMIN_USER_IDS in .env.", uid)
        ok = is_authorized(uid)
        now = time.time()
        if now - _seen_cache.get(uid, 0) > 60:
            _seen_cache[uid] = now
            row = _db().execute("SELECT id FROM users WHERE id=?", (uid,)).fetchone()
            if ok and row is None:
                _ensure(uid, source="config", username=username, name=name)
            if row is not None or ok:
                _db().execute(
                    "UPDATE users SET last_seen=?, username=COALESCE(?, username), name=COALESCE(?, name) WHERE id=?",
                    (int(now), username, name, uid),
                )
        return ok


def admin_ids() -> list[int]:
    ids = set(_cfg["admins"])
    for row in _db().execute("SELECT id FROM users WHERE role='admin' AND status='approved'"):
        ids.add(row["id"])
    return sorted(ids)


def primary_admin() -> int | None:
    ids = admin_ids()
    return ids[0] if ids else None


def request_access(uid: int, username: str | None, name: str | None) -> str:
    """-> 'created' | 'pending' | 'approved' | 'cooldown'. Never creates a duplicate request."""
    with _lock:
        now = int(time.time())
        row = _db().execute("SELECT status, decided_at FROM users WHERE id=?", (uid,)).fetchone()
        if row is None:
            _db().execute(
                "INSERT INTO users(id, username, name, status, source, created_at, requested_at) "
                "VALUES(?,?,?, 'pending', 'request', ?, ?)",
                (uid, username, name, now, now),
            )
            return "created"
        if is_authorized(uid):
            return "approved"
        if row["status"] == "pending":
            return "pending"
        if row["status"] == "removed":
            return "cooldown"  # access was revoked by an admin: only an admin can restore it
        if row["status"] == "rejected" and now - (row["decided_at"] or 0) < REREQUEST_COOLDOWN:
            return "cooldown"
        _db().execute(
            "UPDATE users SET status='pending', requested_at=?, username=COALESCE(?, username), "
            "name=COALESCE(?, name) WHERE id=?", (now, username, name, uid))
        return "created"


def decide(uid: int, approve: bool, by: int) -> bool:
    """Approve/reject a pending request. False if it is no longer pending (already decided)."""
    with _lock:
        row = _db().execute("SELECT status FROM users WHERE id=?", (uid,)).fetchone()
        if not row or row["status"] != "pending":
            return False
        _db().execute(
            "UPDATE users SET status=?, decided_at=?, decided_by=? WHERE id=?",
            ("approved" if approve else "rejected", int(time.time()), by, uid),
        )
        return True


def add_user(uid: int, by: int) -> str:
    """-> 'added' | 'already'."""
    with _lock:
        if is_authorized(uid):
            return "already"
        now = int(time.time())
        if get_user(uid) is None:
            _db().execute(
                "INSERT INTO users(id, status, source, created_at, decided_at, decided_by) "
                "VALUES(?, 'approved', 'admin', ?, ?, ?)", (uid, now, now, by))
        else:
            _db().execute("UPDATE users SET status='approved', source='admin', decided_at=?, decided_by=? "
                          "WHERE id=?", (now, by, uid))
        return "added"


def remove_user(uid: int, by: int) -> str:
    """-> 'removed' | 'unknown' | 'config' (listed in .env) | 'admin' (admins can't be removed here)."""
    with _lock:
        if uid in _cfg["admins"] or uid in _cfg["allowed"]:
            return "config"
        row = get_user(uid)
        if row is None or row["status"] not in ("approved", "pending"):
            return "unknown"
        if is_admin(uid):
            return "admin"
        _db().execute("UPDATE users SET status='removed', decided_at=?, decided_by=? WHERE id=?",
                      (int(time.time()), by, uid))
        return "removed"


def list_users() -> list[dict]:
    rows = _db().execute(
        "SELECT u.*, "
        "(SELECT COUNT(*) FROM torrents t WHERE t.owner_id=u.id) AS downloads, "
        "(SELECT COUNT(*) FROM searches s WHERE s.user_id=u.id) AS searches "
        "FROM users u ORDER BY (u.status='pending') DESC, u.role='admin' DESC, u.last_seen DESC"
    ).fetchall()
    out = []
    for r in rows:
        d = dict(r)
        d["effective_role"] = "admin" if (d["id"] in _cfg["admins"] or (d["role"] == "admin" and d["status"] == "approved")) else "user"
        if d["id"] in _cfg["allowed"] or d["id"] in _cfg["admins"]:
            d["status"] = "approved"
        out.append(d)
    return out


def pending_requests() -> list[dict]:
    return [dict(r) for r in _db().execute(
        "SELECT * FROM users WHERE status='pending' ORDER BY requested_at")]


def display_name(uid: int) -> str:
    row = get_user(uid)
    if not row:
        return str(uid)
    if row.get("username"):
        return "@" + row["username"]
    return (row.get("name") or str(uid))[:30]


# ---------------------------------------------------------------- limits

def global_defaults() -> dict:
    return dict(_cfg["defaults"])


def limits(uid: int) -> dict:
    """Effective limits {active, daily, size, search}; 0 = unlimited. Admins are never limited."""
    if is_admin(uid):
        return {k: 0 for k in LIMIT_COLUMNS}
    row = get_user(uid) or {}
    out = {}
    for key, col in LIMIT_COLUMNS.items():
        val = row.get(col)
        out[key] = _cfg["defaults"][key] if val is None else val
    return out


def set_limit(uid: int, key: str, value) -> None:
    """value=None resets the user to the global default; 0 means unlimited."""
    if key not in LIMIT_COLUMNS:
        raise ValueError(f"unknown limit '{key}' (valid: {', '.join(LIMIT_COLUMNS)})")
    if value is not None:
        value = float(value) if key == "size" else int(value)
        if value < 0:
            raise ValueError("limits cannot be negative")
    with _lock:
        if get_user(uid) is None:
            raise ValueError("unknown user")
        _db().execute(f"UPDATE users SET {LIMIT_COLUMNS[key]}=? WHERE id=?", (value, uid))


def searches_since(uid: int, since: int) -> int:
    return _db().execute("SELECT COUNT(*) FROM searches WHERE user_id=? AND ts>=?", (uid, since)).fetchone()[0]


def begin_search(uid: int, query: str) -> None:
    """Rate-limit check + usage record for one search. Raises LimitError if over the limit."""
    with _lock:
        per_min = limits(uid)["search"]
        now = int(time.time())
        if per_min and searches_since(uid, now - 60) >= per_min:
            raise LimitError(f"Search limit reached ({per_min} per minute). Wait a moment and try again.")
        _db().execute("INSERT INTO searches(user_id, query, ts) VALUES(?,?,?)", (uid, query[:120], now))


def downloads_today(uid: int) -> int:
    """New downloads in the last 24 h (a retry of the same infohash is not counted twice)."""
    return _db().execute(
        "SELECT COUNT(DISTINCT COALESCE(hash, provider || ':' || torrent_id)) FROM torrents "
        "WHERE owner_id=? AND added_at>=?", (uid, int(time.time()) - 86400)).fetchone()[0]


def check_add(uid: int, active_now: int, *, already_owned: bool = False) -> None:
    """Raise LimitError if this user may not start another download."""
    lim = limits(uid)
    if lim["active"] and active_now >= lim["active"]:
        raise LimitError(f"You already have {active_now} active download(s) (limit {lim['active']}). "
                         "Wait for one to finish or cancel it in /queue.")
    if lim["daily"] and not already_owned and downloads_today(uid) >= lim["daily"]:
        raise LimitError(f"Daily download limit reached ({lim['daily']} per 24 h).")


def check_size(uid: int, size: int | None) -> None:
    gb = limits(uid)["size"]
    if gb and size and size > gb * 1024 ** 3:
        raise LimitError(f"This torrent is {size / 1024 ** 3:.1f} GB; your limit is {gb:g} GB.")


# ---------------------------------------------------------------- ownership

def claim(provider: str, torrent_id: str, uid: int, *, hash: str | None = None,
          name: str | None = None, size: int | None = None) -> None:
    """Record that `uid` owns this torrent (several users may own the same one: a shared infohash)."""
    now = int(time.time())
    with _lock:
        db = _db()
        row = db.execute("SELECT removed_at FROM torrents WHERE provider=? AND torrent_id=? AND owner_id=?",
                         (provider, str(torrent_id), uid)).fetchone()
        if row is None:
            db.execute(
                "INSERT INTO torrents(provider, torrent_id, owner_id, hash, name, size, status, added_at) "
                "VALUES(?,?,?,?,?,?, 'active', ?)",
                (provider, str(torrent_id), uid, (hash or "").lower() or None, name, size, now))
        elif row["removed_at"] is not None:  # re-added after a delete
            db.execute(
                "UPDATE torrents SET removed_at=NULL, status='active', added_at=?, finished_at=NULL "
                "WHERE provider=? AND torrent_id=? AND owner_id=?", (now, provider, str(torrent_id), uid))


def owns(provider: str, torrent_id: str, uid: int) -> bool:
    return _db().execute(
        "SELECT 1 FROM torrents WHERE provider=? AND torrent_id=? AND owner_id=? AND removed_at IS NULL",
        (provider, str(torrent_id), uid)).fetchone() is not None


def owned_ids(provider: str, uid: int) -> set[str]:
    return {r["torrent_id"] for r in _db().execute(
        "SELECT torrent_id FROM torrents WHERE provider=? AND owner_id=? AND removed_at IS NULL", (provider, uid))}


def owned_hashes(provider: str, uid: int) -> set[str]:
    return {r["hash"] for r in _db().execute(
        "SELECT hash FROM torrents WHERE provider=? AND owner_id=? AND removed_at IS NULL AND hash IS NOT NULL",
        (provider, uid))}


def owners_of(provider: str, torrent_id: str) -> list[int]:
    return [r["owner_id"] for r in _db().execute(
        "SELECT owner_id FROM torrents WHERE provider=? AND torrent_id=? AND removed_at IS NULL",
        (provider, str(torrent_id)))]


def owner_map(provider: str) -> dict[str, list[int]]:
    out: dict[str, list[int]] = {}
    for r in _db().execute("SELECT torrent_id, owner_id FROM torrents WHERE provider=? AND removed_at IS NULL", (provider,)):
        out.setdefault(r["torrent_id"], []).append(r["owner_id"])
    return out


def row_status(provider: str, torrent_id: str, uid: int) -> str | None:
    row = _db().execute(
        "SELECT status FROM torrents WHERE provider=? AND torrent_id=? AND owner_id=? AND removed_at IS NULL",
        (provider, str(torrent_id), uid)).fetchone()
    return row["status"] if row else None


def release(provider: str, torrent_id: str, uid: int | None = None) -> int:
    """Drop `uid`'s ownership (or everyone's if uid is None). Returns how many owners remain."""
    now = int(time.time())
    with _lock:
        db = _db()
        where = "provider=? AND torrent_id=? AND removed_at IS NULL"
        args: list = [provider, str(torrent_id)]
        if uid is not None:
            where += " AND owner_id=?"
            args.append(uid)
        db.execute(f"UPDATE torrents SET status=CASE WHEN status='active' THEN 'cancelled' ELSE status END, "
                   f"finished_at=COALESCE(finished_at, ?), removed_at=? WHERE {where}", [now, now, *args])
        return len(owners_of(provider, torrent_id))


_STATUS_MAP = {"ready": "completed", "error": "failed"}


def mark(provider: str, torrent_id: str, status: str, **fields) -> None:
    """Set the lifecycle status (active|completed|failed|cancelled) for every owner row."""
    with _lock:
        _apply_status(provider, str(torrent_id), status, fields.get("name"), fields.get("size"), fields.get("hash"))


def _apply_status(provider, tid, status, name=None, size=None, hash=None) -> None:
    now = int(time.time())
    _db().execute(
        "UPDATE torrents SET status=?, name=COALESCE(?, name), size=COALESCE(?, size), hash=COALESCE(?, hash), "
        "finished_at=CASE WHEN ? IN ('completed','failed','cancelled') THEN COALESCE(finished_at, ?) ELSE NULL END "
        "WHERE provider=? AND torrent_id=? AND removed_at IS NULL AND status<>'cancelled'",
        (status, name, size, (hash or "").lower() or None, status, now, provider, tid))


def sync(provider: str, infos, *, full: bool = False) -> None:
    """Refresh stored status/name/size from a live listing. With full=True the listing is the whole
    account, so active rows that no longer exist there (deleted outside the bot) are closed."""
    with _lock:
        _db().execute("BEGIN")
        try:
            seen = set()
            for info in infos:
                tid = str(info.id)
                seen.add(tid)
                _apply_status(provider, tid, _STATUS_MAP.get(info.status, "active"),
                              info.name, info.size, info.hash)
            if full:
                for r in _db().execute(
                        "SELECT torrent_id FROM torrents WHERE provider=? AND removed_at IS NULL AND status='active'",
                        (provider,)).fetchall():
                    if r["torrent_id"] not in seen:
                        _apply_status(provider, r["torrent_id"], "failed")
            _db().execute("COMMIT")
        except Exception:
            _db().execute("ROLLBACK")
            raise


def claim_legacy(provider: str, infos, uid: int) -> int:
    """Torrents that were in the account before multi-user support belong to the first admin
    (the only person who could have added them). Runs once per provider."""
    key = f"legacy_claimed:{provider}"
    with _lock:
        if _meta_get(key):
            return 0
        known = set(owner_map(provider))
        n = 0
        for info in infos:
            if str(info.id) not in known:
                claim(provider, str(info.id), uid, hash=info.hash, name=info.name, size=info.size)
                _apply_status(provider, str(info.id), _STATUS_MAP.get(info.status, "active"))
                n += 1
        _meta_set(key, "1")
        return n


# ---------------------------------------------------------------- reporting

def user_downloads(uid: int, *, only_active: bool = False, limit: int = 10) -> list[dict]:
    sql = "SELECT * FROM torrents WHERE owner_id=? AND removed_at IS NULL"
    if only_active:
        sql += " AND status='active'"
    sql += " ORDER BY added_at DESC LIMIT ?"
    return [dict(r) for r in _db().execute(sql, (uid, limit))]


def all_active_downloads() -> list[dict]:
    return [dict(r) for r in _db().execute(
        "SELECT * FROM torrents WHERE removed_at IS NULL AND status='active' ORDER BY added_at DESC")]


def user_stats(uid: int) -> dict:
    db = _db()
    counts = {r["status"]: r["n"] for r in db.execute(
        "SELECT status, COUNT(*) AS n FROM torrents WHERE owner_id=? GROUP BY status", (uid,))}
    total_bytes = db.execute(
        "SELECT COALESCE(SUM(size),0) FROM torrents WHERE owner_id=? AND status='completed'", (uid,)).fetchone()[0]
    return {
        "searches": db.execute("SELECT COUNT(*) FROM searches WHERE user_id=?", (uid,)).fetchone()[0],
        "searches_24h": searches_since(uid, int(time.time()) - 86400),
        "downloads": sum(counts.values()),
        "active": counts.get("active", 0),
        "completed": counts.get("completed", 0),
        "failed": counts.get("failed", 0),
        "cancelled": counts.get("cancelled", 0),
        "downloads_24h": downloads_today(uid),
        "bytes": total_bytes,
    }


def overall_stats() -> dict:
    db = _db()
    now = int(time.time())
    counts = {r["status"]: r["n"] for r in db.execute(
        "SELECT status, COUNT(*) AS n FROM torrents GROUP BY status")}
    # a torrent shared by several users is one download on the account: count distinct ones
    return {
        "users_total": db.execute("SELECT COUNT(*) FROM users WHERE status='approved'").fetchone()[0],
        "users_active_7d": db.execute(
            "SELECT COUNT(*) FROM users WHERE status='approved' AND last_seen>=?", (now - 7 * 86400,)).fetchone()[0],
        "pending": db.execute("SELECT COUNT(*) FROM users WHERE status='pending'").fetchone()[0],
        "searches": db.execute("SELECT COUNT(*) FROM searches").fetchone()[0],
        "searches_24h": db.execute("SELECT COUNT(*) FROM searches WHERE ts>=?", (now - 86400,)).fetchone()[0],
        "active": counts.get("active", 0),
        "completed": counts.get("completed", 0),
        "failed": counts.get("failed", 0),
        "cancelled": counts.get("cancelled", 0),
    }


def top_users(limit: int = 10) -> list[dict]:
    return [dict(r) for r in _db().execute(
        "SELECT u.id, u.username, u.name, "
        "(SELECT COUNT(*) FROM searches s WHERE s.user_id=u.id) AS searches, "
        "(SELECT COUNT(*) FROM torrents t WHERE t.owner_id=u.id) AS downloads, "
        "(SELECT COUNT(*) FROM torrents t WHERE t.owner_id=u.id AND t.status='completed') AS completed, "
        "(SELECT COUNT(*) FROM torrents t WHERE t.owner_id=u.id AND t.status='failed') AS failed, "
        "(SELECT COUNT(*) FROM torrents t WHERE t.owner_id=u.id AND t.status='active' AND t.removed_at IS NULL) AS active "
        "FROM users u WHERE u.status='approved' ORDER BY downloads DESC, searches DESC LIMIT ?", (limit,))]
