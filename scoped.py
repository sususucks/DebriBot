"""Per-user view of the shared debrid account.

`provider_for(user_id)` hands out a ScopedProvider instead of the raw provider. It looks and
behaves like the provider (everything not overridden is delegated), but:

  * listings only contain torrents the user owns (admins see everything, labelled by owner);
  * any torrent id the user does not own is reported as "not found" (same message as a missing
    one, so ids can't be probed), for info / files / links / restart / delete alike;
  * deleting removes only the user's ownership; the torrent itself is deleted from the debrid
    account when nobody else owns it (admins delete it outright);
  * adding records ownership and enforces the per-user limits.

TorBox has no notion of users, so this application-level check is the only isolation there is.
"""

from __future__ import annotations

import logging

import users
from debrid.base import DebridError, DebridProvider

log = logging.getLogger("bot.scoped")

NOT_FOUND = "Torrent not found."


class ScopedProvider:
    def __init__(self, raw: DebridProvider, uid: int):
        self._raw = raw
        self.uid = uid

    # everything we don't override (name, slug, supports_*, unrestrict, check_cached, ...)
    def __getattr__(self, name):
        return getattr(self._raw, name)

    @property
    def raw(self) -> DebridProvider:
        return self._raw

    @property
    def is_admin(self) -> bool:
        return users.is_admin(self.uid)

    def _check(self, torrent_id) -> None:
        if not (self.is_admin or users.owns(self._raw.slug, str(torrent_id), self.uid)):
            raise DebridError(NOT_FOUND)

    # ------------------------------------------------------------ listings
    def _visible(self, infos: list) -> list:
        slug = self._raw.slug
        users.sync(slug, infos)
        if self.is_admin:
            owners = users.owner_map(slug)
            for info in infos:
                names = [users.display_name(o) for o in owners.get(str(info.id), [])]
                info.owner = ", ".join(names) if names else "unassigned"
            return infos
        mine = users.owned_ids(slug, self.uid)
        return [i for i in infos if str(i.id) in mine]

    async def list_torrents(self):
        return self._visible(await self._raw.list_torrents())

    async def list_all_torrents(self):
        return self._visible(await self._raw.list_all_torrents())

    # ------------------------------------------------------------ single torrents
    async def torrent_info(self, torrent_id):
        self._check(torrent_id)
        info = await self._raw.torrent_info(torrent_id)
        slug = self._raw.slug
        if not self.is_admin and users.row_status(slug, str(torrent_id), self.uid) == "active":
            users.mark(slug, str(torrent_id), "completed" if info.status == "ready"
                       else "failed" if info.status == "error" else "active",
                       name=info.name, size=info.size, hash=info.hash)
            try:  # the size is only known after the metadata arrives: enforce the size limit then
                users.check_size(self.uid, info.size)
            except users.LimitError as exc:
                await self._release(str(torrent_id))
                raise DebridError(f"{exc} It was removed.") from None
        elif self.is_admin:
            users.mark(slug, str(torrent_id), "completed" if info.status == "ready"
                       else "failed" if info.status == "error" else "active",
                       name=info.name, size=info.size, hash=info.hash)
        return info

    async def torrent_links(self, torrent_id):
        self._check(torrent_id)
        return await self._raw.torrent_links(torrent_id)

    async def torrent_files(self, torrent_id):
        self._check(torrent_id)
        return await self._raw.torrent_files(torrent_id)

    async def select_torrent_files(self, torrent_id, file_ids):
        self._check(torrent_id)
        return await self._raw.select_torrent_files(torrent_id, file_ids)

    async def torrent_file_link(self, torrent_id, file):
        self._check(torrent_id)
        return await self._raw.torrent_file_link(torrent_id, file)

    async def restart_torrent(self, torrent_id):
        self._check(torrent_id)
        return await self._raw.restart_torrent(torrent_id)

    async def delete_torrent(self, torrent_id) -> None:
        self._check(torrent_id)
        await self._release(str(torrent_id))

    async def _release(self, torrent_id: str) -> None:
        """Admin: delete the torrent for everyone. User: drop their own claim, and delete the
        torrent from the account only if no one else still owns it."""
        slug = self._raw.slug
        if self.is_admin:
            users.release(slug, torrent_id, None)
            await self._raw.delete_torrent(torrent_id)
            return
        remaining = users.release(slug, torrent_id, self.uid)
        if remaining == 0:
            await self._raw.delete_torrent(torrent_id)

    # ------------------------------------------------------------ adding
    async def _active_count(self) -> int:
        slug = self._raw.slug
        mine = users.owned_ids(slug, self.uid)
        if not mine:
            return 0
        try:
            infos = await self._raw.list_torrents()
        except DebridError:
            return len(users.user_downloads(self.uid, only_active=True, limit=1000))
        users.sync(slug, infos)
        return sum(1 for i in infos if str(i.id) in mine and i.status in ("queued", "downloading", "select"))

    async def _guard_add(self, hash: str | None) -> bool:
        """Enforce limits before an add. Returns True when the user already owns this infohash."""
        if self.is_admin:
            return False
        owned = bool(hash) and hash.lower() in users.owned_hashes(self._raw.slug, self.uid)
        try:
            users.check_add(self.uid, await self._active_count(), already_owned=owned)
        except users.LimitError as exc:
            raise DebridError(str(exc)) from None
        return owned

    async def add_magnet(self, magnet: str) -> str:
        import torrentsearch as search_mod  # local import: avoids a cycle at module load

        info_hash = search_mod._hash_from_magnet(magnet)
        await self._guard_add(info_hash)
        torrent_id = await self._raw.add_magnet(magnet)
        users.claim(self._raw.slug, str(torrent_id), self.uid, hash=info_hash)
        return torrent_id

    async def add_torrent_file(self, raw: bytes, filename: str) -> str:
        await self._guard_add(None)
        torrent_id = await self._raw.add_torrent_file(raw, filename)
        users.claim(self._raw.slug, str(torrent_id), self.uid, name=filename)
        return torrent_id

    def claim_existing(self, torrent_id, info=None) -> None:
        """The user reuses a torrent that is already in the account (same infohash)."""
        users.claim(self._raw.slug, str(torrent_id), self.uid,
                    hash=getattr(info, "hash", None), name=getattr(info, "name", None),
                    size=getattr(info, "size", None))
