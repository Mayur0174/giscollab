"""Rendering of temporary geometry: teammates' live drawings and edit
previews, plus validation-error highlighting.

Previews use ``QgsRubberBand`` canvas items only: they are never written to
any layer, never persisted and never exported.
"""
from __future__ import annotations

from typing import Callable, Dict, List, Optional, Tuple

from qgis.core import QgsCoordinateReferenceSystem, QgsGeometry, QgsPointXY
from qgis.gui import QgsMapCanvas, QgsRubberBand, QgsVertexMarker
from qgis.PyQt.QtCore import QObject, Qt, QTimer
from qgis.PyQt.QtGui import QColor

from ..utils.compat import LINE_GEOMETRY, POINT_GEOMETRY, POLYGON_GEOMETRY, qt_enum
from ..utils.geometry import geojson_to_geometry

DASH = qt_enum(Qt, "PenStyle.DashLine", "DashLine")
DOT = qt_enum(Qt, "PenStyle.DotLine", "DotLine")
SOLID = qt_enum(Qt, "PenStyle.SolidLine", "SolidLine")


def _band(canvas: QgsMapCanvas, gtype, color: QColor, width: float, style, fill_alpha: int = 0) -> QgsRubberBand:
    band = QgsRubberBand(canvas, gtype)
    stroke = QColor(color)
    stroke.setAlpha(230)
    band.setStrokeColor(stroke)
    fill = QColor(color)
    fill.setAlpha(fill_alpha)
    band.setFillColor(fill)
    band.setWidth(int(width))
    band.setLineStyle(style)
    return band


class _DrawingPreview:
    def __init__(self, canvas: QgsMapCanvas, color: QColor) -> None:
        self.vertices: List[Tuple[float, float]] = []
        self.cursor: Optional[Tuple[float, float]] = None
        self.class_id: Optional[str] = None
        self.participant_id = ""
        self.fill = _band(canvas, POLYGON_GEOMETRY, color, 1, DASH, fill_alpha=45)
        self.line = _band(canvas, LINE_GEOMETRY, color, 2, DASH)
        self.rubber = _band(canvas, LINE_GEOMETRY, color, 1, DOT)
        self.points = _band(canvas, POINT_GEOMETRY, color, 2, SOLID)
        self.points.setIcon(QgsRubberBand.ICON_CIRCLE)
        self.points.setIconSize(7)
        self._types = [(self.fill, POLYGON_GEOMETRY), (self.line, LINE_GEOMETRY),
                       (self.rubber, LINE_GEOMETRY), (self.points, POINT_GEOMETRY)]

    def bands(self) -> List[QgsRubberBand]:
        return [b for b, _t in self._types]

    def render(self, crs: QgsCoordinateReferenceSystem) -> None:
        pts = [QgsPointXY(x, y) for x, y in self.vertices]
        for b, t in self._types:
            b.reset(t)
        if not pts:
            return
        if len(pts) >= 2:
            self.line.setToGeometry(QgsGeometry.fromPolylineXY(pts), crs)
        ring = list(pts)
        if self.cursor is not None:
            cur = QgsPointXY(*self.cursor)
            self.rubber.setToGeometry(QgsGeometry.fromPolylineXY([pts[-1], cur] + ([pts[0]] if len(pts) >= 2 else [])), crs)
            ring.append(cur)
        if len(ring) >= 3:
            self.fill.setToGeometry(QgsGeometry.fromPolygonXY([ring]), crs)
        self.points.setToGeometry(QgsGeometry.fromMultiPointXY(pts), crs)

    def remove(self, canvas: QgsMapCanvas) -> None:
        for b in self.bands():
            canvas.scene().removeItem(b)


class RemotePreviewManager(QObject):
    """Shows teammates' in-progress drawings and live edit previews."""

    def __init__(self, canvas: QgsMapCanvas, crs: QgsCoordinateReferenceSystem,
                 color_for: Callable[[str], str], parent: Optional[QObject] = None) -> None:
        super().__init__(parent)
        self.canvas = canvas
        self.crs = crs
        self.color_for = color_for
        self.visible = True
        self.drawings: Dict[str, _DrawingPreview] = {}
        self.edits: Dict[str, Tuple[str, QgsRubberBand]] = {}

    def set_visible(self, visible: bool) -> None:
        self.visible = visible
        for d in self.drawings.values():
            for b in d.bands():
                b.setVisible(visible)
        for _pid, band in self.edits.values():
            band.setVisible(visible)

    # ------------------------------------------------------------- drawings
    def _get(self, did: str, pid: str) -> _DrawingPreview:
        d = self.drawings.get(did)
        if d is None:
            d = _DrawingPreview(self.canvas, QColor(self.color_for(pid)))
            for b in d.bands():
                b.setVisible(self.visible)
            d.participant_id = pid
            self.drawings[did] = d
        return d

    def handle(self, mtype: str, data: Dict) -> None:
        did = data.get("drawing_id")
        pid = data.get("participant_id", "")
        if not did:
            return
        if mtype in ("drawing.started", "drawing.state"):
            d = self._get(did, pid)
            d.vertices = [(float(v[0]), float(v[1])) for v in data.get("vertices") or []]
            d.class_id = data.get("class_id")
            cur = data.get("cursor")
            d.cursor = (float(cur[0]), float(cur[1])) if cur else None
            d.render(self.crs)
        elif mtype == "drawing.vertex_added":
            d = self._get(did, pid)
            idx = int(data.get("index", len(d.vertices)))
            d.vertices = d.vertices[:idx]
            d.vertices.append((float(data["x"]), float(data["y"])))
            d.render(self.crs)
        elif mtype == "drawing.vertex_removed":
            d = self.drawings.get(did)
            if d is not None:
                d.vertices = d.vertices[: int(data.get("vertex_count", max(0, len(d.vertices) - 1)))]
                d.render(self.crs)
        elif mtype == "drawing.cursor_moved":
            d = self._get(did, pid)
            d.cursor = (float(data["x"]), float(data["y"]))
            d.render(self.crs)
        elif mtype in ("drawing.completed", "drawing.cancelled", "drawing.expired"):
            self.remove_drawing(did)

    def remove_drawing(self, did: str) -> None:
        d = self.drawings.pop(did, None)
        if d is not None:
            d.remove(self.canvas)

    def remove_participant(self, pid: str) -> None:
        for did in [k for k, d in self.drawings.items() if d.participant_id == pid]:
            self.remove_drawing(did)

    def drawing_vertices(self, did: str) -> List[Tuple[float, float]]:
        d = self.drawings.get(did)
        return list(d.vertices) if d else []

    # --------------------------------------------------------- edit previews
    def edit_preview(self, feature_id: str, pid: str, geometry: Optional[Dict]) -> None:
        existing = self.edits.pop(feature_id, None)
        if existing is not None:
            self.canvas.scene().removeItem(existing[1])
        if geometry is None:
            return
        band = _band(self.canvas, POLYGON_GEOMETRY, QColor(self.color_for(pid)), 2, DASH, fill_alpha=60)
        band.setToGeometry(geojson_to_geometry(geometry), self.crs)
        band.setVisible(self.visible)
        self.edits[feature_id] = (pid, band)

    def refresh(self) -> None:
        for d in self.drawings.values():
            d.render(self.crs)

    def clear(self) -> None:
        for did in list(self.drawings):
            self.remove_drawing(did)
        for fid in list(self.edits):
            self.edit_preview(fid, "", None)


class ValidationHighlighter(QObject):
    """Highlights problematic geometry and the exact error location."""

    def __init__(self, canvas: QgsMapCanvas, parent: Optional[QObject] = None) -> None:
        super().__init__(parent)
        self.canvas = canvas
        self.band = _band(canvas, POLYGON_GEOMETRY, QColor(220, 0, 0), 3, SOLID, fill_alpha=50)
        self.marker: Optional[QgsVertexMarker] = None
        self._timer = QTimer(self)
        self._timer.setSingleShot(True)
        self._timer.timeout.connect(self.clear)

    def show(self, geom: Optional[QgsGeometry], crs: QgsCoordinateReferenceSystem,
             location: Optional[Tuple[float, float]] = None, location_crs: Optional[QgsCoordinateReferenceSystem] = None,
             seconds: int = 12) -> None:
        self.clear()
        if geom is not None and not geom.isEmpty():
            self.band.setToGeometry(geom, crs)
        if location is not None:
            from qgis.core import QgsCoordinateTransform, QgsProject

            pt = QgsPointXY(location[0], location[1])
            src = location_crs or crs
            if src != self.canvas.mapSettings().destinationCrs():
                try:
                    pt = QgsCoordinateTransform(src, self.canvas.mapSettings().destinationCrs(),
                                                QgsProject.instance().transformContext()).transform(pt)
                except Exception:
                    pass
            self.marker = QgsVertexMarker(self.canvas)
            self.marker.setCenter(pt)
            self.marker.setColor(QColor(220, 0, 0))
            self.marker.setIconType(QgsVertexMarker.ICON_X)
            self.marker.setIconSize(18)
            self.marker.setPenWidth(3)
        self._timer.start(seconds * 1000)

    def clear(self) -> None:
        self.band.reset(POLYGON_GEOMETRY)
        if self.marker is not None:
            self.canvas.scene().removeItem(self.marker)
            self.marker = None

    def dispose(self) -> None:
        self.clear()
        self.canvas.scene().removeItem(self.band)
