"""The words of a song as lines, with their start times when TIDAL sends them.

Timed lyrics arrive in the LRC format, one "[minutes:seconds.fraction] words" per line.
"""

import re
from bisect import bisect_right
from dataclasses import dataclass

STAMP = re.compile(r"\[(\d+):([0-5]?\d)(?:[.:](\d{1,3}))?\]")
OFFSET = re.compile(r"\[offset:\s*([+-]?\d+)\s*\]", re.IGNORECASE)


@dataclass(frozen=True)
class Lyrics:
    lines: tuple[str, ...]
    times: tuple[float, ...] = ()  # seconds, one per line; empty if the words are not timed
    provider: str = ""
    right_to_left: bool = False

    @property
    def synced(self) -> bool:
        return bool(self.times)

    def line_at(self, position: float) -> int:
        """The line being sung at this time, or -1 before the first one."""
        return bisect_right(self.times, position) - 1


def parse_timed(text: str) -> list[tuple[float, str]]:
    offset, found = 0.0, []
    for line in text.splitlines():
        rest = line.strip()
        if match := OFFSET.match(rest):
            offset = int(match[1]) / 1000  # positive means "show sooner"
            continue
        starts = []
        while match := STAMP.match(rest):
            minutes, seconds, fraction = match.groups()
            part = int(fraction) / 10 ** len(fraction) if fraction else 0.0
            starts.append(int(minutes) * 60 + int(seconds) + part)
            rest = rest[match.end() :].lstrip()
        found.extend((start, rest) for start in starts)  # untimed lines are tags
    return sorted(((max(0.0, t - offset), words) for t, words in found), key=lambda f: f[0])


def build(text: str | None, timed: str | None, provider="", right_to_left=False) -> Lyrics | None:
    """Prefer the timed version. None means there are no words at all."""
    provider = provider or ""
    if lines := parse_timed(timed or ""):
        times, words = zip(*lines)
        return Lyrics(words, times, provider, right_to_left)
    plain = (text or "").strip()
    return Lyrics(tuple(plain.splitlines()), (), provider, right_to_left) if plain else None
