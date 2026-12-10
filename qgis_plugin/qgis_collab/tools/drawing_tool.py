"""Live polygon drawing tool.

* left click: add a vertex (snapped when snapping is enabled)
* mouse move: rubber-band preview, broadcast to teammates (throttled)
* Backspace / Delete: remove the last vertex
* right click, double click or Enter: finish the polygon
* Esc: cancel

Vertices are kept in the room's canonical CRS (what the server and the
teammates use); the local rubber band is rendered via the CRS bridge, so the
canvas may use any CRS.
"""
from __future__ import annotations

import uuid
from typing import Callable, List, Optional, Tuple

from qgis.core import QgsGeometry, QgsPointXY
from qgis.gui import QgsMapCanvas, QgsMapMouseEvent, QgsMapTool, QgsRubberBand
from qgis.PyQt.QtCore import Qt, pyqtSignal
from qgis.PyQt.QtGui import QColor, QCursor, QKeyEvent

from ..utils.compat import LINE_GEOMETRY, POINT_GEOMETRY, POLYGON_GEOMETRY, qt_enum
from ..utils.crs import CrsBridge
from ..utils.throttle import Throttle

LEFT = qt_enum(Qt, "MouseButton.LeftButton", "LeftButton")
RIGHT = qt_enum(Qt, "MouseButton.RightButton", "RightButton")
KEY_BACKSPACE = qt_enum(Qt, "Key.Key_Backspace", "Key_Backspace")
KEY_DELETE = qt_enum(Qt, "Key.Key_Delete", "Key_Delete")
KEY_RETURN = qt_enum(Qt, "Key.Key_Return", "Key_Return")
KEY_ENTER = qt_enum(Qt, "Key.Key_Enter", "Key_Enter")
KEY_ESCAPE = qt_enum(Qt, "Key.Key_Escape", "Key_Escape")
CROSS = qt_enum(Qt, "CursorShape.CrossCursor", "CrossCursor")
DASH = qt_enum(Qt, "PenStyle.DashLine", "DashLine")

Vertex = Tuple[float, float]


class DrawingTool(QgsMapTool):
    """Emits ``finished(drawing_id, class_id, vertices)`` with canonical vertices."""

    finished = pyqtSignal(str, str, list)
    cancelled = pyqtSignal(str)
    message = pyqtSignal(str, str)  # text, level
    drawingStateChanged = pyqtSignal(bool)

    def __init__(self, canvas: QgsMapCanvas, bridge: CrsBridge, send: Callable[[str, dict], bool],
                 class_provider: Callable[[], Optional[str]], color: str = "#ff7f0e",
                 draft_saver: Optional[Callable[[str, Optional[str], List[List[float]]], None]] = None,
                 rate_hz: float = 15.0) -> None:
        super().__init__(canvas)
        self.canvas = canvas
        self.bridge = bridge
        self._send = send
        self._class_provider = class_provider
        self._draft_saver = draft_saver
        self.drawing_id: Optional[str] = None
        self.class_id: Optional[str] = None
        self.vertices: List[Vertex] = []
        self.cursor: Optional[Vertex] = None
        self._cursor_throttle = Throttle(self._send_cursor, rate_hz, self)
        self.setCursor(QCursor(CROSS))

        c = QColor(color)
        self._fill = QgsRubberBand(canvas, POLYGON_GEOMETRY)
        fill = QColor(c)
        fill.setAlpha(60)
        self._fill.setFillColor(fill)
        self._fill.setStrokeColor(QColor(0, 0, 0, 0))
        self._line = QgsRubberBand(canvas, LINE_GEOMETRY)
        self._line.setStrokeColor(c)
        self._line.setWidth(2)
        self._rubber = QgsRubberBand(canvas, LINE_GEOMETRY)
        self._rubber.setStrokeColor(c)
        self._rubber.setLineStyle(DASH)
        self._rubber.setWidth(1)
        self._points = QgsRubberBand(canvas, POINT_GEOMETRY)
        self._points.setStrokeColor(c)
        self._points.setIcon(QgsRubberBand.ICON_BOX)
        self._points.setIconSize(6)

    # ------------------------------------------------------------- helpers
    def set_rate(self, rate_hz: float) -> None:
        self._cursor_throttle.set_rate(rate_hz)

    def set_color(self, color: str) -> None:
        c = QColor(color)
        for band in (self._line, self._rubber, self._points):
            band.setStrokeColor(c)
        fill = QColor(c)
        fill.setAlpha(60)
        self._fill.setFillColor(fill)

    def is_drawing(self) -> bool:
        return self.drawing_id is not None

    def _canonical(self, e: QgsMapMouseEvent) -> Optional[Vertex]:
        pt = e.snapPoint() if hasattr(e, "snapPoint") else e.mapPoint()
        cp = self.bridge.safe_to_canonical_point(QgsPointXY(pt))
        if cp is None:
            self.message.emit("This location cannot be converted to the room's coordinate system.", "warning")
            return None
        return (cp.x(), cp.y())

    def _vertex_payload(self) -> List[List[float]]:
        return [[x, y] for x, y in self.vertices]

    def _save_draft(self) -> None:
        if self._draft_saver and self.drawing_id:
            try:
                self._draft_saver(self.drawing_id, self.class_id, self._vertex_payload())
            except Exception:  # never let the recovery store break drawing
                pass

    # -------------------------------------------------------------- render
    def _render(self) -> None:
        crs = self.bridge.canonical
        self._fill.reset(POLYGON_GEOMETRY)
        self._line.reset(LINE_GEOMETRY)
        self._rubber.reset(LINE_GEOMETRY)
        self._points.reset(POINT_GEOMETRY)
        if not self.vertices:
            return
        pts = [QgsPointXY(x, y) for x, y in self.vertices]
        if len(pts) >= 2:
            self._line.setToGeometry(QgsGeometry.fromPolylineXY(pts), crs)
        ring = list(pts)
        if self.cursor is not None:
            cur = QgsPointXY(*self.cursor)
            rubber = [pts[-1], cur] + ([pts[0]] if len(pts) >= 2 else [])
            self._rubber.setToGeometry(QgsGeometry.fromPolylineXY(rubber), crs)
            ring.append(cur)
        if len(ring) >= 3:
            self._fill.setToGeometry(QgsGeometry.fromPolygonXY([ring]), crs)
        self._points.setToGeometry(QgsGeometry.fromMultiPointXY(pts), crs)

    # ------------------------------------------------------- live protocol
    def _send_cursor(self, v: Vertex) -> None:
        if self.drawing_id:
            self._send("drawing.cursor_moved", {"drawing_id": self.drawing_id, "x": v[0], "y": v[1]})

    def resync(self) -> None:
        """Re-announce the full drawing (after reconnect or an out-of-sync error)."""
        if self.drawing_id:
            self._send("drawing.reset", {"drawing_id": self.drawing_id, "class_id": self.class_id,
                                         "vertices": self._vertex_payload()})

    # ------------------------------------------------------------- actions
    def start_drawing(self, first: Vertex) -> None:
        self.class_id = self._class_provider()
        self.drawing_id = str(uuid.uuid4())
        self.vertices = [first]
        self._send("drawing.started", {"drawing_id": self.drawing_id, "class_id": self.class_id,
                                       "vertices": self._vertex_payload()})
        self.drawingStateChanged.emit(True)

    def restore_draft(self, drawing_id: str, class_id: Optional[str], vertices: List[List[float]]) -> None:
        """Continue an unfinished drawing recovered after a crash/restart."""
        self.drawing_id = drawing_id
        self.class_id = class_id
        self.vertices = [(float(v[0]), float(v[1])) for v in vertices]
        self.resync()
        self._render()
        self.drawingStateChanged.emit(True)

    def add_vertex(self, v: Vertex) -> None:
        if self.vertices and abs(self.vertices[-1][0] - v[0]) < 1e-12 and abs(self.vertices[-1][1] - v[1]) < 1e-12:
            return  # ignore duplicate clicks
        if not self.drawing_id:
            self.start_drawing(v)
        else:
            self.vertices.append(v)
            self._send("drawing.vertex_added", {"drawing_id": self.drawing_id, "index": len(self.vertices) - 1,
                                                "x": v[0], "y": v[1]})
        self._save_draft()
        self._render()

    def remove_last_vertex(self) -> None:
        if not self.vertices:
            return
        self.vertices.pop()
        if self.drawing_id:
            self._send("drawing.vertex_removed", {"drawing_id": self.drawing_id, "index": len(self.vertices)})
        if not self.vertices:
            self.cancel("all vertices removed")
            return
        self._save_draft()
        self._render()

    def finish(self) -> None:
        if not self.drawing_id:
            return
        if len(self.vertices) < 3:
            self.message.emit("A polygon needs at least 3 vertices. Keep clicking to add more.", "warning")
            return
        did, cid, verts = self.drawing_id, self.class_id or "", self._vertex_payload()
        # The controller validates and submits; on validation failure it calls
        # ``keep_drawing`` so the user can fix the shape.
        self._send("drawing.completed", {"drawing_id": did})
        self._reset_state()
        self.finished.emit(did, cid, verts)

    def keep_drawing(self, drawing_id: str, class_id: Optional[str], vertices: List[List[float]]) -> None:
        """Re-open a drawing that failed validation (re-announced to teammates)."""
        self.restore_draft(drawing_id, class_id, vertices)

    def cancel(self, reason: str = "cancelled") -> None:
        did = self.drawing_id
        if did:
            self._send("drawing.cancelled", {"drawing_id": did, "reason": reason[:80]})
        self._reset_state()
        if did:
            self.cancelled.emit(did)

    def _reset_state(self) -> None:
        self._cursor_throttle.cancel()
        self.drawing_id = None
        self.class_id = None
        self.vertices = []
        self.cursor = None
        self._render()
        self.drawingStateChanged.emit(False)

    # ------------------------------------------------------------ QgsMapTool
    def canvasReleaseEvent(self, e: QgsMapMouseEvent) -> None:
        if e.button() == LEFT:
            v = self._canonical(e)
            if v is not None:
                self.add_vertex(v)
        elif e.button() == RIGHT:
            self.finish()

    def canvasDoubleClickEvent(self, e: QgsMapMouseEvent) -> None:
        if e.button() == LEFT:
            self.finish()

    def canvasMoveEvent(self, e: QgsMapMouseEvent) -> None:
        v = self._canonical(e)
        if v is None:
            return
        self.cursor = v
        if self.drawing_id:
            self._render()
            self._cursor_throttle.push(v)

    def keyPressEvent(self, e: QKeyEvent) -> None:
        key = e.key()
        if key in (KEY_BACKSPACE, KEY_DELETE):
            self.remove_last_vertex()
            e.accept()
        elif key in (KEY_RETURN, KEY_ENTER):
            self.finish()
            e.accept()
        elif key == KEY_ESCAPE:
            self.cancel()
            e.accept()
        else:
            e.ignore()

    def refresh(self) -> None:
        """Re-render after a canvas CRS change."""
        self._render()

    def deactivate(self) -> None:
        if self.drawing_id:
            self.cancel("tool changed")
        super().deactivate()

    def isEditTool(self) -> bool:  # noqa: N802 (QGIS API)
        return True

    def dispose(self) -> None:
        self._reset_state()
        scene = self.canvas.scene()
        for band in (self._fill, self._line, self._rubber, self._points):
            scene.removeItem(band)
