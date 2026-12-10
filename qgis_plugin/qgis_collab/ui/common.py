"""Shared widgets and helpers for the plugin UI."""
from __future__ import annotations

import secrets
from typing import Optional

from qgis.PyQt.QtCore import QRegularExpression, Qt
from qgis.PyQt.QtGui import QColor, QGuiApplication, QIcon, QPixmap, QRegularExpressionValidator
from qgis.PyQt.QtWidgets import (
    QDialogButtonBox,
    QFrame,
    QHBoxLayout,
    QLabel,
    QLineEdit,
    QMessageBox,
    QToolButton,
    QWidget,
)

from ..utils.compat import qt_enum

PASSWORD = qt_enum(QLineEdit, "EchoMode.Password", "Password")
NORMAL = qt_enum(QLineEdit, "EchoMode.Normal", "Normal")
RICH = qt_enum(Qt, "TextFormat.RichText", "RichText")
HLINE = qt_enum(QFrame, "Shape.HLine", "HLine")
SUNKEN = qt_enum(QFrame, "Shadow.Sunken", "Sunken")
ALIGN_CENTER = qt_enum(Qt, "AlignmentFlag.AlignCenter", "AlignCenter")
SELECTABLE = qt_enum(Qt, "TextInteractionFlag.TextSelectableByMouse", "TextSelectableByMouse")
MSG_YES = qt_enum(QMessageBox, "StandardButton.Yes", "Yes")
MSG_NO = qt_enum(QMessageBox, "StandardButton.No", "No")

STATE_COLORS = {
    "Connected": "#2e7d32",
    "Connecting": "#f9a825",
    "Reconnecting": "#ef6c00",
    "Synchronizing": "#1565c0",
    "Conflict detected": "#c62828",
    "Save failed": "#c62828",
    "Disconnected": "#757575",
}

LEVEL_COLORS = {"info": "#1565c0", "success": "#2e7d32", "warning": "#ef6c00", "critical": "#c62828"}


def room_code_validator(parent=None) -> QRegularExpressionValidator:
    return QRegularExpressionValidator(QRegularExpression(r"^\d{0,5}$"), parent)


def key_validator(parent=None) -> QRegularExpressionValidator:
    return QRegularExpressionValidator(QRegularExpression(r"^\d{0,5}$"), parent)


def generate_key() -> str:
    """A random 5-digit numeric room key (leading zeros allowed)."""
    return f"{secrets.randbelow(100000):05d}"


def is_valid_code(text: str) -> bool:
    return len(text) == 5 and text.isdigit()


def copy_to_clipboard(text: str) -> None:
    QGuiApplication.clipboard().setText(text)


def hline() -> QFrame:
    f = QFrame()
    f.setFrameShape(HLINE)
    f.setFrameShadow(SUNKEN)
    return f


def color_icon(color: str, size: int = 12) -> QIcon:
    pm = QPixmap(size, size)
    pm.fill(QColor(color))
    return QIcon(pm)


def confirm(parent: Optional[QWidget], title: str, text: str) -> bool:
    return QMessageBox.question(parent, title, text, MSG_YES | MSG_NO, MSG_NO) == MSG_YES


class SecretField(QWidget):
    """Masked 5-digit input with a show/hide toggle."""

    def __init__(self, placeholder: str = "5-digit key", parent: Optional[QWidget] = None) -> None:
        super().__init__(parent)
        lay = QHBoxLayout(self)
        lay.setContentsMargins(0, 0, 0, 0)
        self.edit = QLineEdit()
        self.edit.setEchoMode(PASSWORD)
        self.edit.setValidator(key_validator(self.edit))
        self.edit.setPlaceholderText(placeholder)
        self.edit.setMaxLength(5)
        self.toggle = QToolButton()
        self.toggle.setText("Show")
        self.toggle.setCheckable(True)
        self.toggle.toggled.connect(self._toggle)
        lay.addWidget(self.edit)
        lay.addWidget(self.toggle)

    def _toggle(self, shown: bool) -> None:
        self.edit.setEchoMode(NORMAL if shown else PASSWORD)
        self.toggle.setText("Hide" if shown else "Show")

    def text(self) -> str:
        return self.edit.text().strip()

    def setText(self, text: str) -> None:  # noqa: N802 (Qt naming)
        self.edit.setText(text)

    def clear(self) -> None:
        self.edit.clear()


def status_label() -> QLabel:
    lbl = QLabel()
    lbl.setWordWrap(True)
    lbl.setTextFormat(RICH)
    return lbl


def set_status(label: QLabel, text: str, level: str = "info") -> None:
    color = LEVEL_COLORS.get(level, "#333")
    safe = (text or "").replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")
    label.setText(f'<span style="color:{color}">{safe}</span>' if safe else "")

BTN_OK = qt_enum(QDialogButtonBox, "StandardButton.Ok", "Ok")
BTN_SAVE = qt_enum(QDialogButtonBox, "StandardButton.Save", "Save")
BTN_CANCEL = qt_enum(QDialogButtonBox, "StandardButton.Cancel", "Cancel")
BTN_CLOSE = qt_enum(QDialogButtonBox, "StandardButton.Close", "Close")
