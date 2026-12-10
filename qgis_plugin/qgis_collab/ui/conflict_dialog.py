"""Conflict resolution and attribute editing dialogs."""
from __future__ import annotations

import json
from typing import Any, Dict, Optional

from qgis.PyQt.QtWidgets import (
    QComboBox,
    QDialog,
    QFormLayout,
    QHBoxLayout,
    QLabel,
    QPlainTextEdit,
    QPushButton,
    QVBoxLayout,
)

from .common import set_status, status_label


class ConflictDialog(QDialog):
    """Shown when saving an edit fails because a teammate changed the annotation first."""

    def __init__(self, current: Optional[Dict[str, Any]], parent=None) -> None:
        super().__init__(parent)
        self.choice = "cancel"
        self.setWindowTitle("Editing conflict")
        lay = QVBoxLayout(self)
        who = (current or {}).get("updated_by_name") or "a teammate"
        when = str((current or {}).get("updated_at") or "")[:19].replace("T", " ")
        deleted = bool((current or {}).get("deleted_at"))
        text = (f"<b>This annotation was changed by {who}</b>{(' at ' + when + ' UTC') if when else ''} "
                "after you started editing.<br><br>")
        if deleted:
            text += "It has since been <b>deleted</b>. You can discard your edit, or restore it from History."
        else:
            text += ("Choose <b>Keep their version</b> to discard your change, or <b>Apply my change</b> to save your "
                     "shape on top of theirs (their version stays in History).")
        lbl = QLabel(text)
        lbl.setWordWrap(True)
        lay.addWidget(lbl)
        row = QHBoxLayout()
        theirs = QPushButton("Keep their version")
        theirs.clicked.connect(lambda: self._done("theirs"))
        mine = QPushButton("Apply my change")
        mine.setEnabled(not deleted)
        mine.clicked.connect(lambda: self._done("mine"))
        later = QPushButton("Decide later")
        later.clicked.connect(lambda: self._done("cancel"))
        row.addWidget(theirs)
        row.addWidget(mine)
        row.addStretch(1)
        row.addWidget(later)
        lay.addLayout(row)

    def _done(self, choice: str) -> None:
        self.choice = choice
        self.accept()


class AttributesDialog(QDialog):
    """Edit an annotation's class and free-form attributes (JSON object)."""

    def __init__(self, controller, feature_id: str, parent=None) -> None:
        super().__init__(parent)
        self.controller = controller
        self.feature_id = feature_id
        ann = controller.sync.features[feature_id]
        self.setWindowTitle("Annotation attributes")
        self.setMinimumWidth(420)
        lay = QVBoxLayout(self)
        form = QFormLayout()
        self.klass = QComboBox()
        for c in controller.room.sorted_classes():
            self.klass.addItem(c.name, c.id)
        self.klass.setCurrentIndex(max(0, self.klass.findData(ann.class_id)))
        form.addRow("Class", self.klass)
        form.addRow("Created by", QLabel(f"{ann.created_by_name or '?'} – {ann.created_at[:19].replace('T', ' ')}"))
        form.addRow("Last change", QLabel(f"{ann.updated_by_name or '?'} – {ann.updated_at[:19].replace('T', ' ')} "
                                          f"(version {ann.version})"))
        lay.addLayout(form)
        lay.addWidget(QLabel("Attributes (JSON object):"))
        self.attrs = QPlainTextEdit(json.dumps(ann.attributes, indent=2, ensure_ascii=False))
        lay.addWidget(self.attrs)
        self.status = status_label()
        lay.addWidget(self.status)
        row = QHBoxLayout()
        row.addStretch(1)
        cancel = QPushButton("Cancel")
        cancel.clicked.connect(self.reject)
        save = QPushButton("Save")
        save.clicked.connect(self.save)
        row.addWidget(cancel)
        row.addWidget(save)
        lay.addLayout(row)

    def save(self) -> None:
        try:
            attrs = json.loads(self.attrs.toPlainText() or "{}")
        except ValueError as exc:
            return set_status(self.status, f"Invalid JSON: {exc}", "warning")
        if not isinstance(attrs, dict):
            return set_status(self.status, "Attributes must be a JSON object, e.g. {\"floors\": 2}.", "warning")
        ann = self.controller.sync.features.get(self.feature_id)
        if ann is None:
            return set_status(self.status, "The annotation was deleted.", "warning")
        new_class = self.klass.currentData()
        self.controller.update_fields(self.feature_id,
                                      class_id=new_class if new_class != ann.class_id else None,
                                      attributes=attrs if attrs != ann.attributes else None)
        self.accept()
