"""Join Room dialog: find the room by ID, then authenticate with the key."""
from __future__ import annotations

from typing import Any, Dict, Optional

from qgis.PyQt.QtWidgets import (
    QCheckBox,
    QDialog,
    QFormLayout,
    QGroupBox,
    QHBoxLayout,
    QLabel,
    QLineEdit,
    QPushButton,
    QVBoxLayout,
)

from .common import PASSWORD, SecretField, is_valid_code, room_code_validator, set_status, status_label

AVAILABILITY = {
    "available": "Open – you can join",
    "full": "Full – the participant limit is reached",
    "locked": "Locked by the host – only existing participants can rejoin",
    "closed": "Closed",
    "archived": "Archived",
}


class JoinRoomDialog(QDialog):
    def __init__(self, controller, parent=None, room_code: str = "") -> None:
        super().__init__(parent)
        self.controller = controller
        self.result_data: Optional[Dict[str, Any]] = None
        self.setWindowTitle("QGIS Collab – Join Room")
        self.setMinimumWidth(440)
        lay = QVBoxLayout(self)

        find = QHBoxLayout()
        self.code = QLineEdit(room_code or controller.settings.last_room)
        self.code.setValidator(room_code_validator(self.code))
        self.code.setMaxLength(5)
        self.code.setPlaceholderText("5-digit Room ID")
        self.code.textChanged.connect(self._code_changed)
        self.find_btn = QPushButton("Find Room")
        self.find_btn.clicked.connect(self.find)
        find.addWidget(QLabel("Room ID"))
        find.addWidget(self.code)
        find.addWidget(self.find_btn)
        lay.addLayout(find)
        self.room_info = status_label()
        lay.addWidget(self.room_info)

        self.auth = QGroupBox("Join")
        form = QFormLayout(self.auth)
        self.key = SecretField("5-digit room key")
        form.addRow("Room key", self.key)
        self.name = QLineEdit(controller.settings.display_name)
        self.name.setMaxLength(40)
        form.addRow("Your display name", self.name)
        self.recover = QCheckBox("I am the host on a new computer (use a recovery token)")
        self.recover.toggled.connect(lambda on: self.token.setVisible(on))
        form.addRow("", self.recover)
        self.token = QLineEdit()
        self.token.setEchoMode(PASSWORD)
        self.token.setPlaceholderText("host recovery token")
        self.token.setVisible(False)
        form.addRow("", self.token)
        lay.addWidget(self.auth)
        self.auth.setEnabled(False)

        self.status = status_label()
        lay.addWidget(self.status)
        buttons = QHBoxLayout()
        buttons.addStretch(1)
        cancel = QPushButton("Cancel")
        cancel.clicked.connect(self.reject)
        self.join_btn = QPushButton("Join Collaboration")
        self.join_btn.setEnabled(False)
        self.join_btn.clicked.connect(self.join)
        buttons.addWidget(cancel)
        buttons.addWidget(self.join_btn)
        lay.addLayout(buttons)
        if is_valid_code(self.code.text()):
            self.find_btn.setDefault(True)

    def _code_changed(self) -> None:
        self.auth.setEnabled(False)
        self.join_btn.setEnabled(False)
        self.room_info.clear()

    def find(self) -> None:
        code = self.code.text().strip()
        if not is_valid_code(code):
            set_status(self.status, "A Room ID has exactly 5 digits (leading zeros included).", "warning")
            return
        if not self.controller.settings.server_url:
            set_status(self.status, "Configure the server first (Server settings on the home page).", "warning")
            return
        set_status(self.status, "Looking up room…")
        self.find_btn.setEnabled(False)

        def done(res) -> None:
            self.find_btn.setEnabled(True)
            if not res.ok:
                set_status(self.status, res.user_message(), "warning")
                return
            d = res.data
            set_status(self.status, "")
            avail = AVAILABILITY.get(d.get("availability"), d.get("availability", ""))
            set_status(self.room_info, f"{d['project_name']} – {d['participant_count']}/{d['max_participants']} "
                                       f"participants. {avail}.", "success" if d.get("joinable") else "warning")
            # A locked room can still be rejoined by existing participants,
            # so the form stays usable unless the room is closed.
            usable = d.get("availability") not in ("closed", "archived")
            self.auth.setEnabled(usable)
            self.join_btn.setEnabled(usable)
            if usable:
                self.join_btn.setDefault(True)
                self.key.edit.setFocus()

        self.controller.lookup_room(code, done)

    def join(self) -> None:
        code = self.code.text().strip()
        key = self.key.text()
        name = self.name.text().strip()
        if not is_valid_code(key):
            set_status(self.status, "The room key has exactly 5 digits.", "warning")
            return
        if not name:
            set_status(self.status, "Enter your display name.", "warning")
            return
        token = self.token.text().strip() if self.recover.isChecked() else None
        self.join_btn.setEnabled(False)
        set_status(self.status, "Joining…")

        def done(res) -> None:
            self.join_btn.setEnabled(True)
            self.key.clear()
            if not res.ok:
                set_status(self.status, res.user_message(), "warning")
                return
            if token and res.data.get("role") == "host":
                self.controller.store_recovered_host_token(code, token)
            self.token.clear()
            self.result_data = res.data
            self.accept()

        self.controller.join_room(code, key, name, done, host_token=token)
