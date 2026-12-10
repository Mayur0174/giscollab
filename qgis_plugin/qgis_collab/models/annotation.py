"""Client-side annotation models (mirrors of authoritative server data)."""
from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Dict, Optional


@dataclass
class AnnotationClass:
    id: str
    name: str
    color: str = "#e31a1c"
    fill_opacity: float = 0.35
    outline_color: str = "#e31a1c"
    geometry_type: str = "Polygon"
    validation_rules: Dict[str, Any] = field(default_factory=dict)
    sort_order: int = 0

    @classmethod
    def from_api(cls, d: Dict[str, Any]) -> "AnnotationClass":
        return cls(
            id=d["id"],
            name=d["name"],
            color=d.get("color") or "#e31a1c",
            fill_opacity=float(d.get("fill_opacity", 0.35)),
            outline_color=d.get("outline_color") or d.get("color") or "#e31a1c",
            geometry_type=d.get("geometry_type", "Polygon"),
            validation_rules=d.get("validation_rules") or {},
            sort_order=int(d.get("sort_order", 0)),
        )

    @property
    def min_vertices(self) -> int:
        return int(self.validation_rules.get("min_vertices", 3))

    @property
    def max_vertices(self) -> int:
        return int(self.validation_rules.get("max_vertices", 5000))


@dataclass
class Annotation:
    id: str
    class_id: str
    geometry: Dict[str, Any]
    attributes: Dict[str, Any]
    version: int
    created_by: Optional[str] = None
    created_by_name: Optional[str] = None
    updated_by: Optional[str] = None
    updated_by_name: Optional[str] = None
    created_at: str = ""
    updated_at: str = ""
    deleted_at: Optional[str] = None
    revision: int = 0

    @classmethod
    def from_api(cls, d: Dict[str, Any]) -> "Annotation":
        return cls(
            id=d["id"],
            class_id=d["class_id"],
            geometry=d.get("geometry") or {},
            attributes=d.get("attributes") or {},
            version=int(d.get("version", 1)),
            created_by=d.get("created_by"),
            created_by_name=d.get("created_by_name"),
            updated_by=d.get("updated_by"),
            updated_by_name=d.get("updated_by_name"),
            created_at=d.get("created_at") or "",
            updated_at=d.get("updated_at") or "",
            deleted_at=d.get("deleted_at"),
            revision=int(d.get("revision") or 0),
        )

    def state(self) -> Dict[str, Any]:
        """Snapshot of the editable state (used by undo/redo)."""
        return {"geometry": self.geometry, "class_id": self.class_id, "attributes": dict(self.attributes)}
