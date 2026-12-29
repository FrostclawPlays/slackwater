"""Playback through libmpv.

mpv's own playlist holds at most two entries: the playing track and, shortly
before it ends, the next one. That gives gapless transitions while the real
queue lives in PlayQueue and stream addresses stay fresh.

With crossfade on, the next track is instead opened in a second mpv instance, which
takes over while the first one fades out.
"""

import logging
import math
import os
import re
import socket
import time

import mpv
import requests
import tidalapi
from PySide6.QtCore import QObject, QTimer, Signal

from . import catalog
from .catalog import ProtectedStream
from .playqueue import PlayQueue
from .rules import Rules

log = logging.getLogger(__name__)

PREFETCH_SECONDS = 30
STALE_PAUSE_SECONDS = 600  # signed stream addresses expire, so reload after this
MAX_FAILURES = 3
EOF, ERROR = 0, 4  # mpv end-file reasons
# A file that "ends" after an error, with more than this left, has lost part of its download.
CUT_SHORT_SECONDS = 3
MAX_CROSSFADE = 12
FADE_STEP_MS = 40

# Failures where trying the next track would only make things worse.
STOP_ERRORS = (
    requests.ConnectionError,
    requests.Timeout,
    tidalapi.exceptions.TooManyRequests,
    tidalapi.exceptions.AbuseDetected,
    tidalapi.exceptions.TidalBackoffError,
    tidalapi.exceptions.AuthenticationError,
)


def explain(exc: Exception) -> str:
    if isinstance(exc, ProtectedStream):
        return "TIDAL sent a DRM-protected stream, which this app cannot play."
    if isinstance(exc, (requests.ConnectionError, requests.Timeout)):
        return "Cannot reach TIDAL. Check your connection."
    if isinstance(exc, tidalapi.exceptions.AuthenticationError):
        return "Your sign-in expired. Sign out, then sign in again."
    if isinstance(exc, tidalapi.exceptions.AbuseDetected):
        return "TIDAL flagged the account's requests. Stop using the app for a while."
    if isinstance(exc, (tidalapi.exceptions.TooManyRequests, tidalapi.exceptions.TidalBackoffError)):
        return "TIDAL is rate limiting requests. Wait a few minutes."
    if isinstance(exc, requests.HTTPError) and exc.response is not None:
        # The default text holds the request address, session id included.
        if exc.response.status_code == 412:
            return "That changed somewhere else in the meantime. Try again."
        return f"TIDAL refused the request (HTTP {exc.response.status_code})."
    return str(exc) or exc.__class__.__name__


def pipewire_running() -> bool:
    """Whether a PipeWire server accepts connections."""
    name = os.environ.get("PIPEWIRE_REMOTE") or "pipewire-0"
    for variable in ("PIPEWIRE_RUNTIME_DIR", "XDG_RUNTIME_DIR", None):
        folder = os.environ.get(variable) if variable else "/run/pipewire"
        if folder:
            with socket.socket(socket.AF_UNIX) as probe:
                try:
                    probe.connect(os.path.join(folder, name))
                    return True
                except OSError:
                    pass
    return False


class _Deck:
    """One mpv instance, and what is known about the file it holds."""

    def __init__(self, options: dict, notify):
        self.notify = notify
        self.position = 0.0
        self.duration = 0.0
        self.length = 0.0
        self.had_error = False
        self.started = None  # playlist entry ids, as last seen by the GUI thread
        self.loaded = None
        self.fade = 1.0  # share of the user's volume, below 1 while crossfading
        self.audio_out: dict = {}
        self.mpv = mpv.MPV(log_handler=self._on_log, loglevel="warn", **options)
        self.mpv.register_event_callback(self._forward_event)
        for name, handler in (
            ("time-pos", self._observe_position),
            ("duration", self._observe_duration),
            ("audio-out-params", self._observe_audio_out),
        ):
            self.mpv.observe_property(name, handler)

    # Everything below runs on this instance's mpv thread.

    def _on_log(self, level, prefix, text):
        if level in ("error", "fatal"):
            self.had_error = True
        # Stream addresses carry access signatures; keep them out of logs people share.
        log.debug("mpv %s: %s: %s", level, prefix, re.sub(r"\?\S+", "?...", text.strip()))

    def _forward_event(self, event):
        kind = event.event_id.value
        if kind == mpv.MpvEventID.START_FILE:
            self.position = self.length = 0.0  # drop anything left over from the last file
            self.had_error = False
            self.notify(self, "start", event.data.playlist_entry_id, None)
        elif kind == mpv.MpvEventID.FILE_LOADED:
            self.notify(self, "loaded", None, None)
        elif kind == mpv.MpvEventID.END_FILE:
            # Read these now: the next file overwrites them on this same thread.
            seen = (event.data.reason, self.position, self.length, self.had_error)
            self.notify(self, "end", event.data.playlist_entry_id, seen)

    def _observe_position(self, _name, value):
        if value is not None:
            self.position = value

    def _observe_duration(self, _name, value):
        # Only this thread writes duration. mpv reports changes once, so a reset
        # from the GUI thread could erase the next track's length for good.
        self.duration = value or 0.0
        if value:
            self.length = value  # survives the end of the file, unlike duration

    def _observe_audio_out(self, _name, value):
        self.audio_out = value or {}


class Player(QObject):
    track_changed = Signal(object)
    state_changed = Signal(str)  # stopped, loading, playing, paused
    queue_changed = Signal()
    playable_changed = Signal(object)
    mode_changed = Signal()
    progress = Signal(float, float)
    seeked = Signal(float)
    error = Signal(str)
    notice = Signal(str)  # something worth telling the user that is not a failure
    _mpv_event = Signal(object, str, object, object)

    def __init__(self, streams, tasks, parent=None, **mpv_options):
        super().__init__(parent)
        self.streams = streams
        self.tasks = tasks
        self.queue = PlayQueue()
        self.rules = Rules()
        self.state = "stopped"
        self.playable = None

        self.normalize = "off"  # off, track, album
        self.crossfade = 0  # seconds
        self.autoplay = False

        self._generation = 0  # bumps on each load; stale results are dropped
        self._next_token = 0  # same, for the prefetched entry
        self._entry = None  # playlist entry id of the playing file, on the active deck
        self._next = None  # (deck, entry id, queue position, Playable)
        self._prefetching = False
        self._prefetch_failed = False
        self._pending_seek = 0.0
        self._paused_at = None
        self._failures = 0
        self._retried = False
        self._resume_at = 0.0
        self._fading = None  # (outgoing deck, seconds) while two tracks overlap
        self._radio_token = 0
        self._radio_busy = False
        self._radio_start = False  # play what arrives, because nothing else is left
        self._radio_spent = None  # the track whose radio had nothing new

        options = dict(
            vo="null",
            video=False,
            audio_display=False,
            ytdl=False,
            load_scripts=False,
            terminal=False,
            input_default_bindings=False,
            gapless_audio="weak",
            prefetch_playlist=True,
            cache=True,
            demuxer_max_bytes="150MiB",
            audio_client_name="Slackwater",
        )
        # With no server to reach, mpv's PipeWire driver can deadlock, so it is left out.
        self._pipewire = pipewire_running()
        if not self._pipewire:
            options["ao"] = "pulse,alsa"
        options.update(mpv_options)
        self._options = options
        self._volume = 100.0  # percent
        self._device = None
        self._mpv_event.connect(self._on_mpv_event)
        self._deck = _Deck(options, self._mpv_event.emit)
        self._spare = None  # the second deck, made when crossfade is first used

        self._timer = QTimer(self)
        self._timer.setInterval(200)
        self._timer.timeout.connect(self._tick)
        self._timer.start()
        self._fader = QTimer(self)
        self._fader.setInterval(FADE_STEP_MS)
        self._fader.timeout.connect(self._fade_step)

    # ------------------------------------------------------ state

    @property
    def mpv(self):
        return self._deck.mpv

    @property
    def audio_out(self) -> dict:
        return self._deck.audio_out

    @property
    def position(self) -> float:
        # Until mpv reports the new file, its readings belong to the old one.
        if self._entry is None or self._deck.started != self._entry:
            return self._resume_at
        return self._deck.position

    @property
    def duration(self) -> float:
        if self._deck.duration:
            return self._deck.duration
        track = self.queue.current
        return float(getattr(track, "duration", 0) or 0)

    def _decks(self) -> list:
        return [deck for deck in (self._deck, self._spare) if deck is not None]

    def _set_state(self, state: str):
        if state != self.state:
            self.state = state
            self.state_changed.emit(state)

    def _refuse(self, track) -> bool:
        """Say why a track the user asked for will not play."""
        reason = self.rules.why(track)
        if reason:
            self.notice.emit(f"{getattr(track, 'name', 'Track')} was not played: {reason}.")
        return reason is not None

    # ------------------------------------------------------ commands

    def play_tracks(self, tracks, start: int | None = 0):
        tracks = list(tracks)
        if start is not None and 0 <= start < len(tracks):
            if self._refuse(tracks[start]):
                return
            start = sum(1 for t in tracks[:start] if self.rules.allows(t))
        allowed = [t for t in tracks if self.rules.allows(t)]
        if tracks and not allowed:
            self.notice.emit("Your content settings block everything in this list.")
            return
        self._cancel_radio()
        self.queue.set(allowed, start)
        self.queue_changed.emit()
        self._failures = 0
        self._load_current()

    def jump(self, pos: int):
        self._cancel_radio()
        self.queue.jump(pos)
        self._failures = 0
        self._load_current()

    def enqueue(self, track, play_next: bool = False):
        if self._refuse(track):
            return
        if not len(self.queue):
            self.play_tracks([track])
            return
        self.queue.add(track, play_next)
        self._drop_next()
        self.queue_changed.emit()

    def remove(self, pos: int):
        self._drop_next()
        if self.queue.remove(pos):
            self.queue_changed.emit()

    def apply_rules(self):
        """The content settings or blocks changed: take out what they now refuse."""
        if all(self.rules.allows(t) for t in self.queue.items):
            return
        self._drop_next()
        self._finish_fade()
        track = self.queue.current
        lost, following = self.queue.keep(self.rules.allows)
        self.queue_changed.emit()
        if not lost:
            return
        self.notice.emit(f"{getattr(track, 'name', 'Track')}: {self.rules.why(track)}.")
        was_playing = self.state in ("playing", "loading")
        self.stop()
        if following and was_playing:
            self._load_current()
            return
        self.track_changed.emit(self.queue.current)  # None when nothing is left
        if was_playing and self.autoplay:
            self._continue_with_radio(track)

    def toggle(self):
        if self.state == "playing":
            self.pause()
        elif self.state != "loading":
            self.play()

    def play(self):
        if self.state == "paused":
            stale = self._paused_at and time.monotonic() - self._paused_at > STALE_PAUSE_SECONDS
            if stale:
                self._load_current(start_at=self.position)
            else:
                self._set_paused(False)
                self._set_state("playing")
        elif self.state == "stopped" and self.queue.current is not None:
            self._load_current()

    def pause(self):
        if self.state == "playing":
            self._set_paused(True)
            self._paused_at = time.monotonic()
            self._set_state("paused")
        elif self.state == "loading":
            self._generation += 1  # cancel the pending load
            self._cancel_radio()
            self._set_state("stopped")

    def _set_paused(self, on: bool):
        self.mpv.pause = on
        if self._fading:
            self._fading[0].mpv.pause = on

    def stop(self):
        self._generation += 1
        self._cancel_radio()
        self._finish_fade()
        self._drop_next()
        self._entry = None
        self.mpv.command("stop")
        self._deck.position = self._resume_at = 0.0
        self._set_state("stopped")
        self.progress.emit(0.0, 0.0)

    def next(self):
        target = self.queue.next_pos(auto=False)
        if target is not None:
            self.jump(target)
        elif self.autoplay and self.queue.current is not None:
            seed = self.queue.current
            self.stop()
            self._continue_with_radio(seed)
        else:
            self.stop()

    def previous(self):
        if self.state in ("playing", "paused") and self.position > 3:
            self.seek(0)
            return
        target = self.queue.prev_pos()
        if target is not None:
            self.jump(target)

    def seek(self, seconds: float):
        if self.state not in ("playing", "paused"):
            return
        self._finish_fade()
        seconds = max(0.0, seconds)
        if self.duration:
            seconds = min(seconds, self.duration)
        if self._entry is None or self._deck.loaded != self._entry:
            # mpv cannot seek a file it is still opening. Apply this once it is open.
            self._pending_seek = self._deck.position = self._resume_at = seconds
            self.seeked.emit(seconds)
            return
        try:
            self.mpv.command("seek", seconds, "absolute")
        except (SystemError, ValueError) as exc:
            log.warning("Seek failed: %s", exc)
            return
        self._deck.position = seconds
        self.seeked.emit(seconds)

    def set_shuffle(self, on: bool):
        self._drop_next()
        self.queue.set_shuffle(on)
        self.mode_changed.emit()
        self.queue_changed.emit()

    def set_repeat(self, mode: str):
        self._drop_next()
        self.queue.repeat = mode
        if mode != "none":
            self._cancel_radio()
        self.mode_changed.emit()

    def set_volume(self, percent: float):
        self._volume = max(0.0, min(100.0, percent))
        for deck in self._decks():
            self._apply_volume(deck)

    def _apply_volume(self, deck: _Deck):
        # mpv's volume is cubic, so a share of the loudness takes the cube root.
        deck.mpv.volume = self._volume * deck.fade ** (1 / 3)

    def set_device(self, name: str):
        self._device = name or "auto"
        for deck in self._decks():
            deck.mpv.audio_device = self._device

    def devices(self) -> list[tuple[str, str]]:
        if not self._pipewire:  # listing devices starts every driver, PipeWire's included
            return [("auto", "System default")]
        return [(d["name"], d.get("description") or d["name"]) for d in self.mpv.audio_device_list]

    def set_normalize(self, mode: str):
        mode = mode if mode in ("off", "track", "album") else "off"
        if mode == self.normalize:
            return
        self.normalize = mode
        self._drop_next()  # it was queued with the old level
        if self.playable is not None:
            self.mpv.replaygain_fallback = catalog.normalizing_gain(self.playable, mode)

    def set_crossfade(self, seconds: int):
        seconds = max(0, min(MAX_CROSSFADE, int(seconds)))
        if seconds == self.crossfade:
            return
        self._drop_next()  # it sits where the old setting put it
        self.crossfade = seconds
        if not seconds:
            self._finish_fade()

    def set_autoplay(self, on: bool):
        self.autoplay = bool(on)
        self._radio_spent = None
        if not self.autoplay:
            waiting = self._radio_busy and self.state == "loading"
            self._cancel_radio()
            if waiting:
                self._set_state("stopped")
        self.mode_changed.emit()  # it decides whether there is a next track

    def shutdown(self):
        self._timer.stop()
        self._fader.stop()
        self._generation += 1
        for deck in self._decks():
            deck.mpv.terminate()

    # ------------------------------------------------------ loading

    def _load_current(self, start_at: float = 0.0, retry: bool = False):
        track = self.queue.current
        if track is None:
            return
        self._generation += 1
        generation = self._generation
        self._finish_fade()
        self._drop_next()
        self._entry = None
        self._retried = retry
        self._prefetch_failed = False
        self.mpv.command("stop")
        self._deck.position = self._resume_at = start_at
        self.playable = None
        self.playable_changed.emit(None)
        self.track_changed.emit(track)
        self._set_state("loading")

        def ready(playable):
            if generation != self._generation:
                return
            self._pending_seek = start_at
            self._paused_at = None
            try:
                self.mpv.pause = False
                self._entry = self._loadfile(
                    playable.url, "replace", catalog.normalizing_gain(playable, self.normalize)
                )
            except (SystemError, ValueError, OSError) as exc:
                failed(exc)
                return
            self.playable = playable
            self.playable_changed.emit(playable)
            self._set_state("playing")

        def failed(exc):
            if generation != self._generation:
                return
            log.warning("Could not load track: %r", exc)
            self.error.emit(f"{getattr(track, 'name', 'Track')}: {explain(exc)}")
            if isinstance(exc, STOP_ERRORS):
                self.stop()
            else:
                self._skip_after_failure()

        self.tasks.run(lambda: self.streams.resolve(track), ready, failed)

    def _loadfile(self, url: str, mode: str, gain: float = 0.0, deck: _Deck | None = None):
        player = (deck or self._deck).mpv
        args = ["loadfile", url, mode]
        if player.mpv_version_tuple >= (0, 38, 0):
            args.append(-1)  # mpv 0.38 put an index ahead of the options
        # A plain gain that belongs to this file, so it changes exactly at a gapless join.
        args.append(f"replaygain-fallback={gain:.2f}")
        return player.command(*args)["playlist_entry_id"]

    def _skip_after_failure(self):
        self._failures += 1
        target = self.queue.next_pos(auto=False)
        if target is None or self._failures >= MAX_FAILURES:
            self.stop()
            return
        self.queue.jump(target)
        self._load_current()

    # ------------------------------------------------------ the next track

    def _spare_deck(self) -> _Deck:
        if self._spare is None:
            self._spare = _Deck(self._options, self._mpv_event.emit)
            if self._device is not None:
                self._spare.mpv.audio_device = self._device
        return self._spare

    def _prefetch(self):
        target = self.queue.next_pos(auto=True)
        if target is None:
            return
        track = self.queue.items[target]
        generation, token = self._generation, self._next_token
        self._prefetching = True

        def current():
            return generation == self._generation and token == self._next_token

        def ready(playable):
            if not current():
                return
            self._prefetching = False
            gain = catalog.normalizing_gain(playable, self.normalize)
            try:
                if self.crossfade:
                    # Open it now, paused, so that it can start the moment the fade does.
                    deck = self._spare_deck()
                    deck.fade = 0.0
                    self._apply_volume(deck)
                    deck.mpv.pause = True
                    entry = self._loadfile(playable.url, "replace", gain, deck=deck)
                else:
                    # "append-play" also covers a result that arrives after the
                    # current track has already ended.
                    deck = self._deck
                    entry = self._loadfile(playable.url, "append-play", gain)
            except (SystemError, ValueError, OSError) as exc:
                log.warning("Could not queue next track: %s", exc)
                self._prefetch_failed = True
                return
            self._next = (deck, entry, target, playable)

        def failed(exc):
            if current():
                self._prefetching = False
                self._prefetch_failed = True  # the normal load will report it
                log.info("Prefetch failed: %r", exc)

        self.tasks.run(lambda: self.streams.resolve(track), ready, failed)

    def _drop_next(self):
        """Forget the prefetched entry, for example after the queue changed."""
        self._next_token += 1
        self._prefetching = False
        self._prefetch_failed = False
        if self._next is None:
            return
        deck = self._next[0]
        self._next = None
        try:
            if deck is self._deck:
                deck.mpv.command("playlist-remove", 1)
            else:
                deck.mpv.command("stop")
        except (SystemError, ValueError) as exc:
            log.debug("Nothing to remove: %s", exc)

    # ------------------------------------------------------ crossfade

    def _fade_length(self) -> float:
        """How long the two tracks around the coming join should overlap."""
        next_track = self.queue.items[self._next[2]]
        lengths = [self.duration, float(getattr(next_track, "duration", 0) or 0)]
        # A very short track is not faded over more than half of itself.
        return min([float(self.crossfade)] + [length / 2 for length in lengths if length])

    def _crossfade(self, seconds: float):
        """Hand over to the track waiting on the spare deck."""
        deck = self._next[0]
        old, self._deck, self._spare = self._deck, deck, self._deck
        self._take_next()
        if seconds > 0:
            self._fading = (old, seconds)
            deck.fade = 0.0
            self._fader.start()
        else:
            old.mpv.command("stop")
            old.fade = deck.fade = 1.0
        self._apply_volume(deck)
        deck.mpv.pause = False
        self._announce()

    def _fade_step(self):
        if self._fading is None:
            self._fader.stop()
            return
        if self.state != "playing":
            return
        old, seconds = self._fading
        # Timed by the incoming track, so a slow start does not cut the old one short.
        done = min(1.0, self.position / seconds)
        if done >= 1.0:
            self._finish_fade()
            return
        self._deck.fade = math.sin(done * math.pi / 2)  # equal power
        old.fade = math.cos(done * math.pi / 2)
        self._apply_volume(self._deck)
        self._apply_volume(old)

    def _finish_fade(self):
        if self._fading is None:
            return
        old, _seconds = self._fading
        self._fading = None
        self._fader.stop()
        old.mpv.command("stop")
        old.fade = self._deck.fade = 1.0
        self._apply_volume(old)
        self._apply_volume(self._deck)

    # ------------------------------------------------------ autoplay

    def _continue_with_radio(self, seed):
        """Nothing is left, so fetch similar tracks and carry on with them."""
        self._set_state("loading")
        self._fetch_radio(seed, start=True)

    def _cancel_radio(self):
        self._radio_token += 1
        self._radio_busy = False

    def _fetch_radio(self, seed, start: bool = False):
        self._cancel_radio()
        token = self._radio_token
        self._radio_busy = True
        self._radio_start = start

        def ready(tracks):
            if token != self._radio_token:
                return
            self._radio_busy = False
            have = {t.id for t in self.queue.items}
            fresh = [
                t for t in tracks
                if t.id not in have and self.rules.allows(t) and getattr(t, "available", True)
            ]
            if not fresh:
                self._radio_spent = seed
                self.notice.emit("Autoplay found nothing new to play.")
            else:
                for track in fresh:
                    self.queue.add(track)
                self.queue_changed.emit()
            if self._radio_start:
                self._play_what_follows()

        def failed(exc):
            if token != self._radio_token:
                return
            self._radio_busy = False
            self._radio_spent = seed
            log.warning("Could not fetch similar tracks: %r", exc)
            self.error.emit(f"Autoplay: {explain(exc)}")
            if self._radio_start:
                self._play_what_follows()

        self.tasks.run(lambda: catalog.track_radio(seed), ready, failed)

    def _play_what_follows(self):
        """After waiting for Autoplay. The user may have queued something meanwhile."""
        target = self.queue.next_pos(auto=False)
        if target is None and self.queue.pos < 0 and len(self.queue):
            target = 0  # the queue had been emptied
        if target is None:
            self.stop()
        else:
            self.queue.jump(target)
            self._load_current()

    # ------------------------------------------------------ events

    def _on_mpv_event(self, deck, kind, entry, detail):
        if kind == "start":
            deck.started = entry
            if deck is self._deck and self._next and (deck, entry) == self._next[:2]:
                self._advance()
        elif kind == "loaded":
            deck.loaded = deck.started
            if deck is not self._deck or deck.started != self._entry:
                return
            if self._pending_seek:
                target, self._pending_seek = self._pending_seek, 0.0
                self.seek(target)
        elif kind == "end" and deck is not self._deck:
            reason = detail[0]
            if self._next and (deck, entry) == self._next[:2] and reason == ERROR:
                self._next = None
                self._next_token += 1
                self._prefetch_failed = True  # the normal load will report it
            elif self._fading and deck is self._fading[0] and reason in (EOF, ERROR):
                self._finish_fade()
        elif kind == "end" and entry == self._entry and entry is not None:
            reason, reached, length, had_error = detail
            # mpv reports a normal end when a later piece of a Hi-Res track fails to load.
            if reason == EOF and had_error and length - reached > CUT_SHORT_SECONDS:
                log.warning("Stream stopped at %.1f of %.1f seconds", reached, length)
                self._recover(reached)
            elif reason == EOF:
                self._on_track_end()
            elif reason == ERROR:
                self._recover(self.position)

    def _on_track_end(self):
        self._failures = 0
        if self._next is not None:
            if self._next[0] is not self._deck:  # it ended before the fade was due
                self._crossfade(0)
            return  # otherwise mpv is already moving on by itself
        target = self.queue.next_pos(auto=True)
        if target is not None:  # nothing prefetched in time
            self.queue.jump(target)
            self._load_current()
            return
        seed = self.queue.current
        if self.autoplay and seed is not None and seed is not self._radio_spent:
            self._entry = None
            self._set_state("loading")
            if self._radio_busy:
                self._radio_start = True
            else:
                self._fetch_radio(seed, start=True)
        else:
            self.stop()

    def _take_next(self):
        """The prefetched track is now the current one."""
        _deck, self._entry, pos, self.playable = self._next
        self._next = None
        self._next_token += 1
        self._retried = False
        self._pending_seek = self._resume_at = 0.0
        self.queue.jump(pos)

    def _announce(self):
        self.playable_changed.emit(self.playable)
        self.track_changed.emit(self.queue.current)
        self.queue_changed.emit()

    def _advance(self):
        """mpv has moved on to the entry appended behind the last track."""
        self._take_next()
        self.mpv.command("playlist-remove", 0)
        self._announce()

    def _recover(self, reached: float):
        """A stream broke. Fetch a fresh address once, then give up on the track."""
        if not self._retried:
            # A file that died before loading never reached its starting point.
            self._load_current(start_at=max(reached, self._pending_seek), retry=True)
            return
        self.error.emit("Playback failed. Run slackwater --debug for details.")
        self._skip_after_failure()

    def _tick(self):
        if self.state not in ("playing", "paused"):
            return
        self.progress.emit(self.position, self.duration)
        if not self._deck.duration or self._fading:
            return
        remaining = self.duration - self.position
        if (
            self.autoplay
            and not self._radio_busy
            and remaining < PREFETCH_SECONDS
            and self.queue.next_pos(auto=True) is None
            and self.queue.current is not self._radio_spent
        ):
            self._fetch_radio(self.queue.current)
        if self._next is None:
            if not self._prefetching and not self._prefetch_failed and remaining < PREFETCH_SECONDS:
                self._prefetch()
        elif (
            self._next[0] is not self._deck
            and self.state == "playing"
            and self._deck.started == self._entry
            and self._next[0].loaded == self._next[1]
        ):
            fade = self._fade_length()
            if remaining <= fade + 0.1:
                self._crossfade(min(fade, max(0.0, remaining)))

    def output_summary(self) -> str:
        """What mpv hands to the audio server, to compare with the source format."""
        rate = self.audio_out.get("samplerate")
        if not rate:
            return ""
        text = f"output {self.audio_out.get('format', '?')} {rate / 1000:g} kHz"
        source = self.playable.sample_rate if self.playable else None
        if source and source != rate:
            text += " (resampled)"
        return text
