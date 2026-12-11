"""Main dock panel: home page (create/join) and the room workspace."""
from __future__ import annotations

import html
import os
import time
from typing import Optional

from qgis.PyQt.QtCore import Qt, QTimer, QUrl
from qgis.PyQt.QtGui import QDesktopServices, QFont
from qgis.PyQt.QtWidgets import (
    QCheckBox,
    QComboBox,
    QDialog,
    QDockWidget,
    QGridLayout,
    QGroupBox,
    QHBoxLayout,
    QLabel,
    QListWidget,
    QListWidgetItem,
    QPushButton,
    QScrollArea,
    QStackedWidget,
    QTextBrowser,
    QToolButton,
    QVBoxLayout,
    QWidget,
)

from ..controller import TOOL_DELETE, TOOL_DRAW, TOOL_EDIT, TOOL_NONE
from ..services.recovery_manager import STATUS_FAILED, STATUS_REJECTED
from ..utils.compat import exec_dialog, qt_enum
from .common import (
    ALIGN_CENTER,
    STATE_COLORS,
    color_icon,
    confirm,
    copy_to_clipboard,
    hline,
    set_status,
    status_label,
)

VERSION = "1.0.3"
TAGLINE = "One Map. One Team. Real-Time Collaboration."
SUBTITLE = "Collaborate on geospatial annotations in real time."
RIGHT_DOCK = qt_enum(Qt, "DockWidgetArea.RightDockWidgetArea", "RightDockWidgetArea")
LEFT_DOCK = qt_enum(Qt, "DockWidgetArea.LeftDockWidgetArea", "LeftDockWidgetArea")


def _title_font(size: int, bold: bool = True) -> QFont:
    f = QFont()
    f.setPointSize(size)
    f.setBold(bold)
    return f


class MainDock(QDockWidget):
    def __init__(self, controller, iface, parent=None) -> None:
        super().__init__("QGIS Collab", parent)
        self.setObjectName("QgisCollabDock")
        self.setAllowedAreas(RIGHT_DOCK | LEFT_DOCK)
        self.controller = controller
        self.iface = iface
        self.stack = QStackedWidget()
        self.stack.addWidget(self._home_page())
        scroll = QScrollArea()
        scroll.setWidgetResizable(True)
        scroll.setWidget(self._workspace_page())
        self.stack.addWidget(scroll)
        self.setWidget(self.stack)

        c = controller
        c.stateChanged.connect(self._on_state)
        c.roomEntered.connect(self._on_room_entered)
        c.roomLeft.connect(self._on_room_left)
        c.nativeEditingChanged.connect(self._on_native_editing)
        c.roomUpdated.connect(self._refresh_room)
        c.toolChanged.connect(self._on_tool)
        c.message.connect(self.show_message)
        c.activeClassChanged.connect(self._sync_class_combo)
        c.draftFound.connect(self._offer_draft)
        c.conflictDetected.connect(self._on_conflict)
        c.hostTransferOffered.connect(self._on_host_offer)
        c.sync.participantsChanged.connect(self._fill_participants)
        c.sync.pendingChanged.connect(self._fill_pending)
        c.sync.undoStackChanged.connect(self._update_buttons)
        self._activity_timer = QTimer(self)
        self._activity_timer.setInterval(5000)
        self._activity_timer.timeout.connect(self._fill_participants)
        self._refresh_server_label()

    # ================================================================ home
    def _home_page(self) -> QWidget:
        w = QWidget()
        lay = QVBoxLayout(w)
        title = QLabel("QGIS Collab")
        title.setFont(_title_font(18))
        title.setAlignment(ALIGN_CENTER)
        tag = QLabel(TAGLINE)
        tag.setFont(_title_font(10, False))
        tag.setAlignment(ALIGN_CENTER)
        sub = QLabel(SUBTITLE)
        sub.setAlignment(ALIGN_CENTER)
        sub.setWordWrap(True)
        for x in (title, tag, sub):
            lay.addWidget(x)
        lay.addSpacing(12)
        self.create_btn = QPushButton("Create Room")
        self.create_btn.setMinimumHeight(40)
        self.create_btn.clicked.connect(self.open_create)
        self.join_btn = QPushButton("Join Room")
        self.join_btn.setMinimumHeight(40)
        self.join_btn.clicked.connect(self.open_join)
        lay.addWidget(self.create_btn)
        lay.addWidget(self.join_btn)
        lay.addSpacing(12)
        lay.addWidget(hline())
        self.server_label = status_label()
        lay.addWidget(self.server_label)
        row = QHBoxLayout()
        settings = QPushButton("Server settings…")
        settings.clicked.connect(self.open_server_settings)
        help_btn = QPushButton("Help")
        help_btn.clicked.connect(self.open_help)
        row.addWidget(settings)
        row.addWidget(help_btn)
        lay.addLayout(row)
        self.home_status = status_label()
        lay.addWidget(self.home_status)
        lay.addStretch(1)
        ver = QLabel(f"Version {VERSION}")
        ver.setAlignment(ALIGN_CENTER)
        lay.addWidget(ver)
        return w

    def _refresh_server_label(self) -> None:
        url = self.controller.settings.server_url
        if url:
            set_status(self.server_label, f"Server: {url}", "info")
        else:
            set_status(self.server_label, "No server configured – open Server settings first.", "warning")

    # =========================================================== workspace
    def _workspace_page(self) -> QWidget:
        w = QWidget()
        lay = QVBoxLayout(w)
        # header
        self.room_title = QLabel("")
        self.room_title.setFont(_title_font(12))
        self.room_title.setWordWrap(True)
        lay.addWidget(self.room_title)
        hrow = QHBoxLayout()
        self.room_code_label = QLabel("")
        self.room_code_label.setFont(_title_font(11))
        copy_btn = QToolButton()
        copy_btn.setText("Copy ID")
        copy_btn.clicked.connect(lambda: copy_to_clipboard(self.controller.room.room_code if self.controller.room
                                                           else ""))
        self.role_label = QLabel("")
        hrow.addWidget(self.room_code_label)
        hrow.addWidget(copy_btn)
        hrow.addStretch(1)
        hrow.addWidget(self.role_label)
        lay.addLayout(hrow)
        self.state_label = QLabel("")
        self.state_label.setWordWrap(True)
        lay.addWidget(self.state_label)

        # participants
        pbox = QGroupBox("Participants")
        pl = QVBoxLayout(pbox)
        self.participants = QListWidget()
        self.participants.setMaximumHeight(130)
        pl.addWidget(self.participants)
        lay.addWidget(pbox)

        # annotation tools
        tbox = QGroupBox("Annotate")
        tl = QGridLayout(tbox)
        self.class_combo = QComboBox()
        self.class_combo.currentIndexChanged.connect(self._class_selected)
        self.manage_classes = QToolButton()
        self.manage_classes.setText("Classes…")
        self.manage_classes.clicked.connect(self.open_classes)
        tl.addWidget(QLabel("Class"), 0, 0)
        tl.addWidget(self.class_combo, 0, 1, 1, 2)
        tl.addWidget(self.manage_classes, 0, 3)
        self.draw_btn = QPushButton("Draw")
        self.draw_btn.setCheckable(True)
        self.draw_btn.clicked.connect(lambda on: self.controller.set_tool(TOOL_DRAW if on else TOOL_NONE))
        self.edit_btn = QPushButton("Edit")
        self.edit_btn.setCheckable(True)
        self.edit_btn.clicked.connect(lambda on: self.controller.set_tool(TOOL_EDIT if on else TOOL_NONE))
        self.delete_btn = QPushButton("Delete")
        self.delete_btn.setCheckable(True)
        self.delete_btn.setToolTip("Click an annotation on the map to delete it")
        self.delete_btn.clicked.connect(lambda on: self.controller.set_tool(TOOL_DELETE if on else TOOL_NONE))
        self.stop_btn = QPushButton("Stop")
        self.stop_btn.clicked.connect(lambda: self.controller.set_tool(TOOL_NONE))
        for i, b in enumerate((self.draw_btn, self.edit_btn, self.delete_btn, self.stop_btn)):
            tl.addWidget(b, 1, i)
        self.undo_btn = QPushButton("Undo")
        self.undo_btn.clicked.connect(self.controller.undo)
        self.redo_btn = QPushButton("Redo")
        self.redo_btn.clicked.connect(self.controller.redo)
        self.del_sel_btn = QPushButton("Delete selected")
        self.del_sel_btn.clicked.connect(self.delete_selected)
        self.attr_btn = QPushButton("Attributes…")
        self.attr_btn.clicked.connect(self.open_attributes)
        for i, b in enumerate((self.undo_btn, self.redo_btn, self.del_sel_btn, self.attr_btn)):
            tl.addWidget(b, 2, i)
        self.qgis_tools_btn = QPushButton("Use QGIS editing tools")
        self.qgis_tools_btn.setCheckable(True)
        self.qgis_tools_btn.setToolTip(
            "Turns on edit mode for the shared layer so every QGIS digitizing tool works on it: Add Polygon "
            "(with snapping and tracing), Vertex tool, Reshape, Split, Merge, rings, parts, Move, Rotate, "
            "Simplify, the attribute table... Each finished edit is saved for everyone.")
        self.qgis_tools_btn.clicked.connect(self._toggle_qgis_tools)
        tl.addWidget(self.qgis_tools_btn, 3, 0, 1, 4)
        self.tool_hint = QLabel("")
        self.tool_hint.setWordWrap(True)
        tl.addWidget(self.tool_hint, 4, 0, 1, 4)
        lay.addWidget(tbox)

        # view toggles
        vbox = QGroupBox("View")
        vl = QVBoxLayout(vbox)
        self.show_cursors = QCheckBox("Show teammates' cursors")
        self.show_cursors.setChecked(True)
        self.show_cursors.toggled.connect(self.controller.set_show_cursors)
        self.show_previews = QCheckBox("Show live drawing previews")
        self.show_previews.setChecked(True)
        self.show_previews.toggled.connect(self.controller.set_show_previews)
        self.share_cursor = QCheckBox("Share my cursor")
        self.share_cursor.setChecked(True)
        self.share_cursor.toggled.connect(self.controller.set_share_cursor)
        mrow = QHBoxLayout()
        mrow.addWidget(QLabel("Layers"))
        self.layer_mode = QComboBox()
        self.layer_mode.addItem("Room default", "")
        self.layer_mode.addItem("Single layer", "single")
        self.layer_mode.addItem("One layer per class", "per_class")
        self.layer_mode.currentIndexChanged.connect(
            lambda _i: self.controller.set_layer_mode_override(self.layer_mode.currentData()))
        mrow.addWidget(self.layer_mode, 1)
        for x in (self.show_cursors, self.show_previews, self.share_cursor):
            vl.addWidget(x)
        vl.addLayout(mrow)
        lay.addWidget(vbox)

        # project actions
        abox = QGroupBox("Project")
        al = QGridLayout(abox)
        self.history_btn = QPushButton("History…")
        self.history_btn.clicked.connect(self.open_history)
        self.export_btn = QPushButton("Export…")
        self.export_btn.clicked.connect(self.open_export)
        self.import_btn = QPushButton("Import…")
        self.import_btn.clicked.connect(self.open_import)
        self.raster_btn = QPushButton("Image check…")
        self.raster_btn.clicked.connect(self.open_raster)
        self.settings_btn = QPushButton("Room settings…")
        self.settings_btn.clicked.connect(self.open_room_settings)
        self.leave_btn = QPushButton("Leave room")
        self.leave_btn.clicked.connect(self.leave)
        for i, b in enumerate((self.history_btn, self.export_btn, self.import_btn, self.raster_btn,
                               self.settings_btn, self.leave_btn)):
            al.addWidget(b, i // 2, i % 2)
        lay.addWidget(abox)

        # pending / rejected changes
        self.pending_box = QGroupBox("Unsynchronised changes")
        ql = QVBoxLayout(self.pending_box)
        self.pending = QListWidget()
        self.pending.setMaximumHeight(110)
        ql.addWidget(self.pending)
        qrow = QHBoxLayout()
        for label, slot in (("Retry", self._retry_pending), ("Discard", self._discard_pending),
                            ("Zoom", self._zoom_pending)):
            b = QPushButton(label)
            b.clicked.connect(slot)
            qrow.addWidget(b)
        ql.addLayout(qrow)
        lay.addWidget(self.pending_box)
        self.pending_box.setVisible(False)

        self.message_label = status_label()
        lay.addWidget(self.message_label)
        lay.addStretch(1)
        return w

    # ============================================================ handlers
    def show_message(self, text: str, level: str = "info") -> None:
        from ..utils.compat import MSG_CRITICAL, MSG_INFO, MSG_SUCCESS, MSG_WARNING

        lvl = {"info": MSG_INFO, "success": MSG_SUCCESS, "warning": MSG_WARNING, "critical": MSG_CRITICAL}.get(level,
                                                                                                         MSG_INFO)
        try:
            self.iface.messageBar().pushMessage("QGIS Collab", text, lvl, 6 if level in ("info", "success") else 10)
        except Exception:  # pragma: no cover - headless ifaces
            pass
        target = self.message_label if self.controller.in_room else self.home_status
        set_status(target, f"{time.strftime('%H:%M:%S')}  {text}", level)

    def _on_state(self, state: str, detail: str) -> None:
        color = STATE_COLORS.get(state, "#333")
        extra = f" ({html.escape(detail)})" if detail else ""
        pend = len(self.controller.pending_ops()) if self.controller.in_room else 0
        pend_txt = f" – {pend} change(s) waiting to sync" if pend else ""
        self.state_label.setText(f'<span style="color:{color}">● {state}{extra}</span>{pend_txt}')
        self.state_label.setToolTip("If this stays on Reconnecting, use Server settings → Test connection on the "
                                    "home page: it checks the live (WebSocket) connection too." if state ==
                                    "Reconnecting" else "")
        self._update_buttons()

    def _on_room_entered(self) -> None:
        self.stack.setCurrentIndex(1)
        self.layer_mode.blockSignals(True)
        override = self.controller.settings.layer_mode_override(self.controller.room.room_code)
        self.layer_mode.setCurrentIndex(max(0, self.layer_mode.findData(override)))
        self.layer_mode.blockSignals(False)
        self._refresh_room()
        self._fill_participants()
        self._fill_pending()
        self._activity_timer.start()
        self.message_label.clear()

    def _on_room_left(self, reason: str, message: str) -> None:
        self._activity_timer.stop()
        self._on_native_editing(False)
        self.stack.setCurrentIndex(0)
        self._refresh_server_label()
        texts = {"closed": "The room was closed by the host.", "removed": "You were removed from the room.",
                 "expired": "Your session expired. Join again to continue.",
                 "replaced": "You joined this room from another window.",
                 "incompatible": "The server's protocol version is not supported by this plugin version."}
        if reason != "left":
            self.show_message(message or texts.get(reason, "You left the room."), "warning")
            pending = 0
            try:
                pending = self.controller.recovery.count(self.controller.server_url,
                                                         self.controller.settings.last_room)
            except Exception:
                pass
            if pending:
                self.show_message(f"{pending} unsynchronised change(s) are kept safely and will be sent when you "
                                  "rejoin.", "info")

    def _refresh_room(self) -> None:
        c = self.controller
        room = c.room
        if room is None:
            return
        self.room_title.setText(room.project_name)
        status = " – LOCKED" if room.status == "locked" else ""
        self.room_code_label.setText(f"Room {room.room_code}{status}")
        self.role_label.setText("Host" if room.is_host else "Participant")
        self.class_combo.blockSignals(True)
        self.class_combo.clear()
        for k in room.sorted_classes():
            self.class_combo.addItem(color_icon(k.color), k.name, k.id)
        self.class_combo.blockSignals(False)
        self._sync_class_combo(c.active_class_id or "")
        self.manage_classes.setEnabled(room.permission("manage_classes"))
        self.export_btn.setEnabled(room.permission("export"))
        self.import_btn.setEnabled(room.permission("import_features"))
        self.settings_btn.setVisible(room.is_host)
        self._update_buttons()

    def _sync_class_combo(self, class_id: str) -> None:
        idx = self.class_combo.findData(class_id) if class_id else -1
        self.class_combo.blockSignals(True)
        self.class_combo.setCurrentIndex(max(0, idx) if self.class_combo.count() else -1)
        self.class_combo.blockSignals(False)

    def _class_selected(self, _idx: int) -> None:
        self.controller.set_active_class(self.class_combo.currentData())

    def _on_tool(self, tool: str) -> None:
        self.draw_btn.setChecked(tool == TOOL_DRAW)
        self.edit_btn.setChecked(tool == TOOL_EDIT)
        self.delete_btn.setChecked(tool == TOOL_DELETE)
        hints = {
            TOOL_DRAW: "Click to add vertices. Backspace removes the last one. Right-click, double-click or Enter "
                       "finishes; Esc cancels.",
            TOOL_EDIT: "Click an annotation to lock it for editing. Drag vertices, double-click an edge to add one, "
                       "right-click a vertex to remove it. Enter saves, Esc cancels.",
            TOOL_DELETE: "Click an annotation to delete it.",
        }
        self.tool_hint.setText(hints.get(tool, ""))
        if tool == TOOL_DELETE and self.controller.pick_tool is not None:
            self.controller.pick_tool.picked.connect(self._picked_for_delete)
        else:
            try:
                self.controller.pick_tool.picked.disconnect(self._picked_for_delete)
            except (TypeError, RuntimeError, AttributeError):
                pass

    def _picked_for_delete(self, fid: str) -> None:
        ann = self.controller.sync.features.get(fid)
        if ann is None:
            return
        name = self.controller.room.class_name(ann.class_id)
        if confirm(self, "Delete annotation", f"Delete this '{name}' annotation? It can be restored from History."):
            self.controller.delete_features([fid])

    QGIS_TOOLS_HINT = ("QGIS editing tools are on for the shared layer (Digitizing and Advanced Digitizing "
                       "toolbars). Every finished edit is saved for everyone; new polygons get the class chosen "
                       "above. Use the plugin's Undo button: QGIS's own undo history is cleared at each save.")

    def _toggle_qgis_tools(self, on: bool) -> None:
        if not self._need_room():
            self.qgis_tools_btn.setChecked(False)
            return
        if on:
            if not self.controller.room.classes:
                self.show_message("Create an annotation class first (Classes…).", "warning")
            self.controller.start_native_editing()
        else:
            self.controller.stop_native_editing()
        self._on_native_editing(self.controller.native_editing())

    def _on_native_editing(self, on: bool) -> None:
        self.qgis_tools_btn.blockSignals(True)
        self.qgis_tools_btn.setChecked(on)
        self.qgis_tools_btn.blockSignals(False)
        if on:
            self.tool_hint.setText(self.QGIS_TOOLS_HINT)
        elif self.tool_hint.text() == self.QGIS_TOOLS_HINT:
            self.tool_hint.setText("")

    def _update_buttons(self) -> None:
        c = self.controller
        online = c.in_room and c.connected
        self.edit_btn.setEnabled(online)
        self.delete_btn.setEnabled(online)
        self.del_sel_btn.setEnabled(online)
        self.attr_btn.setEnabled(online)
        self.undo_btn.setEnabled(online and c.sync.can_undo())
        self.redo_btn.setEnabled(online and c.sync.can_redo())
        for b in (self.history_btn, self.import_btn, self.raster_btn, self.settings_btn):
            b.setEnabled(online if b is not self.import_btn else online and bool(c.room and
                                                                                 c.room.permission("import_features")))

    def _fill_participants(self) -> None:
        c = self.controller
        if not c.in_room:
            return
        self.participants.clear()
        me = c.room.participant_id
        for p in sorted(c.sync.participants.values(), key=lambda p: (p.role != "host", p.display_name.lower())):
            parts = [p.display_name + (" (you)" if p.id == me else "")]
            if p.role == "host":
                parts.append("host")
            activity = p.activity or "Idle"
            if p.class_id and c.room.classes.get(p.class_id) and activity in ("Drawing", "Editing"):
                activity += f" {c.room.class_name(p.class_id)}"
            parts.append(activity if p.connected else "offline")
            item = QListWidgetItem(color_icon(p.color), " · ".join(parts))
            self.participants.addItem(item)

    def _fill_pending(self) -> None:
        c = self.controller
        if not c.in_room:
            return
        self.pending.clear()
        ops = c.pending_ops()
        for op in ops:
            label = {"create": "New annotation", "update": "Edit", "delete": "Delete", "restore": "Restore"}.get(
                op.kind, op.kind)
            state = {STATUS_REJECTED: "needs review", STATUS_FAILED: "will retry"}.get(op.status, "sending")
            text = f"{label} – {state}"
            if op.last_error:
                text += f": {op.last_error}"
            item = QListWidgetItem(text)
            item.setData(256, op.op_id)
            item.setToolTip(text)
            self.pending.addItem(item)
        self.pending_box.setVisible(bool(ops))
        self._on_state(c.sync.state, "")

    def _selected_op(self) -> Optional[str]:
        item = self.pending.currentItem()
        return item.data(256) if item else None

    def _retry_pending(self) -> None:
        op_id = self._selected_op()
        if op_id:
            self.controller.retry_op(op_id)
        else:
            self.controller.sync.retry_failed()

    def _discard_pending(self) -> None:
        op_id = self._selected_op()
        if op_id and confirm(self, "Discard change", "Discard this unsynchronised change? It will be lost."):
            self.controller.discard_op(op_id)

    def _zoom_pending(self) -> None:
        op_id = self._selected_op()
        if not op_id:
            return
        op = self.controller.recovery.get(op_id)
        if op and op.feature_id:
            self.controller.zoom_to_feature(op.feature_id)
        elif op and op.payload.get("geometry") and self.controller.bridge:
            from ..utils.geometry import geojson_to_geometry

            g = self.controller.bridge.to_canvas_geometry(geojson_to_geometry(op.payload["geometry"]))
            rect = g.boundingBox()
            rect.scale(1.5)
            self.controller.canvas.setExtent(rect)
            self.controller.canvas.refresh()

    def _offer_draft(self, draft) -> None:
        n = len(draft.get("vertices") or [])
        if confirm(self, "Unfinished drawing", f"An unfinished drawing with {n} vertex(es) was recovered. "
                                               "Continue drawing it?"):
            self.controller.restore_draft(draft)
        else:
            self.controller.discard_draft()

    def _on_conflict(self, fid: str, local_gj, res) -> None:
        from .conflict_dialog import ConflictDialog

        dlg = ConflictDialog((res.details or {}).get("current"), self)
        exec_dialog(dlg)
        if dlg.choice in ("theirs", "mine"):
            self.controller.resolve_conflict(fid, local_gj, dlg.choice)

    def _on_host_offer(self, data) -> None:
        who = data.get("from_display_name") or "The host"
        if self.controller.room is None:
            return
        if confirm(self, "Become host", f"{who} offers you host control of this room. Accept?"):
            def done(res) -> None:
                self.show_message("You are now the host." if res.ok else res.user_message(),
                                  "success" if res.ok else "warning")
            self.controller.accept_host_transfer(data["transfer_id"], done)

    # ============================================================= actions
    def _need_room(self) -> bool:
        if self.controller.room is None:
            self.show_message("Join or create a room first.", "warning")
            return False
        return True

    def open_server_settings(self) -> None:
        from .server_settings import ServerSettingsDialog

        exec_dialog(ServerSettingsDialog(self.controller, self))
        self._refresh_server_label()

    def open_create(self) -> None:
        if not self.controller.settings.server_url:
            self.open_server_settings()
            if not self.controller.settings.server_url:
                return
        from .create_room import CreateRoomDialog

        dlg = CreateRoomDialog(self.controller, self)
        accepted = exec_dialog(dlg)
        if dlg.result_data and accepted:
            self.controller.enter_room(dlg.result_data["room"], dlg.result_data["session"])
        elif dlg.result_data:
            set_status(self.home_status, f"Room {dlg.result_data['room']['room_code']} created. Use Join Room to "
                                         "enter it later.", "info")

    def open_join(self) -> None:
        if not self.controller.settings.server_url:
            self.open_server_settings()
            if not self.controller.settings.server_url:
                return
        from .join_room import JoinRoomDialog

        dlg = JoinRoomDialog(self.controller, self)
        if exec_dialog(dlg) and dlg.result_data:
            self.controller.enter_room(dlg.result_data["room"], dlg.result_data["session"])

    def open_classes(self) -> None:
        if not self._need_room():
            return
        from .class_manager import ClassManagerDialog

        exec_dialog(ClassManagerDialog(self.controller, self))

    def open_room_settings(self) -> None:
        if not self._need_room():
            return
        from .room_settings import RoomSettingsDialog

        exec_dialog(RoomSettingsDialog(self.controller, self))

    def open_history(self) -> None:
        if not self._need_room():
            return
        from .history_dialog import HistoryDialog

        ids = self.controller.selected_ids()
        exec_dialog(HistoryDialog(self.controller, self, ids[0] if len(ids) == 1 else None))

    def open_export(self) -> None:
        if not self._need_room():
            return
        from .export_dialog import ExportDialog

        exec_dialog(ExportDialog(self.controller, self))

    def open_import(self) -> None:
        if not self._need_room():
            return
        from .import_dialog import ImportDialog

        exec_dialog(ImportDialog(self.controller, self))

    def open_raster(self) -> None:
        if not self._need_room():
            return
        from .raster_dialog import RasterDialog

        exec_dialog(RasterDialog(self.controller, self))

    def open_attributes(self) -> None:
        if not self._need_room():
            return
        ids = self.controller.selected_ids()
        if len(ids) != 1:
            self.show_message("Select exactly one annotation (use the QGIS selection tool on the annotation layer).",
                              "warning")
            return
        from .conflict_dialog import AttributesDialog

        exec_dialog(AttributesDialog(self.controller, ids[0], self))

    def delete_selected(self) -> None:
        if not self._need_room():
            return
        ids = self.controller.selected_ids()
        if not ids:
            self.show_message("No annotations are selected.", "warning")
            return
        if confirm(self, "Delete annotations", f"Delete {len(ids)} selected annotation(s)? They can be restored "
                                               "from History."):
            self.controller.delete_features(ids)

    def leave(self) -> None:
        if not self._need_room():
            return
        n = len(self.controller.pending_ops())
        text = "Leave this room?"
        if n:
            text += f" {n} change(s) are not synchronised yet; they are kept and sent when you rejoin."
        if confirm(self, "Leave room", text):
            self.controller.leave_room(notify_server=True)

    def open_help(self) -> None:
        path = os.path.join(os.path.dirname(os.path.dirname(__file__)), "resources", "help.html")
        dlg = QDialog(self)
        dlg.setWindowTitle("QGIS Collab – Help")
        dlg.resize(640, 560)
        lay = QVBoxLayout(dlg)
        view = QTextBrowser()
        view.setOpenExternalLinks(True)
        try:
            with open(path, encoding="utf-8") as fh:
                view.setHtml(fh.read())
        except OSError:
            view.setPlainText("Help file not found.")
        lay.addWidget(view)
        close = QPushButton("Close")
        close.clicked.connect(dlg.accept)
        lay.addWidget(close)
        exec_dialog(dlg)

    def open_url(self, url: str) -> None:
        QDesktopServices.openUrl(QUrl(url))
