"""Annotation class manager (host, or participants with permission)."""
from __future__ import annotations

from typing import Any, Dict, Optional

from qgis.PyQt.QtCore import Qt
from qgis.PyQt.QtGui import QColor
from qgis.PyQt.QtWidgets import (
    QCheckBox,
    QColorDialog,
    QDialog,
    QDoubleSpinBox,
    QFormLayout,
    QHBoxLayout,
    QLabel,
    QLineEdit,
    QListWidget,
    QListWidgetItem,
    QPushButton,
    QSpinBox,
    QVBoxLayout,
)

from ..models.annotation import AnnotationClass
from ..utils.compat import exec_dialog, qt_enum
from .common import color_icon, confirm, set_status, status_label

CHECKABLE = qt_enum(Qt, "ItemFlag.ItemIsUserCheckable", "ItemIsUserCheckable")
CHECKED = qt_enum(Qt, "CheckState.Checked", "Checked")
UNCHECKED = qt_enum(Qt, "CheckState.Unchecked", "Unchecked")


class ClassEditor(QDialog):
    def __init__(self, room, klass: Optional[AnnotationClass] = None, parent=None) -> None:
        super().__init__(parent)
        self.setWindowTitle("Edit class" if klass else "New class")
        self.color = QColor(klass.color if klass else "#6a3d9a")
        rules = klass.validation_rules if klass else {}
        lay = QVBoxLayout(self)
        form = QFormLayout()
        self.name = QLineEdit(klass.name if klass else "")
        self.name.setMaxLength(80)
        form.addRow("Name", self.name)
        self.color_btn = QPushButton()
        self.color_btn.clicked.connect(self._pick)
        self._update_color()
        form.addRow("Colour", self.color_btn)
        self.opacity = QDoubleSpinBox()
        self.opacity.setRange(0, 1)
        self.opacity.setSingleStep(0.05)
        self.opacity.setValue(klass.fill_opacity if klass else 0.35)
        form.addRow("Fill opacity", self.opacity)
        self.min_v = QSpinBox()
        self.min_v.setRange(3, 1000)
        self.min_v.setValue(int(rules.get("min_vertices", 3)))
        form.addRow("Minimum vertices", self.min_v)
        self.max_v = QSpinBox()
        self.max_v.setRange(3, 20000)
        self.max_v.setValue(int(rules.get("max_vertices", 5000)))
        form.addRow("Maximum vertices", self.max_v)
        self.min_area = QDoubleSpinBox()
        self.min_area.setRange(0, 1e12)
        self.min_area.setDecimals(4)
        self.min_area.setValue(float(rules.get("min_area", 0.0)))
        self.min_area.setSuffix(" map units²")
        form.addRow("Minimum area", self.min_area)
        self.self_overlap = QCheckBox("Annotations of this class may overlap each other")
        self.self_overlap.setChecked(bool(rules.get("allow_self_overlap", True)))
        form.addRow("", self.self_overlap)
        lay.addLayout(form)
        lay.addWidget(QLabel("Must not overlap annotations of these classes:"))
        self.no_overlap = QListWidget()
        blocked = set(rules.get("no_overlap_with") or [])
        for c in room.sorted_classes():
            if klass and c.id == klass.id:
                continue
            item = QListWidgetItem(color_icon(c.color), c.name)
            item.setData(256, c.id)
            item.setFlags(item.flags() | CHECKABLE)
            item.setCheckState(CHECKED if c.id in blocked else UNCHECKED)
            self.no_overlap.addItem(item)
        lay.addWidget(self.no_overlap)
        self.status = status_label()
        lay.addWidget(self.status)
        row = QHBoxLayout()
        row.addStretch(1)
        cancel = QPushButton("Cancel")
        cancel.clicked.connect(self.reject)
        ok = QPushButton("Save")
        ok.clicked.connect(self._ok)
        row.addWidget(cancel)
        row.addWidget(ok)
        lay.addLayout(row)

    def _update_color(self) -> None:
        self.color_btn.setText(self.color.name())
        self.color_btn.setIcon(color_icon(self.color.name(), 16))

    def _pick(self) -> None:
        c = QColorDialog.getColor(self.color, self, "Class colour")
        if c.isValid():
            self.color = c
            self._update_color()

    def _ok(self) -> None:
        if not self.name.text().strip():
            return set_status(self.status, "Enter a class name.", "warning")
        if self.max_v.value() < self.min_v.value():
            return set_status(self.status, "Maximum vertices must be at least the minimum.", "warning")
        self.accept()

    def payload(self) -> Dict[str, Any]:
        blocked = []
        for i in range(self.no_overlap.count()):
            item = self.no_overlap.item(i)
            if item.checkState() == CHECKED:
                blocked.append(item.data(256))
        return {
            "name": self.name.text().strip(),
            "color": self.color.name(),
            "outline_color": self.color.name(),
            "fill_opacity": round(self.opacity.value(), 3),
            "validation_rules": {
                "min_vertices": self.min_v.value(),
                "max_vertices": self.max_v.value(),
                "min_area": self.min_area.value(),
                "allow_self_overlap": self.self_overlap.isChecked(),
                "no_overlap_with": blocked,
            },
        }


class ClassManagerDialog(QDialog):
    def __init__(self, controller, parent=None) -> None:
        super().__init__(parent)
        self.controller = controller
        self.setWindowTitle("Annotation classes")
        self.setMinimumWidth(420)
        lay = QVBoxLayout(self)
        self.list = QListWidget()
        self.list.itemDoubleClicked.connect(lambda _i: self.edit())
        lay.addWidget(self.list)
        row = QHBoxLayout()
        for label, slot in (("Add…", self.add), ("Edit…", self.edit), ("Delete", self.delete)):
            b = QPushButton(label)
            b.clicked.connect(slot)
            row.addWidget(b)
        row.addStretch(1)
        lay.addLayout(row)
        self.status = status_label()
        lay.addWidget(self.status)
        close = QPushButton("Close")
        close.clicked.connect(self.accept)
        lay.addWidget(close)
        self.fill()
        controller.roomUpdated.connect(self.fill)
        self.finished.connect(lambda _r: self._disconnect())

    def _disconnect(self) -> None:
        try:
            self.controller.roomUpdated.disconnect(self.fill)
        except (TypeError, RuntimeError):
            pass

    def fill(self) -> None:
        self.list.clear()
        if self.controller.room is None:
            return
        for c in self.controller.room.sorted_classes():
            item = QListWidgetItem(color_icon(c.color), c.name)
            item.setData(256, c.id)
            self.list.addItem(item)

    def _report(self, ok_msg: str):
        def done(res) -> None:
            set_status(self.status, ok_msg if res.ok else res.user_message(), "success" if res.ok else "warning")
        return done

    def add(self) -> None:
        dlg = ClassEditor(self.controller.room, None, self)
        if exec_dialog(dlg):
            body = dlg.payload()
            body["sort_order"] = len(self.controller.room.classes)
            self.controller.create_class(body, self._report("Class created."))

    def edit(self) -> None:
        item = self.list.currentItem()
        if item is None:
            return
        klass = self.controller.room.classes.get(item.data(256))
        if klass is None:
            return
        dlg = ClassEditor(self.controller.room, klass, self)
        if exec_dialog(dlg):
            self.controller.update_class(klass.id, dlg.payload(), self._report("Class updated."))

    def delete(self) -> None:
        item = self.list.currentItem()
        if item is None:
            return
        if not confirm(self, "Delete class", f"Delete the class '{item.text()}'? Classes that are still used by "
                                             "annotations cannot be deleted."):
            return
        self.controller.delete_class(item.data(256), self._report("Class deleted."))
