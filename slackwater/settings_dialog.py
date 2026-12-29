"""The playback settings window. Changes apply as they are made."""

from PySide6.QtCore import Qt
from PySide6.QtWidgets import (
    QCheckBox,
    QComboBox,
    QDialog,
    QDialogButtonBox,
    QFormLayout,
    QGroupBox,
    QLabel,
    QListWidget,
    QListWidgetItem,
    QPushButton,
    QSpinBox,
    QVBoxLayout,
)

from .player import MAX_CROSSFADE

NORMALIZE = (
    ("off", "Off"),
    ("track", "Even out every track"),
    ("album", "Even out albums, keeping their own dynamics"),
)


def _hint(text: str) -> QLabel:
    label = QLabel(text)
    label.setWordWrap(True)
    font = label.font()
    font.setPointSizeF(font.pointSizeF() * 0.9)
    label.setFont(font)
    return label


class SettingsDialog(QDialog):
    def __init__(self, window):
        super().__init__(window)
        self.window_ = window
        player = window.player
        self.setWindowTitle("Playback settings")
        self.setMinimumWidth(480)
        layout = QVBoxLayout(self)

        playback = QGroupBox("Playback")
        form = QFormLayout(playback)
        self.normalize = QComboBox()
        for value, label in NORMALIZE:
            self.normalize.addItem(label, value)
        self.normalize.setCurrentIndex(self.normalize.findData(player.normalize))
        self.normalize.currentIndexChanged.connect(
            lambda _i: window.set_option("normalize", self.normalize.currentData())
        )
        form.addRow("Normalize audio:", self.normalize)
        form.addRow(_hint("Turns loud tracks down. The output is then no longer bit-perfect."))
        self.crossfade = QSpinBox()
        self.crossfade.setRange(0, MAX_CROSSFADE)
        self.crossfade.setSuffix(" seconds")
        self.crossfade.setSpecialValueText("Off (gapless)")
        self.crossfade.setValue(player.crossfade)
        self.crossfade.valueChanged.connect(lambda v: window.set_option("crossfade", v))
        form.addRow("Crossfade:", self.crossfade)
        self.autoplay = QCheckBox("Play similar tracks when the queue ends")
        self.autoplay.setChecked(player.autoplay)
        self.autoplay.toggled.connect(lambda on: window.set_option("autoplay", on))
        form.addRow("Autoplay:", self.autoplay)
        layout.addWidget(playback)

        content = QGroupBox("Content filters")
        inside = QVBoxLayout(content)
        self.explicit = QCheckBox("Allow explicit content")
        self.ai = QCheckBox("Allow content that TIDAL labels as AI")
        for box, name in ((self.explicit, "explicit"), (self.ai, "ai")):
            box.setChecked(getattr(player.rules, name))
            box.toggled.connect(lambda on, name=name: window.set_option(name, on))
            inside.addWidget(box)
        inside.addWidget(_hint("Filtered tracks are greyed out and skipped."))
        layout.addWidget(content)

        blocked = QGroupBox("Blocked content")
        inside = QVBoxLayout(blocked)
        self.blocked = QListWidget()
        self.blocked.currentItemChanged.connect(lambda *_: self._update_unblock())
        inside.addWidget(self.blocked)
        self.unblock = QPushButton("Unblock")
        self.unblock.clicked.connect(self._unblock)
        inside.addWidget(self.unblock, alignment=Qt.AlignRight)
        inside.addWidget(
            _hint(
                "To block something, right-click a track or album. Blocks are saved to "
                "your TIDAL account, so they apply in TIDAL's own apps too."
            )
        )
        layout.addWidget(blocked)

        buttons = QDialogButtonBox(QDialogButtonBox.Close)
        buttons.rejected.connect(self.reject)
        layout.addWidget(buttons)
        self.refresh()

    def refresh(self):
        """List what is blocked now."""
        self.blocked.clear()
        for kind, label in (("artist", "Artist"), ("track", "Track")):
            entries = self.window_.player.rules.blocked[kind]
            for ident, name in sorted(entries.items(), key=lambda entry: entry[1].casefold()):
                item = QListWidgetItem(f"{label}: {name}")
                item.setData(Qt.UserRole, (kind, ident, name))
                self.blocked.addItem(item)
        self._update_unblock()

    def _update_unblock(self):
        self.unblock.setEnabled(self.blocked.currentItem() is not None)

    def _unblock(self):
        item = self.blocked.currentItem()
        if item is not None:
            kind, ident, name = item.data(Qt.UserRole)
            self.unblock.setEnabled(False)
            self.window_.set_blocked(kind, ident, name, False)
