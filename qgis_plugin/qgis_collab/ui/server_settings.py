"""Server connection settings dialog."""
from __future__ import annotations

from qgis.PyQt.QtWidgets import (
    QCheckBox,
    QDialog,
    QDialogButtonBox,
    QFormLayout,
    QLineEdit,
    QPushButton,
    QVBoxLayout,
)

from ..services.session_manager import normalize_server_url, validate_server_url
from ..utils import logging as log
from .common import BTN_CANCEL, BTN_SAVE, set_status, status_label


class ServerSettingsDialog(QDialog):
    def __init__(self, controller, parent=None) -> None:
        super().__init__(parent)
        self.controller = controller
        self.setWindowTitle("QGIS Collab – Server settings")
        self.setMinimumWidth(460)
        s = controller.settings
        lay = QVBoxLayout(self)
        form = QFormLayout()
        self.url = QLineEdit(s.server_url)
        self.url.setPlaceholderText("https://collab.example.com")
        form.addRow("Server URL", self.url)
        self.insecure = QCheckBox("Allow insecure HTTP (testing only – keys are sent unencrypted)")
        self.insecure.setChecked(s.allow_insecure)
        form.addRow("", self.insecure)
        self.name = QLineEdit(s.display_name)
        self.name.setMaxLength(40)
        form.addRow("Default display name", self.name)
        self.debug = QCheckBox("Verbose diagnostic logging (secrets are always redacted)")
        self.debug.setChecked(s.debug_logging)
        form.addRow("", self.debug)
        lay.addLayout(form)
        self.test_btn = QPushButton("Test connection")
        self.test_btn.clicked.connect(self.test)
        lay.addWidget(self.test_btn)
        self.status = status_label()
        lay.addWidget(self.status)
        buttons = QDialogButtonBox(BTN_SAVE | BTN_CANCEL)
        buttons.accepted.connect(self.save)
        buttons.rejected.connect(self.reject)
        lay.addWidget(buttons)

    def _checked_url(self):
        url = normalize_server_url(self.url.text())
        ok, msg = validate_server_url(url, self.insecure.isChecked())
        if not ok:
            set_status(self.status, msg, "warning")
            return None
        return url

    def test(self) -> None:
        url = self._checked_url()
        if not url:
            return
        set_status(self.status, "Contacting server…")
        self.test_btn.setEnabled(False)

        def done(res) -> None:
            if res.ok and isinstance(res.data, dict):
                d = res.data
                head = (f"Server: {d.get('name', 'server')} version {d.get('version', '?')} "
                        f"(protocol {d.get('protocol_version', '?')}).")
                set_status(self.status, head + " Checking the live connection…")
                self._test_live(url, head)
            else:
                self.test_btn.setEnabled(True)
                set_status(self.status, res.user_message(), "warning")

        self.controller.test_connection(url, done)

    def _test_live(self, url: str, head: str) -> None:
        """Open the WebSocket channel (without joining a room) to check TLS, proxies and upgrade support."""
        from ..services.websocket_client import create_transport, http_to_ws

        t = create_transport(self)
        state = {"done": False, "error": ""}

        def finish(ok: bool, msg: str) -> None:
            if state["done"]:
                return
            state["done"] = True
            self.test_btn.setEnabled(True)
            if ok:
                set_status(self.status, head + " Live connection: OK.", "success")
            else:
                set_status(self.status, head + f" Live connection FAILED: {msg}. Annotations cannot sync in real "
                                               "time; see Troubleshooting in the user guide.", "warning")
            t.abort()
            t.deleteLater()

        t.connected.connect(lambda: finish(True, ""))
        t.errorOccurred.connect(lambda msg: state.__setitem__("error", msg))
        t.disconnected.connect(lambda code, reason: finish(False, state["error"] or reason or
                                                           f"closed with code {code}"))
        try:
            t.open(http_to_ws(url) + "/ws/v1/rooms/00000")
        except Exception as exc:
            finish(False, str(exc))

    def save(self) -> None:
        url = self._checked_url()
        if not url:
            return
        s = self.controller.settings
        s.allow_insecure = self.insecure.isChecked()
        s.display_name = self.name.text().strip()
        s.debug_logging = self.debug.isChecked()
        log.set_debug(self.debug.isChecked())
        self.controller.set_server(url)
        self.accept()
