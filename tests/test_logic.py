"""Queue ordering, sign-in URL handling, and token storage."""

import datetime
import random
import stat
from types import SimpleNamespace

import keyring
import pytest
from keyring.backend import KeyringBackend

from slackwater import lyrics
from slackwater.auth import Account, TokenStore, is_redirect_url
from slackwater.catalog import Playable, normalizing_gain
from slackwater.history import LIMIT, History, Place
from slackwater.playqueue import PlayQueue
from slackwater.rules import Rules


class T:  # identity matters, so plain objects
    def __init__(self, n):
        self.id = n


def ids(queue):
    return [t.id for t in queue.items]


def test_shuffle_keeps_the_current_track_and_restores_order():
    tracks = [T(i) for i in range(10)]
    queue = PlayQueue(random.Random(1))
    queue.set(tracks, 4)
    queue.set_shuffle(True)
    assert queue.current.id == 4 and queue.pos == 0 and ids(queue) != list(range(10))
    queue.set_shuffle(False)
    assert ids(queue) == list(range(10)) and queue.current.id == 4


def test_repeat_modes():
    queue = PlayQueue()
    queue.set([T(0), T(1)], 1)
    assert queue.next_pos() is None
    queue.repeat = "all"
    assert queue.next_pos() == 0
    queue.repeat = "one"
    assert queue.next_pos() == 1 and queue.next_pos(auto=False) is None


def test_add_and_remove_with_duplicates():
    a, b, c = T("a"), T("b"), T("c")
    queue = PlayQueue(random.Random(2))
    queue.set([a, b], 0)
    queue.add(c, play_next=True)
    queue.add(a)
    assert ids(queue) == ["a", "c", "b", "a"]
    assert not queue.remove(0)  # playing
    assert queue.remove(2)
    queue.set_shuffle(True)
    queue.set_shuffle(False)
    assert ids(queue) == ["a", "c", "a"]


def test_empty_queue():
    queue = PlayQueue()
    queue.set([], None)
    queue.set_shuffle(True)
    assert queue.current is None and queue.next_pos() is None and queue.prev_pos() is None


@pytest.mark.parametrize(
    "url,good",
    [
        ("https://tidal.com/android/login/auth?code=abc&appMode=android", True),
        (" https://tidal.com/android/login/auth?code=abc ", True),
        ("https://tidal.com/android/login/auth", False),
        ("https://tidal.com.evil.example/android/login/auth?code=abc", False),
        ("http://tidal.com/android/login/auth?code=abc", False),
        ("hello", False),
        ("https://[", False),
    ],
)
def test_redirect_url(url, good):
    assert is_redirect_url(url) is good


class Memory(KeyringBackend):
    priority = 1
    broken = False

    def __init__(self):
        self.data = {}

    def get_password(self, service, user):
        if self.broken:
            raise RuntimeError("locked")
        return self.data.get((service, user))

    def set_password(self, service, user, value):
        if self.broken:
            raise RuntimeError("locked")
        self.data[(service, user)] = value

    def delete_password(self, service, user):
        del self.data[(service, user)]


@pytest.fixture
def ring():
    previous = keyring.get_keyring()
    backend = Memory()
    keyring.set_keyring(backend)
    yield backend
    keyring.set_keyring(previous)


def test_tokens_go_to_the_keyring(ring, tmp_path):
    store = TokenStore(tmp_path / "s.json")
    store.save({"access_token": "a"})
    assert store.load()["access_token"] == "a" and not store.fallback.exists()
    store.clear()
    assert store.load() is None


def test_private_file_when_the_keyring_fails_and_newest_wins(ring, tmp_path):
    store = TokenStore(tmp_path / "d" / "s.json")
    store.save({"access_token": "old"})
    ring.broken = True
    store.save({"access_token": "new"})
    assert store.where == "file"
    assert stat.S_IMODE(store.fallback.stat().st_mode) == 0o600
    ring.broken = False
    assert store.load()["access_token"] == "new"


def test_rotated_tokens_are_saved(ring, tmp_path):
    account = Account(TokenStore(tmp_path / "s.json"))
    session = account.session
    session.token_type, session.access_token, session.refresh_token = "Bearer", "a1", "r1"
    session.expiry_time = datetime.datetime.now(datetime.UTC)
    account.persist()
    session.access_token, session.refresh_token = "a2", "r2"
    account.persist()
    assert account.store.load()["refresh_token"] == "r2"
    account.logout()
    assert account.store.load() is None and account.session is not session


def test_login_link_uses_pkce(tmp_path):
    url = Account(TokenStore(tmp_path / "s.json")).login_url()
    assert url.startswith("https://login.tidal.com/authorize?")
    assert "code_challenge_method=S256" in url


def test_offline_restore_keeps_the_stored_sign_in(ring, tmp_path, monkeypatch):
    import requests

    account = Account(TokenStore(tmp_path / "s.json"))
    account.store.save({"token_type": "Bearer", "access_token": "a", "refresh_token": "r"})

    def offline(*args, **kwargs):
        raise requests.ConnectionError()

    monkeypatch.setattr(account.session.request_session, "request", offline)
    with pytest.raises(requests.ConnectionError):
        account.restore()
    assert account.store.load()["refresh_token"] == "r"


def test_timed_lyrics_are_parsed():
    words = lyrics.build(
        "plain",
        "[ar:Somebody]\n[offset:+500]\n[01:02.5] two\n[00:10.00][00:20:250] one\nstray\n[00:00.20]",
    )
    assert words.lines == ("", "one", "one", "two")
    assert words.times == (0.0, 9.5, 19.75, 62.0)
    assert words.synced
    assert [words.line_at(t) for t in (0, 9.4, 9.5, 100)] == [0, 0, 1, 3]


def test_untimed_and_missing_lyrics():
    words = lyrics.build("one\n\ntwo\n", "")
    assert words.lines == ("one", "", "two") and not words.synced
    assert words.line_at(5) == -1
    assert lyrics.build("", None) is None
    assert lyrics.build(None, "[ti:Only tags]") is None


# ---------------------------------------------------------------- playback settings


def item(ident, *artists, **flags):
    named = [SimpleNamespace(id=a, name=f"Artist {a}") for a in artists or (1,)]
    return SimpleNamespace(id=ident, artists=named, **flags)


def test_rules_say_why_something_is_held_back():
    rules = Rules()
    assert rules.why(item(5, explicit=True, ai=True)) is None  # everything allowed at first
    rules.explicit = rules.ai = False
    assert rules.why(item(5, explicit=True)) == "explicit content is turned off"
    assert rules.why(item(5, ai=True)) == "AI content is turned off"
    assert rules.why(item(5)) is None  # no labels at all
    rules.blocked = {"artist": {"9": "Nine"}, "track": {"5": "Five"}}
    assert rules.why(item(5)) == "you blocked this track"
    assert rules.why(item(5), "album") is None  # album 5 is a different thing
    assert rules.why(item(6, 1, 9)) == "you blocked Artist 9"  # as a featured artist too
    rules.reset_blocks()
    assert rules.why(item(6, 1, 9)) is None


@pytest.mark.parametrize(
    "start, gone, repeat, lost, following, current, left",
    [
        (1, "d", "none", False, True, "b", "abc"),
        (1, "a", "none", False, True, "b", "bcd"),
        (1, "b", "none", True, True, "c", "acd"),
        (1, "bc", "none", True, True, "d", "ad"),
        (3, "d", "none", True, False, "c", "abc"),
        (3, "d", "all", True, True, "a", "abc"),
        (0, "abcd", "all", True, False, None, ""),
    ],
)
def test_queue_keeps_its_place_when_entries_are_refused(
    start, gone, repeat, lost, following, current, left
):
    queue = PlayQueue()
    queue.repeat = repeat
    queue.set(list("abcd"), start)
    assert queue.keep(lambda t: t not in gone) == (lost, following)
    assert "".join(queue.items) == left and queue.current == current


def test_refused_entries_do_not_come_back_after_unshuffling():
    queue = PlayQueue(random.Random(3))
    queue.shuffle = True
    queue.set(list("abcdef"), 2)
    queue.keep(lambda t: t != "e")
    queue.set_shuffle(False)
    assert queue.items == list("abcdf") and queue.current == "c"


def test_normalizing_never_turns_anything_up():
    def playable(track, album=None):
        return Playable("u", "FLAC", 16, 44100, track_gain=track, album_gain=album)

    assert normalizing_gain(playable(-10.0, -8.0), "off") == 0
    assert normalizing_gain(playable(-10.0, -8.0), "track") == -6
    assert normalizing_gain(playable(-10.0, -8.0), "album") == -4
    assert normalizing_gain(playable(-10.0), "album") == -6  # no album figure
    assert normalizing_gain(playable(2.0), "track") == 0  # a quiet track stays as it is
    assert normalizing_gain(playable(None), "track") == 0
    assert normalizing_gain(playable(-90.0), "track") == -40


# ---------------------------------------------------------------- history


def places(history):
    return [p.target for p in history.places], history.at


def visit(*targets):
    history = History()
    for target in targets:
        history.visit(Place("section", target))
    return history


def test_history_moves_like_a_browser():
    history = visit(1, 2, 2, 3)
    assert places(history) == ([1, 2, 3], 2)  # staying put adds nothing
    assert history.back().target == 2 and history.back().target == 1
    assert history.back() is None and history.can_forward
    assert history.forward().target == 2
    history.visit(Place("section", 9))
    assert places(history) == ([1, 2, 9], 2) and not history.can_forward
    assert len(visit(*range(LIMIT + 20)).places) == LIMIT


@pytest.mark.parametrize(
    "steps_back, gone, left, at",
    [
        (0, 2, [1, 3], 1),  # behind us, and its neighbours then merge
        (1, 2, [1, 3], 0),  # we are on the copy that merges away
        (0, 1, [2, 3, 2], 2),  # the first step of all
        (3, 1, [2, 3, 2], 0),  # where we are
    ],
)
def test_history_forgets_places(steps_back, gone, left, at):
    history = visit(*([1, 2, 1, 3] if gone == 2 else [1, 2, 3, 2]))
    for _ in range(steps_back):
        history.back()
    history.forget(lambda place: place.target == gone)
    assert places(history) == (left, at)
