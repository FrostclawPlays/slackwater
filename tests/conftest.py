"""Fixtures: real FLAC audio served locally, described the way TIDAL describes it.

No TIDAL account or network is used. The manifests go through python-tidalapi's
real parsing code.
"""

import base64
import json
import os
import re
import subprocess
import sys
import threading
import time
import traceback
from functools import partial
from http.server import SimpleHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from types import SimpleNamespace

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import mpv
import pytest
from PySide6.QtCore import QtMsgType, qInstallMessageHandler
from PySide6.QtWidgets import QApplication
from tidalapi.media import Stream

SEG_SECONDS = 1


@pytest.fixture(scope="session")
def app():
    import locale

    application = QApplication.instance() or QApplication([])
    locale.setlocale(locale.LC_NUMERIC, "C")
    return application


@pytest.fixture(autouse=True)
def no_hidden_errors(monkeypatch):
    """Fail on errors that would only be printed: in Qt slots, paint events, and mpv callbacks."""
    errors = []

    def python_error(kind, value, trace):
        errors.append("".join(traceback.format_exception(kind, value, trace)))

    def qt_message(mode, _context, message):
        quiet = mode in (QtMsgType.QtDebugMsg, QtMsgType.QtInfoMsg)
        # The offscreen platform has no window manager, and says so.
        if not quiet and "This plugin does not support" not in message:
            errors.append(message)

    def mpv_warning(message, category=UserWarning, *_args, **_kwargs):
        if category is RuntimeWarning:
            errors.append(str(message))

    monkeypatch.setattr(sys, "excepthook", python_error)
    monkeypatch.setattr(threading, "excepthook", lambda args: python_error(*args[:3]))
    monkeypatch.setattr(mpv, "warn", mpv_warning)
    previous = qInstallMessageHandler(qt_message)
    yield
    qInstallMessageHandler(previous)
    assert not errors, "\n".join(errors)


def wait_until(app, condition, timeout=20):
    end = time.monotonic() + timeout
    while time.monotonic() < end:
        app.processEvents()
        if condition():
            return True
        time.sleep(0.005)
    return False


def ffmpeg(*args, cwd=None):
    subprocess.run(["ffmpeg", "-v", "error", "-y", *args], check=True, cwd=cwd)


def pcm(path) -> bytes:
    """Decode to 32-bit samples, so two files can be compared exactly."""
    return subprocess.run(
        ["ffmpeg", "-v", "error", "-i", str(path), "-f", "s32le", "-c:a", "pcm_s32le", "-"],
        check=True,
        capture_output=True,
    ).stdout


SIGNED = "Policy=eyJ.a1&amp;Signature=Zx~9-_.m4a&amp;Key-Pair-Id=K.1"


class QuietHandler(SimpleHTTPRequestHandler):
    """Serves byte ranges, as a CDN does. mpv cannot seek a stream without them."""

    def log_message(self, *args):
        pass

    def do_GET(self):
        wanted = re.fullmatch(r"bytes=(\d+)-(\d*)", self.headers.get("Range", ""))
        path = Path(self.translate_path(self.path))
        if not wanted or not path.is_file():
            return super().do_GET()
        data = path.read_bytes()
        start = int(wanted[1])
        body = data[start : int(wanted[2]) + 1 if wanted[2] else len(data)]
        self.send_response(206 if body else 416)
        self.send_header("Content-Range", f"bytes {start}-{start + len(body) - 1}/{len(data)}")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        try:
            self.wfile.write(body)
        except (BrokenPipeError, ConnectionResetError):
            pass  # mpv hangs up when it seeks elsewhere


@pytest.fixture(scope="session")
def media(tmp_path_factory):
    root = tmp_path_factory.mktemp("media")
    server = ThreadingHTTPServer(("127.0.0.1", 0), partial(QuietHandler, directory=str(root)))
    threading.Thread(target=server.serve_forever, daemon=True).start()
    base = f"http://127.0.0.1:{server.server_port}"

    def source(name, rate, fmt, seed, seconds=4):
        path = root / f"{name}.flac"
        ffmpeg(
            "-f", "lavfi", "-i", f"anoisesrc=r={rate}:d={seconds}:seed={seed}:a=0.5",
            "-ac", "2", "-sample_fmt", fmt, "-c:a", "flac", str(path),
        )
        return path

    def dash(name, src, rate):
        folder = root / name
        folder.mkdir()
        ffmpeg(
            "-i", str(src), "-c:a", "copy", "-f", "dash", "-strict", "experimental",
            "-seg_duration", str(SEG_SECONDS), "-use_template", "1", "-use_timeline", "1",
            "-init_seg_name", "init.mp4", "-media_seg_name", "seg-$Number$.mp4",
            "out.mpd", cwd=folder,
        )
        timeline = re.search(
            r"<SegmentTimeline>(.*?)</SegmentTimeline>", (folder / "out.mpd").read_text(), re.S
        ).group(1)
        timescale = re.search(r'timescale="(\d+)"', (folder / "out.mpd").read_text()).group(1)
        seconds = len(pcm(src)) / 8 / rate
        return (
            "<?xml version='1.0' encoding='UTF-8'?>"
            '<MPD xmlns="urn:mpeg:dash:schema:mpd:2011" '
            'profiles="urn:mpeg:dash:profile:isoff-main:2011" type="static" '
            f'minBufferTime="PT3.993S" mediaPresentationDuration="PT{seconds:.3f}S">'
            '<Period id="0"><AdaptationSet id="0" contentType="audio" mimeType="audio/mp4" '
            'segmentAlignment="true"><Representation id="0" codecs="flac" '
            f'bandwidth="2000000" audioSamplingRate="{rate}">'
            f'<SegmentTemplate timescale="{timescale}" '
            f'initialization="{base}/{name}/init.mp4?{SIGNED}" '
            f'media="{base}/{name}/seg-$Number$.mp4?{SIGNED}" startNumber="1">'
            f"<SegmentTimeline>{timeline}</SegmentTimeline></SegmentTemplate>"
            "</Representation></AdaptationSet></Period></MPD>"
        )

    hires_a = source("hires_a", 96000, "s32", 1)
    hires_b = source("hires_b", 96000, "s32", 2)
    cd = source("cd", 44100, "s16", 3)
    long = source("long", 96000, "s32", 4, seconds=10)

    yield SimpleNamespace(
        root=root,
        base=base,
        hires_a=hires_a,
        hires_b=hires_b,
        cd=cd,
        mpd_a=dash("a", hires_a, 96000),
        mpd_b=dash("b", hires_b, 96000),
        mpd_long=dash("long_dash", long, 96000),
    )
    server.shutdown()


def make_stream(track_id, quality, manifest_text, mime, bit_depth, sample_rate, **extra):
    return Stream().parse(
        {
            **extra,
            "trackId": track_id,
            "audioMode": "STEREO",
            "audioQuality": quality,
            "manifestMimeType": mime,
            "manifestHash": "x",
            "manifest": base64.b64encode(manifest_text.encode()).decode(),
            "bitDepth": bit_depth,
            "sampleRate": sample_rate,
        }
    )


def dash_stream(track_id, mpd):
    return make_stream(track_id, "HI_RES_LOSSLESS", mpd, "application/dash+xml", 24, 96000)


def bts_stream(track_id, url, codec="flac", quality="LOSSLESS", encryption="NONE", **extra):
    body = {"mimeType": "audio/flac", "codecs": codec, "encryptionType": encryption, "urls": [url]}
    if encryption != "NONE":
        body["keyId"] = "abc"
    return make_stream(
        track_id, quality, json.dumps(body), "application/vnd.tidal.bts", 16, 44100, **extra
    )


class FakeTrack:
    """Stands in for tidalapi.Track. `streams` maps quality to a Stream."""

    def __init__(self, ident, streams, name=None, duration=4):
        self.id = ident
        self.name = self.full_name = name or f"Track {ident}"
        self.duration = duration
        self.streams = streams
        self.requests = []
        self.available = True
        self.media_metadata_tags = ["LOSSLESS", "HIRES_LOSSLESS"]
        self.artists = [SimpleNamespace(name="Test Artist")]
        self.album = SimpleNamespace(
            id=1, name="Test Album", artist=self.artists[0], image=lambda size: ""
        )
        self.session = SimpleNamespace(config=SimpleNamespace(quality=""))

    def get_stream(self):
        quality = self.session.config.quality
        self.requests.append(quality)
        stream = self.streams.get(quality) or self.streams["*"]
        if isinstance(stream, Exception):
            raise stream
        return stream
