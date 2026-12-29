"""The real Player, libmpv, and manifest parsing against local FLAC streams."""

import array
import math
import socket
import time

import pytest
from conftest import FakeTrack, bts_stream, dash_stream, pcm, wait_until

from slackwater.catalog import ProtectedStream, Streams, segmented_url
from slackwater.player import Player, pipewire_running
from slackwater.tasks import Tasks


@pytest.fixture
def make_player(app, tmp_path):
    made = []

    def make(**options):
        streams = Streams(schemes=("http://",))
        options.setdefault("ao", "null")
        player = Player(streams, Tasks(), **options)
        player.errors, player.seen = [], []
        player.error.connect(player.errors.append)
        player.track_changed.connect(lambda t: player.seen.append(t.id))
        made.append(player)
        return player

    yield make
    for player in made:
        player.shutdown()


def render(app, make_player, tmp_path, tracks):
    """Play tracks into a WAV file with a gapless hand-over, and return its samples."""
    out = tmp_path / "out.wav"
    player = make_player(ao="pcm", ao_pcm_file=str(out), ao_pcm_waveheader=True)
    original = player._loadfile

    def paused_load(url, mode, *rest, **kw):
        if mode == "replace":
            player.mpv.pause = True  # hold until the next track is queued
        return original(url, mode, *rest, **kw)

    player._loadfile = paused_load
    player.play_tracks(tracks)
    assert wait_until(app, lambda: player.state == "playing")
    if len(tracks) > 1:
        assert wait_until(app, lambda: player._next is not None)
    player.mpv.pause = False
    assert wait_until(app, lambda: player.state == "stopped"), player.errors
    assert not player.errors
    playable_path = out
    player.shutdown()
    return pcm(playable_path)


def test_hires_dash_is_bit_exact(app, make_player, tmp_path, media):
    track = FakeTrack(1, {"*": dash_stream(1, media.mpd_a)})
    assert render(app, make_player, tmp_path, [track]) == pcm(media.hires_a)


def test_cd_quality_direct_url_is_bit_exact(app, make_player, tmp_path, media):
    track = FakeTrack(1, {"*": bts_stream(1, f"{media.base}/cd.flac")})
    assert render(app, make_player, tmp_path, [track]) == pcm(media.cd)


def test_two_tracks_join_without_a_gap(app, make_player, tmp_path, media):
    tracks = [
        FakeTrack(1, {"*": dash_stream(1, media.mpd_a)}),
        FakeTrack(2, {"*": dash_stream(2, media.mpd_b)}),
    ]
    assert render(app, make_player, tmp_path, tracks) == pcm(media.hires_a) + pcm(media.hires_b)


@pytest.mark.parametrize("target, early", [(1.37, False), (2.0, False), (3.2, False), (2.5, True)])
def test_seeking_in_hires_lands_on_the_right_sample(
    app, make_player, tmp_path, media, target, early
):
    out = tmp_path / "out.wav"
    player = make_player(ao="pcm", ao_pcm_file=str(out), ao_pcm_waveheader=True)
    original = player._loadfile

    def paused_load(url, mode, *rest, **kw):
        player.mpv.pause = True
        return original(url, mode, *rest, **kw)

    player._loadfile = paused_load
    player.play_tracks([FakeTrack(1, {"*": dash_stream(1, media.mpd_a)})])
    assert wait_until(app, lambda: player.state == "playing")
    if not early:  # otherwise seek while mpv is still opening the file
        assert wait_until(app, lambda: player._deck.loaded == player._entry)
    player.seek(target)
    assert wait_until(app, lambda: player._deck.loaded == player._entry)
    assert wait_until(app, lambda: abs((player.mpv.time_pos or 0) - target) < 0.05)
    assert abs(player.position - target) < 0.05
    player.mpv.pause = False
    assert wait_until(app, lambda: player.state == "stopped"), player.errors
    player.shutdown()
    played, whole = pcm(out), pcm(media.hires_a)
    assert whole.endswith(played)
    assert abs((len(whole) - len(played)) / 8 / 96000 - target) < 0.01


def test_segment_list_keeps_every_segment_with_its_own_length():
    mpd = (
        "<?xml version='1.0' encoding='UTF-8'?>"
        '<MPD xmlns="urn:mpeg:dash:schema:mpd:2011"><Period><AdaptationSet><Representation>'
        '<SegmentTemplate timescale="1000"><SegmentTimeline>'
        '<S d="4000" r="1"/><S d="1500"/>'
        "</SegmentTimeline></SegmentTemplate>"
        "</Representation></AdaptationSet></Period></MPD>"
    )
    urls = [f"https://h/{i}.mp4?t=a;b,c" for i in range(4)]
    q = [f"%{len(u)}%{u}" for u in urls]
    assert segmented_url(mpd, urls) == (
        f"edl://!mp4_dash,init={q[0]};{q[1]},length=4.000000;"
        f"{q[2]},length=4.000000;{q[3]},length=1.500000"
    )
    with pytest.raises(ValueError):
        segmented_url(mpd, urls[:-1])


def cd_tracks(media, count, seconds=4):
    return [
        FakeTrack(i, {"*": bts_stream(i, f"{media.base}/cd.flac")}, duration=seconds)
        for i in range(1, count + 1)
    ]


def test_queue_advances_by_itself_then_stops(app, make_player, media):
    player = make_player()
    player.play_tracks(cd_tracks(media, 3))
    advanced = []
    original = player._advance
    player._advance = lambda: (advanced.append(1), original())
    assert wait_until(app, lambda: player.state == "stopped" and len(player.seen) == 3, 40)
    assert player.seen == [1, 2, 3]
    assert len(advanced) == 2  # both hand-overs used the prefetched entry


def test_skip_pause_seek_and_previous(app, make_player, media):
    player = make_player()
    player.play_tracks(cd_tracks(media, 3))
    assert wait_until(app, lambda: player.state == "playing" and player.position > 0.2)
    player.pause()
    assert player.state == "paused"
    player.seek(3.2)
    assert wait_until(app, lambda: abs(player.position - 3.2) < 0.3)
    player.previous()  # past three seconds, so this restarts the track
    assert wait_until(app, lambda: player.position < 0.5)
    assert player.queue.pos == 0
    player.play()
    player.next()
    assert wait_until(app, lambda: player.state == "playing" and player.queue.pos == 1)
    player.previous()
    assert wait_until(app, lambda: player.state == "playing" and player.queue.pos == 0)


def test_queue_edits_replace_the_prefetched_track(app, make_player, media):
    player = make_player()
    tracks = cd_tracks(media, 3)
    player.play_tracks(tracks[:2])
    assert wait_until(app, lambda: player._next is not None)
    player.enqueue(tracks[2], play_next=True)
    assert player._next is None
    assert wait_until(app, lambda: player.state == "stopped" and len(player.seen) == 3, 40)
    assert player.seen == [1, 3, 2]


def test_repeat_one_replays(app, make_player, media):
    player = make_player()
    player.set_repeat("one")
    player.play_tracks(cd_tracks(media, 2))
    assert wait_until(app, lambda: len(player.seen) >= 3, 40)
    assert set(player.seen) == {1}


def test_pause_while_loading_cancels(app, make_player, media):
    player = make_player()
    player.play_tracks(cd_tracks(media, 1))
    assert player.state == "loading"
    player.pause()
    assert not wait_until(app, lambda: player.state == "playing", 1)


def test_protected_stream_is_refused_and_skipped(app, make_player, media):
    locked = FakeTrack(1, {"*": bts_stream(1, f"{media.base}/cd.flac", encryption="OLD_AES")})
    player = make_player()
    player.play_tracks([locked, *cd_tracks(media, 2)[1:]])
    assert wait_until(app, lambda: player.state == "playing" and player.queue.pos == 1)
    assert "DRM" in player.errors[0]


def test_widevine_dash_is_refused(media, tmp_path):
    mpd = media.mpd_a.replace("<Representation", "<ContentProtection/><Representation")
    with pytest.raises(ProtectedStream):
        Streams(("http://",)).resolve(FakeTrack(1, {"*": dash_stream(1, mpd)}))


def test_unexpected_address_is_refused(tmp_path):
    track = FakeTrack(1, {"*": bts_stream(1, "file:///etc/hostname")})
    with pytest.raises(ValueError):
        Streams().resolve(track)


def test_aac_answer_to_hires_request_retries_lossless(media, tmp_path):
    track = FakeTrack(
        1,
        {
            "HI_RES_LOSSLESS": bts_stream(1, f"{media.base}/cd.flac", "mp4a.40.2", "HIGH"),
            "LOSSLESS": bts_stream(1, f"{media.base}/cd.flac"),
        },
    )
    playable = Streams(("http://",)).resolve(track)
    assert track.requests == ["HI_RES_LOSSLESS", "LOSSLESS"]
    assert playable.lossless and playable.describe() == "FLAC 16-bit / 44.1 kHz"


def test_dead_stream_retries_once_then_moves_on(app, make_player, media):
    dead = FakeTrack(1, {"*": bts_stream(1, f"{media.base}/missing.flac")})
    player = make_player()
    player.play_tracks([dead, *cd_tracks(media, 2)[1:]])
    assert wait_until(app, lambda: player.queue.pos == 1 and player.state == "playing", 30)
    assert len(dead.requests) == 2
    assert player.errors


class FailsFirst(FakeTrack):
    """Hands out a broken stream the first `times` times, then a good one."""

    def __init__(self, ident, broken, good, times):
        super().__init__(ident, {"*": good}, duration=10)
        self.broken, self.times = broken, times

    def get_stream(self):
        good = super().get_stream()
        return self.broken if len(self.requests) <= self.times else good


def lost_middle_piece(media):
    """The 10 second stream, with the fourth piece missing from the server."""
    mpd = media.mpd_long.replace("seg-$Number$", "gone-$Number$")
    folder = media.root / "long_dash"
    for number in (1, 2, 3, 5, 6, 7, 8, 9, 10, 11):
        source, copy = folder / f"seg-{number}.mp4", folder / f"gone-{number}.mp4"
        if source.exists():
            copy.write_bytes(source.read_bytes())
    return dash_stream(1, mpd)


def test_a_lost_piece_reloads_the_same_track_where_it_stopped(app, make_player, media):
    good = dash_stream(1, media.mpd_long)
    track = FailsFirst(1, lost_middle_piece(media), good, times=1)
    player = make_player()
    starts = []
    original = player._load_current

    def load(start_at=0.0, retry=False):
        starts.append(start_at)
        original(start_at=start_at, retry=retry)

    player._load_current = load
    player.play_tracks([track, *cd_tracks(media, 2)[1:]])
    assert wait_until(app, lambda: player.queue.pos == 1, 40), (starts, player.errors)
    assert len(track.requests) == 2
    assert not player.errors
    assert 2.0 < starts[1] < 4.0, starts  # resumed, instead of starting over


def test_a_piece_that_stays_lost_is_reported(app, make_player, media):
    broken = lost_middle_piece(media)
    track = FailsFirst(1, broken, broken, times=99)
    player = make_player()
    player.play_tracks([track, *cd_tracks(media, 2)[1:]])
    assert wait_until(app, lambda: player.queue.pos == 1, 40), player.errors
    assert len(track.requests) == 2
    assert player.errors


def test_offline_stops_instead_of_racing_through_the_queue(app, make_player, media):
    import requests

    offline = [FakeTrack(i, {"*": requests.ConnectionError()}) for i in range(1, 5)]
    player = make_player()
    player.play_tracks(offline)
    assert wait_until(app, lambda: player.state == "stopped")
    assert player.queue.pos == 0 and len(player.errors) == 1


def test_long_pause_fetches_a_fresh_address(app, make_player, media):
    player = make_player()
    tracks = cd_tracks(media, 1)
    player.play_tracks(tracks)
    assert wait_until(app, lambda: player.position > 1)
    player.pause()
    player._paused_at -= 3600
    player.play()
    assert wait_until(app, lambda: player.state == "playing" and player.position > 0.9)
    assert len(tracks[0].requests) >= 2


# ---------------------------------------------------------------- normalization


def gains(track_db, album_db):
    return dict(
        trackReplayGain=track_db, trackPeakAmplitude=0.9,
        albumReplayGain=album_db, albumPeakAmplitude=0.9,
    )


def level(samples: bytes) -> float:
    values = array.array("i", samples)
    return math.sqrt(sum(float(v) * v for v in values) / len(values))


def test_normalizing_turns_each_track_down_exactly_at_the_join(app, make_player, tmp_path, media):
    out = tmp_path / "out.wav"
    player = make_player(ao="pcm", ao_pcm_file=str(out), ao_pcm_waveheader=True)
    original = player._loadfile

    def paused_load(url, mode, *rest, **kw):
        if mode == "replace":
            player.mpv.pause = True
        return original(url, mode, *rest, **kw)

    player._loadfile = paused_load
    player.set_normalize("track")
    player.play_tracks([
        FakeTrack(1, {"*": bts_stream(1, f"{media.base}/cd.flac", **gains(-10, -20))}),
        FakeTrack(2, {"*": bts_stream(2, f"{media.base}/cd.flac", **gains(-16, -20))}),
    ])
    assert wait_until(app, lambda: player._next is not None)
    player.mpv.pause = False
    assert wait_until(app, lambda: player.state == "stopped"), player.errors
    player.shutdown()
    played, source = pcm(out), pcm(media.cd)
    assert len(played) == 2 * len(source)
    # -10 and -16 dB as measured, plus the 4 dB the web player adds.
    for half, expected in ((played[: len(source)], -6), (played[len(source) :], -12)):
        assert 20 * math.log10(level(half) / level(source)) == pytest.approx(expected, abs=0.05)


def test_changing_normalization_acts_on_the_playing_track(app, make_player, media):
    player = make_player()
    stream = bts_stream(1, f"{media.base}/long.flac", **gains(-10, -13))
    player.play_tracks([FakeTrack(1, {"*": stream}, duration=10)])
    assert wait_until(app, lambda: player.state == "playing" and player.position > 0.2)
    for mode, expected in (("album", -9), ("track", -6), ("off", 0)):
        player.set_normalize(mode)
        assert wait_until(app, lambda: abs(player.mpv.replaygain_fallback - expected) < 0.01)


# ---------------------------------------------------------------- crossfade


def settled(player):
    """One deck playing at the user's volume, and the other one idle."""
    return (
        not player._fading
        and player.mpv.volume == pytest.approx(80)
        and (player._spare is None or player._next is not None or player._spare.mpv.idle_active)
    )


def test_crossfade_overlaps_the_two_tracks(app, make_player, media):
    player = make_player()
    player.set_volume(80)
    player.set_crossfade(2)
    player.play_tracks(cd_tracks(media, 2))
    first = player.mpv
    assert wait_until(app, lambda: player._fading, 10), player.errors
    second = player.mpv
    assert second is not first and player.queue.pos == 1 and player.seen == [1, 2]
    seen = []

    def watch():
        if player._fading and not first.idle_active:
            seen.append((first.time_pos, second.time_pos, first.volume, second.volume))
        return not player._fading

    assert wait_until(app, watch, 10)
    both = [s for s in seen if s[0] is not None and s[1] is not None]
    assert both[-1][0] > both[0][0] and both[-1][1] > both[0][1]  # both were running
    assert both[0][2] > both[-1][2] and both[0][3] < both[-1][3]  # one fell, one rose
    assert all(0 <= s[2] <= 80.001 and 0 <= s[3] <= 80.001 for s in both)
    assert settled(player) and first.idle_active
    assert wait_until(app, lambda: player.state == "stopped", 10)
    assert not player.errors and player.mpv.volume == pytest.approx(80)


def test_crossfade_fades_when_the_volume_was_never_touched(app, make_player, media):
    player = make_player()
    player.set_crossfade(2)
    player.play_tracks(cd_tracks(media, 2))
    first = player.mpv
    assert wait_until(app, lambda: player._fading and 0.6 < player.position < 1.4, 10)
    assert first.volume < 99 and player.mpv.volume < 99


def test_crossfade_keeps_going_from_deck_to_deck(app, make_player, media):
    player = make_player()
    player.set_crossfade(2)
    tracks = [
        FakeTrack(1, {"*": dash_stream(1, media.mpd_a)}),
        FakeTrack(2, {"*": dash_stream(2, media.mpd_b)}),
        FakeTrack(3, {"*": bts_stream(3, f"{media.base}/cd.flac")}),
    ]
    started = time.monotonic()
    player.play_tracks(tracks)
    assert wait_until(app, lambda: player.state == "stopped" and len(player.seen) == 3, 30)
    assert player.seen == [1, 2, 3] and not player.errors
    assert time.monotonic() - started < 10.5  # 12 s of audio, less two 2 s overlaps


def test_pausing_and_seeking_during_a_crossfade(app, make_player, media):
    player = make_player()
    player.set_volume(80)
    player.set_crossfade(2)
    player.play_tracks(cd_tracks(media, 2))
    first = player.mpv
    assert wait_until(app, lambda: player._fading and player.position > 0.3, 10)
    player.pause()
    assert first.pause and player.mpv.pause
    wait_until(app, lambda: False, 0.3)  # let both outputs come to rest
    stopped_at = (first.time_pos, player.mpv.time_pos)
    wait_until(app, lambda: False, 0.5)
    assert (first.time_pos, player.mpv.time_pos) == stopped_at
    player.play()
    assert not first.pause and not player.mpv.pause
    player.seek(1.0)
    assert not player._fading and player.mpv.volume == pytest.approx(80)
    assert wait_until(app, lambda: first.idle_active)
    assert player.queue.pos == 1 and player.state == "playing"


def test_skipping_during_a_crossfade_ends_it(app, make_player, media):
    player = make_player()
    player.set_volume(80)
    player.set_crossfade(2)
    player.play_tracks(cd_tracks(media, 4))
    first = player.mpv
    assert wait_until(app, lambda: player._fading, 10)
    player.next()
    assert not player._fading
    assert wait_until(app, lambda: player.state == "playing" and player.position > 0.3)
    assert player.queue.pos == 2 and player.mpv.volume == pytest.approx(80)
    # The old deck is silent: idle, or holding the next track paused.
    assert first is player._spare.mpv and (first.idle_active or first.pause)
    player.stop()
    assert all(deck.mpv.idle_active for deck in player._decks())


def test_turning_crossfade_off_goes_back_to_gapless(app, make_player, media):
    player = make_player()
    player.set_crossfade(2)
    player.play_tracks(cd_tracks(media, 2))
    assert wait_until(app, lambda: player._next is not None)
    assert player._next[0] is not player._deck
    player.set_crossfade(0)
    assert player._next is None
    assert wait_until(app, lambda: player._next is not None)
    assert player._next[0] is player._deck
    deck = player._deck
    assert wait_until(app, lambda: player.queue.pos == 1 and player.position > 0.3, 10)
    assert player._deck is deck and not player.errors


def test_crossfade_with_a_next_track_that_fails(app, make_player, media):
    player = make_player()
    player.set_crossfade(2)
    tracks = cd_tracks(media, 3)
    tracks[1] = FakeTrack(2, {"*": bts_stream(2, f"{media.base}/missing.flac")})
    player.play_tracks(tracks)
    assert wait_until(app, lambda: player.queue.pos == 2 and player.position > 0.3, 30)
    assert player.state == "playing" and player.errors  # said so, then carried on


def test_without_a_pipewire_server_its_driver_is_left_alone(app, tmp_path, monkeypatch):
    monkeypatch.delenv("PIPEWIRE_REMOTE", raising=False)
    monkeypatch.setenv("PIPEWIRE_RUNTIME_DIR", str(tmp_path))
    monkeypatch.setenv("XDG_RUNTIME_DIR", str(tmp_path))
    assert not pipewire_running()

    player = Player(Streams(("http://",)), Tasks())
    assert player.mpv.ao == [{"name": "pulse", "enabled": True, "params": {}},
                             {"name": "alsa", "enabled": True, "params": {}}]
    assert player.devices() == [("auto", "System default")]
    player.shutdown()

    with socket.socket(socket.AF_UNIX) as server:
        server.bind(str(tmp_path / "pipewire-0"))
        server.listen()
        assert pipewire_running()
