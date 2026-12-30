"""The views visited, with back and forward as in a web browser."""

from dataclasses import dataclass

LIMIT = 50


@dataclass(eq=False)
class Place:
    kind: str  # section, search, collection, artist, radio
    target: object  # sidebar row, search text, album or playlist, artist, track
    tab: int | None = None  # for views with tabs; None keeps whichever is open
    scroll: int = 0
    data: object = None  # results worth keeping, so that going back is instant

    @property
    def key(self) -> tuple:
        return self.kind, getattr(self.target, "id", self.target)


class History:
    def __init__(self):
        self.clear()

    def clear(self):
        self.places: list[Place] = []
        self.at = -1

    @property
    def current(self) -> Place | None:
        return self.places[self.at] if self.at >= 0 else None

    @property
    def can_back(self) -> bool:
        return self.at > 0

    @property
    def can_forward(self) -> bool:
        return self.at < len(self.places) - 1

    def visit(self, place: Place) -> Place:
        """Go somewhere new. Returns the current place, which is unchanged if already there."""
        if self.current is not None and self.current.key == place.key:
            return self.current
        del self.places[self.at + 1 :]
        self.places.append(place)
        del self.places[:-LIMIT]
        self.at = len(self.places) - 1
        return place

    def back(self) -> Place | None:
        if not self.can_back:
            return None
        self.at -= 1
        return self.current

    def forward(self) -> Place | None:
        if not self.can_forward:
            return None
        self.at += 1
        return self.current

    def forget(self, gone):
        """Drop every place that gone() picks, such as a deleted playlist."""
        kept, at = [], -1
        for index, place in enumerate(self.places):
            # Removing a place can leave the same view twice in a row.
            if not gone(place) and not (kept and kept[-1].key == place.key):
                kept.append(place)
            if index <= self.at:
                at = len(kept) - 1
        self.places = kept
        self.at = max(at, 0) if kept else -1
