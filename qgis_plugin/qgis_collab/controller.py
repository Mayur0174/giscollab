"""Collaboration controller: owns the services and map tools for one QGIS
session and exposes high-level actions to the UI.

The UI never talks to the network directly; everything goes through this
object so the same logic is exercised by the headless plugin tests.
"""
from __future__ import annotations

from typing import Any, Callable, Dict, List, Optional

from qgis.core import QgsGeometry, QgsPointXY, QgsProject, QgsSnappingConfig, QgsTolerance
from qgis.PyQt.QtCore import QObject, QTimer, pyqtSignal

from .models.room import Room
from .services.api_client import ApiClient, ApiResult
from .services.layer_manager import LayerManager
from .services.lock_manager import LockManager
from .services.native_editing import NativeEditSync
from .services.recovery_manager import STATUS_FAILED, STATUS_PENDING, STATUS_REJECTED, RecoveryManager
from .services.session_manager import SessionManager
from .services.sync_manager import SyncManager
from .tools.cursor_overlay import CursorOverlay
from .tools.drawing_tool import DrawingTool
from .tools.editing_tool import EditingTool, PickTool
from .tools.geometry_preview import RemotePreviewManager, ValidationHighlighter
from .utils import logging as log
from .utils.crs import CrsBridge, crs_from_authid
from .utils.geometry import geojson_to_geometry, geometry_to_geojson, polygon_from_vertices, validate_polygon
from .utils.throttle import Throttle

Callback = Callable[[ApiResult], None]

TOOL_NONE, TOOL_DRAW, TOOL_EDIT, TOOL_DELETE = "", "draw", "edit", "delete"
ACTIVITY = {TOOL_NONE: "Viewing", TOOL_DRAW: "Drawing", TOOL_EDIT: "Editing", TOOL_DELETE: "Deleting"}
CURSOR_IDLE_MS = 15000


class CollabController(QObject):
    stateChanged = pyqtSignal(str, str)
    roomEntered = pyqtSignal()
    roomLeft = pyqtSignal(str, str)           # reason, message
    roomUpdated = pyqtSignal()
    toolChanged = pyqtSignal(str)
    nativeEditingChanged = pyqtSignal(bool)   # QGIS edit mode on the shared layer
    message = pyqtSignal(str, str)            # text, level
    activeClassChanged = pyqtSignal(str)
    draftFound = pyqtSignal(object)           # draft dict
    conflictDetected = pyqtSignal(str, object, object)  # feature id, local geojson, ApiResult
    hostTransferOffered = pyqtSignal(object)

    def __init__(self, iface, parent: Optional[QObject] = None, recovery_path: Optional[str] = None,
                 settings: Optional[SessionManager] = None) -> None:
        super().__init__(parent)
        self.iface = iface
        self.canvas = iface.mapCanvas()
        self.project = QgsProject.instance()
        self.settings = settings or SessionManager()
        log.set_debug(self.settings.debug_logging)
        self.api = ApiClient(self.settings.server_url, self)
        self.recovery = RecoveryManager(recovery_path)
        self.sync = SyncManager(self.api, self.recovery, self)
        self.locks = LockManager(self.api, self)
        self.layers = LayerManager(self.project, self)
        self.room: Optional[Room] = None
        self.server_url = ""
        self.bridge: Optional[CrsBridge] = None
        self.previews: Optional[RemotePreviewManager] = None
        self.cursors: Optional[CursorOverlay] = None
        self.highlighter: Optional[ValidationHighlighter] = None
        self.draw_tool: Optional[DrawingTool] = None
        self.edit_tool: Optional[EditingTool] = None
        self.pick_tool: Optional[PickTool] = None
        self.native: Optional[NativeEditSync] = None
        self.tool = TOOL_NONE
        self.active_class_id: Optional[str] = None
        self.share_cursor = True
        self._saved_snapping: Optional[QgsSnappingConfig] = None
        self._previous_map_tool = None
        self._cursor_throttle = Throttle(self._send_cursor, 15, self)
        self._cursor_idle = QTimer(self)
        self._cursor_idle.setSingleShot(True)
        self._cursor_idle.setInterval(CURSOR_IDLE_MS)
        self._cursor_idle.timeout.connect(lambda: self.sync.send("cursor.hidden", {}))
        self._cursor_visible = False
        self._interactive_ops: set = set()  # edits whose refusal is handled in the editor

        s = self.sync
        s.statusChanged.connect(self.stateChanged)
        s.snapshotLoaded.connect(self._on_snapshot)
        s.featureUpserted.connect(self._on_feature_upserted)
        s.featureRemoved.connect(self._on_feature_removed)
        s.remoteDrawing.connect(self._on_remote_drawing)
        s.remoteCursor.connect(self._on_remote_cursor)
        s.editPreview.connect(self._on_edit_preview)
        s.participantsChanged.connect(self._on_participants)
        s.classesChanged.connect(self._on_classes)
        s.roomChanged.connect(self._on_room_changed)
        s.notification.connect(self.message)
        s.sessionEnded.connect(self._on_session_ended)
        s.pendingChanged.connect(self._refresh_pending_layer)
        s.operationRejected.connect(self._on_op_rejected)
        s.serverError.connect(self._on_server_error)
        s.hostTransferOffered.connect(self.hostTransferOffered)
        s.on_welcome = self._on_welcome
        self.locks.lockLost.connect(self._on_lock_lost)

    # ============================================================ properties
    @property
    def in_room(self) -> bool:
        return self.room is not None

    @property
    def connected(self) -> bool:
        return self.sync.connected

    def participant_info(self, pid: str):
        p = self.sync.participants.get(pid)
        return (p.display_name, p.color) if p else None

    def _color_for(self, pid: str) -> str:
        p = self.sync.participants.get(pid)
        return p.color if p else "#888888"

    def my_color(self) -> str:
        if self.room:
            p = self.sync.participants.get(self.room.participant_id)
            if p:
                return p.color
        return "#ff7f0e"

    # ======================================================= server / rooms
    def set_server(self, url: str) -> None:
        self.settings.server_url = url
        self.api.set_base_url(self.settings.server_url)

    def test_connection(self, url: str, cb: Callback) -> None:
        probe = ApiClient(url, self)
        probe.server_info(lambda res: (cb(res), probe.deleteLater()))

    def create_room(self, project_name: str, display_name: str, secret_key: str, max_participants: int,
                    project_crs: str, classes: List[Dict[str, Any]], layer_mode: str,
                    cb: Callable[[ApiResult, bool, str], None]) -> None:
        body = {
            "project_name": project_name, "display_name": display_name, "secret_key": secret_key,
            "max_participants": max_participants, "project_crs": project_crs,
            "client_id": self.settings.client_id, "classes": classes,
            "settings": {"layer_mode": layer_mode},
        }
        server = self.settings.server_url

        def done(res: ApiResult) -> None:
            stored, msg = False, ""
            if res.ok:
                code = res.data["room"]["room_code"]
                stored, msg = self.settings.store_host_token(server, code, res.data["host_token"])
                self.settings.display_name = display_name
            cb(res, stored, msg)

        self.api.token = None
        self.api.create_room(body, done)

    def lookup_room(self, code: str, cb: Callback) -> None:
        self.api.lookup_room(code, cb)

    def join_room(self, code: str, secret_key: str, display_name: str, cb: Callback,
                  host_token: Optional[str] = None) -> None:
        server = self.settings.server_url
        if host_token is None and self.settings.has_host_token(server, code):
            host_token = self.settings.load_host_token(server, code)
        body = {"room_code": code, "secret_key": secret_key, "display_name": display_name,
                "client_id": self.settings.client_id}
        if host_token:
            body["host_token"] = host_token

        def done(res: ApiResult) -> None:
            if res.ok:
                self.settings.display_name = display_name
            cb(res)

        self.api.token = None
        self.api.join_room(body, done)

    def store_recovered_host_token(self, code: str, token: str) -> None:
        self.settings.store_host_token(self.settings.server_url, code, token)

    # ======================================================== enter / leave
    def enter_room(self, room_data: Dict[str, Any], session: Dict[str, Any]) -> None:
        if self.room is not None:
            self.leave_room(notify_server=True)
        self.server_url = self.settings.server_url
        room = Room.from_api(room_data, self.server_url)
        self.room = room
        self.api.token = session["token"]
        mode = self.settings.layer_mode_override(room.room_code) or room.settings.get("layer_mode", "single")
        self.layers.setup(room, mode)
        self.native = NativeEditSync(self.layers, self.sync, lambda: self.active_class_id, self)
        self.native.message.connect(self.message)
        self.native.editingChanged.connect(self.nativeEditingChanged)
        self.bridge = CrsBridge(crs_from_authid(room.project_crs), self.project)
        self.bridge.set_canvas_crs(self.canvas.mapSettings().destinationCrs())
        self.previews = RemotePreviewManager(self.canvas, self.bridge.canonical, self._color_for, self)
        self.cursors = CursorOverlay(self.canvas, self.bridge, self.participant_info, self)
        self.highlighter = ValidationHighlighter(self.canvas, self)
        rate = self._rate()
        self.draw_tool = DrawingTool(self.canvas, self.bridge, self.sync.send, lambda: self.active_class_id,
                                     draft_saver=self._save_draft, rate_hz=rate)
        self.draw_tool.finished.connect(self._on_drawing_finished)
        self.draw_tool.cancelled.connect(lambda _did: self._clear_draft())
        self.draw_tool.message.connect(self.message)
        self.edit_tool = EditingTool(self.canvas, self.bridge, self.layers.features_at, rate_hz=rate)
        self.edit_tool.lockRequested.connect(self._on_lock_requested)
        self.edit_tool.commitRequested.connect(self._on_edit_commit)
        self.edit_tool.cancelRequested.connect(self._on_edit_cancel)
        self.edit_tool.preview.connect(
            lambda fid, gj: self.sync.send("feature.edit_preview", {"feature_id": fid, "geometry": gj}))
        self.edit_tool.message.connect(self.message)
        self.pick_tool = PickTool(self.canvas, self.bridge, self.layers.features_at)
        classes = room.sorted_classes()
        self.active_class_id = classes[0].id if classes else None
        self._apply_room_settings()
        self.canvas.destinationCrsChanged.connect(self._on_canvas_crs)
        self.canvas.xyCoordinates.connect(self._on_canvas_xy)
        self.canvas.mapToolSet.connect(self._on_map_tool_set)
        self.settings.set_last_room(room.room_code)
        self.sync.start(room, session["token"], self.server_url)
        self._refresh_pending_layer()
        self.roomEntered.emit()
        draft = self.recovery.load_draft(self.server_url, room.room_code)
        if draft and len(draft.get("vertices") or []) >= 1:
            self.draftFound.emit(draft)

    def leave_room(self, notify_server: bool = True, reason: str = "left", message: str = "") -> None:
        if self.room is None:
            return
        room = self.room
        self.set_tool(TOOL_NONE)
        self.locks.release_all() if notify_server else self.locks.clear()
        if notify_server and self.sync.connected:
            self.sync.send("cursor.hidden", {})
        self.sync.stop()
        if notify_server:
            self.api.leave_room(room.room_code, lambda _res: None)
        self.locks.clear()
        for sig, slot in ((self.canvas.destinationCrsChanged, self._on_canvas_crs),
                          (self.canvas.xyCoordinates, self._on_canvas_xy),
                          (self.canvas.mapToolSet, self._on_map_tool_set)):
            try:
                sig.disconnect(slot)
            except (TypeError, RuntimeError):
                pass
        self._cursor_throttle.cancel()
        self._cursor_idle.stop()
        for tool in (self.draw_tool, self.edit_tool):
            if tool is not None:
                tool.dispose()
        for obj in (self.previews, self.cursors):
            if obj is not None:
                obj.clear() if obj is self.previews else obj.dispose()
        if self.highlighter is not None:
            self.highlighter.dispose()
        self.draw_tool = self.edit_tool = self.pick_tool = None
        self.previews = self.cursors = self.highlighter = None
        self._restore_snapping()
        if self.native is not None:
            self.native.flush()
            self.native.shutdown()
            self.native.deleteLater()
            self.native = None
        self.layers.teardown()
        self.room = None
        self.api.token = None
        self.roomLeft.emit(reason, message)

    def shutdown(self) -> None:
        self.leave_room(notify_server=True)
        self.api.close()
        self.recovery.close()

    # ================================================================ tools
    def set_tool(self, tool: str) -> None:
        if self.room is None:
            tool = TOOL_NONE
        target = {TOOL_DRAW: self.draw_tool, TOOL_EDIT: self.edit_tool, TOOL_DELETE: self.pick_tool}.get(tool)
        if tool == TOOL_DRAW and not self.room.classes:
            self.message.emit("Create an annotation class before drawing.", "warning")
            return
        if tool == TOOL_DRAW and not self.connected and self.room.settings.get("offline_editing") == "disabled":
            self.message.emit("Drawing while offline is disabled for this room.", "warning")
            return
        if tool in (TOOL_EDIT, TOOL_DELETE) and not self.connected:
            self.message.emit("Editing and deleting need a live connection (offline mode allows creating only).",
                              "warning")
            return
        current = self.canvas.mapTool()
        ours = (self.draw_tool, self.edit_tool, self.pick_tool)
        if target is None:
            if current in ours and current is not None:
                if self._previous_map_tool is not None and self._previous_map_tool not in ours:
                    try:
                        self.canvas.setMapTool(self._previous_map_tool)
                    except RuntimeError:
                        self.canvas.unsetMapTool(current)
                else:
                    self.canvas.unsetMapTool(current)
            self._set_tool_state(TOOL_NONE)
            return
        if current not in ours:
            self._previous_map_tool = current
        self.canvas.setMapTool(target)
        self.canvas.setFocus()
        self._set_tool_state(tool)

    def _set_tool_state(self, tool: str) -> None:
        if tool != self.tool:
            self.tool = tool
            self.toolChanged.emit(tool)
            self.send_presence()

    def _on_map_tool_set(self, new_tool, _old=None) -> None:
        mapping = {id(self.draw_tool): TOOL_DRAW, id(self.edit_tool): TOOL_EDIT, id(self.pick_tool): TOOL_DELETE}
        self._set_tool_state(mapping.get(id(new_tool), TOOL_NONE) if new_tool is not None else TOOL_NONE)

    def set_active_class(self, class_id: Optional[str]) -> None:
        if class_id != self.active_class_id:
            self.active_class_id = class_id
            self.activeClassChanged.emit(class_id or "")
            self.send_presence()

    def send_presence(self) -> None:
        if self.room is None:
            return
        data: Dict[str, Any] = {"activity": ACTIVITY.get(self.tool, "Viewing")}
        if self.active_class_id:
            data["class_id"] = self.active_class_id
        self.sync.send("presence.update", data)

    # ============================================================== drawing
    def _save_draft(self, drawing_id: str, class_id: Optional[str], vertices: List[List[float]]) -> None:
        if self.room is not None:
            self.recovery.save_draft(self.server_url, self.room.room_code, drawing_id, class_id, vertices)

    def _clear_draft(self) -> None:
        if self.room is not None:
            self.recovery.clear_draft(self.server_url, self.room.room_code)

    def restore_draft(self, draft: Dict[str, Any]) -> None:
        self.set_tool(TOOL_DRAW)
        if self.tool == TOOL_DRAW and self.draw_tool is not None:
            if draft.get("class_id") in (self.room.classes if self.room else {}):
                self.set_active_class(draft["class_id"])
            self.draw_tool.restore_draft(draft["drawing_id"], self.active_class_id, draft["vertices"])

    def discard_draft(self) -> None:
        self._clear_draft()

    def _on_drawing_finished(self, drawing_id: str, class_id: str, vertices: List[List[float]]) -> None:
        room = self.room
        if room is None:
            return
        klass = room.classes.get(class_id) or room.classes.get(self.active_class_id or "")
        if klass is None:
            self.message.emit("The selected class no longer exists. Pick another class and finish again.", "warning")
            self.draw_tool.keep_drawing(drawing_id, None, vertices)
            return
        geom = polygon_from_vertices([(v[0], v[1]) for v in vertices])
        issues = validate_polygon(geom, klass.min_vertices, klass.max_vertices)
        if not issues and room.settings.get("enforce_boundary") and room.settings.get("boundary"):
            boundary = geojson_to_geometry(room.settings["boundary"])
            if not boundary.isEmpty() and not boundary.buffer(1e-9, 2).contains(geom):
                from .utils.geometry import LocalIssue

                issues = [LocalIssue("outside_boundary", "The polygon extends outside the project boundary.")]
        if issues:
            first = issues[0]
            self.highlighter.show(geom, self.bridge.canonical, first.location, self.bridge.canonical)
            self.message.emit(f"{first.message} Fix the shape (Backspace removes the last vertex) and finish "
                              "again, or press Esc to cancel.", "warning")
            self.draw_tool.keep_drawing(drawing_id, klass.id, vertices)
            return
        if not self.connected and room.settings.get("offline_editing") == "disabled":
            self.message.emit("You are offline and offline drawing is disabled for this room.", "warning")
            self.draw_tool.keep_drawing(drawing_id, klass.id, vertices)
            return
        gj = geometry_to_geojson(geom)

        def done(res: ApiResult) -> None:
            if res.ok:
                return
            if res.retryable:
                self.message.emit("Saved locally. The annotation will be uploaded when the connection returns.",
                                  "info")
            elif res.error_code == "invalid_geometry":
                self._show_server_issues(geom, res)

        self.sync.create_feature(klass.id, gj, drawing_id=drawing_id, callback=done)
        self._clear_draft()  # the operation itself is now durable in the recovery store

    def _show_server_issues(self, geom: Optional[QgsGeometry], res: ApiResult) -> None:
        issues = res.details.get("issues") or []
        loc = None
        if issues and isinstance(issues[0].get("location"), list) and len(issues[0]["location"]) >= 2:
            loc = (float(issues[0]["location"][0]), float(issues[0]["location"][1]))
        if self.highlighter is not None and self.bridge is not None:
            self.highlighter.show(geom, self.bridge.canonical, loc, self.bridge.canonical)
        self.message.emit(f"The server rejected the polygon: {res.message}", "warning")

    # ============================================================== editing
    def _can_modify(self, fid: str, perm: str) -> Optional[str]:
        """Return an error message if the current user may not modify ``fid``."""
        room = self.room
        ann = self.sync.features.get(fid)
        if room is None or ann is None:
            return "This annotation no longer exists."
        if ann.created_by != room.participant_id and not room.permission(perm):
            return "The host does not allow changing other participants' annotations."
        owner = self.sync.remote_locks.get(fid)
        if owner and owner != room.participant_id:
            p = self.sync.participants.get(owner)
            return f"{p.display_name if p else 'Another participant'} is editing this annotation."
        return None

    def _on_lock_requested(self, fid: str) -> None:
        problem = self._can_modify(fid, "edit_others")
        if problem:
            self.message.emit(problem, "warning")
            self.edit_tool.lock_failed()
            return

        def done(res: ApiResult) -> None:
            if self.edit_tool is None:
                if res.ok:
                    self.locks.release(fid)
                return
            ann = self.sync.features.get(fid)
            if res.ok and ann is not None and self.tool == TOOL_EDIT:
                self.edit_tool.begin(fid, ann.geometry)
            else:
                if res.ok:
                    self.locks.release(fid)
                else:
                    self.message.emit(res.user_message(), "warning")
                self.edit_tool.lock_failed()

        self.locks.acquire(fid, done)

    def _on_edit_commit(self, fid: str, gj: Dict[str, Any]) -> None:
        tool = self.edit_tool
        ann = self.sync.features.get(fid)
        if tool is None or ann is None or self.room is None:
            return
        if not tool.dirty:
            self._on_edit_cancel(fid)
            return
        klass = self.room.classes.get(ann.class_id)
        geom = geojson_to_geometry(gj)
        issues = validate_polygon(geom, klass.min_vertices if klass else 3, klass.max_vertices if klass else 5000)
        if issues:
            self.highlighter.show(geom, self.bridge.canonical, issues[0].location, self.bridge.canonical)
            self.message.emit(f"{issues[0].message} Adjust the vertices and press Enter again.", "warning")
            return

        def submit() -> None:
            op_ref: List[str] = []

            def handled_here() -> None:
                # The refusal is resolved interactively in the editor (which still
                # holds the user's geometry), so it must not also wait in the
                # review queue as a duplicate.
                if op_ref:
                    self.sync.discard_op(op_ref[0])

            def done(res: ApiResult) -> None:
                if op_ref:
                    self._interactive_ops.discard(op_ref[0])
                if res.ok:
                    self.locks.forget(fid)
                    if self.edit_tool is not None and self.edit_tool.feature_id == fid:
                        self.edit_tool.end()
                    self.message.emit("Changes saved.", "success")
                elif res.retryable:
                    if self.edit_tool is not None and self.edit_tool.feature_id == fid:
                        self.edit_tool.end()
                    self.message.emit("The connection dropped; your edit is queued and will be retried.", "warning")
                elif res.error_code == "version_conflict":
                    handled_here()
                    self.conflictDetected.emit(fid, gj, res)
                elif res.error_code == "invalid_geometry":
                    handled_here()
                    self._show_server_issues(geom, res)
                elif res.error_code in ("lock_expired", "feature_locked", "invalid_lock_token", "not_lock_owner"):
                    handled_here()
                    self.locks.forget(fid)
                    self.message.emit(f"{res.message} Press Enter to try again.", "warning")
                else:
                    self.message.emit(res.user_message(), "warning")

            op_ref.append(self.sync.update_feature(fid, ann.version, geometry=gj, lock_token=self.locks.token(fid),
                                                   release_lock=True, callback=done))
            self._interactive_ops.add(op_ref[0])

        if self.locks.holds(fid):
            submit()
        else:
            def relocked(res: ApiResult) -> None:
                if res.ok:
                    submit()
                else:
                    self.message.emit(f"Cannot save: {res.user_message()}", "warning")

            self.locks.acquire(fid, relocked)

    def _on_edit_cancel(self, fid: str) -> None:
        self.sync.send("feature.edit_preview_cleared", {"feature_id": fid})
        self.locks.release(fid)
        if self.edit_tool is not None:
            self.edit_tool.end()

    def resolve_conflict(self, fid: str, local_gj: Dict[str, Any], choice: str) -> None:
        """``choice``: 'theirs' (discard mine) or 'mine' (re-apply my geometry on the latest version)."""
        if choice == "theirs":
            self._on_edit_cancel(fid)
            self.message.emit("Kept your teammate's version.", "info")
            return
        ann = self.sync.features.get(fid)
        if ann is None:
            self.message.emit("The annotation was deleted by a teammate; your edit cannot be applied.", "warning")
            self._on_edit_cancel(fid)
            return
        if self.edit_tool is not None and self.edit_tool.feature_id == fid:
            self.edit_tool.dirty = True
        self._on_edit_commit(fid, local_gj)

    def _on_lock_lost(self, fid: str, msg: str) -> None:
        if self.edit_tool is not None and self.edit_tool.feature_id == fid:
            self.message.emit(f"{msg} Your changes are kept; press Enter to re-acquire the lock and save.",
                              "warning")

    # ============================================================== delete
    def delete_features(self, ids: List[str]) -> None:
        refused: List[str] = []
        for fid in ids:
            problem = self._can_modify(fid, "delete_others")
            if problem:
                refused.append(problem)
                continue
            ann = self.sync.features[fid]

            def done(res: ApiResult) -> None:
                if not res.ok and not res.retryable and res.error_code != "version_conflict":
                    self.message.emit(f"Delete failed: {res.user_message()}", "warning")
                elif res.error_code == "version_conflict":
                    self.message.emit("Not deleted: a teammate changed the annotation. Review it and try again.",
                                      "warning")

            self.sync.delete_feature(fid, ann.version, lock_token=self.locks.token(fid), callback=done)
        if refused:
            self.message.emit(refused[0] if len(refused) == 1 else f"{len(refused)} annotations were not deleted: "
                              f"{refused[0]}", "warning")

    def selected_ids(self) -> List[str]:
        return [fid for fid in self.layers.selected_feature_ids() if fid in self.sync.features]

    def reclassify(self, ids: List[str], class_id: str) -> None:
        for fid in ids:
            problem = self._can_modify(fid, "edit_others")
            if problem:
                self.message.emit(problem, "warning")
                continue
            ann = self.sync.features[fid]
            if ann.class_id != class_id:
                self.sync.update_feature(fid, ann.version, class_id=class_id, lock_token=self.locks.token(fid),
                                         callback=self._report_failure("Reclassify"))

    def update_fields(self, fid: str, class_id: Optional[str] = None,
                      attributes: Optional[Dict[str, Any]] = None) -> None:
        """Change class and/or attributes in one versioned update."""
        if class_id is None and attributes is None:
            return
        problem = self._can_modify(fid, "edit_others")
        if problem:
            self.message.emit(problem, "warning")
            return
        ann = self.sync.features[fid]
        self.sync.update_feature(fid, ann.version, class_id=class_id, attributes=attributes,
                                 lock_token=self.locks.token(fid), callback=self._report_failure("Saving"))

    def _report_failure(self, what: str) -> Callback:
        def done(res: ApiResult) -> None:
            if not res.ok and not res.retryable:
                self.message.emit(f"{what} failed: {res.user_message()}", "warning")
        return done

    # ============================================================ undo/redo
    def undo(self) -> None:
        self.sync.undo()

    def redo(self) -> None:
        self.sync.redo()

    # ================================================ QGIS editing tools
    def native_editing(self) -> bool:
        return self.native is not None and self.native.editing()

    def start_native_editing(self) -> bool:
        """Put the shared layer in QGIS edit mode so every QGIS digitizing tool can be used on it."""
        if self.native is None:
            return False
        self.set_tool(TOOL_NONE)
        layer = self.native.start_editing(self.iface)
        if layer is None:
            return False
        try:
            self.iface.actionVertexTool().trigger()
        except Exception:
            pass
        return True

    def stop_native_editing(self) -> None:
        if self.native is not None:
            self.native.stop_editing()

    # ===================================================== sync callbacks
    def _on_snapshot(self) -> None:
        self.layers.rebuild(list(self.sync.features.values()))
        self._refresh_pending_layer()

    def _on_feature_upserted(self, ann) -> None:
        self.layers.upsert(ann)
        if self.previews is not None:
            self.previews.edit_preview(ann.id, "", None)

    def _on_feature_removed(self, fid: str) -> None:
        self.layers.remove(fid)
        if self.previews is not None:
            self.previews.edit_preview(fid, "", None)
        if self.edit_tool is not None and self.edit_tool.feature_id == fid:
            self.edit_tool.end()
            self.locks.forget(fid)
            self.message.emit("The annotation you were editing was deleted.", "warning")

    def _on_remote_drawing(self, mtype: str, data: Dict[str, Any]) -> None:
        if self.previews is not None and self.room is not None and data.get("participant_id") != self.room.participant_id:
            self.previews.handle(mtype, data)

    def _on_remote_cursor(self, pid: str, pos) -> None:
        if self.cursors is not None and self.room is not None and pid != self.room.participant_id:
            self.cursors.update_cursor(pid, pos)

    def _on_edit_preview(self, fid: str, pid: str, geometry) -> None:
        if self.previews is None or self.room is None or pid == self.room.participant_id:
            return
        self.previews.edit_preview(fid, pid, geometry)

    def _on_participants(self) -> None:
        if self.cursors is not None:
            self.cursors.refresh_labels()
        if self.previews is not None:
            for did, d in list(self.previews.drawings.items()):
                if d.participant_id not in self.sync.participants:
                    self.previews.remove_drawing(did)
        if self.draw_tool is not None:
            self.draw_tool.set_color(self.my_color())

    def _on_classes(self) -> None:
        self.layers.apply_styles()
        if self.room is not None and self.active_class_id not in self.room.classes:
            classes = self.room.sorted_classes()
            self.set_active_class(classes[0].id if classes else None)
        self.roomUpdated.emit()

    def _on_room_changed(self) -> None:
        room = self.room
        if room is None:
            return
        override = self.settings.layer_mode_override(room.room_code)
        mode = override or room.settings.get("layer_mode", "single")
        if mode != self.layers.mode:
            self.layers.set_mode(mode, list(self.sync.features.values()))
            self._refresh_pending_layer()
        self._apply_room_settings()
        self.roomUpdated.emit()

    def _on_welcome(self, _data: Dict[str, Any]) -> None:
        if self.draw_tool is not None and self.draw_tool.is_drawing():
            QTimer.singleShot(0, self.draw_tool.resync)
        QTimer.singleShot(0, self.send_presence)

    def _on_server_error(self, data: Dict[str, Any]) -> None:
        code = data.get("code")
        if code in ("drawing_out_of_sync", "drawing_unknown") and self.draw_tool is not None:
            if self.draw_tool.drawing_id and data.get("drawing_id") in (None, self.draw_tool.drawing_id):
                self.draw_tool.resync()
        elif code == "lock_required" and self.edit_tool is not None and self.edit_tool.is_editing():
            log.warning("Live edit preview refused: lock not held")

    def _on_session_ended(self, reason: str, message: str) -> None:
        self.leave_room(notify_server=False, reason=reason, message=message)

    def _on_op_rejected(self, op, res: ApiResult) -> None:
        if op.op_id in self._interactive_ops or (self.native is not None and self.native.owns(op.op_id)):
            return  # reported by the editor itself
        self.message.emit(f"A change was refused by the server: {res.user_message()} "
                          "Review it in 'Unsynchronised changes'.", "warning")

    def _refresh_pending_layer(self) -> None:
        if self.room is None:
            return
        items = []
        for op in self.sync.pending_ops([STATUS_PENDING, STATUS_FAILED, STATUS_REJECTED]):
            geom = op.payload.get("geometry")
            if not geom:
                continue
            try:
                items.append((op.op_id, op.status, self.room.class_name(op.payload.get("class_id")),
                              geojson_to_geometry(geom)))
            except Exception:
                continue
        self.layers.set_pending(items)

    # ============================================================ settings
    def _rate(self) -> float:
        if self.room is None:
            return 15.0
        return float(min(20, max(10, int(self.room.settings.get("cursor_rate_hz", 15)))))

    def _apply_room_settings(self) -> None:
        room = self.room
        if room is None:
            return
        rate = self._rate()
        self._cursor_throttle.set_rate(rate)
        if self.draw_tool is not None:
            self.draw_tool.set_rate(rate)
            self.draw_tool.set_color(self.my_color())
        if self.edit_tool is not None:
            self.edit_tool.set_rate(rate)
        if self.cursors is not None:
            self.cursors.set_visible(bool(room.settings.get("cursor_visibility", True)) and self._show_cursors)
        if self.previews is not None:
            self.previews.set_visible(bool(room.settings.get("drawing_previews", True)) and self._show_previews)
        self._apply_snapping()

    _show_cursors = True
    _show_previews = True

    def set_show_cursors(self, show: bool) -> None:
        self._show_cursors = show
        self._apply_room_settings()

    def set_show_previews(self, show: bool) -> None:
        self._show_previews = show
        self._apply_room_settings()

    def set_share_cursor(self, share: bool) -> None:
        self.share_cursor = share
        if not share:
            self.sync.send("cursor.hidden", {})

    def _apply_snapping(self) -> None:
        room = self.room
        if room is None:
            return
        snap = room.settings.get("snapping") or {}
        if self._saved_snapping is None:
            self._saved_snapping = QgsSnappingConfig(self.project.snappingConfig())
        cfg = QgsSnappingConfig(self.project.snappingConfig())
        cfg.setEnabled(bool(snap.get("enabled", True)))
        mode = snap.get("mode", "vertex_and_segment")
        try:
            from qgis.core import Qgis

            vertex, segment = Qgis.SnappingType.Vertex, Qgis.SnappingType.Segment
            flags = {"vertex": vertex, "segment": segment}.get(mode, vertex | segment)
            cfg.setTypeFlag(Qgis.SnappingTypes(flags))
        except AttributeError:  # pragma: no cover - QGIS < 3.26
            cfg.setType({"vertex": QgsSnappingConfig.Vertex, "segment": QgsSnappingConfig.Segment}.get(
                mode, QgsSnappingConfig.VertexAndSegment))
        cfg.setTolerance(float(snap.get("tolerance_px", 10)))
        cfg.setUnits(QgsTolerance.Pixels)
        try:
            from qgis.core import Qgis

            cfg.setMode(Qgis.SnappingMode.AllLayers)
        except AttributeError:  # pragma: no cover
            cfg.setMode(QgsSnappingConfig.AllLayers)
        self.project.setSnappingConfig(cfg)

    def _restore_snapping(self) -> None:
        if self._saved_snapping is not None:
            self.project.setSnappingConfig(self._saved_snapping)
            self._saved_snapping = None

    def set_layer_mode_override(self, mode: str) -> None:
        if self.room is None:
            return
        self.settings.set_layer_mode_override(self.room.room_code, mode)
        self._on_room_changed()

    # ================================================================ canvas
    def _on_canvas_crs(self) -> None:
        if self.bridge is None:
            return
        editing = self.edit_tool.canonical_geojson() if self.edit_tool is not None else None
        self.bridge.set_canvas_crs(self.canvas.mapSettings().destinationCrs())
        if self.cursors is not None:
            self.cursors.reproject()
        if self.draw_tool is not None:
            self.draw_tool.refresh()
        if self.edit_tool is not None:
            self.edit_tool.replace_canonical(editing)

    def _on_canvas_xy(self, pt: QgsPointXY) -> None:
        if self.room is None or not self.share_cursor or not self.sync.connected:
            return
        if self.draw_tool is not None and self.draw_tool.is_drawing():
            return  # the drawing tool sends drawing.cursor_moved instead
        self._cursor_throttle.push(QgsPointXY(pt))

    def _send_cursor(self, pt: QgsPointXY) -> None:
        if self.bridge is None:
            return
        cpt = self.bridge.safe_to_canonical_point(pt)
        if cpt is None:
            return
        if self.sync.send("cursor.moved", {"x": cpt.x(), "y": cpt.y()}):
            self._cursor_idle.start()

    # =========================================================== host/admin
    def _room_path(self) -> str:
        return f"/api/v1/rooms/{self.room.room_code}"

    def update_room(self, body: Dict[str, Any], cb: Callback) -> None:
        def done(res: ApiResult) -> None:
            if res.ok and self.room is not None:
                self.room.apply_public_update(res.data)
                self.room.set_classes(res.data.get("classes") or [])
                self._on_room_changed()
            cb(res)

        self.api.update_room(self.room.room_code, body, done)

    def set_raster(self, meta: Dict[str, Any], cb: Callback) -> None:
        def done(res: ApiResult) -> None:
            if res.ok and self.room is not None:
                self.room.apply_public_update(res.data)
                self.roomUpdated.emit()
            cb(res)

        self.api.request("PUT", f"{self._room_path()}/raster", meta, done)

    def rotate_key(self, new_key: str, revoke: bool, cb: Callback) -> None:
        self.api.request("POST", f"{self._room_path()}/key", {"new_secret_key": new_key, "revoke_sessions": revoke},
                         cb)

    def close_room(self, archive: bool, cb: Callback) -> None:
        self.api.request("POST", f"{self._room_path()}/close", {"archive": archive}, cb)

    def remove_participant(self, pid: str, cb: Callback) -> None:
        self.api.request("POST", f"{self._room_path()}/participants/{pid}/remove", None, cb)

    def offer_host_transfer(self, pid: str, cb: Callback) -> None:
        self.api.request("POST", f"{self._room_path()}/host/transfer", {"participant_id": pid}, cb)

    def accept_host_transfer(self, transfer_id: str, cb: Callback) -> None:
        room = self.room

        def done(res: ApiResult) -> None:
            if res.ok and room is not None and isinstance(res.data, dict) and res.data.get("host_token"):
                self.settings.store_host_token(self.server_url, room.room_code, res.data["host_token"])
            cb(res)

        self.api.request("POST", f"{self._room_path()}/host/accept", {"transfer_id": transfer_id}, done)

    # --------------------------------------------------------------- classes
    def create_class(self, body: Dict[str, Any], cb: Callback) -> None:
        self.api.request("POST", f"{self._room_path()}/classes", body, self._class_done(cb))

    def update_class(self, class_id: str, body: Dict[str, Any], cb: Callback) -> None:
        self.api.request("PATCH", f"{self._room_path()}/classes/{class_id}", body, self._class_done(cb))

    def delete_class(self, class_id: str, cb: Callback) -> None:
        def done(res: ApiResult) -> None:
            if res.ok and self.room is not None:
                self.room.classes.pop(class_id, None)
                self._on_classes()
            cb(res)

        self.api.request("DELETE", f"{self._room_path()}/classes/{class_id}", None, done)

    def _class_done(self, cb: Callback) -> Callback:
        def done(res: ApiResult) -> None:
            if res.ok and self.room is not None:
                from .models.annotation import AnnotationClass

                c = AnnotationClass.from_api(res.data)
                self.room.classes[c.id] = c
                self._on_classes()
            cb(res)
        return done

    # --------------------------------------------------------------- history
    def history(self, cb: Callback, feature_id: Optional[str] = None, participant_id: Optional[str] = None,
                class_id: Optional[str] = None, operation_type: Optional[str] = None,
                before: Optional[int] = None) -> None:
        self.api.request("GET", f"{self._room_path()}/history", callback=cb,
                         params={"feature_id": feature_id, "participant_id": participant_id, "class_id": class_id,
                                 "operation_type": operation_type, "before": before, "limit": 200})

    def restore_revision(self, feature_id: str, history_id: int, cb: Callback) -> None:
        if self.room is None or not self.room.permission("restore_history"):
            cb(ApiResult(403, error_code="forbidden", message="The host does not allow restoring history."))
            return
        ann = self.sync.features.get(feature_id)
        version = ann.version if ann else self.sync.tombstones.get(feature_id)
        if version is None:
            # unknown locally (e.g. deleted before we joined): ask the server
            def got(res: ApiResult) -> None:
                if not res.ok:
                    cb(res)
                    return
                self.sync.restore_feature(feature_id, int(res.data["version"]), history_id, callback=cb)

            self.api.request("GET", f"{self._room_path()}/features/{feature_id}", callback=got)
            return
        self.sync.restore_feature(feature_id, version, history_id, callback=cb)

    # ------------------------------------------------------- import / export
    def export_geojson(self, crs: str, cb: Callback, class_ids: Optional[List[str]] = None,
                       feature_ids: Optional[List[str]] = None, bbox: Optional[List[float]] = None) -> None:
        params = {"format": "geojson", "crs": crs,
                  "class_ids": ",".join(class_ids) if class_ids else None,
                  "feature_ids": ",".join(feature_ids) if feature_ids else None,
                  "bbox": ",".join(repr(float(v)) for v in bbox) if bbox else None}
        self.api.request("GET", f"{self._room_path()}/export", callback=cb, params=params, timeout_ms=120000)

    def import_features(self, features: List[Dict[str, Any]], source_srid: int, source_name: str, dry_run: bool,
                        skip_duplicates: bool, skip_invalid: bool, cb: Callback, operation_id: str) -> None:
        body = {"operation_id": operation_id, "source_srid": source_srid, "source_name": source_name[:200],
                "features": features, "dry_run": dry_run, "skip_duplicates": skip_duplicates,
                "skip_invalid": skip_invalid}
        self.api.request("POST", f"{self._room_path()}/import", body, cb, timeout_ms=180000)

    # ---------------------------------------------------------- pending ops
    def pending_ops(self):
        return self.sync.pending_ops([STATUS_PENDING, STATUS_FAILED, STATUS_REJECTED])

    def retry_op(self, op_id: str) -> None:
        self.sync.retry_op(op_id)

    def discard_op(self, op_id: str) -> None:
        self.sync.discard_op(op_id)

    def zoom_to_feature(self, fid: str) -> None:
        geom = self.layers.geometry(fid)
        if geom is None or self.bridge is None:
            return
        rect = self.bridge.to_canvas_geometry(geom).boundingBox()
        rect.scale(1.5)
        self.canvas.setExtent(rect)
        self.canvas.refresh()
