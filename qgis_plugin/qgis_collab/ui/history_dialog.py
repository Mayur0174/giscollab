"""Annotation history: browse changes and restore earlier versions.

Restoring never rewrites history: it creates a new revision whose content is
the selected earlier version.
"""
from __future__ import annotations

from typing import Any, Dict, List, Optional

from qgis.PyQt.QtWidgets import (
    QAbstractItemView,
    QCheckBox,
    QComboBox,
    QDialog,
    QHBoxLayout,
    QLabel,
    QPushButton,
    QTableWidget,
    QTableWidgetItem,
    QVBoxLayout,
)

from ..utils.compat import qt_enum
from .common import confirm, set_status, status_label

SELECT_ROWS = qt_enum(QAbstractItemView, "SelectionBehavior.SelectRows", "SelectRows")
NO_EDIT = qt_enum(QAbstractItemView, "EditTrigger.NoEditTriggers", "NoEditTriggers")
OPS = [("All operations", None), ("Created", "created"), ("Modified", "modified"), ("Reclassified", "reclassified"),
       ("Deleted", "deleted"), ("Restored", "restored")]


class HistoryDialog(QDialog):
    def __init__(self, controller, parent=None, feature_id: Optional[str] = None) -> None:
        super().__init__(parent)
        self.controller = controller
        self.entries: List[Dict[str, Any]] = []
        self.next_before: Optional[int] = None
        self.setWindowTitle("Annotation history")
        self.resize(820, 460)
        lay = QVBoxLayout(self)
        filters = QHBoxLayout()
        self.only_selected = QCheckBox("Selected annotation only")
        self.only_selected.setChecked(feature_id is not None)
        self._feature_id = feature_id
        self.who = QComboBox()
        self.who.addItem("Everyone", None)
        for p in sorted(controller.sync.participants.values(), key=lambda p: p.display_name.lower()):
            self.who.addItem(p.display_name, p.id)
        self.klass = QComboBox()
        self.klass.addItem("All classes", None)
        for c in controller.room.sorted_classes():
            self.klass.addItem(c.name, c.id)
        self.op = QComboBox()
        for label, val in OPS:
            self.op.addItem(label, val)
        refresh = QPushButton("Refresh")
        refresh.clicked.connect(self.reload)
        for w in (self.only_selected, self.who, self.klass, self.op, refresh):
            filters.addWidget(w)
        filters.addStretch(1)
        lay.addLayout(filters)
        self.table = QTableWidget(0, 6)
        self.table.setHorizontalHeaderLabels(["Time (UTC)", "Participant", "Operation", "Class", "Version", "Annotation"])
        self.table.setSelectionBehavior(SELECT_ROWS)
        self.table.setEditTriggers(NO_EDIT)
        self.table.horizontalHeader().setStretchLastSection(True)
        lay.addWidget(self.table)
        row = QHBoxLayout()
        self.more = QPushButton("Load older")
        self.more.clicked.connect(lambda: self.load(self.next_before))
        zoom = QPushButton("Zoom to annotation")
        zoom.clicked.connect(self.zoom)
        self.restore_btn = QPushButton("Restore this version")
        self.restore_btn.clicked.connect(self.restore)
        self.restore_btn.setEnabled(controller.room.permission("restore_history"))
        row.addWidget(self.more)
        row.addStretch(1)
        row.addWidget(zoom)
        row.addWidget(self.restore_btn)
        lay.addLayout(row)
        lay.addWidget(QLabel("Restoring creates a new revision with the selected version's shape, class and "
                             "attributes. Nothing is deleted from history."))
        self.status = status_label()
        lay.addWidget(self.status)
        for w in (self.only_selected,):
            w.toggled.connect(self.reload)
        for w in (self.who, self.klass, self.op):
            w.currentIndexChanged.connect(self.reload)
        self.reload()

    def _feature_filter(self) -> Optional[str]:
        if not self.only_selected.isChecked():
            return None
        if self._feature_id:
            return self._feature_id
        ids = self.controller.selected_ids()
        return ids[0] if ids else None

    def reload(self) -> None:
        self.entries = []
        self.table.setRowCount(0)
        if self.only_selected.isChecked() and not self._feature_filter():
            set_status(self.status, "Select an annotation on the map first.", "warning")
            return
        self.load(None)

    def load(self, before: Optional[int]) -> None:
        set_status(self.status, "Loading…")

        def done(res) -> None:
            if not res.ok:
                set_status(self.status, res.user_message(), "warning")
                return
            set_status(self.status, "")
            self.next_before = res.data.get("next_before")
            self.more.setEnabled(self.next_before is not None)
            for e in res.data.get("entries", []):
                self._add(e)

        self.controller.history(done, feature_id=self._feature_filter(), participant_id=self.who.currentData(),
                                class_id=self.klass.currentData(), operation_type=self.op.currentData(),
                                before=before)

    def _add(self, e: Dict[str, Any]) -> None:
        r = self.table.rowCount()
        self.table.insertRow(r)
        self.entries.append(e)
        klass = e.get("new_class_id") or e.get("previous_class_id")
        values = [str(e.get("created_at", ""))[:19].replace("T", " "), e.get("participant_name") or "—",
                  e.get("operation_type", ""), self.controller.room.class_name(klass), str(e.get("feature_version", "")),
                  str(e.get("feature_id", ""))[:8]]
        for c, v in enumerate(values):
            self.table.setItem(r, c, QTableWidgetItem(v))

    def _current(self) -> Optional[Dict[str, Any]]:
        r = self.table.currentRow()
        return self.entries[r] if 0 <= r < len(self.entries) else None

    def zoom(self) -> None:
        e = self._current()
        if e:
            self.controller.zoom_to_feature(e["feature_id"])

    def restore(self) -> None:
        e = self._current()
        if not e:
            return set_status(self.status, "Select a history entry.", "warning")
        if e.get("operation_type") == "deleted" and not e.get("previous_geometry"):
            return set_status(self.status, "This entry has no shape to restore.", "warning")
        if not confirm(self, "Restore version", "Restore the annotation to this version? This creates a new revision "
                                                "visible to everyone."):
            return

        def done(res) -> None:
            if res.ok:
                set_status(self.status, "Version restored.", "success")
                self.reload()
            else:
                set_status(self.status, res.user_message(), "warning")

        self.controller.restore_revision(e["feature_id"], int(e["id"]), done)
