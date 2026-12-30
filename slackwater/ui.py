"""Qt Widgets interface. Uses the system style and icon theme (Breeze on Plasma)."""

import hashlib
import logging
import os
import time
from functools import partial
from pathlib import Path

import requests
from PySide6.QtCore import (
    QAbstractTableModel,
    QEvent,
    QModelIndex,
    QSettings,
    QSize,
    QSortFilterProxyModel,
    Qt,
    QTimer,
    QUrl,
    Signal,
)
from PySide6.QtGui import (
    QColor,
    QDesktopServices,
    QGuiApplication,
    QIcon,
    QKeySequence,
    QPainter,
    QPixmap,
    QShortcut,
)
from PySide6.QtWidgets import (
    QAbstractItemView,
    QApplication,
    QComboBox,
    QHBoxLayout,
    QHeaderView,
    QInputDialog,
    QLabel,
    QLineEdit,
    QListView,
    QListWidget,
    QListWidgetItem,
    QMainWindow,
    QMenu,
    QMessageBox,
    QPushButton,
    QSizePolicy,
    QSlider,
    QStackedWidget,
    QStyle,
    QTableView,
    QTabWidget,
    QToolButton,
    QVBoxLayout,
    QWidget,
)

from . import catalog
from .auth import is_redirect_url
from .history import History, Place
from .library import Library
from .player import explain
from .playqueue import REPEAT_MODES
from .rules import artists_of
from .settings_dialog import SettingsDialog
from .tasks import Tasks

log = logging.getLogger(__name__)

NO_LIKED_TRACKS = "You have no liked tracks yet.\nSearch for music, or open Playlists."
NO_LIKED_ALBUMS = "You have no liked albums yet."
NO_PLAYLISTS = "You have no playlists yet."
NO_TRACKS = "There are no tracks here."


def icon(widget: QWidget, theme: str, fallback: QStyle.StandardPixmap) -> QIcon:
    return QIcon.fromTheme(theme, widget.style().standardIcon(fallback))


def clock(seconds: float) -> str:
    minutes, secs = divmod(int(seconds or 0), 60)
    hours, minutes = divmod(minutes, 60)
    return f"{hours}:{minutes:02}:{secs:02}" if hours else f"{minutes}:{secs:02}"


def artist_names(item) -> str:
    return ", ".join(a.name for a in artists_of(item))


class Covers:
    """Cover art, fetched in the background and cached on disk."""

    def __init__(self, directory: Path | None = None):
        base = os.environ.get("XDG_CACHE_HOME") or Path.home() / ".cache"
        self.directory = directory or Path(base) / "slackwater" / "covers"
        self.tasks = Tasks(workers=3)
        self._memory: dict[str, QPixmap] = {}
        self._waiting: dict[str, list] = {}

    def _fetch(self, url: str) -> bytes:
        path = self.directory / hashlib.sha256(url.encode()).hexdigest()
        if path.exists():
            return path.read_bytes()
        response = requests.get(url, timeout=15)
        response.raise_for_status()
        self.directory.mkdir(parents=True, exist_ok=True)
        path.write_bytes(response.content)
        return response.content

    def get(self, item, size: int, callback):
        try:
            url = item.image(size)
        except Exception:
            return
        if not url or not url.startswith("https://"):
            return
        if url in self._memory:
            callback(self._memory[url])
            return
        waiting = self._waiting.setdefault(url, [])
        waiting.append(callback)
        if len(waiting) > 1:
            return

        def ready(data):
            pixmap = QPixmap()
            pixmap.loadFromData(data)
            self._memory[url] = pixmap
            for cb in self._waiting.pop(url, []):
                cb(pixmap)

        self.tasks.run(lambda: self._fetch(url), ready, lambda _exc: self._waiting.pop(url, None))


class TrackModel(QAbstractTableModel):
    HEADERS = ("Title", "Artist", "Album", "Time", "Quality")

    def __init__(self, parent=None):
        super().__init__(parent)
        self.tracks: list = []
        self.playing = None
        self.playing_row = None  # set for the queue, where one track can repeat
        self.why = lambda track: None  # why a track is held back, if it is

    def set_tracks(self, tracks):
        self.beginResetModel()
        self.tracks = list(tracks)
        self.endResetModel()

    def set_playing(self, track, row=None):
        self.playing, self.playing_row = track, row
        self.refresh()

    def refresh(self):
        if self.tracks:
            self.dataChanged.emit(
                self.index(0, 0), self.index(len(self.tracks) - 1, len(self.HEADERS) - 1)
            )

    def rowCount(self, parent=QModelIndex()):
        return 0 if parent.isValid() else len(self.tracks)

    def columnCount(self, parent=QModelIndex()):
        return 0 if parent.isValid() else len(self.HEADERS)

    def headerData(self, section, orientation, role=Qt.DisplayRole):
        if orientation == Qt.Horizontal and role == Qt.DisplayRole:
            return self.HEADERS[section]
        return None

    def _is_playing(self, row) -> bool:
        if self.playing is None:
            return False
        if self.playing_row is not None:
            return row == self.playing_row
        return self.tracks[row].id == self.playing.id

    def data(self, index, role=Qt.DisplayRole):
        if not index.isValid():
            return None
        track = self.tracks[index.row()]
        column = index.column()
        if role in (Qt.DisplayRole, Qt.UserRole):
            if column == 0:
                return str(getattr(track, "full_name", None) or track.name)
            if column == 1:
                return artist_names(track)
            if column == 2:
                return str(track.album.name) if track.album else ""
            if column == 3:
                return (track.duration or 0) if role == Qt.UserRole else clock(track.duration)
            tags = track.media_metadata_tags or []
            if "HIRES_LOSSLESS" in tags:
                return "Hi-Res"
            return "Lossless" if "LOSSLESS" in tags else ""
        if role == Qt.FontRole and self._is_playing(index.row()):
            font = QApplication.font()
            font.setBold(True)
            return font
        if role == Qt.ForegroundRole and (
            not getattr(track, "available", True) or self.why(track)
        ):
            return QApplication.palette().placeholderText()
        if role == Qt.ToolTipRole:
            text = str(self.data(index, Qt.DisplayRole))
            reason = self.why(track)
            return f"{text}\nNot played: {reason}" if reason else text
        return None


# (when not liked, when liked)
LIKE_LABELS = {
    kind: (f"Add to liked {kind}s", f"Remove from liked {kind}s")
    for kind in ("track", "album", "playlist")
}


def is_playlist(item) -> bool:
    return hasattr(item, "get_tracks_count")  # albums lack it


def menu_text(name) -> str:
    return str(name).replace("&", "&&")  # a lone & would mark a shortcut letter


def show_menu(menu: QMenu, position):
    menu.exec(position)
    menu.deleteLater()  # it is a child of its view, which would keep every one


def paint_note(view, text: str):
    """Say why a list is empty, in the middle of it."""
    painter = QPainter(view.viewport())
    painter.setPen(view.palette().placeholderText().color())
    area = view.viewport().rect().adjusted(24, 24, -24, -24)
    painter.drawText(area, Qt.AlignCenter | Qt.TextWordWrap, text)
    painter.end()


class TrackTable(QTableView):
    def __init__(self, window, is_queue: bool = False):
        super().__init__()
        self.note = ""
        self.window_ = window
        self.is_queue = is_queue
        self.tracks_model = TrackModel(self)
        self.tracks_model.why = window.player.rules.why
        if is_queue:
            self.setModel(self.tracks_model)
        else:
            self.proxy = QSortFilterProxyModel(self)
            self.proxy.setSourceModel(self.tracks_model)
            self.proxy.setSortRole(Qt.UserRole)
            self.proxy.setSortCaseSensitivity(Qt.CaseInsensitive)
            self.setModel(self.proxy)
            self.setSortingEnabled(True)
            self.horizontalHeader().setSortIndicator(-1, Qt.AscendingOrder)
            # A third click on a header goes back to the list's own order.
            self.horizontalHeader().setSortIndicatorClearable(True)
        self.setSelectionBehavior(QAbstractItemView.SelectRows)
        self.setSelectionMode(QAbstractItemView.SingleSelection)
        self.setEditTriggers(QAbstractItemView.NoEditTriggers)
        self.setShowGrid(False)
        self.setAlternatingRowColors(True)
        self.verticalHeader().hide()
        header = self.horizontalHeader()
        header.setHighlightSections(False)
        for column in (0, 1, 2):
            header.setSectionResizeMode(column, QHeaderView.Stretch)
        for column in (3, 4):
            header.setSectionResizeMode(column, QHeaderView.ResizeToContents)
        self.activated.connect(self._activate)
        self.setContextMenuPolicy(Qt.CustomContextMenu)
        self.customContextMenuRequested.connect(self._menu)

    def set_note(self, text: str):
        self.note = text
        self.viewport().update()

    def paintEvent(self, event):
        super().paintEvent(event)
        if self.note and not self.tracks_model.tracks:
            paint_note(self, self.note)

    def set_tracks(self, tracks):
        self.note = ""
        self.tracks_model.set_tracks(tracks)
        if not self.is_queue:
            self.proxy.sort(-1)
            self.horizontalHeader().setSortIndicator(-1, Qt.AscendingOrder)

    def visible_tracks(self) -> list:
        model = self.model()
        if self.is_queue:
            return list(self.tracks_model.tracks)
        return [
            self.tracks_model.tracks[model.mapToSource(model.index(row, 0)).row()]
            for row in range(model.rowCount())
        ]

    def _activate(self, index):
        if self.is_queue:
            self.window_.player.jump(index.row())
        else:
            self.window_.player.play_tracks(self.visible_tracks(), index.row())

    def _menu(self, point):
        index = self.indexAt(point)
        if not index.isValid():
            return
        self.selectRow(index.row())
        show_menu(self.menu_for(index.row()), self.viewport().mapToGlobal(point))

    def menu_for(self, row: int) -> QMenu:
        track = self.visible_tracks()[row]
        menu = QMenu(self)
        window, player = self.window_, self.window_.player
        if self.is_queue:
            menu.addAction("Remove from queue", lambda: player.remove(row))
        else:
            allowed = player.rules.allows(track)
            menu.addAction(
                "Play next", lambda: player.enqueue(track, play_next=True)
            ).setEnabled(allowed)
            menu.addAction("Add to queue", lambda: player.enqueue(track)).setEnabled(allowed)
        menu.addSeparator()
        window.like_actions(menu, "track", track)
        window.playlist_submenu(menu, lambda: [track.id], f"\u201c{track.name}\u201d")
        if self is window.table:
            source = self.model().mapToSource(self.model().index(row, 0)).row()
            window.playlist_actions(menu, source)
        menu.addSeparator()
        window.artist_actions(menu, track)
        if track.album:
            menu.addAction("Go to album", lambda: window.open_collection(track.album))
        menu.addAction("Go to track radio", lambda: window.open_radio(track))
        menu.addSeparator()
        window.block_actions(menu, "track", track)
        return menu


class Grid(QListWidget):
    """Albums, playlists, or artists as covers."""

    opened = Signal(object)

    def __init__(self, covers: Covers, artists: bool = False):
        super().__init__()
        self.note = ""
        self.covers = covers
        self.artists = artists
        self.why = lambda entry: None
        self._generation = 0
        self.setViewMode(QListView.IconMode)
        self.setResizeMode(QListView.Adjust)
        self.setMovement(QListView.Static)
        self.setIconSize(QSize(160, 160))
        self.setGridSize(QSize(180, 215))
        self.setUniformItemSizes(True)
        self.setVerticalScrollMode(QAbstractItemView.ScrollPerPixel)
        self.itemActivated.connect(lambda item: self.opened.emit(item.data(Qt.UserRole)))

    def set_note(self, text: str):
        self.note = text
        self.viewport().update()

    def paintEvent(self, event):
        super().paintEvent(event)
        if self.note and not self.count():
            paint_note(self, self.note)

    def remove_entry(self, ident):
        for row in reversed(range(self.count())):
            if self.item(row).data(Qt.UserRole).id == ident:
                self.takeItem(row)
        self.viewport().update()

    def set_entries(self, entries):
        self.note = ""
        self._generation += 1
        generation = self._generation
        self.clear()
        blank = QPixmap(160, 160)
        blank.fill(self.palette().mid().color())
        for entry in entries:
            sub = artist_names(entry)
            item = QListWidgetItem(QIcon(blank), f"{entry.name}\n{sub}" if sub else str(entry.name))
            item.setData(Qt.UserRole, entry)
            item.setToolTip(item.text())
            item.setTextAlignment(Qt.AlignHCenter | Qt.AlignTop)
            self.addItem(item)

            def paint(pixmap, item=item):
                if generation == self._generation and not pixmap.isNull():
                    item.setIcon(QIcon(pixmap))

            self.covers.get(entry, 320, paint)
        self.mark()

    def mark(self):
        """Grey out the albums and artists that the settings refuse."""
        for row in range(self.count()):
            item = self.item(row)
            entry = item.data(Qt.UserRole)
            reason = None if is_playlist(entry) else self.why(entry)
            grey = self.palette().placeholderText() if reason else None
            item.setData(Qt.ForegroundRole, grey)
            item.setToolTip(f"{item.text()}\nNot played: {reason}" if reason else item.text())


class LyricsList(QListWidget):
    scrolled = Signal()  # by the reader, as opposed to following the song

    def __init__(self):
        super().__init__()
        self.note = ""
        self.setWordWrap(True)
        self.setTextElideMode(Qt.ElideNone)
        self.setResizeMode(QListView.Adjust)  # rewrap when the window changes width
        self.setVerticalScrollMode(QAbstractItemView.ScrollPerPixel)
        self.setHorizontalScrollBarPolicy(Qt.ScrollBarAlwaysOff)
        self.setSelectionMode(QAbstractItemView.NoSelection)
        self.setFocusPolicy(Qt.NoFocus)  # Space stays "play or pause"
        self.setSpacing(3)
        font = self.font()
        font.setPointSizeF(font.pointSizeF() * 1.3)
        self.setFont(font)
        self.verticalScrollBar().actionTriggered.connect(lambda _a: self.scrolled.emit())

    def wheelEvent(self, event):
        self.scrolled.emit()
        super().wheelEvent(event)

    def paintEvent(self, event):
        super().paintEvent(event)
        if self.note and not self.count():
            paint_note(self, self.note)


class LyricsView(QWidget):
    """The words of the playing track, following along when TIDAL sends timings."""

    HOLD_SECONDS = 5  # leave the view alone this long after the reader scrolls
    # Light a line slightly before it is sung. This also covers the position reading a
    # little short after a jump made while paused.
    LEAD_SECONDS = 0.25

    def __init__(self, player):
        super().__init__()
        self.player = player
        self.track_id = None  # the track these words belong to
        self.words = None
        self.current = -1
        self._hold_until = 0.0
        layout = QVBoxLayout(self)
        layout.setContentsMargins(0, 0, 0, 0)
        self.list = LyricsList()
        self.list.itemClicked.connect(self._seek_to)
        self.list.scrolled.connect(self._hold)
        layout.addWidget(self.list)
        self.credit = QLabel("")
        self.credit.setTextFormat(Qt.PlainText)
        self.credit.setEnabled(False)
        layout.addWidget(self.credit)
        self._timer = QTimer(self)
        self._timer.setInterval(100)
        self._timer.timeout.connect(self.follow)

    def show_message(self, track_id, text: str):
        self.track_id, self.words, self.current = track_id, None, -1
        self.list.clear()
        self.list.note = text
        self.list.viewport().update()
        self.credit.clear()

    def show_words(self, track_id, words):
        self.show_message(track_id, "")
        self.words, self._hold_until = words, 0.0
        self.list.setLayoutDirection(Qt.RightToLeft if words.right_to_left else Qt.LeftToRight)
        colour = self.palette().placeholderText() if words.synced else self.palette().text()
        for line in words.lines:
            empty = "\u266a" if words.synced else " "  # an instrumental break, or a verse gap
            item = QListWidgetItem(line or empty)
            item.setTextAlignment(Qt.AlignCenter)
            item.setForeground(colour)
            self.list.addItem(item)
        parts = [f"Lyrics from {words.provider}"] if words.provider else []
        if not words.synced:
            parts.append("not timed for this track")
        self.credit.setText(" \u00b7 ".join(parts))
        self.list.scrollToTop()
        self.follow()

    def follow(self):
        """Light the line being sung and keep it in the middle."""
        if self.words is None or not self.words.synced:
            return
        line = -1
        playing = getattr(self.player.queue.current, "id", None)
        if playing == self.track_id and self.player.state in ("playing", "paused"):
            line = self.words.line_at(self.player.position + self.LEAD_SECONDS)
        if line == self.current:
            return
        self._light(self.current, False)
        self._light(line, True)
        self.current = line
        if time.monotonic() >= self._hold_until:
            if line >= 0:
                self.list.scrollToItem(self.list.item(line), QAbstractItemView.PositionAtCenter)
            else:
                self.list.scrollToTop()

    def _light(self, row: int, on: bool):
        item = self.list.item(row) if row >= 0 else None
        if item is None:
            return
        palette = self.palette()
        item.setForeground(palette.text() if on else palette.placeholderText())
        wash = QColor(palette.highlight().color())
        wash.setAlpha(45)
        item.setData(Qt.BackgroundRole, wash if on else None)

    def _hold(self):
        self._hold_until = time.monotonic() + self.HOLD_SECONDS

    def _seek_to(self, item):
        playing = getattr(self.player.queue.current, "id", None)
        if self.words is None or not self.words.synced or playing != self.track_id:
            return
        self._hold_until = 0.0
        self.player.seek(self.words.times[self.list.row(item)])
        self.follow()

    def showEvent(self, event):
        super().showEvent(event)
        self._timer.start()

    def hideEvent(self, event):
        self._timer.stop()
        super().hideEvent(event)


class LoginPage(QWidget):
    submitted = Signal(str)

    def __init__(self, account):
        super().__init__()
        self.account = account
        outer = QVBoxLayout(self)
        box = QWidget()
        box.setFixedWidth(560)  # a known width lets wrapped text size itself
        layout = QVBoxLayout(box)
        layout.setSpacing(10)

        title = QLabel("Sign in to TIDAL")
        font = title.font()
        font.setPointSizeF(font.pointSizeF() * 1.8)
        font.setBold(True)
        title.setFont(font)
        layout.addWidget(title)

        def text(value):
            label = QLabel(value)
            label.setWordWrap(True)
            layout.addWidget(label)
            return label

        text("1. Open TIDAL's sign-in page in your browser and sign in there.")
        row = QHBoxLayout()
        open_button = QPushButton("Open sign-in page")
        open_button.clicked.connect(
            lambda: QDesktopServices.openUrl(QUrl(self.account.login_url()))
        )
        copy_button = QPushButton("Copy link instead")
        copy_button.clicked.connect(
            lambda: QGuiApplication.clipboard().setText(self.account.login_url())
        )
        row.addWidget(open_button)
        row.addWidget(copy_button)
        row.addStretch()
        layout.addLayout(row)

        text(
            "2. TIDAL then shows an \u201cOops\u201d page. That is expected. Copy the full "
            "address from the browser's address bar."
        )
        text("3. Paste it here.")
        self.field = QLineEdit()
        self.field.setPlaceholderText("https://tidal.com/android/login/auth?code=\u2026")
        self.field.setClearButtonEnabled(True)
        self.field.returnPressed.connect(self._submit)
        layout.addWidget(self.field)
        self.button = QPushButton("Finish sign-in")
        self.button.clicked.connect(self._submit)
        layout.addWidget(self.button, alignment=Qt.AlignLeft)
        self.message = text("")

        centred = QHBoxLayout()
        centred.addStretch()
        centred.addWidget(box)
        centred.addStretch()
        outer.addStretch()
        outer.addLayout(centred)
        outer.addStretch()
        QGuiApplication.clipboard().dataChanged.connect(self.check_clipboard)

    def check_clipboard(self):
        """Fill the box when the copied text is the sign-in result."""
        if not self.isVisible():
            return
        value = QGuiApplication.clipboard().text()
        if is_redirect_url(value):
            self.field.setText(value.strip())

    def _submit(self):
        if self.field.text().strip() and self.button.isEnabled():
            self.submitted.emit(self.field.text())

    def busy(self, on: bool):
        self.button.setEnabled(not on)
        self.message.setText("Signing in\u2026" if on else "")


class PlayerBar(QWidget):
    def __init__(self, player, covers):
        super().__init__()
        self.player, self.covers = player, covers
        self._dragging = False
        layout = QHBoxLayout(self)

        self.cover = QLabel()
        self.cover.setFixedSize(72, 72)
        self.cover.setScaledContents(True)
        layout.addWidget(self.cover)

        names = QVBoxLayout()
        self.title = QLabel("Nothing playing")
        font = self.title.font()
        font.setBold(True)
        self.title.setFont(font)
        self.artist = QLabel("")
        self.format = QLabel("")
        self.format.setEnabled(False)
        for label in (self.title, self.artist, self.format):
            label.setTextFormat(Qt.PlainText)
            label.setSizePolicy(QSizePolicy.Ignored, QSizePolicy.Preferred)
            names.addWidget(label)
        layout.addLayout(names, 3)

        middle = QVBoxLayout()
        buttons = QHBoxLayout()
        buttons.addStretch()

        def button(tip, theme, fallback, action):
            widget = QToolButton()
            widget.setToolTip(tip)
            widget.setAccessibleName(tip)
            widget.setIcon(icon(self, theme, fallback))
            widget.setAutoRaise(True)
            widget.clicked.connect(action)
            buttons.addWidget(widget)
            return widget

        self.heart = QToolButton()
        self.heart.setAutoRaise(True)
        buttons.addWidget(self.heart)
        self.show_like(None, False)
        self.radio = QToolButton()
        self.radio.setText("Radio")
        self.radio.setToolTip("Go to track radio")
        self.radio.setAccessibleName("Go to track radio")
        self.radio.setAutoRaise(True)
        self.radio.setEnabled(False)
        buttons.addWidget(self.radio)
        self.shuffle = button(
            "Shuffle", "media-playlist-shuffle", QStyle.SP_BrowserReload,
            lambda: player.set_shuffle(not player.queue.shuffle),
        )
        self.shuffle.setCheckable(True)
        button("Previous", "media-skip-backward", QStyle.SP_MediaSkipBackward, player.previous)
        self.play = button("Play", "media-playback-start", QStyle.SP_MediaPlay, player.toggle)
        button("Next", "media-skip-forward", QStyle.SP_MediaSkipForward, player.next)
        self.repeat = button(
            "Repeat: off", "media-playlist-repeat", QStyle.SP_DialogResetButton, self._cycle_repeat
        )
        self.repeat.setCheckable(True)
        buttons.addStretch()
        middle.addLayout(buttons)

        seek = QHBoxLayout()
        self.elapsed = QLabel("0:00")
        self.total = QLabel("0:00")
        self.slider = QSlider(Qt.Horizontal)
        self.slider.setRange(0, 0)
        self.slider.sliderPressed.connect(lambda: setattr(self, "_dragging", True))
        self.slider.sliderReleased.connect(self._released)
        self.slider.actionTriggered.connect(self._clicked)
        for widget in (self.elapsed, self.slider, self.total):
            seek.addWidget(widget)
        middle.addLayout(seek)
        layout.addLayout(middle, 4)

        side = QVBoxLayout()
        volume_row = QHBoxLayout()
        volume_row.addWidget(QLabel("Volume"))
        self.volume = QSlider(Qt.Horizontal)
        self.volume.setRange(0, 100)
        self.volume.setValue(100)
        self.volume.setToolTip("Keep at 100% to leave the samples untouched")
        self.volume.valueChanged.connect(player.set_volume)
        volume_row.addWidget(self.volume)
        side.addLayout(volume_row)
        self.device = QComboBox()
        self.device.setToolTip("Audio output")
        self.device.setSizePolicy(QSizePolicy.Ignored, QSizePolicy.Fixed)
        side.addWidget(self.device)
        layout.addLayout(side, 2)

        player.track_changed.connect(self._track)
        player.playable_changed.connect(lambda _p: self._format())
        player.state_changed.connect(self._state)
        player.progress.connect(self._progress)
        player.seeked.connect(lambda s: self._progress(s, player.duration))
        player.mode_changed.connect(self._modes)

    def show_like(self, track, liked: bool):
        tip = LIKE_LABELS["track"][liked]
        self.heart.setEnabled(track is not None)
        self.heart.setText("\u2665" if liked else "\u2661")
        self.heart.setToolTip(tip)
        self.heart.setAccessibleName(tip)

    def load_devices(self, wanted: str):
        for name, description in self.player.devices():
            self.device.addItem(description, name)
        index = self.device.findData(wanted)
        self.device.setCurrentIndex(max(0, index))
        self.device.currentIndexChanged.connect(
            lambda _i: self.player.set_device(self.device.currentData())
        )
        if index > 0:
            self.player.set_device(wanted)

    def reset(self):
        self.radio.setEnabled(False)
        self.title.setText("Nothing playing")
        self.title.setToolTip("")
        self.artist.setText("")
        self.format.setText("")
        self.format.setToolTip("")
        self.cover.clear()

    def _cycle_repeat(self):
        mode = REPEAT_MODES[(REPEAT_MODES.index(self.player.queue.repeat) + 1) % len(REPEAT_MODES)]
        self.player.set_repeat(mode)

    def _modes(self):
        queue = self.player.queue
        self.shuffle.setChecked(queue.shuffle)
        self.repeat.setChecked(queue.repeat != "none")
        label = {"none": "off", "all": "all", "one": "this track"}[queue.repeat]
        self.repeat.setToolTip(f"Repeat: {label}")
        theme = "media-playlist-repeat-song" if queue.repeat == "one" else "media-playlist-repeat"
        self.repeat.setIcon(icon(self, theme, QStyle.SP_DialogResetButton))

    def _track(self, track):
        if track is None:
            self.reset()
            return
        self.radio.setEnabled(True)
        self.title.setText(str(track.name))
        self.title.setToolTip(str(track.name))
        self.artist.setText(artist_names(track))
        self.cover.clear()
        if track.album:

            def paint(pixmap, wanted=track):
                if self.player.queue.current is wanted:
                    self.cover.setPixmap(pixmap)

            self.covers.get(track.album, 160, paint)

    def _format(self):
        playable = self.player.playable
        if playable is None:
            self.format.setText("")
            return
        parts = [playable.describe(), self.player.output_summary()]
        self.format.setText("  \u2192  ".join(p for p in parts if p))
        self.format.setToolTip(self.format.text())

    def _state(self, state):
        playing = state in ("playing", "loading")
        self.play.setIcon(
            icon(self, "media-playback-pause", QStyle.SP_MediaPause)
            if playing
            else icon(self, "media-playback-start", QStyle.SP_MediaPlay)
        )
        self.play.setToolTip("Pause" if playing else "Play")
        if state == "loading":
            self.format.setText("Loading\u2026")

    def _progress(self, position, duration):
        self.slider.setRange(0, int(duration))
        self.total.setText(clock(duration))
        if not self._dragging:
            self.slider.setValue(int(position))
            self.elapsed.setText(clock(position))
        if self.player.playable:
            self._format()

    def _released(self):
        self._dragging = False
        self.player.seek(self.slider.value())

    def _clicked(self, _action):
        if not self._dragging:  # keyboard, wheel, or click in the groove
            self.player.seek(self.slider.sliderPosition())


class MainWindow(QMainWindow):
    LIKED, ALBUMS, PLAYLISTS, SEARCH, QUEUE, LYRICS = range(6)

    def __init__(self, account, player, streams, settings: QSettings, covers: Covers | None = None):
        super().__init__()
        self.account, self.player, self.streams, self.settings = account, player, streams, settings
        self.tasks = Tasks(workers=3, parent=self)
        self.covers = covers or Covers()
        self._view = 0  # bumps on navigation so late results are ignored
        self.history = History()
        self._loaded = False  # whether the view on screen has its content
        self._searched = None  # the last search shown, for the sidebar
        self.library = Library(account, player.rules)
        self.settings_dialog = None
        self.editor = Tasks(workers=1, parent=self)  # one at a time, so changes stay in order
        self.collection = None  # the album or playlist shown in the main table
        self._epoch = 0  # bumps on sign-out
        self._lyrics = {}  # track id to Lyrics or None, kept in memory only
        self.setWindowTitle("Slackwater")
        self.resize(1150, 750)

        self.stack = QStackedWidget()
        self.setCentralWidget(self.stack)

        self.waiting = QWidget()
        layout = QVBoxLayout(self.waiting)
        self.waiting_label = QLabel("Connecting to TIDAL\u2026")
        self.waiting_label.setAlignment(Qt.AlignCenter)
        self.waiting_label.setWordWrap(True)
        self.retry = QPushButton("Try again")
        self.retry.clicked.connect(self.connect_to_tidal)
        layout.addStretch()
        layout.addWidget(self.waiting_label)
        layout.addWidget(self.retry, alignment=Qt.AlignHCenter)
        layout.addStretch()

        self.login = LoginPage(account)
        self.login.submitted.connect(self._finish_login)
        self.main = self._build_main()
        for page in (self.waiting, self.login, self.main):
            self.stack.addWidget(page)

        player.error.connect(self.notify)
        player.notice.connect(self.notify)
        player.track_changed.connect(lambda _t: self._mark_playing())
        player.track_changed.connect(lambda _t: self._update_heart())
        player.track_changed.connect(lambda _t: self._load_lyrics())
        player.queue_changed.connect(self._refresh_queue)
        player.playable_changed.connect(self._playable)

        for keys, action in (
            (Qt.Key_Space, player.toggle),
            ("Ctrl+Right", player.next),
            ("Ctrl+Left", player.previous),
            ("Ctrl+F", self.search_box.setFocus),
            ("Ctrl+L", lambda: self.sidebar.setCurrentRow(self.LYRICS)),
            ("Ctrl+,", self.open_settings),
            ("Alt+Left", self.go_back),
            ("Alt+Right", self.go_forward),
            (Qt.Key_Back, self.go_back),
            (Qt.Key_Forward, self.go_forward),
            (QKeySequence.Quit, self.close),
        ):
            QShortcut(QKeySequence(keys), self, activated=action)
        self._update_arrows()
        self._restore_settings()

    def eventFilter(self, watched, event):
        kind = event.type()
        if kind in (QEvent.MouseButtonPress, QEvent.MouseButtonDblClick):
            button = event.button()
            if (
                button in (Qt.BackButton, Qt.ForwardButton)
                and isinstance(watched, QWidget)
                and watched.window() is self
            ):
                # A double click follows its own press, so only presses count.
                if kind == QEvent.MouseButtonPress:
                    self.go_back() if button == Qt.BackButton else self.go_forward()
                return True
        return super().eventFilter(watched, event)

    # The filter sees every widget's events, so it must be gone before Qt destroys them:
    # PySide 6.12 fails inside it during shutdown and can use up all memory.
    def showEvent(self, event):
        QApplication.instance().installEventFilter(self)  # for the mouse side buttons
        super().showEvent(event)

    def hideEvent(self, event):
        QApplication.instance().removeEventFilter(self)
        super().hideEvent(event)

    # ------------------------------------------------------ layout

    def _build_main(self) -> QWidget:
        page = QWidget()
        layout = QVBoxLayout(page)

        top = QHBoxLayout()
        self.back_button = QToolButton()
        self.forward_button = QToolButton()
        for button, theme, fallback, tip, action in (
            (self.back_button, "go-previous", QStyle.SP_ArrowBack,
             "Back (Alt+Left)", self.go_back),
            (self.forward_button, "go-next", QStyle.SP_ArrowForward,
             "Forward (Alt+Right)", self.go_forward),
        ):
            button.setIcon(icon(self, theme, fallback))
            button.setToolTip(tip)
            button.setAccessibleName(tip.split(" (")[0])
            button.setAutoRaise(True)
            button.clicked.connect(action)
            top.addWidget(button)
        self.search_box = QLineEdit()
        self.search_box.setPlaceholderText("Search TIDAL (Ctrl+F)")
        self.search_box.setClearButtonEnabled(True)
        self.search_box.returnPressed.connect(self.run_search)
        top.addWidget(self.search_box, 1)
        self.quality = QComboBox()
        for value, label in catalog.QUALITIES:
            self.quality.addItem(label, value)
        self.quality.currentIndexChanged.connect(self._quality_changed)
        top.addWidget(self.quality)
        settings = QPushButton("Settings\u2026")
        settings.setToolTip("Playback settings (Ctrl+,)")
        settings.clicked.connect(self.open_settings)
        top.addWidget(settings)
        sign_out = QPushButton("Sign out")
        sign_out.clicked.connect(self.sign_out)
        top.addWidget(sign_out)
        layout.addLayout(top)

        body = QHBoxLayout()
        self.sidebar = QListWidget()
        self.sidebar.addItems(["Liked tracks", "Albums", "Playlists", "Search results", "Queue", "Lyrics"])
        self.sidebar.setFixedWidth(170)
        self.sidebar.currentRowChanged.connect(self.show_section)
        body.addWidget(self.sidebar)

        content = QVBoxLayout()
        head = QHBoxLayout()
        self.heading = QLabel("")
        font = self.heading.font()
        font.setPointSizeF(font.pointSizeF() * 1.4)
        font.setBold(True)
        self.heading.setFont(font)
        self.heading.setTextFormat(Qt.PlainText)
        head.addWidget(self.heading, 1)
        self.new_button = QPushButton("New playlist\u2026")
        self.new_button.clicked.connect(lambda: self.new_playlist())
        self.like_button = QPushButton()
        self.like_button.clicked.connect(self._toggle_collection_like)
        self.rename_button = QPushButton("Rename\u2026")
        self.rename_button.clicked.connect(lambda: self.rename_playlist(self.collection))
        self.delete_button = QPushButton("Delete\u2026")
        self.delete_button.clicked.connect(lambda: self.delete_playlist(self.collection))
        for widget in (self.new_button, self.like_button, self.rename_button, self.delete_button):
            widget.hide()
            head.addWidget(widget)
        self.play_all = QPushButton("Play all")
        self.play_all.clicked.connect(self._play_all)
        head.addWidget(self.play_all)
        content.addLayout(head)

        self.views = QStackedWidget()
        self.table = TrackTable(self)
        self.albums = Grid(self.covers)
        self.playlists = Grid(self.covers)
        self.results = QTabWidget()
        self.found_tracks = TrackTable(self)
        self.found_albums = Grid(self.covers)
        self.found_playlists = Grid(self.covers)
        self.found_artists = Grid(self.covers, artists=True)
        self.results.addTab(self.found_tracks, "Tracks")
        self.results.addTab(self.found_artists, "Artists")
        self.results.addTab(self.found_albums, "Albums")
        self.results.addTab(self.found_playlists, "Playlists")
        self.results.currentChanged.connect(lambda _i: self._update_play_all())
        self.queue_table = TrackTable(self, is_queue=True)
        self.queue_table.set_note("The queue is empty.")
        self.artist_view = QTabWidget()
        self.artist_tracks = TrackTable(self)
        self.artist_albums = Grid(self.covers)
        self.artist_singles = Grid(self.covers)
        self.artist_view.addTab(self.artist_tracks, "Top tracks")
        self.artist_view.addTab(self.artist_albums, "Albums")
        self.artist_view.addTab(self.artist_singles, "EPs and singles")
        self.artist_view.currentChanged.connect(lambda _i: self._update_play_all())
        for grid in (self.albums, self.found_albums, self.artist_albums, self.artist_singles):
            grid.why = partial(self.player.rules.why, kind="album")
        self.found_artists.why = partial(self.player.rules.why, kind="artist")
        for grid in self._grids():
            grid.opened.connect(self.open_artist if grid.artists else self.open_collection)
            grid.setContextMenuPolicy(Qt.CustomContextMenu)
            grid.customContextMenuRequested.connect(partial(self._grid_menu, grid))
        self.lyrics = LyricsView(self.player)
        for view in (
            self.table, self.albums, self.playlists, self.results, self.queue_table, self.lyrics,
            self.artist_view,  # not in the sidebar, so it comes after those that are
        ):
            self.views.addWidget(view)
        content.addWidget(self.views)
        body.addLayout(content, 1)
        layout.addLayout(body, 1)

        self.bar = PlayerBar(self.player, self.covers)
        self.bar.heart.clicked.connect(self._toggle_current_like)
        self.bar.radio.clicked.connect(self._open_current_radio)
        layout.addWidget(self.bar)
        return page

    def _grids(self) -> tuple:
        return (
            self.albums, self.playlists, self.found_artists, self.found_albums,
            self.found_playlists, self.artist_albums, self.artist_singles,
        )

    def _tables(self) -> tuple:
        return self.table, self.found_tracks, self.artist_tracks, self.queue_table

    # ------------------------------------------------------ settings

    def _restore_settings(self):
        index = self.quality.findData(self.settings.value("quality", "HI_RES_LOSSLESS"))
        self.quality.setCurrentIndex(max(0, index))
        self.streams.quality = self.quality.currentData()
        self.bar.volume.setValue(int(self.settings.value("volume", 100)))
        self.bar.load_devices(self.settings.value("device", "auto"))
        value = self.settings.value
        self.player.set_normalize(value("normalize", "off"))
        self.player.set_crossfade(value("crossfade", 0, type=int))
        self.player.set_autoplay(value("autoplay", False, type=bool))
        self.player.rules.explicit = value("explicit", True, type=bool)
        self.player.rules.ai = value("ai", True, type=bool)
        geometry = self.settings.value("geometry")
        if geometry:
            self.restoreGeometry(geometry)

    def save_settings(self):
        self.settings.setValue("quality", self.quality.currentData())
        self.settings.setValue("volume", self.bar.volume.value())
        self.settings.setValue("device", self.bar.device.currentData())
        self.settings.setValue("geometry", self.saveGeometry())

    def set_option(self, name: str, value):
        """Apply one playback setting and remember it."""
        if name in ("explicit", "ai"):
            setattr(self.player.rules, name, bool(value))
            self._rules_changed()
        else:
            getattr(self.player, f"set_{name}")(value)
        self.settings.setValue(name, value)

    def open_settings(self):
        if self.stack.currentWidget() is not self.main:
            return
        if self.settings_dialog is None:
            self.settings_dialog = SettingsDialog(self)
            self.settings_dialog.finished.connect(self._settings_closed)
        self.settings_dialog.open()

    def _settings_closed(self, _result):
        self.settings_dialog.deleteLater()
        self.settings_dialog = None

    def _rules_changed(self):
        """Filters or blocks changed: update the queue and what the lists show."""
        self.player.apply_rules()
        for table in self._tables():
            table.tracks_model.refresh()
        for grid in self._grids():
            grid.mark()
        if self.settings_dialog is not None:
            self.settings_dialog.refresh()

    def block_actions(self, menu, kind: str, item):
        """Block or unblock a track and its artists, or an album's artists."""
        blocked = self.player.rules.blocked
        entries = []
        if kind == "track":
            name = f"{item.name} by {artist_names(item)}"
            entries.append(("track", item.id, name, "track"))
        for artist in artists_of(item):
            if getattr(artist, "id", None) is not None:
                label = f"artist: {menu_text(artist.name)}"
                entries.append(("artist", artist.id, str(artist.name), label))
        for what, ident, name, label in entries:
            on = str(ident) not in blocked[what]
            menu.addAction(
                f"{'Block' if on else 'Unblock'} {label}",
                lambda *_, w=what, i=ident, n=name, o=on: self.set_blocked(w, i, n, o),
            )

    def set_blocked(self, kind: str, ident, name: str, on: bool):
        def done(_):
            self.notify(f"{'Blocked' if on else 'Unblocked'} {name}.")
            self._rules_changed()

        def failed():
            if self.settings_dialog is not None:
                self.settings_dialog.refresh()

        self.change(lambda: self.library.set_blocked(kind, ident, name, on), done, failed)

    def closeEvent(self, event):
        self.save_settings()
        super().closeEvent(event)

    def _quality_changed(self, _index):
        self.streams.quality = self.quality.currentData()
        self.notify("Quality applies from the next track.")

    # ------------------------------------------------------ session

    def notify(self, message: str, milliseconds: int = 8000):
        self.statusBar().showMessage(message, milliseconds)

    def fetch(self, work, ready, failed=None, tasks=None):
        """Run an API call in the background, then save any rotated tokens."""
        account = self.account

        def job():
            try:
                return work()
            finally:
                account.persist()

        tasks = tasks or self.tasks
        tasks.run(job, ready, failed or (lambda exc: self.notify(explain(exc))))

    def connect_to_tidal(self):
        self.stack.setCurrentWidget(self.waiting)
        self.waiting_label.setText("Connecting to TIDAL\u2026")
        self.retry.hide()

        def failed(exc):
            log.warning("Could not restore the sign-in: %r", exc)
            self.waiting_label.setText(explain(exc))
            self.retry.show()

        self.tasks.run(self.account.restore, self._signed_in, failed)

    def _signed_in(self, ok: bool):
        if not ok:
            self.stack.setCurrentWidget(self.login)
            self.login.check_clipboard()
            return
        self.stack.setCurrentWidget(self.main)
        if self.account.store.where == "file":
            self.notify("No keyring available: your sign-in is stored in a private file.")
        self.library.reset()
        self._forget_history()
        self.sidebar.setCurrentRow(-1)
        self.sidebar.setCurrentRow(self.LIKED)
        # Learn what is already liked and which playlists can be edited.
        self.change(self.library.playlists)
        self.change(self.library.liked_albums)
        self.change(
            self.library.load_blocks,
            lambda _: self._rules_changed(),
            lambda: self.notify("Could not load your blocked artists and tracks from TIDAL."),
        )

    def _finish_login(self, url: str):
        self.login.busy(True)

        def done(_result):
            self.login.busy(False)
            self.login.field.clear()
            self._signed_in(True)

        def failed(exc):
            self.login.busy(False)
            self.login.message.setText(
                f"Sign-in failed: {explain(exc)}\nA code works once, so open the sign-in "
                "page again for a new one."
            )

        self.tasks.run(lambda: self.account.finish_login(url), done, failed)

    def sign_out(self):
        if self.settings_dialog is not None:
            self.settings_dialog.reject()
        self.player.stop()
        self.player.queue.set([])
        self.player.queue_changed.emit()
        self._view += 1
        self._epoch += 1
        self.collection = None
        self.library.reset()
        self._forget_history()
        self.search_box.clear()
        for table in self._tables():
            table.set_tracks([])
        for grid in self._grids():
            grid.set_entries([])
        self.account.logout()
        self.bar.reset()
        self._lyrics.clear()
        self.lyrics.show_message(None, "")
        self._update_header()
        self._update_heart()
        self.stack.setCurrentWidget(self.login)

    # ------------------------------------------------------ navigation

    def show_section(self, row: int):
        if row < 0:
            return
        if row == self.SEARCH and self._searched is not None:
            last = self._searched
            self._navigate(Place("search", last.target, data=last.data))
        else:
            self._navigate(Place("section", row))

    def open_collection(self, item):
        """Show the tracks of an album or playlist."""
        self._navigate(Place("collection", item))

    def open_artist(self, artist):
        self._navigate(Place("artist", artist, tab=0))

    def open_radio(self, track):
        """Show a track and the ones TIDAL finds similar."""
        self._navigate(Place("radio", track))

    def _open_current_radio(self):
        track = self.player.queue.current
        if track is not None:
            self.open_radio(track)

    def run_search(self):
        query = self.search_box.text().strip()
        if not query:
            return
        place = self._navigate(Place("search", query), show=False)
        place.data = None  # pressing Enter asks TIDAL again
        place.scroll = 0
        self._show(place)

    def go_back(self):
        self._step(self.history.back, self.history.can_back)

    def go_forward(self):
        self._step(self.history.forward, self.history.can_forward)

    def _step(self, move, possible: bool):
        if possible and self.stack.currentWidget() is self.main:
            self._remember()
            self._show(move())

    def _navigate(self, place: Place, show: bool = True) -> Place:
        self._remember()
        place = self.history.visit(place)
        if show:
            self._show(place)
        return place

    def _forget_history(self):
        self.history.clear()
        self._searched = None
        self._loaded = False
        self._update_arrows()

    def _update_arrows(self):
        self.back_button.setEnabled(self.history.can_back)
        self.forward_button.setEnabled(self.history.can_forward)

    def _tabs(self) -> QTabWidget | None:
        view = self.views.currentWidget()
        return view if isinstance(view, QTabWidget) else None

    def _scroller(self):
        """The list on screen, if the view has one."""
        tabs = self._tabs()
        view = tabs.currentWidget() if tabs else self.views.currentWidget()
        return view if hasattr(view, "verticalScrollBar") else None

    def _remember(self):
        """Note where the user is in the view being left."""
        place = self.history.current
        if place is None:
            return
        if self._tabs():
            place.tab = self._tabs().currentIndex()
        # A list that is still loading has no position worth keeping.
        if self._loaded and self._scroller() is not None:
            place.scroll = self._scroller().verticalScrollBar().value()

    def _scroll_back(self, place: Place):
        view = self._scroller()
        if view is not None and place.scroll:
            view.doItemsLayout()  # the scroll range is not known until this is done
            view.verticalScrollBar().setValue(place.scroll)

    def _mark_sidebar(self, row: int):
        self.sidebar.blockSignals(True)
        self.sidebar.setCurrentRow(row)
        if row < 0:
            self.sidebar.clearSelection()
        self.sidebar.blockSignals(False)

    def _show(self, place: Place):
        """Put a place on screen. History is the caller's business."""
        self._view += 1
        self._loaded = False
        self.collection = None
        self.statusBar().clearMessage()
        {
            "section": self._show_section,
            "search": self._show_search,
            "collection": self._show_collection,
            "artist": self._show_artist,
            "radio": self._show_radio,
        }[place.kind](place)
        self._update_play_all()
        self._update_header()
        self._update_arrows()

    def _load(self, place: Place, work, apply):
        """Fetch a view's content, and show it unless the user has moved on."""
        view = self._view

        def ready(result):
            if view != self._view:
                return
            apply(result)
            self._arrived(place)
            self.statusBar().clearMessage()

        self.notify("Loading\u2026", 0)
        self.fetch(work, ready)

    def _arrived(self, place: Place):
        self._loaded = True
        self._scroll_back(place)
        self._update_play_all()
        self._update_header()
        self._update_heart()

    def _show_section(self, place: Place):
        row = place.target
        self._mark_sidebar(row)
        self.views.setCurrentIndex(row)
        self.heading.setText(self.sidebar.item(row).text())

        def filled(work, apply, shown, note):
            def put(result):
                apply(result)
                shown.set_note(note)

            self._load(place, work, put)

        if row == self.LIKED:
            self.table.set_tracks([])
            filled(self.library.liked_tracks, self._show_tracks, self.table, NO_LIKED_TRACKS)
        elif row == self.ALBUMS:
            filled(self.library.liked_albums, self.albums.set_entries, self.albums, NO_LIKED_ALBUMS)
        elif row == self.PLAYLISTS:
            filled(self.library.playlists, self.playlists.set_entries, self.playlists, NO_PLAYLISTS)
        else:  # these are kept up to date whether or not they are on screen
            self._load_lyrics()
            self._loaded = True
            self._scroll_back(place)

    def _show_collection(self, place: Place):
        item = place.target
        self._mark_sidebar(-1)
        self.views.setCurrentWidget(self.table)
        self.heading.setText(str(item.name))
        self.table.set_tracks([])
        self.collection = item

        def work():
            if is_playlist(item):
                return catalog.playlist_tracks(item)
            return catalog.album_tracks(item)

        def apply(tracks):
            self._show_tracks(tracks)
            self.table.set_note(NO_TRACKS)

        self._load(place, work, apply)

    def _show_search(self, place: Place):
        query = place.target
        self._searched = place
        self._mark_sidebar(self.SEARCH)
        self.views.setCurrentWidget(self.results)
        if place.tab is not None:
            self.results.setCurrentIndex(place.tab)
        self.heading.setText(f"Results for \u201c{query}\u201d")
        self.search_box.setText(query)
        if place.data is not None:
            self._fill_search(place.data)
            self._arrived(place)
            return
        self.found_tracks.set_tracks([])
        for grid in (self.found_artists, self.found_albums, self.found_playlists):
            grid.set_entries([])

        def work():
            return catalog.search(self.account.session, query)

        def apply(found):
            place.data = found
            self._fill_search(found)

        self._load(place, work, apply)

    def _fill_search(self, found: dict):
        self.found_tracks.set_tracks(found["tracks"])
        self.found_tracks.set_note("No tracks found.")
        for grid, kind in (
            (self.found_artists, "artists"),
            (self.found_albums, "albums"),
            (self.found_playlists, "playlists"),
        ):
            grid.set_entries(found[kind])
            grid.set_note(f"No {kind} found.")
        self._mark_playing()

    def _show_artist(self, place: Place):
        artist = place.target
        self._mark_sidebar(-1)
        self.views.setCurrentWidget(self.artist_view)
        self.artist_view.setCurrentIndex(place.tab or 0)
        self.heading.setText(str(artist.name))
        if place.data is not None:
            self._fill_artist(place.data)
            self._arrived(place)
            return
        self.artist_tracks.set_tracks([])
        self.artist_albums.set_entries([])
        self.artist_singles.set_entries([])

        def apply(found):
            place.data = found
            self._fill_artist(found)

        self._load(place, lambda: catalog.artist_page(artist), apply)

    def _fill_artist(self, found: dict):
        self.artist_tracks.set_tracks(found["tracks"])
        self.artist_tracks.set_note("No tracks found.")
        self.artist_albums.set_entries(found["albums"])
        self.artist_albums.set_note("No albums found.")
        self.artist_singles.set_entries(found["singles"])
        self.artist_singles.set_note("No EPs or singles found.")
        self._mark_playing()

    def _show_radio(self, place: Place):
        track = place.target
        self._mark_sidebar(-1)
        self.views.setCurrentWidget(self.table)
        self.heading.setText(f"Radio for \u201c{track.name}\u201d")
        self.table.set_tracks([])

        def work():
            similar = catalog.track_radio(track)
            return [track, *(t for t in similar if t.id != track.id)] if similar else []

        def apply(tracks):
            place.data = tracks
            self._show_tracks(tracks)
            self.table.set_note("TIDAL has no radio for this track.")

        if place.data is not None:
            apply(place.data)
            self._arrived(place)
            return
        self._load(place, work, apply)

    def _show_tracks(self, tracks):
        self.table.set_tracks(tracks)
        self._mark_playing()
        self._update_play_all()

    # ------------------------------------------------------ lyrics

    def _load_lyrics(self):
        """Show the playing track's words, if the Lyrics page is open."""
        if self.views.currentWidget() is not self.lyrics:
            return
        track = self.player.queue.current
        if track is None:
            self.lyrics.show_message(None, "Play a track to see its lyrics.")
            return
        if track.id in self._lyrics:
            self._show_lyrics(track.id, self._lyrics[track.id])
            return
        self.lyrics.show_message(track.id, "Loading\u2026")

        def ready(words):
            self._lyrics[track.id] = words
            if len(self._lyrics) > 100:
                del self._lyrics[next(iter(self._lyrics))]
            if self.lyrics.track_id == track.id:  # the song may have moved on
                self._show_lyrics(track.id, words)

        def failed(exc):
            if self.lyrics.track_id == track.id:
                self.lyrics.show_message(track.id, f"Could not load lyrics. {explain(exc)}")

        self.fetch(lambda: catalog.track_lyrics(track), ready, failed)

    def _show_lyrics(self, track_id, words):
        if words is None:
            self.lyrics.show_message(track_id, "TIDAL has no lyrics for this track.")
        else:
            self.lyrics.show_words(track_id, words)

    # ------------------------------------------------------ editing

    def change(self, work, done=None, failed=None):
        """Run a library call on the editing thread, then bring the screen up to date."""
        epoch = self._epoch

        def ready(result):
            if epoch != self._epoch:
                return  # signed out since
            if done:
                done(result)
            self._update_header()
            self._update_heart()

        def error(exc):
            if epoch != self._epoch:
                return
            self.notify(explain(exc))
            if failed:
                failed()

        self.fetch(work, ready, error, self.editor)

    def like_actions(self, menu, kind: str, item):
        """Add the like or unlike entry. Both are offered until the state is known."""
        liked = self.library.is_liked(kind, item)
        add, remove = LIKE_LABELS[kind]
        if liked is not True:
            menu.addAction(add, lambda: self.set_liked(kind, item, True))
        if liked is not False:
            menu.addAction(remove, lambda: self.set_liked(kind, item, False))

    def set_liked(self, kind: str, item, on: bool):
        def done(_):
            verb, preposition = ("Added", "to") if on else ("Removed", "from")
            self.notify(f"{verb} \u201c{item.name}\u201d {preposition} your liked {kind}s.")
            self._show_like_change(kind, item, on)

        self.change(lambda: self.library.set_liked(kind, item, on), done)

    def _show_like_change(self, kind: str, item, on: bool):
        """Update whichever list of likes is on screen."""
        row = self.sidebar.currentRow()
        if kind == "track" and row == self.LIKED:
            others = [t for t in self.table.tracks_model.tracks if t.id != item.id]
            self._replace_tracks([item, *others] if on else others)  # newest first
        elif kind == "album" and row == self.ALBUMS and not on:
            self.albums.remove_entry(item.id)
            self.albums.set_note(NO_LIKED_ALBUMS)
        elif kind == "playlist" and row == self.PLAYLISTS and not on:
            self.playlists.remove_entry(item.id)
            self.playlists.set_note(NO_PLAYLISTS)

    def _toggle_current_like(self):
        track = self.player.queue.current
        if track is not None:
            self.set_liked("track", track, not self.library.is_liked("track", track))

    def _toggle_collection_like(self):
        item = self.collection
        if item is not None:
            kind = "playlist" if is_playlist(item) else "album"
            self.set_liked(kind, item, not self.library.is_liked(kind, item))

    def _update_heart(self):
        track = self.player.queue.current
        liked = track is not None and bool(self.library.is_liked("track", track))
        self.bar.show_like(track, liked)

    def _update_header(self):
        view = self.views.currentWidget()
        item = self.collection if view is self.table else None
        playlist = item is not None and is_playlist(item)
        own = playlist and self.library.is_own(item)
        kind = "playlist" if playlist else "album"
        liked = None if item is None or own else self.library.is_liked(kind, item)
        self.new_button.setVisible(view is self.playlists)
        self.rename_button.setVisible(own)
        self.delete_button.setVisible(own)
        self.like_button.setVisible(liked is not None)
        if liked is not None:
            self.like_button.setText(LIKE_LABELS[kind][liked])

    def _grid_menu(self, grid, point):
        entry = grid.itemAt(point)
        if entry is not None:
            build = self.artist_menu if grid.artists else self.grid_menu
            show_menu(build(entry.data(Qt.UserRole)), grid.viewport().mapToGlobal(point))

    def artist_menu(self, artist) -> QMenu:
        menu = QMenu(self)
        menu.addAction("Open", lambda: self.open_artist(artist))
        menu.addSeparator()
        on = str(artist.id) not in self.player.rules.blocked["artist"]
        menu.addAction(
            f"{'Block' if on else 'Unblock'} artist",
            lambda: self.set_blocked("artist", artist.id, str(artist.name), on),
        )
        return menu

    def artist_actions(self, menu, item):
        """"Go to artist", with a submenu when several are credited."""
        artists = artists_of(item)
        if len(artists) == 1:
            menu.addAction("Go to artist", lambda: self.open_artist(artists[0]))
        elif artists:
            sub = menu.addMenu("Go to artist")
            for artist in artists:
                sub.addAction(menu_text(artist.name), lambda *_, a=artist: self.open_artist(a))

    def grid_menu(self, item) -> QMenu:
        """The right-click menu of an album or playlist cover."""
        menu = QMenu(self)
        menu.addAction("Open", lambda: self.open_collection(item))
        menu.addSeparator()
        if not is_playlist(item):
            self.artist_actions(menu, item)
            self.like_actions(menu, "album", item)
            self.playlist_submenu(
                menu,
                lambda: [t.id for t in catalog.album_tracks(item)],
                f"\u201c{item.name}\u201d",
            )
            menu.addSeparator()
            self.block_actions(menu, "album", item)
        elif self.library.is_own(item):
            menu.addAction("Rename\u2026", lambda: self.rename_playlist(item))
            menu.addAction("Delete\u2026", lambda: self.delete_playlist(item))
        else:
            self.like_actions(menu, "playlist", item)
        return menu

    def playlist_submenu(self, menu, track_ids, what: str):
        """"Add to playlist". track_ids is called on a worker thread."""
        sub = menu.addMenu("Add to playlist")
        sub.addAction("New playlist\u2026", lambda: self.new_playlist(track_ids))
        if self.library.own:
            sub.addSeparator()
        for playlist in self.library.own:
            sub.addAction(
                menu_text(playlist.name),
                lambda *_, p=playlist: self.add_to_playlist(p, track_ids, what),
            )

    def playlist_actions(self, menu, row: int):
        """Reordering and removal, for a track in one of your own playlists."""
        item = self.collection
        if item is None or not is_playlist(item) or not self.library.is_own(item):
            return
        menu.addSeparator()
        is_sorted = self.table.horizontalHeader().sortIndicatorSection() >= 0
        hint = " (turn sorting off first)" if is_sorted else ""
        last = len(self.table.tracks_model.tracks) - 1
        up = menu.addAction("Move up" + hint, lambda: self.move_in_playlist(row, True))
        up.setEnabled(not is_sorted and row > 0)
        down = menu.addAction("Move down" + hint, lambda: self.move_in_playlist(row, False))
        down.setEnabled(not is_sorted and row < last)
        menu.addAction("Remove from this playlist", lambda: self.remove_from_playlist(row))

    def ask_name(self, title: str, current: str) -> str:
        name, accepted = QInputDialog.getText(self, title, "Name:", text=current)
        return name.strip() if accepted else ""

    def confirm_delete(self, name: str) -> bool:
        box = QMessageBox(self)
        box.setIcon(QMessageBox.Warning)
        box.setWindowTitle("Delete playlist")
        box.setTextFormat(Qt.PlainText)
        box.setText(f"Delete \u201c{name}\u201d from your TIDAL account? This cannot be undone.")
        delete = box.addButton("Delete", QMessageBox.DestructiveRole)
        box.setDefaultButton(box.addButton(QMessageBox.Cancel))
        box.exec()
        return box.clickedButton() is delete

    def new_playlist(self, track_ids=None):
        name = self.ask_name("New playlist", "")
        if not name:
            return

        def work():
            made = self.library.create(name)
            if track_ids:
                self.library.add(made.id, track_ids())

        def done(_):
            self.notify(f"Created {name}.")
            self._reload_playlists()

        self.change(work, done, self._reload_playlists)

    def add_to_playlist(self, playlist, track_ids, what: str):
        def done(added):
            if not added:
                self.notify(f"{what} is already in {playlist.name}.")
                return
            self.notify(f"Added {what} to {playlist.name}.")
            if self.collection is not None and self.collection.id == playlist.id:
                self._reload_collection()

        self.change(lambda: self.library.add(playlist.id, track_ids()), done)

    def rename_playlist(self, playlist):
        name = self.ask_name("Rename playlist", str(playlist.name))
        if not name or name == playlist.name:
            return

        def done(_):
            playlist.name = name
            for place in self.history.places:  # other copies of it, one step back
                if place.kind == "collection" and place.target.id == playlist.id:
                    place.target.name = name
            if self.collection is not None and self.collection.id == playlist.id:
                self.collection.name = name
                self.heading.setText(name)
            self.notify(f"Renamed to {name}.")
            self._reload_playlists()

        self.change(lambda: self.library.rename(playlist.id, name), done)

    def delete_playlist(self, playlist):
        if not self.confirm_delete(str(playlist.name)):
            return

        def done(_):
            self.notify(f"Deleted {playlist.name}.")
            was_open = self.collection is not None and self.collection.id == playlist.id
            self.history.forget(
                lambda place: place.kind == "collection" and place.target.id == playlist.id
            )
            self._update_arrows()
            if was_open:
                self._loaded = False
                self.show_section(self.PLAYLISTS)
            else:
                self._reload_playlists()

        self.change(lambda: self.library.delete(playlist.id), done)

    def _reload_playlists(self):
        if self.sidebar.currentRow() == self.PLAYLISTS:
            self.show_section(self.PLAYLISTS)

    def _reload_collection(self):
        if self.collection is not None and self.views.currentWidget() is self.table:
            self.open_collection(self.collection)

    def _copy_at(self, row: int) -> tuple:
        """The track on a row, and which copy of it that is."""
        tracks = self.table.tracks_model.tracks
        return tracks[row], sum(t.id == tracks[row].id for t in tracks[:row])

    def _row_of(self, track_id, nth: int) -> int | None:
        rows = [i for i, t in enumerate(self.table.tracks_model.tracks) if t.id == track_id]
        return rows[nth] if nth < len(rows) else None

    def remove_from_playlist(self, row: int):
        playlist = self.collection
        track, nth = self._copy_at(row)

        def done(_):
            self.notify(f"Removed \u201c{track.name}\u201d from {playlist.name}.")
            at = self._row_of(track.id, nth)
            if self.collection is playlist and at is not None:
                tracks = list(self.table.tracks_model.tracks)
                del tracks[at]
                self._replace_tracks(tracks, min(at, len(tracks) - 1))

        self.change(
            lambda: self.library.remove(playlist.id, track.id, nth), done, self._reload_collection
        )

    def move_in_playlist(self, row: int, up: bool):
        playlist = self.collection
        track, nth = self._copy_at(row)

        def done(_):
            at = self._row_of(track.id, nth)
            if self.collection is not playlist or at is None:
                return
            tracks = list(self.table.tracks_model.tracks)
            to = at - 1 if up else at + 1
            if 0 <= to < len(tracks):
                tracks[at], tracks[to] = tracks[to], tracks[at]
                self._replace_tracks(tracks, to)

        self.change(
            lambda: self.library.move(playlist.id, track.id, nth, up), done, self._reload_collection
        )

    def _replace_tracks(self, tracks, select: int = -1):
        """Show an edited list without losing the sorting or the scroll position."""
        header = self.table.horizontalHeader()
        column, order = header.sortIndicatorSection(), header.sortIndicatorOrder()
        scroll = self.table.verticalScrollBar()
        position = scroll.value()
        self.table.set_tracks(tracks)
        if column >= 0:
            self.table.sortByColumn(column, order)
        if select >= 0:
            index = self.table.tracks_model.index(select, 0)
            self.table.selectRow(self.table.model().mapFromSource(index).row())
        scroll.setValue(position)
        self.table.set_note(NO_TRACKS if self.collection is not None else NO_LIKED_TRACKS)
        self._mark_playing()
        self._update_play_all()

    # ------------------------------------------------------ playback helpers

    def _current_table(self):
        view = self._scroller()
        return view if isinstance(view, TrackTable) and not view.is_queue else None

    def _update_play_all(self):
        table = self._current_table()
        self.play_all.setVisible(bool(table and table.tracks_model.tracks))

    def _play_all(self):
        table = self._current_table()
        if table:
            self.player.play_tracks(table.visible_tracks(), None)

    def _refresh_queue(self):
        self.queue_table.set_tracks(self.player.queue.items)
        self.queue_table.set_note("The queue is empty.")
        self._mark_playing()

    def _mark_playing(self):
        current = self.player.queue.current
        self.table.tracks_model.set_playing(current)
        self.found_tracks.tracks_model.set_playing(current)
        self.artist_tracks.tracks_model.set_playing(current)
        self.queue_table.tracks_model.set_playing(current, self.player.queue.pos)

    def _playable(self, playable):
        if playable is None:
            return
        # A new stream may have rotated the tokens.
        self.tasks.run(self.account.persist)
        if self.streams.quality.endswith("LOSSLESS") and not playable.lossless:
            self.notify("TIDAL has no lossless stream for this track; playing what it sent.")
