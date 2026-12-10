"""Room settings dialog (host controls)."""
from __future__ import annotations

from typing import Any, Dict

from qgis.PyQt.QtWidgets import (
    QCheckBox,
    QComboBox,
    QDialog,
    QFormLayout,
    QHBoxLayout,
    QLabel,
    QLineEdit,
    QListWidget,
    QListWidgetItem,
    QPushButton,
    QSpinBox,
    QTabWidget,
    QVBoxLayout,
    QWidget,
)

from ..utils.geometry import geometry_to_geojson
from .common import SecretField, color_icon, confirm, is_valid_code, set_status, status_label

PERMISSION_LABELS = [
    ("edit_others", "Participants may edit annotations created by others"),
    ("delete_others", "Participants may delete annotations created by others"),
    ("export", "Participants may export annotations"),
    ("import_features", "Participants may import annotations"),
    ("restore_history", "Participants may restore earlier versions"),
    ("manage_classes", "Participants may manage annotation classes"),
]


class RoomSettingsDialog(QDialog):
    def __init__(self, controller, parent=None) -> None:
        super().__init__(parent)
        self.controller = controller
        room = controller.room
        self.setWindowTitle(f"Room settings – {room.project_name} ({room.room_code})")
        self.setMinimumWidth(540)
        lay = QVBoxLayout(self)
        self.tabs = QTabWidget()
        lay.addWidget(self.tabs)
        self.tabs.addTab(self._general_tab(), "General")
        self.tabs.addTab(self._permissions_tab(), "Permissions")
        self.tabs.addTab(self._collab_tab(), "Collaboration")
        self.tabs.addTab(self._participants_tab(), "Participants")
        self.tabs.addTab(self._security_tab(), "Security")
        self.status = status_label()
        lay.addWidget(self.status)
        row = QHBoxLayout()
        row.addStretch(1)
        close = QPushButton("Close")
        close.clicked.connect(self.reject)
        self.save_btn = QPushButton("Save settings")
        self.save_btn.clicked.connect(self.save)
        row.addWidget(close)
        row.addWidget(self.save_btn)
        lay.addLayout(row)
        controller.sync.participantsChanged.connect(self._fill_participants)
        self.finished.connect(lambda _r: self._disconnect())

    def _disconnect(self) -> None:
        try:
            self.controller.sync.participantsChanged.disconnect(self._fill_participants)
        except (TypeError, RuntimeError):
            pass

    # ---------------------------------------------------------------- tabs
    def _general_tab(self) -> QWidget:
        room = self.controller.room
        w = QWidget()
        form = QFormLayout(w)
        self.name = QLineEdit(room.project_name)
        self.name.setMaxLength(120)
        form.addRow("Room name", self.name)
        self.max_p = QSpinBox()
        self.max_p.setRange(1, 10)
        self.max_p.setValue(room.max_participants)
        form.addRow("Maximum participants", self.max_p)
        self.locked = QCheckBox("Lock the room (no new participants can join)")
        self.locked.setChecked(room.status == "locked")
        form.addRow("", self.locked)
        form.addRow("Annotation CRS", QLabel(f"{room.project_crs} (fixed when the room was created)"))
        return w

    def _permissions_tab(self) -> QWidget:
        perms = self.controller.room.settings.get("permissions") or {}
        w = QWidget()
        lay = QVBoxLayout(w)
        self.perm_boxes: Dict[str, QCheckBox] = {}
        for key, label in PERMISSION_LABELS:
            cb = QCheckBox(label)
            cb.setChecked(bool(perms.get(key, False)))
            self.perm_boxes[key] = cb
            lay.addWidget(cb)
        lay.addWidget(QLabel("The host always has every permission."))
        lay.addStretch(1)
        return w

    def _collab_tab(self) -> QWidget:
        s = self.controller.room.settings
        snap = s.get("snapping") or {}
        w = QWidget()
        form = QFormLayout(w)
        self.layer_mode = QComboBox()
        self.layer_mode.addItem("One layer with a class field", "single")
        self.layer_mode.addItem("One layer per class", "per_class")
        self.layer_mode.setCurrentIndex(0 if s.get("layer_mode", "single") == "single" else 1)
        form.addRow("Default layer organisation", self.layer_mode)
        self.snap_enabled = QCheckBox("Enable snapping")
        self.snap_enabled.setChecked(bool(snap.get("enabled", True)))
        form.addRow("", self.snap_enabled)
        self.snap_mode = QComboBox()
        for label, val in (("Vertices and segments", "vertex_and_segment"), ("Vertices", "vertex"),
                           ("Segments", "segment")):
            self.snap_mode.addItem(label, val)
        self.snap_mode.setCurrentIndex(max(0, self.snap_mode.findData(snap.get("mode", "vertex_and_segment"))))
        form.addRow("Snap to", self.snap_mode)
        self.snap_tol = QSpinBox()
        self.snap_tol.setRange(1, 100)
        self.snap_tol.setSuffix(" px")
        self.snap_tol.setValue(int(snap.get("tolerance_px", 10)))
        form.addRow("Snapping tolerance", self.snap_tol)
        self.cursors = QCheckBox("Show teammates' cursors")
        self.cursors.setChecked(bool(s.get("cursor_visibility", True)))
        form.addRow("", self.cursors)
        self.previews = QCheckBox("Show live drawing previews")
        self.previews.setChecked(bool(s.get("drawing_previews", True)))
        form.addRow("", self.previews)
        self.rate = QSpinBox()
        self.rate.setRange(10, 20)
        self.rate.setSuffix(" updates/s")
        self.rate.setValue(min(20, max(10, int(s.get("cursor_rate_hz", 15)))))
        form.addRow("Live update rate", self.rate)
        self.offline = QComboBox()
        self.offline.addItem("Allow creating annotations while offline", "create_only")
        self.offline.addItem("Disable all editing while offline", "disabled")
        self.offline.setCurrentIndex(0 if s.get("offline_editing", "create_only") == "create_only" else 1)
        form.addRow("Offline mode", self.offline)
        self.multipolygon = QCheckBox("Allow multi-part polygons")
        self.multipolygon.setChecked(bool(s.get("allow_multipolygon", True)))
        form.addRow("", self.multipolygon)
        self.enforce_boundary = QCheckBox("Annotations must lie inside the project boundary")
        self.enforce_boundary.setChecked(bool(s.get("enforce_boundary", False)))
        form.addRow("", self.enforce_boundary)
        brow = QHBoxLayout()
        self.boundary_label = QLabel("Boundary set" if s.get("boundary") else "No boundary")
        b_extent = QPushButton("Use canvas extent")
        b_extent.clicked.connect(self._boundary_from_extent)
        b_sel = QPushButton("Use selected annotation")
        b_sel.clicked.connect(self._boundary_from_selection)
        b_clear = QPushButton("Clear")
        b_clear.clicked.connect(self._clear_boundary)
        brow.addWidget(self.boundary_label)
        brow.addWidget(b_extent)
        brow.addWidget(b_sel)
        brow.addWidget(b_clear)
        form.addRow("Boundary", brow)
        self._boundary_change: Any = None
        return w

    def _participants_tab(self) -> QWidget:
        w = QWidget()
        lay = QVBoxLayout(w)
        self.plist = QListWidget()
        lay.addWidget(self.plist)
        row = QHBoxLayout()
        rem = QPushButton("Remove participant")
        rem.clicked.connect(self._remove_participant)
        host = QPushButton("Make host…")
        host.clicked.connect(self._transfer_host)
        row.addWidget(rem)
        row.addWidget(host)
        row.addStretch(1)
        lay.addLayout(row)
        lay.addWidget(QLabel("Removing a participant disconnects them; they would need the room key to rejoin "
                             "(change the key to keep them out)."))
        self._fill_participants()
        return w

    def _security_tab(self) -> QWidget:
        w = QWidget()
        lay = QVBoxLayout(w)
        form = QFormLayout()
        self.new_key = SecretField("new 5-digit key")
        form.addRow("New room key", self.new_key)
        self.new_key2 = SecretField("repeat")
        form.addRow("Confirm", self.new_key2)
        self.revoke = QCheckBox("Disconnect everyone else (they must rejoin with the new key)")
        form.addRow("", self.revoke)
        lay.addLayout(form)
        change = QPushButton("Change room key")
        change.clicked.connect(self._change_key)
        lay.addWidget(change)
        lay.addSpacing(20)
        lay.addWidget(QLabel("<b>Close the room</b>: everyone is disconnected and no one can rejoin. "
                             "Annotations stay on the server for export by the administrator."))
        crow = QHBoxLayout()
        close_btn = QPushButton("Close room")
        close_btn.clicked.connect(lambda: self._close_room(False))
        arch_btn = QPushButton("Close and archive")
        arch_btn.clicked.connect(lambda: self._close_room(True))
        crow.addWidget(close_btn)
        crow.addWidget(arch_btn)
        crow.addStretch(1)
        lay.addLayout(crow)
        lay.addStretch(1)
        return w

    # ------------------------------------------------------------- helpers
    def _fill_participants(self) -> None:
        self.plist.clear()
        me = self.controller.room.participant_id if self.controller.room else ""
        for p in sorted(self.controller.sync.participants.values(), key=lambda p: p.display_name.lower()):
            label = f"{p.display_name}{' (you)' if p.id == me else ''} – {p.role}"
            item = QListWidgetItem(color_icon(p.color), label)
            item.setData(256, p.id)
            self.plist.addItem(item)

    def _selected_pid(self):
        item = self.plist.currentItem()
        return item.data(256) if item else None

    def _remove_participant(self) -> None:
        pid = self._selected_pid()
        if not pid or pid == self.controller.room.participant_id:
            return set_status(self.status, "Select another participant first.", "warning")
        p = self.controller.sync.participants.get(pid)
        if not confirm(self, "Remove participant", f"Remove {p.display_name if p else 'this participant'}?"):
            return
        self.controller.remove_participant(pid, lambda res: set_status(
            self.status, "Participant removed." if res.ok else res.user_message(), "success" if res.ok else "warning"))

    def _transfer_host(self) -> None:
        pid = self._selected_pid()
        if not pid or pid == self.controller.room.participant_id:
            return set_status(self.status, "Select another participant first.", "warning")
        p = self.controller.sync.participants.get(pid)
        if not confirm(self, "Transfer host", f"Offer host control to {p.display_name if p else 'them'}? "
                                              "You become a regular participant once they accept."):
            return
        self.controller.offer_host_transfer(pid, lambda res: set_status(
            self.status, "Host transfer offered; waiting for them to accept." if res.ok else res.user_message(),
            "success" if res.ok else "warning"))

    def _change_key(self) -> None:
        k1, k2 = self.new_key.text(), self.new_key2.text()
        if not is_valid_code(k1):
            return set_status(self.status, "The key must be exactly 5 digits.", "warning")
        if k1 != k2:
            return set_status(self.status, "The keys do not match.", "warning")

        def done(res) -> None:
            self.new_key.clear()
            self.new_key2.clear()
            set_status(self.status, "Room key changed. Tell your team the new key." if res.ok else res.user_message(),
                       "success" if res.ok else "warning")

        self.controller.rotate_key(k1, self.revoke.isChecked(), done)

    def _close_room(self, archive: bool) -> None:
        if not confirm(self, "Close room", "Close this room for everyone? This cannot be undone from the plugin."):
            return

        def done(res) -> None:
            if res.ok:
                self.accept()
            else:
                set_status(self.status, res.user_message(), "warning")

        self.controller.close_room(archive, done)

    def _boundary_from_extent(self) -> None:
        from qgis.core import QgsCsException, QgsGeometry

        c = self.controller
        try:
            rect = c.bridge.to_canonical_rect(c.canvas.extent())
            if rect.isNull() or rect.isEmpty() or rect.width() <= 0 or rect.height() <= 0:
                raise ValueError("empty extent")
            boundary = geometry_to_geojson(QgsGeometry.fromRect(rect))
        except (ValueError, QgsCsException):
            return set_status(self.status, "The map view has no usable extent. Load your imagery and zoom to the "
                                           "project area first.", "warning")
        self._boundary_change = boundary
        self.boundary_label.setText("Boundary: canvas extent (unsaved)")

    def _boundary_from_selection(self) -> None:
        ids = self.controller.selected_ids()
        if len(ids) != 1:
            return set_status(self.status, "Select exactly one annotation to use as the boundary.", "warning")
        geom = self.controller.layers.geometry(ids[0])
        try:
            self._boundary_change = geometry_to_geojson(geom)
        except ValueError as exc:
            return set_status(self.status, f"That annotation cannot be used as a boundary: {exc}.", "warning")
        self.boundary_label.setText("Boundary: selected annotation (unsaved)")

    def _clear_boundary(self) -> None:
        self._boundary_change = "clear"
        self.boundary_label.setText("No boundary (unsaved)")

    def save(self) -> None:
        settings: Dict[str, Any] = {
            "permissions": {k: cb.isChecked() for k, cb in self.perm_boxes.items()},
            "layer_mode": self.layer_mode.currentData(),
            "snapping": {"enabled": self.snap_enabled.isChecked(), "tolerance_px": self.snap_tol.value(),
                         "mode": self.snap_mode.currentData()},
            "cursor_visibility": self.cursors.isChecked(),
            "drawing_previews": self.previews.isChecked(),
            "cursor_rate_hz": self.rate.value(),
            "offline_editing": self.offline.currentData(),
            "allow_multipolygon": self.multipolygon.isChecked(),
            "enforce_boundary": self.enforce_boundary.isChecked(),
        }
        if self._boundary_change == "clear":
            settings["clear_boundary"] = True
        elif self._boundary_change:
            settings["boundary"] = self._boundary_change
        body = {"project_name": self.name.text().strip() or self.controller.room.project_name,
                "max_participants": self.max_p.value(),
                "status": "locked" if self.locked.isChecked() else "open",
                "settings": settings}
        self.save_btn.setEnabled(False)

        def done(res) -> None:
            self.save_btn.setEnabled(True)
            if res.ok:
                self._boundary_change = None
                set_status(self.status, "Settings saved and applied for everyone.", "success")
            else:
                set_status(self.status, res.user_message(), "warning")

        self.controller.update_room(body, done)
