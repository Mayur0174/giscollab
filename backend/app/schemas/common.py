"""Shared schema building blocks."""
from __future__ import annotations

import math
import re
from typing import Any, Dict, List, Literal, Optional
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

HEX_COLOR = re.compile(r"^#(?:[0-9a-fA-F]{6}|[0-9a-fA-F]{8})$")
CRS_PATTERN = re.compile(r"^EPSG:[0-9]{1,6}$")


class StrictModel(BaseModel):
    model_config = ConfigDict(extra="forbid")


def validate_display_name(v: str) -> str:
    v = " ".join((v or "").split())
    if not (1 <= len(v) <= 60):
        raise ValueError("Display name must be 1-60 characters")
    if any(ord(c) < 32 for c in v):
        raise ValueError("Display name contains control characters")
    return v


def validate_project_name(v: str) -> str:
    v = " ".join((v or "").split())
    if not (1 <= len(v) <= 120):
        raise ValueError("Project name must be 1-120 characters")
    if any(ord(c) < 32 for c in v):
        raise ValueError("Project name contains control characters")
    return v


def validate_crs(v: str) -> str:
    v = (v or "").strip().upper()
    if not CRS_PATTERN.match(v):
        raise ValueError("CRS must be an EPSG code such as 'EPSG:32643'")
    return v


class GeoJSONGeometry(BaseModel):
    """A Polygon or MultiPolygon GeoJSON geometry with structural checks.

    Structural validation happens here; topological validation (self
    intersections, ring validity, overlaps) is done in PostGIS.
    """

    model_config = ConfigDict(extra="ignore")

    type: Literal["Polygon", "MultiPolygon"]
    coordinates: List[Any]

    @model_validator(mode="after")
    def _check(self) -> "GeoJSONGeometry":
        polys = [self.coordinates] if self.type == "Polygon" else self.coordinates
        if not isinstance(polys, list) or not polys:
            raise ValueError("Geometry has no polygons")
        total = 0
        for poly in polys:
            if not isinstance(poly, list) or not poly:
                raise ValueError("Polygon has no rings")
            for ring in poly:
                if not isinstance(ring, list) or len(ring) < 4:
                    raise ValueError("Each polygon ring needs at least 4 positions (3 distinct vertices, closed)")
                for pos in ring:
                    if not isinstance(pos, (list, tuple)) or len(pos) < 2:
                        raise ValueError("Invalid coordinate position")
                    for c in pos[:2]:
                        if isinstance(c, bool) or not isinstance(c, (int, float)) or not math.isfinite(c):
                            raise ValueError("Coordinates must be finite numbers")
                        if abs(c) > 1e10:
                            raise ValueError("Coordinate value out of range")
                if list(ring[0][:2]) != list(ring[-1][:2]):
                    raise ValueError("Polygon rings must be closed (first position equals last)")
                total += len(ring)
        if total > 200000:
            raise ValueError("Geometry has too many vertices")
        return self

    def to_geojson(self) -> Dict[str, Any]:
        # Drop Z/M values: annotations are 2D.
        def strip(c):
            if c and isinstance(c[0], (int, float)):
                return [float(c[0]), float(c[1])]
            return [strip(x) for x in c]

        return {"type": self.type, "coordinates": strip(self.coordinates)}


class ValidationRules(StrictModel):
    allow_self_overlap: bool = True
    no_overlap_with: List[UUID] = Field(default_factory=list)
    min_area: float = Field(default=0.0, ge=0)
    min_vertices: int = Field(default=3, ge=3, le=1000)
    max_vertices: int = Field(default=5000, ge=3, le=20000)
    overlap_tolerance: float = Field(default=0.0, ge=0)

    @model_validator(mode="after")
    def _check(self) -> "ValidationRules":
        if self.max_vertices < self.min_vertices:
            raise ValueError("max_vertices must be >= min_vertices")
        return self


class Permissions(StrictModel):
    edit_others: bool = True
    delete_others: bool = True
    export: bool = True
    import_features: bool = False
    restore_history: bool = True
    manage_classes: bool = False


class SnappingSettings(StrictModel):
    enabled: bool = True
    tolerance_px: int = Field(default=10, ge=1, le=100)
    mode: Literal["vertex", "segment", "vertex_and_segment"] = "vertex_and_segment"


class RasterMetadata(StrictModel):
    name: str = Field(default="", max_length=200)
    crs: str
    extent: List[float] = Field(min_length=4, max_length=4)
    width: int = Field(gt=0)
    height: int = Field(gt=0)
    pixel_size_x: float = Field(gt=0)
    pixel_size_y: float = Field(gt=0)
    band_count: int = Field(default=1, ge=1, le=1000)
    fingerprint: Optional[str] = Field(default=None, max_length=128)

    @field_validator("crs")
    @classmethod
    def _crs(cls, v: str) -> str:
        v = v.strip()
        if not v or len(v) > 64:
            raise ValueError("Invalid raster CRS")
        return v

    @field_validator("extent")
    @classmethod
    def _extent(cls, v: List[float]) -> List[float]:
        if any(not math.isfinite(x) for x in v) or v[0] >= v[2] or v[1] >= v[3]:
            raise ValueError("Extent must be [xmin, ymin, xmax, ymax] with xmin<xmax and ymin<ymax")
        return v


class RoomSettings(StrictModel):
    layer_mode: Literal["single", "per_class"] = "single"
    permissions: Permissions = Field(default_factory=Permissions)
    offline_editing: Literal["create_only", "disabled"] = "create_only"
    snapping: SnappingSettings = Field(default_factory=SnappingSettings)
    cursor_visibility: bool = True
    drawing_previews: bool = True
    cursor_rate_hz: int = Field(default=15, ge=1, le=30)
    enforce_boundary: bool = False
    boundary: Optional[GeoJSONGeometry] = None
    raster: Optional[RasterMetadata] = None
    allow_multipolygon: bool = True


class RoomSettingsPatch(StrictModel):
    layer_mode: Optional[Literal["single", "per_class"]] = None
    permissions: Optional[Permissions] = None
    offline_editing: Optional[Literal["create_only", "disabled"]] = None
    snapping: Optional[SnappingSettings] = None
    cursor_visibility: Optional[bool] = None
    drawing_previews: Optional[bool] = None
    cursor_rate_hz: Optional[int] = Field(default=None, ge=1, le=30)
    enforce_boundary: Optional[bool] = None
    boundary: Optional[GeoJSONGeometry] = None
    clear_boundary: bool = False
    allow_multipolygon: Optional[bool] = None
