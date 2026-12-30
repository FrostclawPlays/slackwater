"""The app on top of the real python-tidalapi, with simulated TIDAL server replies.

Only the HTTP layer is faked, so the library's own parsing, sign-in, token
refresh, and stream handling all run.
"""

import base64
import copy
import datetime
import json
from urllib.parse import urlsplit

import keyring
import pytest
import requests
from conftest import wait_until
from PySide6.QtCore import QEvent, QSettings, Qt, QTimer
from PySide6.QtTest import QTest
from PySide6.QtWidgets import QApplication, QDialog, QInputDialog, QLineEdit, QMenu, QMessageBox
from test_logic import Memory

from slackwater import catalog
from slackwater.auth import Account, TokenStore
from slackwater.catalog import Streams
from slackwater.mpris import metadata_for
from slackwater.player import Player
from slackwater.tasks import Tasks
from slackwater.ui import Covers, MainWindow

USER = 999
ARTIST = {"id": 7, "name": "Test Artist", "type": "MAIN", "picture": None}
STAMP = "2026-01-02T03:04:05.000+0000"


def track_json(n):
    return {
        "id": n, "title": f"Track {n}", "duration": 4, "explicit": False, "version": None,
        "allowStreaming": True, "streamReady": True, "stemReady": False, "djReady": True,
        "adSupportedStreamReady": True, "trackNumber": n, "volumeNumber": 1, "popularity": 1,
        "audioQuality": "LOSSLESS", "audioModes": ["STEREO"], "isrc": "X", "url": "",
        "mediaMetadata": {"tags": ["LOSSLESS"]}, "artist": ARTIST, "artists": [ARTIST],
        "album": {"id": 100, "title": "Test Album", "cover": "aa-bb-cc", "videoCover": None},
    }


ALBUM = {
    "id": 100, "title": "Test Album", "cover": "aa-bb-cc", "videoCover": None, "duration": 12,
    "streamReady": True, "allowStreaming": True, "numberOfTracks": 3, "numberOfVideos": 0,
    "numberOfVolumes": 1, "artist": ARTIST, "artists": [ARTIST], "releaseDate": "2020-01-01",
    "type": "ALBUM",
}


def video_json(n):
    return {**track_json(n), "title": f"Video {n}", "type": "Music Video", "album": None,
            "quality": "MP4_1080P", "imageId": "aa-bb-cc"}


def playlist_json(ident, owner, title=None, tracks=3, videos=0):
    return {
        "uuid": ident, "title": title or f"List {ident}",
        "numberOfTracks": tracks, "numberOfVideos": videos,
        "description": "", "duration": 12, "type": "USER", "image": None, "squareImage": None,
        "promotedArtists": [], "creator": {"id": owner}, "lastUpdated": STAMP, "created": STAMP,
        "publicPlaylist": False, "popularity": 0,
    }


class Tidal:
    """Answers the requests python-tidalapi makes, and remembers changes.

    A playlist's entries are track numbers, with "v5" standing for video 5. Like
    TIDAL, it only edits a playlist when the request names its current version.
    """

    def __init__(self, media):
        self.media = media
        self.calls = []
        self.timeouts = []
        self.refreshes = 0
        self.liked = {"tracks": [1, 2, 3], "albums": [100]}
        self.lists = {
            "mine": {"title": "List mine", "owner": USER, "items": [1, 2, 3], "version": 1},
            "theirs": {"title": "List theirs", "owner": 5, "items": [1, 2, 3], "version": 1},
        }
        self.saved_lists = ["theirs"]  # other people's playlists that are liked
        # Made-up words. Track 1 has timed lines, track 2 plain text, track 3 nothing.
        self.lyrics = {
            1: ("alpha\nbravo\ncharlie",
                "[00:00.50] alpha\n[00:01.50] bravo\n[00:02.20]\n[00:03.00] charlie"),
            2: ("delta\necho", ""),
        }
        self.before_write = None  # lets a test change a playlist at the last moment
        self.marks = {}  # track number to extra fields, such as "ai" or "explicit"
        self.album_marks = {}
        self.blocks = {"artists": [], "tracks": []}
        self.radio = [3, 4, 5]  # what "similar tracks" returns
        self.releases = 1  # how many albums the artist has

    def track(self, n):
        return {**track_json(n), "ai": False, **self.marks.get(n, {})}

    def album(self):
        return {**ALBUM, "ai": False, "explicit": False, **self.album_marks}

    def __call__(self, session, method, url, params=None, data=None, headers=None, **kwargs):
        self.timeouts.append(kwargs.get("timeout"))
        parts = urlsplit(url)
        path = parts.path.removeprefix("/v1/")
        self.calls.append((method.upper(), path))
        response = requests.Response()
        response.status_code = 200
        response.url = url
        response.headers["etag"] = "1"
        response.request = requests.Request(method, url).prepare()
        if parts.netloc == "resources.tidal.com":
            response._content = b"not an image"
            return response
        name = path.split("/")[1] if path.startswith("playlists/") else None
        if name in self.lists:
            if method.upper() != "GET" and "/items" in path:
                if self.before_write:
                    change, self.before_write = self.before_write, None
                    change(self.lists[name])
                    self.lists[name]["version"] += 1
                if (headers or {}).get("If-None-Match") != str(self.lists[name]["version"]):
                    response.status_code, response._content = 412, b"{}"
                    return response
        body = self.body(method.upper(), path, params or {}, data or {})
        if name in self.lists:
            response.headers["etag"] = str(self.lists[name]["version"])
        if body is None:
            response.status_code, body = 404, {}
        response._content = json.dumps(body).encode()
        return response

    def playlist(self, ident):
        found = self.lists[ident]
        videos = sum(isinstance(i, str) for i in found["items"])
        return playlist_json(
            ident, found["owner"], found["title"], len(found["items"]) - videos, videos
        )

    def body(self, method, path, params, data):
        offset = int(params.get("offset", 0))
        limit = int(params.get("limit", 50))

        def page(items):
            return {"totalNumberOfItems": len(items), "items": items[offset : offset + limit]}

        def saved(items):
            return page([{"created": STAMP, "item": i} for i in items])

        def entry(i):
            return video_json(int(i[1:])) if isinstance(i, str) else self.track(i)

        if path.endswith("oauth2/token"):
            self.refreshes += 1
            return {
                "access_token": f"access{self.refreshes}", "token_type": "Bearer",
                "refresh_token": f"refresh{self.refreshes}", "expires_in": 3600,
            }
        if path == "sessions":
            return {"sessionId": "sid", "countryCode": "US", "userId": USER}
        if path.startswith(f"users/{USER}/blocks/"):
            kind, *ident = path.split("/")[3:]
            if method == "POST":
                self.blocks[kind].append(int(data["artistId" if kind == "artists" else "trackId"]))
                return {}
            if method == "DELETE":
                self.blocks[kind].remove(int(ident[0]))
                return {}
            blocked = (lambda n: ARTIST) if kind == "artists" else self.track
            return page([{"created": STAMP, "item": blocked(n)} for n in self.blocks[kind]])
        if path.startswith("tracks/") and path.endswith("/radio"):
            if self.radio is None:
                return None  # TIDAL answers 404
            return page([self.track(n) for n in self.radio])
        if path == f"users/{USER}":
            return {"id": USER, "username": "u", "email": "u@example.com",
                    "firstName": "A", "lastName": "B"}

        if path.startswith(f"users/{USER}/favorites/"):
            kind, *ident = path.split("/")[3:]
            if method == "POST":
                new = int(data["trackId" if kind == "tracks" else "albumId"])
                self.liked[kind] = [new] + [i for i in self.liked[kind] if i != new]
                return {}
            if method == "DELETE":
                self.liked[kind].remove(int(ident[0]))
                return {}
            if kind == "tracks":
                return saved([self.track(i) for i in self.liked[kind]])
            return saved([self.album() for _ in self.liked[kind]])

        if path == "/v2/my-collection/playlists/folders/add-favorites":
            self.saved_lists.append(params["uuids"])
            return {}
        if path == "/v2/my-collection/playlists/folders/remove":
            self.saved_lists.remove(params["trns"].removeprefix("trn:playlist:"))
            return {}
        if path == "/v2/my-collection/playlists/folders/create-playlist":
            ident = f"new{len(self.lists)}"
            self.lists[ident] = {"title": params["name"], "owner": USER, "items": [], "version": 1}
            return {"data": self.playlist(ident)}

        if path == f"users/{USER}/playlistsAndFavoritePlaylists":
            found = [i for i, p in self.lists.items() if p["owner"] == USER or i in self.saved_lists]
            return page([{"created": STAMP, "playlist": self.playlist(i)} for i in found])
        if path.startswith("playlists/"):
            _, ident, *rest = path.split("/")
            if ident not in self.lists:
                return None
            found = self.lists[ident]
            items = found["items"]
            if not rest:
                if method == "DELETE":
                    del self.lists[ident]
                    return {}
                if method == "POST":
                    found["title"] = data["title"]
                    found["version"] += 1
                return self.playlist(ident)
            if rest == ["tracks"]:
                return page([self.track(i) for i in items if isinstance(i, int)])
            if method == "GET":
                return page([
                    {"created": STAMP, "type": "video" if isinstance(i, str) else "track",
                     "item": entry(i)}
                    for i in items
                ])
            found["version"] += 1
            if len(rest) == 1:  # append
                new = [int(i) for i in data["trackIds"].split(",")]
                if data["onDupes"] == "SKIP":
                    new = [i for i in new if i not in items]
                at = int(data["toIndex"])
                items[at:at] = new
                return {"addedItemIds": new}
            index = int(rest[1])
            moved = items.pop(index)
            if method == "POST":
                items.insert(int(data["toIndex"]), moved)
            return {}

        if path.startswith("tracks/") and path.endswith("/lyrics"):
            number = int(path.split("/")[1])
            if number not in self.lyrics:
                return None
            text, timed = self.lyrics[number]
            return {"trackId": number, "lyricsProvider": "TestWords", "providerCommontrackId": "1",
                    "providerLyricsId": "2", "lyrics": text, "subtitles": timed,
                    "isRightToLeft": False}

        if path == "albums/100/tracks":
            return page([self.track(n) for n in (1, 2, 3)])
        if path == "search":
            empty = {"items": []}
            return {"artists": {"items": [ARTIST]}, "videos": empty, "topHit": None,
                    "tracks": {"items": [self.track(n) for n in (1, 2, 3)]},
                    "albums": {"items": [self.album()]},
                    "playlists": {"items": [self.playlist("theirs")]}}
        if path.startswith("artists/8/"):
            return page([])
        if path == "artists/7/toptracks":
            return page([self.track(n) for n in (3, 1)])
        if path == "artists/7/albums":
            if params.get("filter") == "EPSANDSINGLES":
                return page([{**self.album(), "id": 101, "title": "Test Single"}])
            albums = [self.album()]
            albums += [{**self.album(), "id": 200 + n} for n in range(1, self.releases)]
            return page(albums)
        if path.endswith("playbackinfopostpaywall"):
            manifest = {"mimeType": "audio/flac", "codecs": "flac", "encryptionType": "NONE",
                        "urls": [f"{self.media.base}/cd.flac"]}
            return {
                "trackId": int(path.split("/")[1]), "audioMode": "STEREO",
                "audioQuality": "LOSSLESS", "manifestMimeType": "application/vnd.tidal.bts",
                "manifestHash": "x", "bitDepth": 16, "sampleRate": 44100,
                "manifest": base64.b64encode(json.dumps(manifest).encode()).decode(),
            }
        return None


@pytest.fixture
def tidal(media, monkeypatch):
    server = Tidal(media)
    monkeypatch.setattr(
        requests.Session, "request", lambda self, *a, **k: server(self, *a, **k)
    )
    previous = keyring.get_keyring()
    keyring.set_keyring(Memory())
    yield server
    keyring.set_keyring(previous)


@pytest.fixture
def window(app, tmp_path, tidal):
    yield from _window(app, tmp_path, tidal)


def _window(app, tmp_path, tidal):
    account = Account(TokenStore(tmp_path / "session.json"))
    account.store.save({"token_type": "Bearer", "access_token": "a", "refresh_token": "r",
                        "expiry_time": None})
    player = Player(
        Streams(("http://",)), Tasks(), ao="null",
    )
    settings = QSettings(str(tmp_path / "s.ini"), QSettings.IniFormat)
    made = MainWindow(account, player, player.streams, settings, Covers(tmp_path / "covers"))
    made.errors = []
    made.fetch_errors = []
    player.error.connect(made.errors.append)
    notify = made.notify
    made.notify = lambda message, ms=8000: (made.fetch_errors.append(message), notify(message, ms))
    made.show()
    made.activateWindow()
    made.connect_to_tidal()
    assert wait_until(app, lambda: made.stack.currentWidget() is made.main)
    yield made
    made.close()
    player.shutdown()


def rows(table):
    return table.model().rowCount()


def cell(table, row, column):
    return table.model().index(row, column).data()


def test_every_screen_works_with_real_library_objects(app, window):
    assert wait_until(app, lambda: rows(window.table) == 3), window.fetch_errors
    assert [cell(window.table, 0, c) for c in range(5)] == [
        "Track 1", "Test Artist", "Test Album", "0:04", "Lossless"
    ]

    window.sidebar.setCurrentRow(window.ALBUMS)
    assert wait_until(app, lambda: window.albums.count() == 1), window.fetch_errors
    window.albums.opened.emit(window.albums.item(0).data(Qt.UserRole))
    assert wait_until(app, lambda: rows(window.table) == 3), window.fetch_errors

    window.sidebar.setCurrentRow(window.PLAYLISTS)
    assert wait_until(app, lambda: window.playlists.count() == 2), window.fetch_errors
    for index in range(2):
        window.open_collection(window.playlists.item(index).data(Qt.UserRole))
        assert wait_until(app, lambda: rows(window.table) == 3), window.fetch_errors

    window.search_box.setText("x")
    window.run_search()
    assert wait_until(app, lambda: rows(window.found_tracks) == 3), window.fetch_errors
    assert window.found_albums.count() == 1 and window.found_playlists.count() == 1

    # "Go to album" starts from the partial album attached to a track.
    window.open_collection(window.found_tracks.tracks_model.tracks[0].album)
    assert wait_until(app, lambda: rows(window.table) == 3), window.fetch_errors

    window.table.activated.emit(window.table.model().index(0, 0))
    assert wait_until(app, lambda: window.player.state == "playing"), window.errors
    assert window.player.playable.describe() == "FLAC 16-bit / 44.1 kHz"
    data = metadata_for(window.player.queue.current)
    assert data["xesam:album"].value == "Test Album"
    assert data["mpris:artUrl"].value.startswith("https://resources.tidal.com/")
    assert not window.errors


def test_an_empty_list_says_why(app, window, tidal, capfd, tmp_path):
    assert wait_until(app, lambda: rows(window.table) == 3)
    assert window.table.note  # set, but only painted while the table is empty
    tidal.liked["tracks"] = []
    window.sidebar.setCurrentRow(window.ALBUMS)
    window.sidebar.setCurrentRow(window.LIKED)
    assert not window.table.note  # no verdict while still loading
    assert wait_until(app, lambda: "no liked tracks" in window.table.note), window.fetch_errors
    assert rows(window.table) == 0 and not window.play_all.isVisible()
    capfd.readouterr()
    window.grab().save(str(tmp_path / "empty.png"))
    assert "Error" not in capfd.readouterr().err


def test_sign_out_clears_the_screen_and_tokens(app, window):
    assert wait_until(app, lambda: rows(window.table) == 3)
    window.table.activated.emit(window.table.model().index(0, 0))
    assert wait_until(app, lambda: window.player.state == "playing")
    window.sign_out()
    assert window.account.store.load() is None
    assert window.bar.title.text() == "Nothing playing"
    assert window.bar.format.text() == ""


def test_space_types_in_the_search_box(app, window):
    toggled = []
    window.player.state_changed.connect(toggled.append)
    window.search_box.setFocus()
    assert wait_until(app, lambda: window.search_box.hasFocus())
    QTest.keyClicks(window.search_box, "low water")
    assert window.search_box.text() == "low water" and not toggled


def test_every_request_has_a_timeout(app, window, tidal):
    assert wait_until(app, lambda: rows(window.table) == 3)
    window.table.activated.emit(window.table.model().index(0, 0))
    assert wait_until(app, lambda: window.player.state == "playing")
    assert tidal.timeouts and all(tidal.timeouts)


def test_a_refreshed_token_is_saved_at_once(tmp_path, tidal):
    account = Account(TokenStore(tmp_path / "session.json"))
    past = datetime.datetime.now(datetime.UTC) - datetime.timedelta(hours=1)
    account.store.save({"token_type": "Bearer", "access_token": "a", "refresh_token": "r",
                        "expiry_time": past.isoformat()})
    assert account.restore()
    account.session.token_refresh(account.session.refresh_token)  # no explicit save after
    assert account.store.load()["refresh_token"] == "refresh2"


def test_browser_sign_in(tmp_path, tidal):
    account = Account(TokenStore(tmp_path / "session.json"))
    account.login_url()
    account.finish_login("https://tidal.com/android/login/auth?code=abc")
    assert account.store.load()["access_token"] == "access1"
    again = Account(TokenStore(tmp_path / "session.json"))
    assert again.restore() and again.session.is_pkce


def test_next_track_arriving_after_the_end_still_plays(app, window):
    """The current file ends before the app has queued the next one."""
    import time

    player = window.player
    assert wait_until(app, lambda: rows(window.table) == 3)
    tracks = window.table.visible_tracks()
    player._prefetch_failed = False
    real_tick, player._tick = player._tick, None
    player._timer.stop()
    player.play_tracks(tracks[:2])
    assert wait_until(app, lambda: player.state == "playing" and player.position > 0.2)

    class Now:  # resolves and delivers on the spot
        def run(self, work, ready, failed):
            ready(work())

    time.sleep(5)  # mpv reaches the end while Qt has not yet seen the event
    player.tasks, tasks = Now(), player.tasks
    player._prefetch()
    player.tasks = tasks
    assert wait_until(app, lambda: player.queue.pos == 1 and player.position > 0.2, 10)
    player._tick = real_tick


def test_queue_change_right_at_the_hand_over(app, window):
    """mpv has moved to the next file but the app has not processed that yet."""
    import time

    player = window.player
    assert wait_until(app, lambda: rows(window.table) == 3)
    tracks = window.table.visible_tracks()
    player.play_tracks(tracks[:2])
    assert wait_until(app, lambda: player._next is not None)
    time.sleep(max(0, 4.5 - player.position))  # cross the boundary without Qt
    player.set_repeat("all")
    assert wait_until(app, lambda: player.queue.pos == 1 and player.position > 0.5, 3)
    assert player.state == "playing" and not window.errors


# ---------------------------------------------------------------- editing


def labels(menu):
    return [a.text() for a in menu.actions() if not a.isSeparator()]


def submenu(menu, label):
    action = next(a for a in menu.actions() if a.text() == label)
    child = action.menu()
    # PySide6 6.10 deletes the submenu once the action wrapper it came from is gone.
    child.opened_by = action
    return child


def pick(menu, *path):
    for label in path[:-1]:
        menu = submenu(menu, label)
    found = [a for a in menu.actions() if a.text() == path[-1]]
    assert found, (path[-1], labels(menu))
    assert found[0].isEnabled(), path[-1]
    found[0].trigger()


def numbers(window):
    return [t.id for t in window.table.tracks_model.tracks]


def loaded(app, window):
    """Wait for the first screen and for the lists behind the menus."""
    library = window.library
    assert wait_until(
        app,
        lambda: rows(window.table) == 3 and library.own and library.liked["album"] is not None,
    ), window.fetch_errors


def open_list(app, window, name):
    window.sidebar.setCurrentRow(window.PLAYLISTS)
    wanted = [None]

    def find():
        for row in range(window.playlists.count()):
            entry = window.playlists.item(row).data(Qt.UserRole)
            if entry.id == name:
                wanted[0] = entry
        return wanted[0] is not None

    assert wait_until(app, find), window.fetch_errors
    window.open_collection(wanted[0])
    assert wait_until(app, lambda: rows(window.table) > 0), window.fetch_errors
    return wanted[0]


def test_like_and_unlike_a_track(app, window, tidal):
    loaded(app, window)
    pick(window.table.menu_for(1), "Remove from liked tracks")
    assert wait_until(app, lambda: tidal.liked["tracks"] == [1, 3] and numbers(window) == [1, 3])

    window.search_box.setText("x")
    window.run_search()
    assert wait_until(app, lambda: rows(window.found_tracks) == 3)
    menu = window.found_tracks.menu_for(1)
    assert "Remove from liked tracks" not in labels(menu)
    pick(menu, "Add to liked tracks")
    assert wait_until(app, lambda: tidal.liked["tracks"] == [2, 1, 3]), window.fetch_errors
    assert wait_until(app, lambda: "Add to liked tracks" not in labels(window.found_tracks.menu_for(1)))


def test_the_heart_follows_the_playing_track(app, window, tidal):
    loaded(app, window)
    heart = window.bar.heart
    assert not heart.isEnabled()
    window.table.activated.emit(window.table.model().index(0, 0))
    assert wait_until(app, lambda: heart.isEnabled() and heart.text() == "\u2665")
    heart.click()
    assert wait_until(app, lambda: heart.text() == "\u2661"), window.fetch_errors
    assert tidal.liked["tracks"] == [2, 3] and numbers(window) == [2, 3]
    heart.click()
    assert wait_until(app, lambda: heart.text() == "\u2665"), window.fetch_errors
    assert tidal.liked["tracks"] == [1, 2, 3] and numbers(window) == [1, 2, 3]


def test_like_and_unlike_albums_and_playlists(app, window, tidal):
    loaded(app, window)
    window.sidebar.setCurrentRow(window.ALBUMS)
    assert wait_until(app, lambda: window.albums.count() == 1)
    album = window.albums.item(0).data(Qt.UserRole)
    window.open_collection(album)
    assert wait_until(app, lambda: window.like_button.isVisible())
    assert window.like_button.text() == "Remove from liked albums"
    window.like_button.click()
    assert wait_until(app, lambda: tidal.liked["albums"] == []), window.fetch_errors
    assert wait_until(app, lambda: window.like_button.text() == "Add to liked albums")
    pick(window.grid_menu(album), "Add to liked albums")
    assert wait_until(app, lambda: tidal.liked["albums"] == [100]), window.fetch_errors

    theirs = open_list(app, window, "theirs")
    assert not window.rename_button.isVisible() and not window.delete_button.isVisible()
    assert window.like_button.text() == "Remove from liked playlists"
    assert "Remove from this playlist" not in labels(window.table.menu_for(0))
    window.sidebar.setCurrentRow(window.PLAYLISTS)
    assert wait_until(app, lambda: window.playlists.count() == 2)
    pick(window.grid_menu(theirs), "Remove from liked playlists")
    assert wait_until(app, lambda: window.playlists.count() == 1), window.fetch_errors
    assert tidal.saved_lists == []
    pick(window.grid_menu(theirs), "Add to liked playlists")
    assert wait_until(app, lambda: tidal.saved_lists == ["theirs"]), window.fetch_errors


def test_a_like_made_while_the_list_loads_is_kept(app, window, tidal, monkeypatch):
    loaded(app, window)
    library = window.library
    library.liked["track"] = None
    slow = catalog.liked_tracks

    def listing_overtaken_by_a_like(session):
        found = slow(session)
        library.set_liked("track", found[0], False)
        return found

    monkeypatch.setattr(catalog, "liked_tracks", listing_overtaken_by_a_like)
    library.liked_tracks()
    assert library.liked["track"] == {2, 3}


def test_add_to_a_playlist(app, window, tidal):
    loaded(app, window)
    tidal.lists["mine"]["items"] = [1]
    pick(window.table.menu_for(1), "Add to playlist", "List mine")
    assert wait_until(app, lambda: tidal.lists["mine"]["items"] == [1, 2]), window.fetch_errors
    pick(window.table.menu_for(1), "Add to playlist", "List mine")
    assert wait_until(app, lambda: "\u201cTrack 2\u201d is already in List mine." in window.fetch_errors)

    window.sidebar.setCurrentRow(window.ALBUMS)
    assert wait_until(app, lambda: window.albums.count() == 1)
    pick(window.grid_menu(window.albums.item(0).data(Qt.UserRole)), "Add to playlist", "List mine")
    assert wait_until(app, lambda: tidal.lists["mine"]["items"] == [1, 2, 3]), window.fetch_errors


def test_create_rename_and_delete_a_playlist(app, window, tidal):
    loaded(app, window)
    window.ask_name = lambda title, current: "Road trip"
    pick(window.table.menu_for(2), "Add to playlist", "New playlist\u2026")
    assert wait_until(app, lambda: len(tidal.lists) == 3 and tidal.lists["new2"]["items"] == [3])
    assert wait_until(app, lambda: any(p.name == "Road trip" for p in window.library.own))

    window.sidebar.setCurrentRow(window.PLAYLISTS)
    assert wait_until(app, lambda: window.playlists.count() == 3 and window.new_button.isVisible())
    window.ask_name = lambda title, current: "Empty one"
    window.new_button.click()
    assert wait_until(app, lambda: window.playlists.count() == 4), window.fetch_errors

    open_list(app, window, "new2")
    window.library.own = [copy.copy(p) for p in window.library.own]  # not the screen's objects
    window.ask_name = lambda title, current: "Long drive"
    window.rename_button.click()
    assert wait_until(app, lambda: window.heading.text() == "Long drive"), window.fetch_errors
    assert tidal.lists["new2"]["title"] == "Long drive"
    menu = window.table.menu_for(0)
    assert "Long drive" in labels(submenu(menu, "Add to playlist"))

    window.confirm_delete = lambda name: False
    window.delete_button.click()
    window.confirm_delete = lambda name: True
    assert "new2" in tidal.lists
    window.delete_button.click()
    assert wait_until(app, lambda: "new2" not in tidal.lists), window.fetch_errors
    assert wait_until(app, lambda: window.views.currentWidget() is window.playlists)
    assert wait_until(app, lambda: window.playlists.count() == 3)
    assert "Long drive" not in [p.name for p in window.library.own]


def test_remove_takes_the_chosen_copy_past_videos(app, window, tidal):
    loaded(app, window)
    tidal.lists["mine"]["items"] = ["v9", 1, 2, "v8", 1, 3]
    open_list(app, window, "mine")
    assert numbers(window) == [1, 2, 1, 3]
    pick(window.table.menu_for(2), "Remove from this playlist")  # the second copy of 1
    assert wait_until(app, lambda: numbers(window) == [1, 2, 3]), window.fetch_errors
    assert tidal.lists["mine"]["items"] == ["v9", 1, 2, "v8", 3]


def test_move_up_and_down(app, window, tidal):
    loaded(app, window)
    tidal.lists["mine"]["items"] = [1, "v9", 2, 3]
    open_list(app, window, "mine")
    menu = window.table.menu_for(0)
    assert not [a for a in menu.actions() if a.text() == "Move up"][0].isEnabled()

    pick(menu, "Move down")
    assert wait_until(app, lambda: numbers(window) == [2, 1, 3]), window.fetch_errors
    assert [i for i in tidal.lists["mine"]["items"] if i != "v9"] == [2, 1, 3]
    assert window.table.currentIndex().row() == 1  # the moved track stays selected

    pick(window.table.menu_for(2), "Move up")
    assert wait_until(app, lambda: numbers(window) == [2, 3, 1]), window.fetch_errors
    assert [i for i in tidal.lists["mine"]["items"] if i != "v9"] == [2, 3, 1]


def test_sorting_blocks_moving_but_not_removing(app, window, tidal):
    loaded(app, window)
    open_list(app, window, "mine")
    window.table.sortByColumn(0, Qt.DescendingOrder)
    menu = window.table.menu_for(0)  # shows Track 3
    moves = [a for a in menu.actions() if a.text().startswith("Move")]
    assert len(moves) == 2 and not any(a.isEnabled() for a in moves)
    pick(menu, "Remove from this playlist")
    assert wait_until(app, lambda: tidal.lists["mine"]["items"] == [1, 2]), window.fetch_errors
    assert wait_until(app, lambda: [t.id for t in window.table.visible_tracks()] == [2, 1])


def test_edits_made_elsewhere_do_not_hit_the_wrong_track(app, window, tidal):
    loaded(app, window)
    open_list(app, window, "mine")
    tidal.lists["mine"]["items"] = [3, 1, 2]  # reordered on another device
    pick(window.table.menu_for(0), "Remove from this playlist")  # shows Track 1
    assert wait_until(app, lambda: tidal.lists["mine"]["items"] == [3, 2]), window.fetch_errors


def test_a_change_at_the_last_moment_is_reported_and_reloaded(app, window, tidal):
    loaded(app, window)
    open_list(app, window, "mine")
    tidal.before_write = lambda found: found["items"].reverse()
    pick(window.table.menu_for(0), "Remove from this playlist")
    assert wait_until(app, lambda: numbers(window) == [3, 2, 1]), window.fetch_errors
    assert tidal.lists["mine"]["items"] == [3, 2, 1]  # nothing was removed
    assert any("changed somewhere else" in m for m in window.fetch_errors)


def test_the_real_dialogs(app, window):
    def answer(act):
        def later():
            dialog = QApplication.activeModalWidget()
            if isinstance(dialog, QDialog):
                act(dialog)
            else:
                QTimer.singleShot(20, later)

        QTimer.singleShot(20, later)

    def type_name(dialog):
        assert isinstance(dialog, QInputDialog)
        dialog.findChild(QLineEdit).setText("  Typed  ")
        dialog.accept()

    answer(type_name)
    assert window.ask_name("New playlist", "") == "Typed"
    answer(lambda dialog: dialog.reject())
    assert window.ask_name("New playlist", "x") == ""

    def click(label):
        return lambda box: next(
            b for b in box.buttons() if b.text().replace("&", "") == label
        ).click()

    answer(click("Cancel"))
    assert window.confirm_delete("<b>x</b>") is False
    answer(click("Delete"))
    assert window.confirm_delete("x") is True
    assert not isinstance(QApplication.activeModalWidget(), QMessageBox)


# ---------------------------------------------------------------- lyrics


def shown(window):
    return [window.lyrics.list.item(i).text() for i in range(window.lyrics.list.count())]


def play(app, window, row):
    window.table.activated.emit(window.table.model().index(row, 0))
    assert wait_until(
        app, lambda: window.player.state == "playing" and window.player.position > 0.05
    ), window.errors


def test_timed_lyrics_follow_the_song_and_seek(app, window, tidal):
    loaded(app, window)
    window.sidebar.setCurrentRow(window.LYRICS)
    assert window.lyrics.list.note == "Play a track to see its lyrics."
    window.table.activated.emit(window.table.model().index(0, 0))
    assert wait_until(app, lambda: shown(window) == ["alpha", "bravo", "\u266a", "charlie"])
    assert window.lyrics.credit.text() == "Lyrics from TestWords"
    assert not window.play_all.isVisible()

    view = window.lyrics
    assert wait_until(app, lambda: view.current == 0), window.player.position
    assert wait_until(app, lambda: view.current == 1), window.player.position
    window.player.pause()

    view.list.itemClicked.emit(view.list.item(3))  # a jump while paused
    assert wait_until(app, lambda: 2.75 < (window.player.mpv.time_pos or 0) < 3.1)
    assert wait_until(app, lambda: view.current == 3)
    lit = [view.list.item(i).data(Qt.BackgroundRole) is not None for i in range(4)]
    assert lit == [False, False, False, True]
    view.list.itemClicked.emit(view.list.item(0))
    assert wait_until(app, lambda: view.current == 0)


def test_lyrics_change_with_the_track(app, window, tidal):
    loaded(app, window)
    play(app, window, 0)
    window.sidebar.setCurrentRow(window.LYRICS)  # opened in the middle of a song
    assert wait_until(app, lambda: len(shown(window)) == 4), window.fetch_errors

    window.player.next()
    assert wait_until(app, lambda: shown(window) == ["delta", "echo"]), window.fetch_errors
    assert window.lyrics.credit.text() == "Lyrics from TestWords \u00b7 not timed for this track"
    window.lyrics.list.itemClicked.emit(window.lyrics.list.item(1))  # no time to seek to

    window.player.next()
    missing = "TIDAL has no lyrics for this track."
    assert wait_until(app, lambda: window.lyrics.list.note == missing), window.fetch_errors
    assert shown(window) == []

    asked = [c for c in tidal.calls if c[1].endswith("/lyrics")]
    window.player.previous()
    assert wait_until(app, lambda: shown(window) == ["delta", "echo"])
    assert [c for c in tidal.calls if c[1].endswith("/lyrics")] == asked  # remembered


def test_lyrics_are_only_fetched_while_the_page_is_open(app, window, tidal):
    loaded(app, window)
    play(app, window, 0)
    assert not [c for c in tidal.calls if c[1].endswith("/lyrics")]
    QTest.keyClick(window, Qt.Key_L, Qt.ControlModifier)
    assert wait_until(app, lambda: len(shown(window)) == 4)
    window.sign_out()
    assert shown(window) == [] and window._lyrics == {}


# ---------------------------------------------------------------- playback settings


def greyed(table, row):
    return table.model().index(row, 0).data(Qt.ForegroundRole) is not None


def tooltip(table, row):
    return table.model().index(row, 0).data(Qt.ToolTipRole)


def activate(table, row):
    table.activated.emit(table.model().index(row, 0))


def queued(window):
    return [t.id for t in window.player.queue.items]


@pytest.fixture
def marked(tidal):
    """Track 2 carries the AI label and track 3 is explicit. Asked for before `window`."""
    tidal.marks = {2: {"ai": True}, 3: {"explicit": True}}
    return tidal


def test_the_ai_label_survives_the_library_parsing(app, marked, window):
    assert wait_until(app, lambda: rows(window.table) == 3)
    tracks = window.table.tracks_model.tracks
    assert [t.ai for t in tracks] == [False, True, False]
    assert [t.explicit for t in tracks] == [False, False, True]
    marked.album_marks = {"ai": True}
    window.sidebar.setCurrentRow(window.ALBUMS)
    assert wait_until(app, lambda: window.albums.count() == 1)
    assert window.albums.item(0).data(Qt.UserRole).ai is True


def test_content_filters_grey_out_and_skip(app, marked, window):
    assert wait_until(app, lambda: rows(window.table) == 3)
    assert not any(greyed(window.table, row) for row in range(3))
    window.set_option("ai", False)
    assert [greyed(window.table, row) for row in range(3)] == [False, True, False]
    assert "AI content is turned off" in tooltip(window.table, 1)
    window.play_all.click()
    assert queued(window) == [1, 3]

    window.set_option("explicit", False)
    assert queued(window) == [1]
    assert [greyed(window.table, row) for row in range(3)] == [False, True, True]
    window.player.stop()
    activate(window.table, 1)  # asking for a filtered track says why, and plays nothing
    assert window.player.state == "stopped" and queued(window) == [1]
    assert any("AI content is turned off" in m for m in window.fetch_errors)
    menu = window.table.menu_for(1)
    assert [a.isEnabled() for a in menu.actions()][:2] == [False, False]

    window.set_option("ai", True)
    window.set_option("explicit", True)
    assert not any(greyed(window.table, row) for row in range(3))


def test_a_filtered_album_is_greyed(app, tidal, window):
    tidal.album_marks = {"explicit": True}
    assert wait_until(app, lambda: rows(window.table) == 3)
    window.sidebar.setCurrentRow(window.ALBUMS)
    assert wait_until(app, lambda: window.albums.count() == 1)
    item = window.albums.item(0)
    assert item.data(Qt.ForegroundRole) is None
    window.set_option("explicit", False)
    assert item.data(Qt.ForegroundRole) is not None
    assert "explicit content is turned off" in item.toolTip()
    window.set_option("explicit", True)
    assert item.data(Qt.ForegroundRole) is None


def test_blocking_the_playing_track_moves_on(app, window, tidal):
    loaded(app, window)
    activate(window.table, 0)
    assert wait_until(app, lambda: window.player.state == "playing")
    pick(window.table.menu_for(0), "Block track")
    assert wait_until(app, lambda: tidal.blocks["tracks"] == [1]), window.fetch_errors
    assert wait_until(app, lambda: window.player.queue.current.id == 2
                      and window.player.state == "playing"), window.errors
    assert queued(window) == [2, 3] and greyed(window.table, 0)
    assert "you blocked this track" in tooltip(window.table, 0)

    pick(window.table.menu_for(0), "Unblock track")
    assert wait_until(app, lambda: tidal.blocks["tracks"] == [] and not greyed(window.table, 0))


def test_block_an_artist_then_unblock_from_settings(app, window, tidal):
    loaded(app, window)
    activate(window.table, 0)
    assert wait_until(app, lambda: window.player.state == "playing")
    pick(window.table.menu_for(1), "Block artist: Test Artist")
    assert wait_until(app, lambda: tidal.blocks["artists"] == [7]), window.fetch_errors
    assert wait_until(app, lambda: window.player.state == "stopped" and not queued(window))
    assert window.bar.title.text() == "Nothing playing" and not window.bar.heart.isEnabled()
    assert all(greyed(window.table, row) for row in range(3))
    window.play_all.click()
    assert window.player.state == "stopped"

    window.open_settings()
    dialog = window.settings_dialog
    assert [dialog.blocked.item(i).text() for i in range(dialog.blocked.count())] == [
        "Artist: Test Artist"
    ]
    assert not dialog.unblock.isEnabled()
    dialog.blocked.setCurrentRow(0)
    dialog.unblock.click()
    assert wait_until(app, lambda: tidal.blocks["artists"] == []), window.fetch_errors
    assert wait_until(app, lambda: dialog.blocked.count() == 0)
    assert not any(greyed(window.table, row) for row in range(3))
    dialog.reject()
    assert wait_until(app, lambda: window.settings_dialog is None)


def test_blocks_already_on_the_account_apply_at_sign_in(app, tmp_path, tidal):
    tidal.blocks["tracks"] = [2]
    for made in _window(app, tmp_path, tidal):
        assert wait_until(app, lambda: rows(made.table) == 3)
        assert wait_until(app, lambda: greyed(made.table, 1)), made.fetch_errors
        made.play_all.click()
        assert queued(made) == [1, 3]
        made.open_settings()
        assert made.settings_dialog.blocked.item(0).text() == "Track: Track 2 by Test Artist"
        made.settings_dialog.reject()
        made.sign_out()
        assert made.player.rules.blocked == {"artist": {}, "track": {}}


def test_a_refused_block_is_reported(app, window, tidal, monkeypatch):
    loaded(app, window)
    body = tidal.body
    monkeypatch.setattr(
        tidal, "body",
        lambda method, path, *rest: None if "/blocks/" in path else body(method, path, *rest),
    )
    before = len(window.fetch_errors)
    pick(window.table.menu_for(0), "Block track")
    assert wait_until(app, lambda: len(window.fetch_errors) > before)
    assert not greyed(window.table, 0) and not window.player.rules.blocked["track"]


def test_settings_dialog_applies_and_is_remembered(app, window):
    loaded(app, window)
    window.open_settings()
    dialog = window.settings_dialog
    dialog.normalize.setCurrentIndex(dialog.normalize.findData("album"))
    dialog.crossfade.setValue(6)
    dialog.autoplay.setChecked(True)
    dialog.explicit.setChecked(False)
    dialog.ai.setChecked(False)
    player = window.player
    assert (player.normalize, player.crossfade, player.autoplay) == ("album", 6, True)
    assert (player.rules.explicit, player.rules.ai) == (False, False)
    dialog.reject()
    window.settings.sync()

    # A fresh window reading the same file starts with the same choices.
    player.set_normalize("off")
    player.set_crossfade(0)
    player.set_autoplay(False)
    player.rules.explicit = player.rules.ai = True
    window.settings = QSettings(window.settings.fileName(), QSettings.IniFormat)
    window._restore_settings()
    assert (player.normalize, player.crossfade, player.autoplay) == ("album", 6, True)
    assert (player.rules.explicit, player.rules.ai) == (False, False)


def test_autoplay_carries_on_with_similar_tracks(app, window, tidal):
    loaded(app, window)
    tidal.marks = {4: {"explicit": True}}
    window.set_option("explicit", False)
    window.set_option("autoplay", True)
    activate(window.table, 2)  # the last track
    player = window.player
    assert wait_until(app, lambda: queued(window) == [1, 2, 3, 5]), window.errors
    assert wait_until(app, lambda: player.queue.current.id == 5 and player.position > 0.3, 15)
    assert ("GET", "tracks/3/radio") in tidal.calls and not window.errors


def test_next_at_the_end_uses_autoplay(app, window, tidal):
    loaded(app, window)
    window.player.autoplay = False
    activate(window.table, 2)
    assert wait_until(app, lambda: window.player.state == "playing")
    window.player.autoplay = True
    window.player.next()
    assert wait_until(app, lambda: window.player.state == "playing"
                      and window.player.queue.current.id == 4), window.errors


def test_autoplay_with_nothing_new_stops(app, window, tidal):
    loaded(app, window)
    tidal.radio = [1, 2, 3]
    window.set_option("autoplay", True)
    activate(window.table, 2)
    assert wait_until(app, lambda: window.player.state == "stopped", 15)
    assert sum(path.endswith("/radio") for _, path in tidal.calls) == 1
    assert any("nothing new" in m for m in window.fetch_errors)


def test_a_track_queued_while_autoplay_fetches_is_not_skipped(app, window, tidal):
    loaded(app, window)
    player = window.player
    held = []

    class Held:  # keeps the radio request until the test lets it go
        def run(self, work, ready, failed):
            held.append((work, ready))

    activate(window.table, 2)
    assert wait_until(app, lambda: player.state == "playing")
    player.autoplay = True
    tasks, player.tasks = player.tasks, Held()
    player.next()  # at the end of the queue, so this asks for similar tracks
    player.tasks = tasks
    assert player.state == "loading"
    player.enqueue(window.table.tracks_model.tracks[0])
    work, ready = held[0]
    ready(work())
    assert wait_until(app, lambda: player.state == "playing"), window.errors
    assert queued(window) == [1, 2, 3, 1, 4, 5] and player.queue.pos == 3


# ---------------------------------------------------------------- artists and history


def search(app, window, text="x"):
    window.search_box.setText(text)
    window.run_search()
    assert wait_until(app, lambda: window.found_artists.count() == 1), window.fetch_errors


def open_artist(app, window):
    window.open_artist(window.found_artists.item(0).data(Qt.UserRole))
    assert wait_until(app, lambda: rows(window.artist_tracks) == 2), window.fetch_errors


def searches(tidal):
    return tidal.calls.count(("GET", "search"))


def test_search_lists_artists_and_opens_their_page(app, window, tidal):
    loaded(app, window)
    search(app, window)
    assert window.results.tabText(1) == "Artists"
    assert window.found_artists.item(0).text() == "Test Artist"
    window.results.setCurrentIndex(1)
    assert not window.play_all.isVisible()

    window.found_artists.itemActivated.emit(window.found_artists.item(0))
    assert wait_until(app, lambda: rows(window.artist_tracks) == 2), window.fetch_errors
    assert window.heading.text() == "Test Artist" and window.sidebar.currentRow() == -1
    assert window.play_all.isVisible()
    assert window.artist_albums.count() == 1
    assert window.artist_singles.item(0).text().startswith("Test Single")
    window.play_all.click()
    assert queued(window) == [3, 1]
    assert wait_until(app, lambda: window.player.state == "playing"), window.errors
    assert window.artist_tracks.tracks_model.playing.id == 3

    window.artist_view.setCurrentIndex(1)
    assert not window.play_all.isVisible()
    window.artist_albums.itemActivated.emit(window.artist_albums.item(0))
    assert wait_until(app, lambda: rows(window.table) == 3), window.fetch_errors
    assert window.heading.text() == "Test Album"


def test_back_and_forward_retrace_the_way(app, window, tidal):
    loaded(app, window)
    assert not window.back_button.isEnabled() and not window.forward_button.isEnabled()
    search(app, window)
    window.results.setCurrentIndex(1)
    open_artist(app, window)
    window.artist_view.setCurrentIndex(1)
    window.open_collection(window.artist_albums.item(0).data(Qt.UserRole))
    assert wait_until(app, lambda: rows(window.table) == 3)

    asked = len(tidal.calls)
    window.back_button.click()
    assert window.heading.text() == "Test Artist" and window.artist_view.currentIndex() == 1
    assert window.artist_albums.count() == 1
    window.back_button.click()
    assert window.heading.text() == "Results for \u201cx\u201d"
    assert window.results.currentIndex() == 1 and window.found_artists.count() == 1
    assert window.sidebar.currentRow() == window.SEARCH
    assert not [c for c in tidal.calls[asked:] if c[1].startswith(("search", "artists/"))]
    window.back_button.click()
    assert window.heading.text() == "Liked tracks" and window.sidebar.currentRow() == window.LIKED
    assert not window.back_button.isEnabled()
    assert wait_until(app, lambda: rows(window.table) == 3)

    for expected in ("Results for \u201cx\u201d", "Test Artist", "Test Album"):
        window.forward_button.click()
        assert window.heading.text() == expected
    assert wait_until(app, lambda: rows(window.table) == 3)
    assert not window.forward_button.isEnabled()

    window.back_button.click()
    window.sidebar.setCurrentRow(window.QUEUE)  # turning off drops the way forward
    assert not window.forward_button.isEnabled()
    window.back_button.click()
    assert window.heading.text() == "Test Artist"


def test_the_sidebar_returns_to_the_last_search(app, window, tidal):
    loaded(app, window)
    search(app, window)
    window.sidebar.setCurrentRow(window.QUEUE)
    window.sidebar.setCurrentRow(window.SEARCH)
    assert window.heading.text() == "Results for \u201cx\u201d" and searches(tidal) == 1
    window.run_search()  # pressing Enter asks again, without adding a step
    assert wait_until(app, lambda: searches(tidal) == 2 and window.found_artists.count() == 1)
    window.back_button.click()
    assert window.heading.text() == "Queue"


def test_leaving_before_a_page_arrives(app, window, tidal):
    loaded(app, window)
    search(app, window)
    window.open_artist(window.found_artists.item(0).data(Qt.UserRole))
    window.go_back()
    wait_until(app, lambda: False, 0.5)
    assert window.heading.text() == "Results for \u201cx\u201d"
    assert window.views.currentWidget() is window.results
    window.go_forward()
    assert wait_until(app, lambda: rows(window.artist_tracks) == 2), window.fetch_errors


def test_going_back_restores_the_scroll_position(app, window, tidal):
    tidal.liked["tracks"] = list(range(1, 90))
    tidal.releases = 40
    assert wait_until(app, lambda: rows(window.table) == 3)
    window.sidebar.setCurrentRow(window.ALBUMS)
    window.sidebar.setCurrentRow(window.LIKED)
    assert wait_until(app, lambda: rows(window.table) == 89), window.fetch_errors
    bar = window.table.verticalScrollBar()
    bar.setValue(30)
    search(app, window)
    window.go_back()
    assert wait_until(app, lambda: rows(window.table) == 89 and bar.value() == 30), bar.value()

    window.go_forward()
    open_artist(app, window)
    window.artist_view.setCurrentIndex(1)
    grid = window.artist_albums
    assert wait_until(app, lambda: grid.verticalScrollBar().maximum() > 200)
    grid.verticalScrollBar().setValue(200)
    window.open_collection(grid.item(20).data(Qt.UserRole))
    window.go_back()
    assert window.heading.text() == "Test Artist"
    assert wait_until(app, lambda: grid.verticalScrollBar().value() == 200), (
        grid.verticalScrollBar().value()
    )


def test_keys_and_mouse_buttons_move_through_history(app, window, tidal):
    loaded(app, window)
    window.sidebar.setCurrentRow(window.QUEUE)
    QTest.mouseClick(window.queue_table.viewport(), Qt.BackButton)
    assert window.heading.text() == "Liked tracks"
    assert wait_until(app, lambda: rows(window.table) == 3)
    QTest.mouseClick(window.table.viewport(), Qt.ForwardButton)
    assert window.heading.text() == "Queue"
    window.queue_table.setFocus()
    QTest.keyClick(window.queue_table, Qt.Key_Left, Qt.AltModifier)
    assert window.heading.text() == "Liked tracks"
    QTest.keyClick(window.table, Qt.Key_Right, Qt.AltModifier)
    assert window.heading.text() == "Queue"
    window.hide()  # a window that is gone must stop watching other widgets
    QTest.mouseClick(window.queue_table.viewport(), Qt.BackButton)
    assert window.heading.text() == "Queue"
    window.show()
    QTest.mouseClick(window.queue_table.viewport(), Qt.BackButton)
    assert window.heading.text() == "Liked tracks"


def test_blocking_an_artist_from_the_search_results(app, window, tidal):
    loaded(app, window)
    search(app, window)
    artist = window.found_artists.item(0).data(Qt.UserRole)
    pick(window.artist_menu(artist), "Block artist")
    assert wait_until(app, lambda: tidal.blocks["artists"] == [7]), window.fetch_errors
    item = window.found_artists.item(0)
    assert wait_until(app, lambda: item.data(Qt.ForegroundRole) is not None)
    assert "you blocked Test Artist" in item.toolTip()
    pick(window.artist_menu(artist), "Unblock artist")
    assert wait_until(app, lambda: tidal.blocks["artists"] == [])
    assert wait_until(app, lambda: item.data(Qt.ForegroundRole) is None)


def test_a_deleted_playlist_leaves_the_history(app, window, tidal):
    loaded(app, window)
    open_list(app, window, "mine")
    window.confirm_delete = lambda name: True
    window.delete_button.click()
    assert wait_until(app, lambda: "mine" not in tidal.lists), window.fetch_errors
    assert wait_until(app, lambda: window.views.currentWidget() is window.playlists)
    window.go_back()  # past where the playlist was, straight to the start
    assert window.heading.text() == "Liked tracks" and not window.back_button.isEnabled()


def test_signing_out_clears_the_history(app, window, tidal):
    loaded(app, window)
    search(app, window)
    window.sign_out()
    assert not window.back_button.isEnabled() and window.search_box.text() == ""
    window.go_back()
    assert window.stack.currentWidget() is window.login
    assert window.found_artists.count() == 0


def test_context_menus_are_freed_once_closed(app, window):
    loaded(app, window)
    closer = QTimer()  # stands in for the user dismissing each menu
    closer.timeout.connect(lambda: app.activePopupWidget() and app.activePopupWidget().close())
    closer.start(20)
    table = window.table
    for _ in range(3):
        table._menu(table.visualRect(table.model().index(0, 0)).center())
    closer.stop()
    app.sendPostedEvents(None, QEvent.Type.DeferredDelete)
    assert table.findChildren(QMenu, "", Qt.FindDirectChildrenOnly) == []


def listed(window):
    return [t.id for t in window.table.visible_tracks()]


def test_track_radio_lists_the_track_and_similar_ones(app, window, tidal):
    loaded(app, window)
    seed = window.table.visible_tracks()[0]
    tidal.radio = [seed.id, 4, 5]  # TIDAL may list the track itself
    pick(window.table.menu_for(0), "Go to track radio")
    assert wait_until(app, lambda: listed(window) == [seed.id, 4, 5]), window.fetch_errors
    assert window.heading.text() == f"Radio for \u201c{seed.name}\u201d"
    assert window.play_all.isVisible() and not window.like_button.isVisible()
    window.play_all.click()
    assert wait_until(app, lambda: window.player.state == "playing"), window.errors
    assert queued(window) == [seed.id, 4, 5]
    window.go_back()
    assert window.heading.text() == "Liked tracks"
    window.go_forward()
    assert listed(window) == [seed.id, 4, 5]  # kept, not fetched again
    assert tidal.calls.count(("GET", f"tracks/{seed.id}/radio")) == 1


def test_the_radio_button_is_for_the_playing_track(app, window, tidal):
    loaded(app, window)
    assert not window.bar.radio.isEnabled()
    activate(window.table, 1)
    assert wait_until(app, lambda: window.player.state == "playing"), window.errors
    playing = window.player.queue.current
    window.bar.radio.click()
    assert window.heading.text() == f"Radio for \u201c{playing.name}\u201d"
    assert wait_until(app, lambda: listed(window)[:1] == [playing.id] and rows(window.table) > 1)
    window.sidebar.setCurrentRow(window.QUEUE)
    assert "Go to track radio" in labels(window.queue_table.menu_for(0))


def test_a_track_without_a_radio_says_so(app, window, tidal):
    loaded(app, window)
    tidal.radio = None
    pick(window.table.menu_for(0), "Go to track radio")
    note = "TIDAL has no radio for this track."
    assert wait_until(app, lambda: window.table.note == note), window.fetch_errors
    assert rows(window.table) == 0 and not window.play_all.isVisible()


def test_go_to_artist_from_a_track_and_an_album(app, window, tidal):
    loaded(app, window)
    pick(window.table.menu_for(0), "Go to artist")
    assert window.heading.text() == "Test Artist"
    assert wait_until(app, lambda: rows(window.artist_tracks) == 2), window.fetch_errors
    album = window.artist_albums.item(0).data(Qt.UserRole)
    assert "Go to artist" in labels(window.grid_menu(album))
    window.go_back()
    assert window.heading.text() == "Liked tracks"


def test_go_to_one_of_several_artists(app, window, tidal):
    loaded(app, window)
    guest = {"id": 8, "name": "Guest & Co", "type": "FEATURED", "picture": None}
    for n in (1, 2, 3):
        tidal.marks[n] = {"artists": [ARTIST, guest]}
    window.sidebar.setCurrentRow(window.ALBUMS)
    window.sidebar.setCurrentRow(window.LIKED)  # fetch the marked tracks
    assert wait_until(app, lambda: rows(window.table) == 3
                      and cell(window.table, 0, 1) == "Test Artist, Guest & Co"), window.fetch_errors
    menu = window.table.menu_for(0)
    names = submenu(menu, "Go to artist")
    assert labels(names) == ["Test Artist", "Guest && Co"]
    pick(menu, "Go to artist", "Guest && Co")
    assert window.heading.text() == "Guest & Co"
    note = "No tracks found."
    assert wait_until(app, lambda: window.artist_tracks.note == note), window.fetch_errors
