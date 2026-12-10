"""Create Room dialog: room form, then a result page with the Room ID."""
from __future__ import annotations

from typing import Any, Dict, List, Optional

from qgis.core import QgsCoordinateReferenceSystem, QgsProject
from qgis.gui import QgsProjectionSelectionWidget
from qgis.PyQt.QtCore import Qt
from qgis.PyQt.QtGui import QColor, QFont
from qgis.PyQt.QtWidgets import (
    QColorDialog,
    QComboBox,
    QDialog,
    QFormLayout,
    QGroupBox,
    QHBoxLayout,
    QLabel,
    QLineEdit,
    QPushButton,
    QSpinBox,
    QStackedWidget,
    QTableWidget,
    QTableWidgetItem,
    QVBoxLayout,
    QWidget,
)

from ..utils.compat import qt_enum
from .common import (
    ALIGN_CENTER,
    SELECTABLE,
    SecretField,
    copy_to_clipboard,
    generate_key,
    hline,
    is_valid_code,
    set_status,
    status_label,
)

DEFAULT_CLASSES = [("Building", "#e31a1c"), ("Road", "#ff7f00"), ("Vegetation", "#33a02c"), ("Water", "#1f78b4")]
ITEM_EDITABLE = qt_enum(Qt, "ItemFlag.ItemIsEditable", "ItemIsEditable")


class CreateRoomDialog(QDialog):
    def __init__(self, controller, parent=None) -> None:
        super().__init__(parent)
        self.controller = controller
        self.result_data: Optional[Dict[str, Any]] = None
        self.setWindowTitle("QGIS Collab – Create Room")
        self.setMinimumWidth(520)
        lay = QVBoxLayout(self)
        self.stack = QStackedWidget()
        lay.addWidget(self.stack)
        self.stack.addWidget(self._form_page())
        self.stack.addWidget(self._result_page())

    # ----------------------------------------------------------------- form
    def _form_page(self) -> QWidget:
        page = QWidget()
        lay = QVBoxLayout(page)
        form = QFormLayout()
        self.project_name = QLineEdit(QgsProject.instance().baseName() or "")
        self.project_name.setMaxLength(120)
        self.project_name.setPlaceholderText("e.g. Village survey – block 4")
        form.addRow("Project name", self.project_name)
        self.display_name = QLineEdit(self.controller.settings.display_name)
        self.display_name.setMaxLength(40)
        form.addRow("Your display name", self.display_name)

        key_row = QWidget()
        kl = QHBoxLayout(key_row)
        kl.setContentsMargins(0, 0, 0, 0)
        self.key = SecretField("5 digits")
        gen = QPushButton("Generate")
        gen.clicked.connect(self._generate)
        kl.addWidget(self.key)
        kl.addWidget(gen)
        form.addRow("Room secret key", key_row)
        self.key2 = SecretField("repeat the key")
        form.addRow("Confirm key", self.key2)

        self.max_participants = QSpinBox()
        self.max_participants.setRange(2, 10)
        self.max_participants.setValue(5)
        form.addRow("Maximum participants", self.max_participants)
        self.crs = QgsProjectionSelectionWidget()
        project_crs = QgsProject.instance().crs()
        self.crs.setCrs(project_crs if project_crs.isValid() else QgsCoordinateReferenceSystem("EPSG:4326"))
        form.addRow("Annotation CRS", self.crs)
        self.layer_mode = QComboBox()
        self.layer_mode.addItem("One layer with a class field (recommended)", "single")
        self.layer_mode.addItem("One layer per class", "per_class")
        form.addRow("Layer organisation", self.layer_mode)
        lay.addLayout(form)

        box = QGroupBox("Annotation classes")
        bl = QVBoxLayout(box)
        self.classes = QTableWidget(0, 2)
        self.classes.setHorizontalHeaderLabels(["Name", "Colour"])
        self.classes.horizontalHeader().setStretchLastSection(True)
        self.classes.cellDoubleClicked.connect(self._pick_color)
        for name, color in DEFAULT_CLASSES:
            self._add_class_row(name, color)
        row = QHBoxLayout()
        add = QPushButton("Add class")
        add.clicked.connect(lambda: self._add_class_row(f"Class {self.classes.rowCount() + 1}", "#6a3d9a"))
        rem = QPushButton("Remove selected")
        rem.clicked.connect(lambda: self.classes.removeRow(self.classes.currentRow()))
        row.addWidget(add)
        row.addWidget(rem)
        row.addStretch(1)
        bl.addWidget(self.classes)
        bl.addLayout(row)
        bl.addWidget(QLabel("Double-click a colour to change it. Classes can be edited later."))
        lay.addWidget(box)

        self.form_status = status_label()
        lay.addWidget(self.form_status)
        buttons = QHBoxLayout()
        buttons.addStretch(1)
        cancel = QPushButton("Cancel")
        cancel.clicked.connect(self.reject)
        self.create_btn = QPushButton("Create Room")
        self.create_btn.setDefault(True)
        self.create_btn.clicked.connect(self.create)
        buttons.addWidget(cancel)
        buttons.addWidget(self.create_btn)
        lay.addLayout(buttons)
        return page

    def _generate(self) -> None:
        k = generate_key()
        self.key.setText(k)
        self.key2.setText(k)
        self.key.toggle.setChecked(True)

    def _add_class_row(self, name: str, color: str) -> None:
        r = self.classes.rowCount()
        self.classes.insertRow(r)
        self.classes.setItem(r, 0, QTableWidgetItem(name))
        item = QTableWidgetItem(color)
        item.setBackground(QColor(color))
        item.setFlags(item.flags() & ~ITEM_EDITABLE)
        self.classes.setItem(r, 1, item)

    def _pick_color(self, row: int, col: int) -> None:
        if col != 1:
            return
        item = self.classes.item(row, 1)
        c = QColorDialog.getColor(QColor(item.text()), self, "Class colour")
        if c.isValid():
            item.setText(c.name())
            item.setBackground(c)

    def _class_payload(self) -> List[Dict[str, Any]]:
        out, seen = [], set()
        for r in range(self.classes.rowCount()):
            name = (self.classes.item(r, 0).text() if self.classes.item(r, 0) else "").strip()
            if not name or name.lower() in seen:
                continue
            seen.add(name.lower())
            color = self.classes.item(r, 1).text()
            out.append({"name": name[:80], "color": color, "outline_color": color, "sort_order": r})
        return out

    def create(self) -> None:
        name = self.project_name.text().strip()
        who = self.display_name.text().strip()
        key, key2 = self.key.text(), self.key2.text()
        crs = self.crs.crs()
        if not name:
            return set_status(self.form_status, "Enter a project name.", "warning")
        if not who:
            return set_status(self.form_status, "Enter your display name.", "warning")
        if not is_valid_code(key):
            return set_status(self.form_status, "The room key must be exactly 5 digits.", "warning")
        if key != key2:
            return set_status(self.form_status, "The two keys do not match.", "warning")
        if not crs.isValid() or not crs.authid().upper().startswith("EPSG:"):
            return set_status(self.form_status, "Choose a valid EPSG coordinate reference system.", "warning")
        if not self.controller.settings.server_url:
            return set_status(self.form_status, "Configure the server first (Server settings on the home page).",
                              "warning")
        self.create_btn.setEnabled(False)
        set_status(self.form_status, "Creating room…")

        def done(res, stored: bool, msg: str) -> None:
            self.create_btn.setEnabled(True)
            if not res.ok:
                set_status(self.form_status, res.user_message(), "warning")
                return
            self.key.clear()
            self.key2.clear()
            self.result_data = res.data
            self._show_result(res.data, stored, msg)

        self.controller.create_room(name, who, key, self.max_participants.value(), crs.authid(),
                                    self._class_payload(), self.layer_mode.currentData(), done)

    # --------------------------------------------------------------- result
    def _result_page(self) -> QWidget:
        page = QWidget()
        lay = QVBoxLayout(page)
        title = QLabel("Room created")
        f = QFont()
        f.setPointSize(13)
        f.setBold(True)
        title.setFont(f)
        lay.addWidget(title)
        lay.addWidget(QLabel("Share the Room ID with your team. Share the secret key separately "
                             "(for example by phone or a different chat)."))
        self.code_label = QLabel("")
        cf = QFont()
        cf.setPointSize(28)
        cf.setBold(True)
        cf.setLetterSpacing(qt_enum(QFont, "SpacingType.AbsoluteSpacing", "AbsoluteSpacing"), 6)
        self.code_label.setFont(cf)
        self.code_label.setAlignment(ALIGN_CENTER)
        self.code_label.setTextInteractionFlags(SELECTABLE)
        lay.addWidget(self.code_label)
        row = QHBoxLayout()
        copy_id = QPushButton("Copy Room ID")
        copy_id.clicked.connect(lambda: copy_to_clipboard(self.code_label.text()))
        copy_inv = QPushButton("Copy invitation")
        copy_inv.clicked.connect(self._copy_invitation)
        row.addWidget(copy_id)
        row.addWidget(copy_inv)
        lay.addLayout(row)
        lay.addWidget(hline())
        self.host_status = status_label()
        lay.addWidget(self.host_status)
        self.token_box = QGroupBox("Host recovery token – shown only once")
        tl = QVBoxLayout(self.token_box)
        tl.addWidget(QLabel("QGIS could not store your host capability securely. Save this token in a password "
                            "manager: it lets you regain host control from another computer. It is not the room key."))
        trow = QHBoxLayout()
        self.token_edit = QLineEdit()
        self.token_edit.setReadOnly(True)
        copy_tok = QPushButton("Copy")
        copy_tok.clicked.connect(lambda: copy_to_clipboard(self.token_edit.text()))
        trow.addWidget(self.token_edit)
        trow.addWidget(copy_tok)
        tl.addLayout(trow)
        lay.addWidget(self.token_box)
        lay.addStretch(1)
        buttons = QHBoxLayout()
        buttons.addStretch(1)
        close = QPushButton("Close")
        close.clicked.connect(self.reject)
        self.enter_btn = QPushButton("Enter Room")
        self.enter_btn.setDefault(True)
        self.enter_btn.clicked.connect(self.accept)
        buttons.addWidget(close)
        buttons.addWidget(self.enter_btn)
        lay.addLayout(buttons)
        return page

    def _show_result(self, data: Dict[str, Any], stored: bool, msg: str) -> None:
        room = data["room"]
        self.code_label.setText(room["room_code"])
        if stored:
            set_status(self.host_status, "You are the host. " + msg, "success")
            self.token_box.setVisible(False)
            self.token_edit.clear()
        else:
            set_status(self.host_status, f"You are the host. {msg}", "warning")
            self.token_edit.setText(data.get("host_token", ""))
            self.token_box.setVisible(True)
        self.stack.setCurrentIndex(1)

    def _copy_invitation(self) -> None:
        if not self.result_data:
            return
        room = self.result_data["room"]
        text = (f"Join my QGIS Collab annotation room \"{room['project_name']}\".\n"
                f"Server: {self.controller.settings.server_url}\n"
                f"Room ID: {room['room_code']}\n"
                "Ask me for the 5-digit room key (sent separately).")
        copy_to_clipboard(text)

    def accept(self) -> None:  # noqa: D401
        self.token_edit.clear()
        super().accept()

    def reject(self) -> None:
        self.token_edit.clear()
        super().reject()
