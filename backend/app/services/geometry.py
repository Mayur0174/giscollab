"""Geometry validation performed authoritatively in PostGIS."""
from __future__ import annotations

import json
import uuid
from dataclasses import dataclass, field
from typing import Any, Dict, List, Optional

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.errors import unprocessable
from app.config import get_settings
from app.models.tables import AnnotationClass, Room
from app.schemas.common import RoomSettings, ValidationRules

_GEOGRAPHIC_CACHE: Dict[int, bool] = {}


@dataclass
class GeometryIssue:
    code: str
    message: str
    location: Optional[List[float]] = None
    feature_id: Optional[str] = None

    def to_dict(self) -> Dict[str, Any]:
        d: Dict[str, Any] = {"code": self.code, "message": self.message}
        if self.location is not None:
            d["location"] = self.location
        if self.feature_id is not None:
            d["feature_id"] = self.feature_id
        return d


@dataclass
class ValidatedGeometry:
    geojson: str  # normalised GeoJSON (project CRS)
    area: float
    npoints: int
    issues: List[GeometryIssue] = field(default_factory=list)

    @property
    def ok(self) -> bool:
        return not self.issues


async def srid_exists(db: AsyncSession, srid: int) -> bool:
    row = (await db.execute(text("SELECT 1 FROM spatial_ref_sys WHERE srid = :s"), {"s": srid})).first()
    return row is not None


async def is_geographic(db: AsyncSession, srid: int) -> bool:
    if srid in _GEOGRAPHIC_CACHE:
        return _GEOGRAPHIC_CACHE[srid]
    row = (
        await db.execute(text("SELECT proj4text, srtext FROM spatial_ref_sys WHERE srid = :s"), {"s": srid})
    ).first()
    geo = False
    if row is not None:
        proj4, srtext = row
        geo = "+proj=longlat" in (proj4 or "") or (srtext or "").upper().startswith("GEOGCS")
    _GEOGRAPHIC_CACHE[srid] = geo
    return geo


def room_settings(room: Room) -> RoomSettings:
    try:
        return RoomSettings.model_validate(room.project_settings or {})
    except Exception:  # corrupted settings should never block work
        return RoomSettings()


def class_rules(klass: AnnotationClass) -> ValidationRules:
    try:
        return ValidationRules.model_validate(klass.validation_rules or {})
    except Exception:
        return ValidationRules()


_VALIDATE_SQL = text(
    """
    WITH src AS (
        SELECT ST_SetSRID(ST_Force2D(ST_GeomFromGeoJSON(:gj)), :srid) AS g0
    ), norm AS (
        SELECT ST_RemoveRepeatedPoints(g0) AS g FROM src
    )
    SELECT
        ST_IsEmpty(g)                                   AS empty,
        GeometryType(g)                                 AS gtype,
        ST_IsValid(g)                                   AS valid,
        ST_IsValidReason(g)                             AS reason,
        ST_AsGeoJSON((ST_IsValidDetail(g)).location, 15, 0)    AS loc,
        ST_NPoints(g)                                   AS npoints,
        CASE WHEN :geographic
             THEN ST_Area(ST_Transform(g, 4326)::geography)
             ELSE ST_Area(g) END                        AS area,
        ST_XMin(g) AS xmin, ST_YMin(g) AS ymin, ST_XMax(g) AS xmax, ST_YMax(g) AS ymax,
        ST_AsGeoJSON(g, 15, 0)                             AS normalized
    FROM norm
    """
)

_BOUNDARY_SQL = text(
    """
    SELECT ST_CoveredBy(
        ST_SetSRID(ST_GeomFromGeoJSON(:gj), :srid),
        ST_SetSRID(ST_GeomFromGeoJSON(:boundary), :srid)
    )
    """
)

_ENVELOPE_SQL = text(
    """
    SELECT ST_CoveredBy(
        ST_SetSRID(ST_GeomFromGeoJSON(:gj), :srid),
        ST_MakeEnvelope(:xmin, :ymin, :xmax, :ymax, :srid)
    )
    """
)

_OVERLAP_SQL = text(
    """
    WITH g AS (SELECT ST_SetSRID(ST_GeomFromGeoJSON(:gj), :srid) AS g)
    SELECT f.id::text, c.name, ST_Area(ST_Intersection(f.geom, g.g)) AS overlap
    FROM features f
    JOIN annotation_classes c ON c.id = f.class_id
    CROSS JOIN g
    WHERE f.room_id = :room_id
      AND f.deleted_at IS NULL
      AND f.class_id = ANY(:class_ids)
      AND (CAST(:exclude AS uuid) IS NULL OR f.id <> CAST(:exclude AS uuid))
      AND f.geom && g.g
      AND ST_Relate(f.geom, g.g, '2********')
    LIMIT 20
    """
)


async def validate_geometry(
    db: AsyncSession,
    room: Room,
    klass: AnnotationClass,
    geometry: Dict[str, Any],
    exclude_feature_id: Optional[uuid.UUID] = None,
    check_overlaps: bool = True,
    srid: Optional[int] = None,
) -> ValidatedGeometry:
    """Validate ``geometry`` (GeoJSON, in ``srid`` or the room CRS)."""
    settings = room_settings(room)
    rules = class_rules(klass)
    srid = srid or room.srid
    geographic = await is_geographic(db, srid)
    issues: List[GeometryIssue] = []

    if geometry.get("type") == "MultiPolygon" and not settings.allow_multipolygon:
        issues.append(GeometryIssue("multipolygon_not_allowed", "Multi-part polygons are not allowed in this project."))

    gj = json.dumps(geometry)
    try:
        async with db.begin_nested():
            row = (await db.execute(_VALIDATE_SQL, {"gj": gj, "srid": srid, "geographic": geographic})).mappings().one()
    except Exception as exc:  # malformed input rejected by PostGIS
        raise unprocessable(
            "invalid_geometry",
            "The geometry could not be parsed.",
            issues=[GeometryIssue("unparseable", f"PostGIS rejected the geometry: {type(exc).__name__}").to_dict()],
        )

    if row["empty"]:
        issues.append(GeometryIssue("empty", "The geometry is empty."))
    if row["gtype"] not in ("POLYGON", "MULTIPOLYGON"):
        issues.append(GeometryIssue("wrong_type", f"Expected a polygon, got {row['gtype']}."))
    if not row["valid"]:
        loc = None
        if row["loc"]:
            try:
                loc = json.loads(row["loc"])["coordinates"][:2]
            except Exception:
                loc = None
        reason = row["reason"] or "invalid geometry"
        code = "self_intersection" if "intersection" in reason.lower() else "invalid_ring"
        if "too few points" in reason.lower():
            code = "too_few_vertices"
        issues.append(GeometryIssue(code, f"Invalid geometry: {reason}", loc))

    # vertex counts exclude the closing vertex of each ring (approximation)
    distinct_vertices = int(row["npoints"] or 0)
    max_v = min(rules.max_vertices, get_settings().max_feature_vertices)
    if distinct_vertices < rules.min_vertices + 1:
        issues.append(
            GeometryIssue(
                "too_few_vertices",
                f"A polygon needs at least {rules.min_vertices} distinct vertices.",
            )
        )
    if distinct_vertices > max_v + 1:
        issues.append(GeometryIssue("too_many_vertices", f"The polygon exceeds {max_v} vertices."))

    if geographic and row["xmin"] is not None:
        if row["xmin"] < -180 or row["xmax"] > 180 or row["ymin"] < -90 or row["ymax"] > 90:
            issues.append(
                GeometryIssue(
                    "coordinates_out_of_range",
                    "Coordinates fall outside longitude/latitude bounds; check the layer CRS.",
                )
            )

    area = float(row["area"] or 0.0)
    if rules.min_area and area < rules.min_area:
        issues.append(
            GeometryIssue("area_too_small", f"Area {area:.3f} is below the class minimum of {rules.min_area}.")
        )

    normalized = row["normalized"]
    if issues:
        return ValidatedGeometry(normalized or gj, area, distinct_vertices, issues)

    # Project boundary restriction
    if settings.enforce_boundary and srid == room.srid:
        covered = None
        if settings.boundary is not None:
            covered = (
                await db.execute(
                    _BOUNDARY_SQL,
                    {"gj": normalized, "srid": srid, "boundary": json.dumps(settings.boundary.to_geojson())},
                )
            ).scalar()
        elif settings.raster is not None and settings.raster.crs.upper() == room.project_crs.upper():
            xmin, ymin, xmax, ymax = settings.raster.extent
            covered = (
                await db.execute(
                    _ENVELOPE_SQL,
                    {"gj": normalized, "srid": srid, "xmin": xmin, "ymin": ymin, "xmax": xmax, "ymax": ymax},
                )
            ).scalar()
        if covered is False:
            issues.append(GeometryIssue("outside_boundary", "The polygon extends outside the project boundary."))

    # Overlap rules
    if check_overlaps and srid == room.srid:
        forbidden_classes = list(rules.no_overlap_with)
        if not rules.allow_self_overlap:
            forbidden_classes.append(klass.id)
        if forbidden_classes:
            rows = (
                await db.execute(
                    _OVERLAP_SQL,
                    {
                        "gj": normalized,
                        "srid": srid,
                        "room_id": room.id,
                        "class_ids": forbidden_classes,
                        "exclude": str(exclude_feature_id) if exclude_feature_id else None,
                    },
                )
            ).all()
            for fid, cname, overlap in rows:
                if overlap is not None and overlap <= rules.overlap_tolerance:
                    continue
                issues.append(
                    GeometryIssue(
                        "overlap_not_allowed",
                        f"Overlaps an existing '{cname}' annotation, which this class does not allow.",
                        feature_id=fid,
                    )
                )

    return ValidatedGeometry(normalized, area, distinct_vertices, issues)


def raise_if_invalid(result: ValidatedGeometry) -> None:
    if result.issues:
        first = result.issues[0]
        raise unprocessable(
            "invalid_geometry",
            first.message,
            issues=[i.to_dict() for i in result.issues],
        )
