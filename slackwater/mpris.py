"""MPRIS2 service, so Plasma's media widget and keyboard media keys work.

D-Bus runs on its own thread with an asyncio loop. Commands reach the GUI thread
as Qt signals; state goes the other way through publish().

The "s", "o", and "a{sv}" annotations below are D-Bus type signatures.
"""

import asyncio
import logging
import threading

from dbus_fast import PropertyAccess, RequestNameReply, Variant
from dbus_fast.aio import MessageBus
from dbus_fast.service import ServiceInterface, dbus_property, method, signal
from PySide6.QtCore import QObject, Signal

log = logging.getLogger(__name__)

BUS_NAME = "org.mpris.MediaPlayer2.slackwater"
PATH = "/org/mpris/MediaPlayer2"
NO_TRACK = "/org/mpris/MediaPlayer2/TrackList/NoTrack"
LOOP = {"none": "None", "all": "Playlist", "one": "Track"}


class Root(ServiceInterface):
    def __init__(self, emit):
        super().__init__("org.mpris.MediaPlayer2")
        self._emit = emit

    @method()
    def Raise(self):
        self._emit("raise", None)

    @method()
    def Quit(self):
        self._emit("quit", None)

    @dbus_property(access=PropertyAccess.READ)
    def CanQuit(self) -> "b":
        return True

    @dbus_property(access=PropertyAccess.READ)
    def CanRaise(self) -> "b":
        return True

    @dbus_property(access=PropertyAccess.READ)
    def HasTrackList(self) -> "b":
        return False

    @dbus_property(access=PropertyAccess.READ)
    def Identity(self) -> "s":
        return "Slackwater"

    @dbus_property(access=PropertyAccess.READ)
    def DesktopEntry(self) -> "s":
        return "slackwater"

    @dbus_property(access=PropertyAccess.READ)
    def SupportedUriSchemes(self) -> "as":
        return []

    @dbus_property(access=PropertyAccess.READ)
    def SupportedMimeTypes(self) -> "as":
        return []


class PlayerInterface(ServiceInterface):
    def __init__(self, emit):
        super().__init__("org.mpris.MediaPlayer2.Player")
        self._emit = emit
        self.values = {
            "PlaybackStatus": "Stopped",
            "LoopStatus": "None",
            "Shuffle": False,
            "Metadata": {"mpris:trackid": Variant("o", NO_TRACK)},
            "Volume": 1.0,
            "CanGoNext": False,
            "CanGoPrevious": False,
            "CanPlay": False,
            "CanPause": False,
            "CanSeek": False,
        }
        self.position_us = 0

    @method()
    def Next(self):
        self._emit("next", None)

    @method()
    def Previous(self):
        self._emit("previous", None)

    @method()
    def Pause(self):
        self._emit("pause", None)

    @method()
    def PlayPause(self):
        self._emit("toggle", None)

    @method()
    def Stop(self):
        self._emit("stop", None)

    @method()
    def Play(self):
        self._emit("play", None)

    @method()
    def Seek(self, offset: "x"):
        self._emit("seek_by", offset / 1e6)

    @method()
    def SetPosition(self, track_id: "o", position: "x"):
        current = self.values["Metadata"]["mpris:trackid"].value
        if track_id == current and position >= 0:
            self._emit("seek_to", position / 1e6)

    @method()
    def OpenUri(self, uri: "s"):
        pass

    @signal()
    def Seeked(self, position) -> "x":
        return position

    @dbus_property(access=PropertyAccess.READ)
    def PlaybackStatus(self) -> "s":
        return self.values["PlaybackStatus"]

    @dbus_property()
    def LoopStatus(self) -> "s":
        return self.values["LoopStatus"]

    @LoopStatus.setter
    def LoopStatus(self, value: "s"):
        for mode, name in LOOP.items():
            if name == value:
                self._emit("repeat", mode)

    @dbus_property()
    def Rate(self) -> "d":
        return 1.0

    @Rate.setter
    def Rate(self, value: "d"):
        pass  # speed changes would resample the audio

    @dbus_property()
    def Shuffle(self) -> "b":
        return self.values["Shuffle"]

    @Shuffle.setter
    def Shuffle(self, value: "b"):
        self._emit("shuffle", value)

    @dbus_property(access=PropertyAccess.READ)
    def Metadata(self) -> "a{sv}":
        return self.values["Metadata"]

    @dbus_property()
    def Volume(self) -> "d":
        return self.values["Volume"]

    @Volume.setter
    def Volume(self, value: "d"):
        self._emit("volume", max(0.0, min(1.0, value)) * 100)

    @dbus_property(access=PropertyAccess.READ)
    def Position(self) -> "x":
        return self.position_us

    @dbus_property(access=PropertyAccess.READ)
    def MinimumRate(self) -> "d":
        return 1.0

    @dbus_property(access=PropertyAccess.READ)
    def MaximumRate(self) -> "d":
        return 1.0

    @dbus_property(access=PropertyAccess.READ)
    def CanGoNext(self) -> "b":
        return self.values["CanGoNext"]

    @dbus_property(access=PropertyAccess.READ)
    def CanGoPrevious(self) -> "b":
        return self.values["CanGoPrevious"]

    @dbus_property(access=PropertyAccess.READ)
    def CanPlay(self) -> "b":
        return self.values["CanPlay"]

    @dbus_property(access=PropertyAccess.READ)
    def CanPause(self) -> "b":
        return self.values["CanPause"]

    @dbus_property(access=PropertyAccess.READ)
    def CanSeek(self) -> "b":
        return self.values["CanSeek"]

    @dbus_property(access=PropertyAccess.READ)
    def CanControl(self) -> "b":
        return True


def metadata_for(track) -> dict:
    if track is None:
        return {"mpris:trackid": Variant("o", NO_TRACK)}
    ident = "".join(c for c in str(track.id) if c.isalnum()) or "0"
    data = {
        "mpris:trackid": Variant("o", f"/org/slackwater/track/{ident}"),
        "mpris:length": Variant("x", int((track.duration or 0) * 1_000_000)),
        "xesam:title": Variant("s", str(track.name)),
        "xesam:artist": Variant("as", [str(a.name) for a in (track.artists or [])]),
    }
    album = getattr(track, "album", None)
    if album is not None:
        data["xesam:album"] = Variant("s", str(album.name or ""))
        try:
            data["mpris:artUrl"] = Variant("s", album.image(640))
        except Exception:
            log.debug("No cover for %s", track.id, exc_info=True)
    return data


class Mpris(QObject):
    command = Signal(str, object)

    def __init__(self, bus_name: str = BUS_NAME, parent=None):
        super().__init__(parent)
        self.bus_name = bus_name
        self.root = Root(self.command.emit)
        self.player = PlayerInterface(self.command.emit)
        self.ready = threading.Event()
        self._loop = asyncio.new_event_loop()
        self._stop = None
        self._thread = threading.Thread(target=self._run, daemon=True, name="mpris")
        self._thread.start()

    def _run(self):
        asyncio.set_event_loop(self._loop)
        try:
            self._loop.run_until_complete(self._serve())
        except Exception as exc:  # playback works without media controls
            log.warning("Media controls unavailable: %s", exc)

    async def _serve(self):
        self._stop = asyncio.Event()
        bus = await MessageBus().connect()
        bus.export(PATH, self.root)
        bus.export(PATH, self.player)
        reply = await bus.request_name(self.bus_name)
        if reply != RequestNameReply.PRIMARY_OWNER:
            log.warning("Another Slackwater already owns the media controls")
        self.ready.set()
        await self._stop.wait()
        bus.disconnect()

    def _call(self, fn, *args):
        if self.ready.is_set() and self._loop.is_running():
            self._loop.call_soon_threadsafe(fn, *args)

    def publish(self, **values):
        self._call(self._apply, values)

    def _apply(self, values: dict):
        changed = {k: v for k, v in values.items() if self.player.values.get(k) != v}
        if changed:
            self.player.values.update(changed)
            self.player.emit_properties_changed(changed)

    def set_position(self, seconds: float):
        self.player.position_us = int(seconds * 1_000_000)

    def seeked(self, seconds: float):
        self.set_position(seconds)
        self._call(self.player.Seeked, int(seconds * 1_000_000))

    def shutdown(self):
        if self._stop is not None:
            self._call(self._stop.set)
            self._thread.join(timeout=2)
