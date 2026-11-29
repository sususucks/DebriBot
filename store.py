"""Tiny JSON file store for per-user data (search history, default category, preferences).

One small file (STATE_FILE, default data/state.json), written atomically. No database,
no dependencies. Safe to delete: the bot just starts with empty history/defaults.
"""

from __future__ import annotations

import json
import logging
import os
import threading
import time

log = logging.getLogger("bot.store")

MAX_HISTORY = 20
_lock = threading.Lock()
_path = os.path.join("data", "state.json")
_cache: dict | None = None


def configure(path: str | None) -> None:
    global _path, _cache
    if path:
        _path = path
    _cache = None


def _load() -> dict:
    global _cache
    if _cache is None:
        try:
            with open(_path, encoding="utf-8") as fh:
                _cache = json.load(fh)
        except FileNotFoundError:
            _cache = {}
        except (OSError, ValueError) as exc:
            log.warning("Could not read %s (%s); starting empty", _path, exc)
            _cache = {}
    return _cache


def _save() -> None:
    try:
        os.makedirs(os.path.dirname(_path) or ".", exist_ok=True)
        tmp = _path + ".tmp"
        with open(tmp, "w", encoding="utf-8") as fh:
            json.dump(_cache, fh, ensure_ascii=False, indent=1)
        os.replace(tmp, _path)
    except OSError as exc:
        log.warning("Could not write %s: %s", _path, exc)


def _user(uid: int) -> dict:
    return _load().setdefault("users", {}).setdefault(str(uid), {})


def legacy_users() -> dict[int, list[dict]]:
    """{user_id: search history} for everyone already in the file (one-time multi-user import)."""
    with _lock:
        out = {}
        for key, data in _load().get("users", {}).items():
            try:
                out[int(key)] = list(data.get("history", []))
            except (ValueError, AttributeError):
                continue
        return out


def get(uid: int, key: str, default=None):
    with _lock:
        return _user(uid).get(key, default)


def put(uid: int, key: str, value) -> None:
    with _lock:
        _user(uid)[key] = value
        _save()


def add_history(uid: int, query: str, category: str = "All") -> None:
    query = query.strip()
    if not query:
        return
    with _lock:
        hist = [h for h in _user(uid).get("history", []) if not (h["q"].lower() == query.lower() and h["c"] == category)]
        hist.insert(0, {"q": query[:120], "c": category, "t": int(time.time())})
        _user(uid)["history"] = hist[:MAX_HISTORY]
        _save()


def history(uid: int, limit: int = MAX_HISTORY) -> list[dict]:
    with _lock:
        return list(_user(uid).get("history", []))[:limit]


def clear_history(uid: int) -> None:
    with _lock:
        _user(uid)["history"] = []
        _save()
