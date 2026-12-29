"""The window and media controls, driven with a fake TIDAL library."""

import os
import shutil
import subprocess
from types import SimpleNamespace

import pytest
from conftest import FakeTrack, bts_stream, wait_until
from PySide6.QtCore import QSettings, Qt

from slackwater.__main__ import connect_media_controls
from slackwater.auth import is_redirect_url
from slackwater.catalog import Streams
from slackwater.mpris import Mpris
from slackwater.player import Player
from slackwater.tasks import Tasks
from slackwater.ui import Covers, MainWindow

NAMES = ["Low Water", "Harbour Lights", "Estuary", "Salt Marsh", "Ebb", "Sandbar"]


def build_library(media):
    tracks = [
        FakeTrack(
            i + 1,
            {"*": bts_stream(i + 1, f"{media.base}/cd.flac")},
            name=name,
        )
        for i, name in enumerate(NAMES * 12)  # 72 tracks: more than one page
    ]
    artist = SimpleNamespace(name="Test Artist")

    def album(n):
        return SimpleNamespace(
            id=n, name=f"Album {n}", artist=artist, artists=[artist],
            image=lambda size: "", tracks=lambda: tracks[:5],
        )

    albums = [album(n) for n in range(1, 8)]
    playlist = SimpleNamespace(
        id="p", name="Morning", image=lambda size: "",
        get_tracks_count=lambda: 60,
        tracks=lambda limit, offset: tracks[offset : offset + limit],
    )
    favorites = SimpleNamespace(
        get_tracks_count=lambda: len(tracks),
        tracks=lambda limit, offset, *order: tracks[offset : offset + limit],
        get_albums_count=lambda: len(albums),
        albums=lambda limit, offset, *order: albums[offset : offset + limit],
    )
    user = SimpleNamespace(
        favorites=favorites,
        playlist_and_favorite_playlists=lambda offset, limit: [playlist][offset:],
    )
    session = SimpleNamespace(
        user=user,
        search=lambda query, models, limit: {
            "tracks": tracks[:3], "artists": [], "albums": albums[:2], "playlists": [playlist],
        },
    )
    return tracks, session


class FakeAccount:
    def __init__(self, session, signed_in=True):
        self.session, self.signed_in = session, signed_in
        self.store = SimpleNamespace(where="keyring")
        self.finished = []

    def restore(self):
        return self.signed_in

    def persist(self):
        pass

    def login_url(self):
        return "https://login.tidal.com/authorize?x=1"

    def finish_login(self, url):
        assert is_redirect_url(url)
        self.finished.append(url)

    def logout(self):
        self.signed_in = False


@pytest.fixture
def make_window(app, tmp_path, media):
    made = []

    def make(signed_in=True):
        tracks, session = build_library(media)
        streams = Streams(("http://",))
        player = Player(
            streams, Tasks(), ao="null",
        )
        settings = QSettings(str(tmp_path / "s.ini"), QSettings.IniFormat)
        window = MainWindow(
            FakeAccount(session, signed_in), player, streams, settings, Covers(tmp_path / "c")
        )
        window.resize(1150, 700)
        window.show()
        window.connect_to_tidal()
        made.append(window)
        return window, tracks

    yield make
    for window in made:
        window.close()
        window.player.shutdown()


def shot(window, name):
    folder = os.environ.get("SHOTS")
    if folder:
        window.grab().save(f"{folder}/{name}.png")


def test_browse_play_search_and_sign_out(app, make_window):
    window, tracks = make_window()
    model = window.table.model()
    assert wait_until(app, lambda: model.rowCount() == 72)

    window.table.sortByColumn(0, Qt.AscendingOrder)
    window.table.activated.emit(model.index(0, 0))
    assert wait_until(app, lambda: window.player.state == "playing" and window.player.position > 0.3)
    assert window.player.queue.current.name == "Ebb"  # first in the sorted view
    assert "FLAC 16-bit / 44.1 kHz" in window.bar.format.text()
    shot(window, "liked")

    window.sidebar.setCurrentRow(window.ALBUMS)
    assert wait_until(app, lambda: window.albums.count() == 7)
    shot(window, "albums")
    window.albums.opened.emit(window.albums.item(0).data(Qt.UserRole))
    assert wait_until(app, lambda: model.rowCount() == 5)

    window.sidebar.setCurrentRow(window.PLAYLISTS)
    assert wait_until(app, lambda: window.playlists.count() == 1)
    window.playlists.opened.emit(window.playlists.item(0).data(Qt.UserRole))
    assert wait_until(app, lambda: model.rowCount() == 60)

    window.search_box.setText("tide")
    window.run_search()
    assert wait_until(app, lambda: window.found_tracks.model().rowCount() == 3)
    assert window.found_albums.count() == 2 and window.play_all.isVisible()

    window.sidebar.setCurrentRow(window.QUEUE)
    assert window.queue_table.model().rowCount() == 72
    shot(window, "queue")

    window.sign_out()
    assert window.stack.currentWidget() is window.login
    assert window.player.state == "stopped" and len(window.player.queue) == 0


def test_sign_in_page_takes_the_copied_address(app, make_window):
    window, _ = make_window(signed_in=False)
    assert wait_until(app, lambda: window.stack.currentWidget() is window.login)
    shot(window, "login")
    url = "https://tidal.com/android/login/auth?code=abc"
    app.clipboard().setText(url)
    assert wait_until(app, lambda: window.login.field.text() == url)
    window.login.button.click()
    assert wait_until(app, lambda: window.stack.currentWidget() is window.main)
    assert window.account.finished == [url]


@pytest.mark.skipif(
    not (os.environ.get("DBUS_SESSION_BUS_ADDRESS") and shutil.which("dbus-send")),
    reason="needs a session bus: run under dbus-run-session",
)
def test_media_keys_control_the_player(app, make_window):
    name = f"org.mpris.MediaPlayer2.slackwatertest{os.getpid()}"
    window, tracks = make_window()
    mpris = Mpris(bus_name=name)
    assert mpris.ready.wait(5)
    connect_media_controls(mpris, window, window.player, app)

    def call(member, *args):
        return subprocess.run(
            ["dbus-send", "--session", "--print-reply", f"--dest={name}",
             "/org/mpris/MediaPlayer2", member, *args],
            check=True, capture_output=True, text=True, timeout=10,
        ).stdout

    def properties():
        return call(
            "org.freedesktop.DBus.Properties.GetAll", "string:org.mpris.MediaPlayer2.Player"
        )

    window.player.play_tracks(tracks[:3])
    assert wait_until(app, lambda: window.player.state == "playing")
    assert wait_until(app, lambda: '"Playing"' in properties())
    assert "Low Water" in properties() and "/org/slackwater/track/1" in properties()

    call("org.mpris.MediaPlayer2.Player.PlayPause")
    assert wait_until(app, lambda: window.player.state == "paused")
    assert wait_until(app, lambda: '"Paused"' in properties())
    call("org.mpris.MediaPlayer2.Player.Next")
    assert wait_until(app, lambda: window.player.queue.pos == 1)
    call(
        "org.freedesktop.DBus.Properties.Set", "string:org.mpris.MediaPlayer2.Player",
        "string:Volume", "variant:double:0.5",
    )
    assert wait_until(app, lambda: window.bar.volume.value() == 50)
    mpris.shutdown()
