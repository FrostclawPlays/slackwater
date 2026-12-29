"""Entry point: python -m slackwater"""

import argparse
import locale
import logging
import signal
import sys

from PySide6.QtCore import QSettings, QTimer
from PySide6.QtGui import QIcon
from PySide6.QtWidgets import QApplication, QMessageBox


def connect_media_controls(mpris, window, player, app):
    """Keep MPRIS and the player in step, in both directions."""

    def command(name, value):
        if name == "raise":
            window.showNormal()
            window.raise_()
            window.activateWindow()
        elif name == "quit":
            window.close()
            app.quit()
        elif name == "seek_by":
            player.seek(player.position + value)
        elif name == "seek_to":
            player.seek(value)
        elif name == "shuffle":
            player.set_shuffle(value)
        elif name == "repeat":
            player.set_repeat(value)
        elif name == "volume":
            window.bar.volume.setValue(round(value))
        else:
            getattr(player, name)()  # next, previous, pause, play, toggle, stop

    mpris.command.connect(command)

    from .mpris import LOOP, metadata_for

    def status(*_):
        queue = player.queue
        has_track = queue.current is not None
        mpris.publish(
            PlaybackStatus={"playing": "Playing", "loading": "Playing", "paused": "Paused"}.get(
                player.state, "Stopped"
            ),
            Metadata=metadata_for(queue.current),
            LoopStatus=LOOP[queue.repeat],
            Shuffle=queue.shuffle,
            CanGoNext=queue.next_pos(auto=False) is not None or (player.autoplay and has_track),
            CanGoPrevious=has_track,
            CanPlay=has_track,
            CanPause=has_track,
            CanSeek=has_track,
        )

    for changed in (player.state_changed, player.track_changed, player.queue_changed, player.mode_changed):
        changed.connect(status)
    player.progress.connect(lambda position, _duration: mpris.set_position(position))
    player.seeked.connect(mpris.seeked)
    window.bar.volume.valueChanged.connect(lambda v: mpris.publish(Volume=v / 100))


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(prog="slackwater", description="Unofficial TIDAL player")
    parser.add_argument("--debug", action="store_true", help="verbose logging")
    args = parser.parse_args(argv)
    logging.basicConfig(
        level=logging.DEBUG if args.debug else logging.WARNING,
        format="%(asctime)s %(levelname)s %(name)s: %(message)s",
    )
    # urllib3 logs full request URLs, which carry session identifiers.
    logging.getLogger("urllib3").setLevel(logging.WARNING)

    app = QApplication(sys.argv[:1])
    app.setApplicationName("slackwater")
    app.setApplicationDisplayName("Slackwater")
    app.setDesktopFileName("slackwater")  # lets Wayland find the window icon
    app.setWindowIcon(QIcon.fromTheme("slackwater", QIcon.fromTheme("multimedia-player")))
    # Qt adopts the system locale; libmpv requires the C numeric format.
    locale.setlocale(locale.LC_NUMERIC, "C")

    try:
        from .player import Player
    except OSError as exc:  # python-mpv raises this when libmpv is missing
        QMessageBox.critical(None, "Slackwater", f"libmpv is missing: {exc}\n\nInstall mpv's library with your package manager.")
        return 1

    from .auth import Account
    from .catalog import Streams
    from .mpris import Mpris
    from .tasks import Tasks
    from .ui import MainWindow

    account = Account()
    streams = Streams()
    tasks = Tasks(workers=2)
    player = Player(streams, tasks)
    window = MainWindow(account, player, streams, QSettings("slackwater", "slackwater"))
    mpris = Mpris()
    connect_media_controls(mpris, window, player, app)

    # Let Ctrl+C in a terminal close the window.
    signal.signal(signal.SIGINT, lambda *_: app.quit())
    heartbeat = QTimer()
    heartbeat.start(300)
    heartbeat.timeout.connect(lambda: None)

    window.show()
    window.connect_to_tidal()
    code = app.exec()

    window.save_settings()
    mpris.shutdown()
    player.shutdown()
    tasks.shutdown()
    window.tasks.shutdown()
    window.covers.tasks.shutdown()
    account.persist()
    return code


if __name__ == "__main__":
    sys.exit(main())
