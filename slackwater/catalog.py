"""Library browsing and stream resolution on top of python-tidalapi.

Streaming only: nothing here saves audio, and DRM-protected streams are refused.
"""

import threading
from dataclasses import dataclass
from xml.etree import ElementTree

import tidalapi
from tidalapi.types import AlbumOrder, ItemOrder, OrderDirection

from . import lyrics

PAGE = 50
# tidalapi parses every playlist through one shared object, so load one list at a time.
_playlist_lock = threading.Lock()
QUALITIES = (
    ("HI_RES_LOSSLESS", "Hi-Res Lossless (up to 24-bit/192 kHz)"),
    ("LOSSLESS", "Lossless (16-bit/44.1 kHz)"),
    ("HIGH", "AAC 320 kbps"),
    ("LOW", "AAC 96 kbps"),
)


class ProtectedStream(Exception):
    """TIDAL sent a DRM-protected stream. This app does not play those."""


def _keep_ai_labels():
    """TIDAL marks AI tracks and albums with "ai". tidalapi drops the mark, so keep it."""
    for cls in (tidalapi.media.Media, tidalapi.album.Album):

        def parse(self, json_obj, *args, _original=cls.parse, **kwargs):
            self.ai = bool(json_obj.get("ai"))  # set first: parse returns a copy
            return _original(self, json_obj, *args, **kwargs)

        cls.parse = parse


_keep_ai_labels()


def _pages(total: int, fetch) -> list:
    """Fetch page by page. Errors propagate, so a partial list is never shown as whole."""
    items = []
    for offset in range(0, total, PAGE):
        items.extend(fetch(min(PAGE, total - offset), offset))
    return items


def liked_tracks(session) -> list:
    favorites = session.user.favorites
    return _pages(
        favorites.get_tracks_count(),
        lambda limit, offset: favorites.tracks(
            limit, offset, ItemOrder.Date, OrderDirection.Descending
        ),
    )


def liked_albums(session) -> list:
    favorites = session.user.favorites
    return _pages(
        favorites.get_albums_count(),
        lambda limit, offset: favorites.albums(
            limit, offset, AlbumOrder.DateAdded, OrderDirection.Descending
        ),
    )


def playlists(session) -> list:
    found, offset = [], 0
    with _playlist_lock:
        while True:
            page = session.user.playlist_and_favorite_playlists(offset=offset, limit=PAGE)
            found.extend(page)
            if len(page) < PAGE:
                return found
            offset += PAGE


def playlist_tracks(playlist) -> list:
    return _pages(
        playlist.get_tracks_count(),
        lambda limit, offset: playlist.tracks(limit=limit, offset=offset),
    )


def album_tracks(album) -> list:
    return list(album.tracks())


def track_radio(track) -> list:
    """TIDAL's "similar tracks" for one track, for autoplay."""
    try:
        return list(track.get_track_radio(limit=PAGE))
    except tidalapi.exceptions.MetadataNotAvailable:
        return []


def blocked(session, kind: str) -> dict:
    """The account's blocked artists or tracks, as {id: name}.

    tidalapi has no calls for blocks. These follow what other open source clients send.
    """
    found, offset = {}, 0
    while True:
        page = session.request.request(
            "GET",
            f"users/{session.user.id}/blocks/{kind}s",
            params={"limit": PAGE, "offset": offset},
        ).json()
        for entry in page["items"]:
            item = entry["item"]
            name = item.get("name") or item.get("title") or str(item["id"])
            if kind == "track" and item.get("artists"):
                name += " by " + ", ".join(a["name"] for a in item["artists"])
            found[str(item["id"])] = name
        offset += PAGE
        if not page["items"] or offset >= page["totalNumberOfItems"]:
            return found


def set_blocked(session, kind: str, ident, on: bool):
    path = f"users/{session.user.id}/blocks/{kind}s"
    if on:
        session.request.request("POST", path, data={f"{kind}Id": str(ident)})
    else:
        session.request.request("DELETE", f"{path}/{ident}")


def track_lyrics(track) -> lyrics.Lyrics | None:
    try:
        found = track.lyrics()
    except tidalapi.exceptions.MetadataNotAvailable:
        return None
    return lyrics.build(found.text, found.subtitles, found.provider, found.right_to_left)


def search(session, query: str) -> dict:
    return session.search(
        query,
        models=[
            tidalapi.media.Track,
            tidalapi.artist.Artist,
            tidalapi.album.Album,
            tidalapi.playlist.Playlist,
        ],
        limit=PAGE,
    )


def artist_page(artist) -> dict:
    """What an artist's page shows: popular tracks, albums, and shorter releases."""
    return {
        "tracks": list(artist.get_top_tracks(limit=PAGE)),
        "albums": list(artist.get_albums(limit=PAGE)),
        "singles": list(artist.get_ep_singles(limit=PAGE)),
    }


def segmented_url(mpd: str, urls: list[str]) -> str:
    """Describe TIDAL's DASH segments in mpv's own playlist form (EDL).

    mpv then joins the segments itself, so playback does not need FFmpeg's DASH
    reader, which some builds (Fedora's among them) leave out.

    urls is the initialisation segment followed by every media segment.
    """
    template = ElementTree.fromstring(mpd.strip().encode()).find(".//{*}SegmentTemplate")
    scale = int(template.get("timescale", "1"))
    durations = []
    for entry in template.findall("{*}SegmentTimeline/{*}S"):
        durations += [int(entry.get("d")) / scale] * (int(entry.get("r", "0")) + 1)
    init, segments = urls[0], urls[1:]
    if not segments or len(segments) != len(durations):
        raise ValueError("TIDAL sent a manifest this app cannot read")

    def quoted(url):  # length-prefixed, so no character in an address is special
        return f"%{len(url.encode())}%{url}"

    parts = [f"!mp4_dash,init={quoted(init)}"]
    parts += [f"{quoted(url)},length={length:.6f}" for url, length in zip(segments, durations)]
    return "edl://" + ";".join(parts)


@dataclass(frozen=True)
class Playable:
    url: str
    codec: str
    bit_depth: int | None
    sample_rate: int | None
    track_gain: float | None = None  # loudness correction in dB, as TIDAL measured it
    album_gain: float | None = None

    @property
    def lossless(self) -> bool:
        return self.codec in ("FLAC", "ALAC")

    def describe(self) -> str:
        if not self.lossless:
            return f"{self.codec} (lossy)"
        rate = f"{self.sample_rate / 1000:g} kHz" if self.sample_rate else "?"
        return f"{self.codec} {self.bit_depth}-bit / {rate}"


# TIDAL's numbers aim quieter than its own web player plays. This is the difference.
PREAMP_DB = 4.0


def normalizing_gain(playable: Playable, mode: str) -> float:
    """Decibels to play a track at. Never above zero, so nothing can clip."""
    if mode == "off":
        return 0.0
    gain = playable.track_gain
    if mode == "album" and playable.album_gain is not None:
        gain = playable.album_gain
    if gain is None:
        return 0.0
    return max(-40.0, min(0.0, gain + PREAMP_DB))


def _gain(value, peak) -> float | None:
    # tidalapi fills in 1.0 for both when TIDAL sent nothing.
    return None if value is None or (value == 1.0 and peak == 1.0) else float(value)


def _codec_name(value) -> str:
    return str(getattr(value, "value", value)).upper()


class Streams:
    """Turns a track into something mpv can open."""

    def __init__(self, schemes=("https://",)):
        self.schemes = schemes
        self.quality = "HI_RES_LOSSLESS"
        self._lock = threading.Lock()

    def _fetch(self, track, quality: str):
        track.session.config.quality = quality
        stream = track.get_stream()
        manifest = stream.get_stream_manifest()
        return stream, manifest

    def resolve(self, track) -> Playable:
        with self._lock:
            wanted = self.quality
            stream, manifest = self._fetch(track, wanted)
            codec = _codec_name(manifest.get_codecs())
            # TIDAL sometimes answers a hi-res request with AAC although a
            # 16-bit FLAC exists, so ask again for plain lossless.
            if wanted == "HI_RES_LOSSLESS" and codec not in ("FLAC", "ALAC"):
                retry_stream, retry_manifest = self._fetch(track, "LOSSLESS")
                retry_codec = _codec_name(retry_manifest.get_codecs())
                if retry_codec in ("FLAC", "ALAC"):
                    stream, manifest, codec = retry_stream, retry_manifest, retry_codec
            return self._materialize(stream, manifest, codec)

    def _materialize(self, stream, manifest, codec: str) -> Playable:
        urls = manifest.get_urls()
        if not urls or not all(u.startswith(self.schemes) for u in urls):
            raise ValueError("TIDAL returned an unexpected stream address")

        if stream.is_mpd:
            xml = stream.get_manifest_data()
            if "ContentProtection" in xml:
                raise ProtectedStream()
            url = segmented_url(xml, urls)
        else:
            encryption = getattr(manifest, "encryption_type", None)
            if manifest.is_encrypted or encryption not in (None, "", "NONE"):
                raise ProtectedStream()
            url = urls[0]

        lossless = codec in ("FLAC", "ALAC")
        sample_rate = manifest.sample_rate if stream.is_mpd else stream.sample_rate
        return Playable(
            url=url,
            codec=codec,
            bit_depth=stream.bit_depth if lossless else None,
            sample_rate=int(sample_rate) if sample_rate else None,
            track_gain=_gain(stream.track_replay_gain, stream.track_peak_amplitude),
            album_gain=_gain(stream.album_replay_gain, stream.album_peak_amplitude),
        )
