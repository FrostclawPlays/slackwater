"""The user's likes and playlists, and the changes this app makes to them.

The methods block on the network, so call them from a worker thread. Changes should
all go through one worker, so that they reach TIDAL in the order they were made.
"""

from tidalapi.media import Track
from tidalapi.playlist import UserPlaylist

from . import catalog
from .rules import Rules

KINDS = ("track", "album", "playlist")
CHUNK = 100  # the most TIDAL takes or returns in one playlist request


class LibraryError(Exception):
    """A change that could not be made. The message is shown to the user."""


class Library:
    def __init__(self, account, rules: Rules | None = None):
        self.account = account
        self.rules = rules or Rules()
        self._stamp = 0  # bumps on every change, so an older listing is not believed
        self.reset()

    def reset(self):
        self._stamp += 1
        self._likes = []  # (kind, id, on) made since sign-in, to replay over slower listings
        self.liked = dict.fromkeys(KINDS)  # sets of ids, or None until loaded
        self.own = []  # playlists the user made, which are the ones that can be edited
        self.rules.reset_blocks()

    def liked_tracks(self) -> list:
        return self._listed("track", catalog.liked_tracks)

    def liked_albums(self) -> list:
        return self._listed("album", catalog.liked_albums)

    def _listed(self, kind, fetch) -> list:
        likes, start = self._likes, len(self._likes)
        found = fetch(self.account.session)
        if likes is self._likes:  # still the same sign-in
            ids = {item.id for item in found}
            for changed, ident, on in likes[start:]:
                if changed == kind:
                    ids = ids | {ident} if on else ids - {ident}
            self.liked[kind] = ids
        return found

    def playlists(self) -> list:
        stamp = self._stamp
        found = catalog.playlists(self.account.session)
        if stamp == self._stamp:
            self.own = [p for p in found if self.is_own(p)]
            self.liked["playlist"] = {p.id for p in found if not self.is_own(p)}
        return found

    def is_own(self, playlist) -> bool:
        me = getattr(self.account.session.user, "id", None)
        return me is not None and getattr(getattr(playlist, "creator", None), "id", None) == me

    def load_blocks(self):
        stamp = self._stamp
        session = self.account.session
        found = {kind: catalog.blocked(session, kind) for kind in ("artist", "track")}
        if stamp == self._stamp:
            self.rules.blocked = found

    def set_blocked(self, kind: str, ident, name: str, on: bool):
        """Block or unblock an artist or track, for this account on every device."""
        stamp = self._stamp
        catalog.set_blocked(self.account.session, kind, ident, on)
        if stamp != self._stamp:
            return  # signed out meanwhile
        entries = dict(self.rules.blocked[kind])
        if on:
            entries[str(ident)] = name
        else:
            entries.pop(str(ident), None)
        self.rules.blocked = {**self.rules.blocked, kind: entries}

    def is_liked(self, kind: str, item) -> bool | None:
        """None means the list has not loaded, so nobody knows yet."""
        ids = self.liked[kind]
        return None if ids is None else item.id in ids

    def set_liked(self, kind: str, item, on: bool):
        favorites = self.account.session.user.favorites
        change = getattr(favorites, f"{'add' if on else 'remove'}_{kind}")
        if not change(str(item.id)):
            raise LibraryError("TIDAL did not accept the change.")
        self._stamp += 1
        self._likes.append((kind, item.id, on))
        ids = self.liked[kind]
        if ids is not None:
            self.liked[kind] = ids | {item.id} if on else ids - {item.id}

    def create(self, title: str):
        made = self.account.session.user.create_playlist(title, "")
        self._stamp += 1
        self.own = [made, *self.own]
        return made

    def rename(self, playlist_id: str, title: str):
        if not self._open(playlist_id).edit(title=title):
            raise LibraryError("TIDAL did not rename the playlist.")
        self._stamp += 1
        for playlist in self.own:
            if playlist.id == playlist_id:
                playlist.name = title

    def delete(self, playlist_id: str):
        if not self._open(playlist_id).delete():
            raise LibraryError("TIDAL did not delete the playlist.")
        self._stamp += 1
        self.own = [p for p in self.own if p.id != playlist_id]

    def add(self, playlist_id: str, track_ids: list) -> int:
        """Append tracks, skipping any already there. Returns how many were added."""
        playlist = self._open(playlist_id)
        ids = [str(ident) for ident in track_ids]
        added = 0
        for start in range(0, len(ids), CHUNK):
            added += len(playlist.add(ids[start : start + CHUNK], limit=CHUNK))
        return added

    # A track is named by its id and which copy of it this is (0 for the first), and
    # its position is read from TIDAL just before the change. A row number from the
    # screen could point at something else if the playlist was edited elsewhere.

    def remove(self, playlist_id: str, track_id, nth: int):
        playlist = self._open(playlist_id)
        here = self._position(self._items(playlist), track_id, nth)
        if not playlist.remove_by_index(here):
            raise LibraryError("TIDAL did not remove the track.")

    def move(self, playlist_id: str, track_id, nth: int, up: bool):
        """Swap a track with the one before it (up) or after it."""
        playlist = self._open(playlist_id)
        items = self._items(playlist)
        here = self._position(items, track_id, nth)
        tracks = [i for i, item in enumerate(items) if isinstance(item, Track)]
        other = tracks.index(here) + (-1 if up else 1)
        if not 0 <= other < len(tracks):
            raise LibraryError("The playlist changed somewhere else. Open it again.")
        # Always move the later of the two to the earlier place. Moving downwards,
        # it is unclear whether TIDAL counts the target before or after removal.
        source, target = max(here, tracks[other]), min(here, tracks[other])
        if target > playlist.num_tracks:  # the library would clamp it
            raise LibraryError("Reorder this mix of videos and tracks in TIDAL's web player.")
        if not playlist.move_by_index(source, target):
            raise LibraryError("TIDAL did not move the track.")

    def _open(self, playlist_id: str) -> UserPlaylist:
        """Read a playlist afresh, for its current length and version tag."""
        return UserPlaylist(self.account.session, playlist_id)

    @staticmethod
    def _items(playlist) -> list:
        """Everything in the playlist. Videos count towards positions too."""
        items = []
        while True:
            page = playlist.items(limit=CHUNK, offset=len(items))
            items.extend(page)
            if len(page) < CHUNK:
                return items

    @staticmethod
    def _position(items: list, track_id, nth: int) -> int:
        copies = [
            i for i, item in enumerate(items)
            if isinstance(item, Track) and str(item.id) == str(track_id)
        ]
        if nth >= len(copies):
            raise LibraryError("That track is no longer in the playlist. Open it again.")
        return copies[nth]
