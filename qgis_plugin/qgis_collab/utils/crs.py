"""Coordinate reference system helpers.

The room's *canonical CRS* is the authority for every coordinate sent to
or received from the server.  Each user may display the map in a different
CRS; all conversions go through :class:`CrsBridge`.
"""
from __future__ import annotations

from typing import Optional, Tuple

from qgis.core import (
    QgsCoordinateReferenceSystem,
    QgsCoordinateTransform,
    QgsCsException,
    QgsGeometry,
    QgsPointXY,
    QgsProject,
    QgsRectangle,
)


def crs_from_authid(authid: str) -> QgsCoordinateReferenceSystem:
    crs = QgsCoordinateReferenceSystem(authid)
    if not crs.isValid():
        raise ValueError(f"Unknown CRS: {authid}")
    return crs


def epsg_code(crs: QgsCoordinateReferenceSystem) -> Optional[int]:
    authid = crs.authid() or ""
    if authid.upper().startswith("EPSG:"):
        try:
            return int(authid.split(":")[1])
        except ValueError:
            return None
    return None


class CrsBridge:
    """Transforms between the canonical (room) CRS and the canvas CRS."""

    def __init__(self, canonical: QgsCoordinateReferenceSystem, project: Optional[QgsProject] = None) -> None:
        self.canonical = canonical
        self.project = project or QgsProject.instance()
        self._canvas_crs: Optional[QgsCoordinateReferenceSystem] = None
        self._to_canonical: Optional[QgsCoordinateTransform] = None
        self._to_canvas: Optional[QgsCoordinateTransform] = None

    def set_canvas_crs(self, crs: QgsCoordinateReferenceSystem) -> None:
        self._canvas_crs = crs
        ctx = self.project.transformContext()
        self._to_canonical = QgsCoordinateTransform(crs, self.canonical, ctx)
        self._to_canvas = QgsCoordinateTransform(self.canonical, crs, ctx)

    @property
    def canvas_crs(self) -> QgsCoordinateReferenceSystem:
        return self._canvas_crs or self.canonical

    def is_identity(self) -> bool:
        return self._canvas_crs is None or self._canvas_crs == self.canonical

    def to_canonical_point(self, pt: QgsPointXY) -> QgsPointXY:
        if self.is_identity():
            return QgsPointXY(pt)
        return self._to_canonical.transform(pt)

    def to_canvas_point(self, pt: QgsPointXY) -> QgsPointXY:
        if self.is_identity():
            return QgsPointXY(pt)
        return self._to_canvas.transform(pt)

    def to_canonical_geometry(self, geom: QgsGeometry) -> QgsGeometry:
        g = QgsGeometry(geom)
        if not self.is_identity():
            g.transform(self._to_canonical)
        return g

    def to_canvas_geometry(self, geom: QgsGeometry) -> QgsGeometry:
        g = QgsGeometry(geom)
        if not self.is_identity():
            g.transform(self._to_canvas)
        return g

    def to_canonical_rect(self, rect: QgsRectangle) -> QgsRectangle:
        if self.is_identity():
            return QgsRectangle(rect)
        return self._to_canonical.transformBoundingBox(rect)

    def safe_to_canonical_point(self, pt: QgsPointXY) -> Optional[QgsPointXY]:
        try:
            return self.to_canonical_point(pt)
        except QgsCsException:
            return None

    def safe_to_canvas_point(self, pt: QgsPointXY) -> Optional[QgsPointXY]:
        try:
            return self.to_canvas_point(pt)
        except QgsCsException:
            return None


def describe_crs(crs: QgsCoordinateReferenceSystem) -> str:
    return f"{crs.authid()} – {crs.description()}" if crs.isValid() else "Invalid CRS"


def transform_extent(extent: QgsRectangle, src: QgsCoordinateReferenceSystem,
                     dst: QgsCoordinateReferenceSystem) -> Tuple[bool, QgsRectangle]:
    if src == dst:
        return True, QgsRectangle(extent)
    try:
        t = QgsCoordinateTransform(src, dst, QgsProject.instance().transformContext())
        return True, t.transformBoundingBox(extent)
    except QgsCsException:
        return False, QgsRectangle()
