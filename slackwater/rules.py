"""Which tracks and albums may be played, going by the user's settings."""


def artists_of(item) -> list:
    found = getattr(item, "artists", None) or []
    if found:
        return list(found)
    artist = getattr(item, "artist", None)
    return [artist] if artist is not None else []


class Rules:
    def __init__(self):
        self.explicit = True  # allow explicit content
        self.ai = True  # allow content TIDAL labels as AI
        self.reset_blocks()

    def reset_blocks(self):
        # id (as text) -> name. Replaced, never edited, because worker threads update it.
        self.blocked = {"artist": {}, "track": {}}

    def why(self, item, kind: str = "track") -> str | None:
        """Why a track, album, or artist is held back, or None if it may play."""
        blocked = self.blocked
        if kind == "artist":
            named = str(getattr(item, "id", "")) in blocked["artist"]
            return f"you blocked {item.name}" if named else None
        # Tracks and albums are numbered separately, so an album never matches a track.
        if kind == "track" and str(getattr(item, "id", "")) in blocked["track"]:
            return "you blocked this track"
        for artist in artists_of(item):
            if str(getattr(artist, "id", "")) in blocked["artist"]:
                return f"you blocked {artist.name}"
        if not self.explicit and getattr(item, "explicit", False):
            return "explicit content is turned off"
        if not self.ai and getattr(item, "ai", False):
            return "AI content is turned off"
        return None

    def allows(self, track) -> bool:
        return self.why(track) is None
