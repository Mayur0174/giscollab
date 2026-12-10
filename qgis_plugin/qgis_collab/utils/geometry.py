"""GeoJSON <-> QgsGeometry conversion and local (pre-flight) validation.

Local validation gives instant feedback; the server repeats every check
authoritatively in PostGIS before committing.
"""
from __future__ import annotations

import json
import math
from typing import Any, Dict, List, Optional, Sequence, Tuple

from qgis.core import QgsGeometry, QgsPointXY, QgsWkbTypes


def _ring(coords: Sequence[Sequence[float]]) -> List[QgsPointXY]:
    return [QgsPointXY(float(c[0]), float(c[1])) for c in coords]


def geojson_to_geometry(geom: Dict[str, Any]) -> QgsGeometry:
    """Convert a GeoJSON Polygon/MultiPolygon dict to a QgsGeometry."""
    if not geom:
        return QgsGeometry()
    gtype = geom.get("type")
    coords = geom.get("coordinates") or []
    if gtype == "Polygon":
        return QgsGeometry.fromPolygonXY([_ring(r) for r in coords])
    if gtype == "MultiPolygon":
        return QgsGeometry.fromMultiPolygonXY([[_ring(r) for r in poly] for poly in coords])
    raise ValueError(f"Unsupported geometry type {gtype!r}")


def _close(ring: List[List[float]]) -> List[List[float]]:
    if ring and ring[0] != ring[-1]:
        ring = ring + [list(ring[0])]
    return ring


def geometry_to_geojson(geom: QgsGeometry) -> Dict[str, Any]:
    """Convert a polygonal QgsGeometry to a GeoJSON dict (full precision)."""
    if geom is None or geom.isEmpty():
        raise ValueError("Empty geometry")
    if QgsWkbTypes.geometryType(geom.wkbType()) != QgsWkbTypes.geometryType(QgsWkbTypes.Polygon):
        raise ValueError("Only polygon geometries are supported")
    if geom.isMultipart():
        polys = geom.asMultiPolygon()
        return {
            "type": "MultiPolygon",
            "coordinates": [[_close([[p.x(), p.y()] for p in ring]) for ring in poly] for poly in polys],
        }
    poly = geom.asPolygon()
    return {"type": "Polygon", "coordinates": [_close([[p.x(), p.y()] for p in ring]) for ring in poly]}


def polygon_from_vertices(vertices: Sequence[Tuple[float, float]]) -> QgsGeometry:
    return QgsGeometry.fromPolygonXY([[QgsPointXY(x, y) for x, y in vertices]])


def dedupe_vertices(vertices: Sequence[Tuple[float, float]], tol: float = 0.0) -> List[Tuple[float, float]]:
    out: List[Tuple[float, float]] = []
    for v in vertices:
        if out and abs(out[-1][0] - v[0]) <= tol and abs(out[-1][1] - v[1]) <= tol:
            continue
        out.append((float(v[0]), float(v[1])))
    if len(out) > 1 and abs(out[0][0] - out[-1][0]) <= tol and abs(out[0][1] - out[-1][1]) <= tol:
        out.pop()
    return out


class LocalIssue:
    def __init__(self, code: str, message: str, location: Optional[Tuple[float, float]] = None):
        self.code = code
        self.message = message
        self.location = location

    def __repr__(self) -> str:  # pragma: no cover
        return f"LocalIssue({self.code!r}, {self.message!r})"


def validate_polygon(geom: QgsGeometry, min_vertices: int = 3, max_vertices: int = 5000) -> List[LocalIssue]:
    """Fast client-side validation mirroring the server rules."""
    issues: List[LocalIssue] = []
    if geom is None or geom.isNull() or geom.isEmpty():
        return [LocalIssue("empty", "The polygon is empty.")]
    if QgsWkbTypes.geometryType(geom.wkbType()) != QgsWkbTypes.geometryType(QgsWkbTypes.Polygon):
        return [LocalIssue("wrong_type", "Only polygons can be annotated.")]
    polys = geom.asMultiPolygon() if geom.isMultipart() else [geom.asPolygon()]
    total = 0
    for poly in polys:
        for ring in poly:
            distinct = len(ring) - 1 if ring and ring[0] == ring[-1] else len(ring)
            total += distinct
            for p in ring:
                if not (math.isfinite(p.x()) and math.isfinite(p.y())):
                    issues.append(LocalIssue("invalid_coordinate", "The polygon has invalid coordinates."))
                    return issues
            if distinct < 3:
                issues.append(LocalIssue("too_few_vertices", "Each ring needs at least 3 distinct vertices."))
    exterior_vertices = len(polys[0][0]) - 1 if polys and polys[0] else 0
    if exterior_vertices < min_vertices:
        issues.append(LocalIssue("too_few_vertices", f"A polygon needs at least {min_vertices} vertices."))
    if total > max_vertices:
        issues.append(LocalIssue("too_many_vertices", f"The polygon exceeds {max_vertices} vertices."))
    if issues:
        return issues
    errors = geom.validateGeometry()
    for err in errors:
        loc = (err.where().x(), err.where().y()) if err.hasWhere() else None
        msg = err.what()
        code = "self_intersection" if "intersect" in msg.lower() else "invalid_ring"
        issues.append(LocalIssue(code, f"Invalid geometry: {msg}", loc))
    if geom.area() <= 0 and not issues:
        issues.append(LocalIssue("zero_area", "The polygon has zero area."))
    return issues


def geometry_json(geom: Dict[str, Any]) -> str:
    return json.dumps(geom, separators=(",", ":"))
