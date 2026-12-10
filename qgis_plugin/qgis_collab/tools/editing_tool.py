"""Collaborative vertex editing tool and a simple feature pick tool.

Editing workflow:

1. click an annotation -> a server-side lock is requested;
2. while the lock is held: drag vertices, double-click a segment to insert a
   vertex, right-click a vertex (or hover + Delete) to remove it.  The working
   geometry is broadcast as a live preview (throttled);
3. Enter commits (versioned, lock token attached), Esc discards and releases.

The working geometry is kept in canvas CRS for hit-testing and converted to
the canonical room CRS when sent.
"""
from __future__ import annotations

import math
from typing import Callable, List, Optional, Tuple

from qgis.core import QgsGeometry, QgsPointXY
from qgis.gui import QgsMapCanvas, QgsMapMouseEvent, QgsMapTool, QgsRubberBand
from qgis.PyQt.QtCore import Qt, pyqtSignal
from qgis.PyQt.QtGui import QColor, QCursor, QKeyEvent

from ..utils.compat import POINT_GEOMETRY, POLYGON_GEOMETRY, qt_enum
from ..utils.crs import CrsBridge
from ..utils.geometry import geojson_to_geometry, geometry_to_geojson
from ..utils.throttle import Throttle

LEFT = qt_enum(Qt, "MouseButton.LeftButton", "LeftButton")
RIGHT = qt_enum(Qt, "MouseButton.RightButton", "RightButton")
KEY_DELETE = qt_enum(Qt, "Key.Key_Delete", "Key_Delete")
KEY_BACKSPACE = qt_enum(Qt, "Key.Key_Backspace", "Key_Backspace")
KEY_RETURN = qt_enum(Qt, "Key.Key_Return", "Key_Return")
KEY_ENTER = qt_enum(Qt, "Key.Key_Enter", "Key_Enter")
KEY_ESCAPE = qt_enum(Qt, "Key.Key_Escape", "Key_Escape")
POINTING = qt_enum(Qt, "CursorShape.PointingHandCursor", "PointingHandCursor")
SIZE_ALL = qt_enum(Qt, "CursorShape.SizeAllCursor", "SizeAllCursor")

VERTEX_TOLERANCE_PX = 8


def canonical_tolerance(canvas: QgsMapCanvas, bridge: CrsBridge, canvas_pt: QgsPointXY, px: float) -> float:
    """Convert a pixel tolerance at ``canvas_pt`` into canonical map units."""
    d = canvas.mapUnitsPerPixel() * px
    a = bridge.safe_to_canonical_point(canvas_pt)
    b = bridge.safe_to_canonical_point(QgsPointXY(canvas_pt.x() + d, canvas_pt.y()))
    c = bridge.safe_to_canonical_point(QgsPointXY(canvas_pt.x(), canvas_pt.y() + d))
    if a is None or b is None or c is None:
        return d
    return max(a.distance(b), a.distance(c))


class PickTool(QgsMapTool):
    """Click an annotation to pick it (used for delete / attributes)."""

    picked = pyqtSignal(str)
    nothing = pyqtSignal()

    def __init__(self, canvas: QgsMapCanvas, bridge: CrsBridge,
                 finder: Callable[[QgsPointXY, float], List[str]]) -> None:
        super().__init__(canvas)
        self.canvas = canvas
        self.bridge = bridge
        self.finder = finder
        self.setCursor(QCursor(POINTING))

    def canvasReleaseEvent(self, e: QgsMapMouseEvent) -> None:
        if e.button() != LEFT:
            return
        pt = QgsPointXY(e.mapPoint())
        cpt = self.bridge.safe_to_canonical_point(pt)
        if cpt is None:
            return
        hits = self.finder(cpt, canonical_tolerance(self.canvas, self.bridge, pt, 4))
        if hits:
            self.picked.emit(hits[0])
        else:
            self.nothing.emit()


class EditingTool(QgsMapTool):
    """Signals:

    * ``lockRequested(feature_id)``: the controller acquires the lock and calls
      :meth:`begin` (or reports why it cannot);
    * ``commitRequested(feature_id, geojson)`` on Enter;
    * ``cancelRequested(feature_id)`` on Esc / tool change;
    * ``preview(feature_id, geojson)`` (already throttled) while editing.
    """

    lockRequested = pyqtSignal(str)
    commitRequested = pyqtSignal(str, dict)
    cancelRequested = pyqtSignal(str)
    preview = pyqtSignal(str, dict)
    message = pyqtSignal(str, str)
    editingStateChanged = pyqtSignal(bool)

    def __init__(self, canvas: QgsMapCanvas, bridge: CrsBridge,
                 finder: Callable[[QgsPointXY, float], List[str]], rate_hz: float = 15.0) -> None:
        super().__init__(canvas)
        self.canvas = canvas
        self.bridge = bridge
        self.finder = finder
        self.feature_id: Optional[str] = None
        self.geom: Optional[QgsGeometry] = None  # canvas CRS
        self.original: Optional[QgsGeometry] = None
        self.dirty = False
        self.waiting_lock: Optional[str] = None
        self._drag_index: Optional[int] = None
        self._hover_index: Optional[int] = None
        self._throttle = Throttle(self._emit_preview, rate_hz, self)
        self.setCursor(QCursor(POINTING))

        self._band = QgsRubberBand(canvas, POLYGON_GEOMETRY)
        self._band.setStrokeColor(QColor(255, 140, 0))
        self._band.setFillColor(QColor(255, 140, 0, 50))
        self._band.setWidth(2)
        self._vertices = QgsRubberBand(canvas, POINT_GEOMETRY)
        self._vertices.setStrokeColor(QColor(200, 0, 0))
        self._vertices.setIcon(QgsRubberBand.ICON_BOX)
        self._vertices.setIconSize(8)
        self._hover = QgsRubberBand(canvas, POINT_GEOMETRY)
        self._hover.setStrokeColor(QColor(0, 120, 255))
        self._hover.setIcon(QgsRubberBand.ICON_CIRCLE)
        self._hover.setIconSize(14)
        self._hover.setWidth(2)

    def set_rate(self, rate_hz: float) -> None:
        self._throttle.set_rate(rate_hz)

    # ------------------------------------------------------------ lifecycle
    def is_editing(self) -> bool:
        return self.feature_id is not None

    def begin(self, feature_id: str, canonical_geometry: dict) -> None:
        """Lock acquired: start editing ``feature_id``."""
        self.waiting_lock = None
        g = self.bridge.to_canvas_geometry(geojson_to_geometry(canonical_geometry))
        self.feature_id = feature_id
        self.geom = g
        self.original = QgsGeometry(g)
        self.dirty = False
        self._render()
        self.setCursor(QCursor(SIZE_ALL))
        self.editingStateChanged.emit(True)
        self.message.emit("Editing: drag vertices, double-click an edge to add a vertex, right-click a vertex to "
                          "remove it. Enter saves, Esc cancels.", "info")

    def lock_failed(self) -> None:
        self.waiting_lock = None

    def end(self) -> None:
        """Leave editing mode (after commit, cancel or lock loss)."""
        self._throttle.cancel()
        self.feature_id = None
        self.geom = None
        self.original = None
        self.dirty = False
        self._drag_index = None
        self._hover_index = None
        self._render()
        self.setCursor(QCursor(POINTING))
        self.editingStateChanged.emit(False)

    def canonical_geojson(self) -> Optional[dict]:
        if self.geom is None:
            return None
        return geometry_to_geojson(self.bridge.to_canonical_geometry(self.geom))

    # ---------------------------------------------------------------- render
    def _render(self) -> None:
        crs = self.bridge.canvas_crs
        self._band.reset(POLYGON_GEOMETRY)
        self._vertices.reset(POINT_GEOMETRY)
        self._hover.reset(POINT_GEOMETRY)
        if self.geom is None:
            return
        self._band.setToGeometry(self.geom, crs)
        pts = [QgsPointXY(v) for v in self.geom.vertices()]
        if pts:
            self._vertices.setToGeometry(QgsGeometry.fromMultiPointXY(pts), crs)
        if self._hover_index is not None:
            v = self.geom.vertexAt(self._hover_index)
            if not v.isEmpty():
                self._hover.setToGeometry(QgsGeometry.fromPointXY(QgsPointXY(v.x(), v.y())), crs)

    def _emit_preview(self, _value=None) -> None:
        gj = self.canonical_geojson()
        if self.feature_id and gj:
            self.preview.emit(self.feature_id, gj)

    def _changed(self) -> None:
        self.dirty = True
        self._render()
        self._throttle.push(None)

    # ------------------------------------------------------------- geometry
    def _tol(self) -> float:
        return self.canvas.mapUnitsPerPixel() * VERTEX_TOLERANCE_PX

    def _vertex_near(self, pt: QgsPointXY) -> Optional[int]:
        if self.geom is None:
            return None
        res = self.geom.closestVertex(pt)
        _p, idx, _before, _after, sqr = res
        if idx >= 0 and math.sqrt(sqr) <= self._tol():
            return idx
        return None

    def _ring_vertex_count(self, idx: int) -> int:
        """Number of distinct vertices in the ring containing vertex ``idx``."""
        ok, vid = self.geom.vertexIdFromVertexNr(idx)
        if not ok:
            return 0
        abstract = self.geom.constGet()
        try:
            n = abstract.vertexCount(vid.part, vid.ring)
        except TypeError:
            n = abstract.vertexCount()
        return n - 1  # closing vertex

    def move_vertex(self, idx: int, pt: QgsPointXY) -> None:
        if self.geom is not None and self.geom.moveVertex(pt.x(), pt.y(), idx):
            self._changed()

    def insert_vertex(self, pt: QgsPointXY) -> bool:
        if self.geom is None:
            return False
        sqr, closest, after, _left = self.geom.closestSegmentWithContext(pt)
        if after < 0 or math.sqrt(sqr) > self._tol():
            return False
        if self.geom.insertVertex(closest.x(), closest.y(), after):
            self._changed()
            return True
        return False

    def delete_vertex(self, idx: int) -> bool:
        if self.geom is None:
            return False
        if self._ring_vertex_count(idx) <= 3:
            self.message.emit("A polygon ring needs at least 3 vertices.", "warning")
            return False
        if self.geom.deleteVertex(idx):
            self._hover_index = None
            self._changed()
            return True
        return False

    # ----------------------------------------------------------- map events
    def canvasPressEvent(self, e: QgsMapMouseEvent) -> None:
        if self.geom is None or e.button() != LEFT:
            return
        self._drag_index = self._vertex_near(QgsPointXY(e.mapPoint()))

    def canvasMoveEvent(self, e: QgsMapMouseEvent) -> None:
        if self.geom is None:
            return
        if self._drag_index is not None:
            pt = e.snapPoint() if hasattr(e, "snapPoint") else e.mapPoint()
            self.move_vertex(self._drag_index, QgsPointXY(pt))
            return
        idx = self._vertex_near(QgsPointXY(e.mapPoint()))
        if idx != self._hover_index:
            self._hover_index = idx
            self._render()

    def canvasReleaseEvent(self, e: QgsMapMouseEvent) -> None:
        pt = QgsPointXY(e.mapPoint())
        if self.geom is None:
            if e.button() == LEFT and not self.waiting_lock:
                cpt = self.bridge.safe_to_canonical_point(pt)
                if cpt is None:
                    return
                hits = self.finder(cpt, canonical_tolerance(self.canvas, self.bridge, pt, 4))
                if hits:
                    self.waiting_lock = hits[0]
                    self.lockRequested.emit(hits[0])
            return
        if e.button() == LEFT:
            self._drag_index = None
        elif e.button() == RIGHT:
            idx = self._vertex_near(pt)
            if idx is not None:
                self.delete_vertex(idx)

    def canvasDoubleClickEvent(self, e: QgsMapMouseEvent) -> None:
        if self.geom is not None and e.button() == LEFT:
            self.insert_vertex(QgsPointXY(e.mapPoint()))

    def keyPressEvent(self, e: QKeyEvent) -> None:
        key = e.key()
        if self.geom is None:
            e.ignore()
            return
        if key in (KEY_DELETE, KEY_BACKSPACE) and self._hover_index is not None:
            self.delete_vertex(self._hover_index)
            e.accept()
        elif key in (KEY_RETURN, KEY_ENTER):
            gj = self.canonical_geojson()
            if gj is not None:
                self.commitRequested.emit(self.feature_id, gj)
            e.accept()
        elif key == KEY_ESCAPE:
            self.cancelRequested.emit(self.feature_id)
            e.accept()
        else:
            e.ignore()

    def refresh(self) -> None:
        """Canvas CRS changed: re-project the working geometry."""
        self._render()

    def replace_canonical(self, canonical_geojson: Optional[dict]) -> None:
        """Re-project the working geometry after the canvas CRS changed."""
        if self.geom is not None and canonical_geojson:
            self.geom = self.bridge.to_canvas_geometry(geojson_to_geometry(canonical_geojson))
            self._render()

    def deactivate(self) -> None:
        if self.feature_id:
            self.cancelRequested.emit(self.feature_id)
        super().deactivate()

    def isEditTool(self) -> bool:  # noqa: N802 (QGIS API)
        return True

    def dispose(self) -> None:
        self.end()
        scene = self.canvas.scene()
        for band in (self._band, self._vertices, self._hover):
            scene.removeItem(band)
