"""Play order: shuffle, repeat, "play next", and removal."""

import random

REPEAT_MODES = ("none", "all", "one")


class PlayQueue:
    def __init__(self, rng: random.Random | None = None):
        self._rng = rng or random.Random()
        self.items: list = []  # tracks in play order
        self._original: list = []  # order before shuffling
        self.pos = -1
        self.shuffle = False
        self.repeat = "none"

    def __len__(self):
        return len(self.items)

    @property
    def current(self):
        return self.items[self.pos] if 0 <= self.pos < len(self.items) else None

    def set(self, tracks, start: int | None = 0):
        """Replace the queue. start=None means "pick for me" (random when shuffling)."""
        self._original = list(tracks)
        self.items = list(tracks)
        if not self.items:
            self.pos = -1
            return
        if start is None:
            start = self._rng.randrange(len(self.items)) if self.shuffle else 0
        self.pos = max(0, min(start, len(self.items) - 1))
        if self.shuffle:
            self._shuffle_keeping_current()

    def _shuffle_keeping_current(self):
        current = self.items.pop(self.pos)
        self._rng.shuffle(self.items)
        self.items.insert(0, current)
        self.pos = 0

    def set_shuffle(self, on: bool):
        if on == self.shuffle:
            return
        self.shuffle = on
        if not self.items:
            return
        if on:
            self._original = list(self.items)
            self._shuffle_keeping_current()
        else:
            current = self.current
            self.items = list(self._original)
            self.pos = next(i for i, t in enumerate(self.items) if t is current)

    def next_pos(self, auto: bool = True) -> int | None:
        """Where playback goes next. auto=False is a manual skip, which ignores repeat-one."""
        if not self.items or self.pos < 0:
            return None
        if auto and self.repeat == "one":
            return self.pos
        if self.pos + 1 < len(self.items):
            return self.pos + 1
        return 0 if self.repeat == "all" else None

    def prev_pos(self) -> int | None:
        if not self.items or self.pos < 0:
            return None
        if self.pos > 0:
            return self.pos - 1
        return len(self.items) - 1 if self.repeat == "all" else 0

    def jump(self, pos: int):
        if 0 <= pos < len(self.items):
            self.pos = pos

    def add(self, track, play_next: bool = False):
        if play_next and self.pos >= 0:
            self.items.insert(self.pos + 1, track)
            anchor = self._index_in_original(self.current)
            self._original.insert(anchor + 1, track)
        else:
            self.items.append(track)
            self._original.append(track)

    def remove(self, pos: int) -> bool:
        """Remove an upcoming or past entry. The playing entry stays."""
        if not 0 <= pos < len(self.items) or pos == self.pos:
            return False
        track = self.items.pop(pos)
        del self._original[self._index_in_original(track)]
        if pos < self.pos:
            self.pos -= 1
        return True

    def keep(self, allowed) -> tuple[bool, bool]:
        """Drop every entry that allowed() refuses.

        Returns (the current entry was dropped, something follows it). After a drop
        the position rests on the next survivor.
        """
        current = self.current
        before = sum(1 for track in self.items[: max(self.pos, 0)] if allowed(track))
        self.items = [t for t in self.items if allowed(t)]
        self._original = [t for t in self._original if allowed(t)]
        lost = current is not None and not allowed(current)
        following = True
        if not self.items or current is None:
            self.pos = -1
            following = False
        elif before < len(self.items):
            self.pos = before
        else:  # nothing survived after it
            following = self.repeat == "all"
            self.pos = 0 if following else len(self.items) - 1
        return lost, following

    def _index_in_original(self, track) -> int:
        return next(i for i, t in enumerate(self._original) if t is track)
