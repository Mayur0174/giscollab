"""Room model (client view of the authoritative room state)."""
from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Dict, List, Optional

from .annotation import AnnotationClass

DEFAULT_SETTINGS: Dict[str, Any] = {
    "layer_mode": "single",
    "permissions": {
        "edit_others": True,
        "delete_others": True,
        "export": True,
        "import_features": False,
        "restore_history": True,
        "manage_classes": False,
    },
    "offline_editing": "create_only",
    "snapping": {"enabled": True, "tolerance_px": 10, "mode": "vertex_and_segment"},
    "cursor_visibility": True,
    "drawing_previews": True,
    "cursor_rate_hz": 15,
    "enforce_boundary": False,
    "boundary": None,
    "raster": None,
    "allow_multipolygon": True,
}


@dataclass
class Room:
    id: str
    room_code: str
    project_name: str
    status: str
    max_participants: int
    project_crs: str
    srid: int
    settings: Dict[str, Any]
    revision: int
    role: str
    participant_id: str
    classes: Dict[str, AnnotationClass] = field(default_factory=dict)
    participants_initial: List[Dict[str, Any]] = field(default_factory=list)
    server_url: str = ""

    @classmethod
    def from_api(cls, d: Dict[str, Any], server_url: str = "") -> "Room":
        settings = dict(DEFAULT_SETTINGS)
        settings.update(d.get("settings") or {})
        room = cls(
            id=d["id"],
            room_code=d["room_code"],
            project_name=d["project_name"],
            status=d["status"],
            max_participants=int(d["max_participants"]),
            project_crs=d["project_crs"],
            srid=int(d["srid"]),
            settings=settings,
            revision=int(d.get("revision", 0)),
            role=d.get("role", "participant"),
            participant_id=d.get("participant_id", ""),
            participants_initial=list(d.get("participants") or []),
            server_url=server_url,
        )
        room.set_classes(d.get("classes") or [])
        return room

    def set_classes(self, classes: List[Dict[str, Any]]) -> None:
        self.classes = {c["id"]: AnnotationClass.from_api(c) for c in classes}

    def apply_public_update(self, d: Dict[str, Any]) -> None:
        if d.get("project_name"):
            self.project_name = d["project_name"]
        if d.get("status"):
            self.status = d["status"]
        if d.get("max_participants"):
            self.max_participants = int(d["max_participants"])
        if isinstance(d.get("settings"), dict):
            merged = dict(DEFAULT_SETTINGS)
            merged.update(d["settings"])
            self.settings = merged

    @property
    def is_host(self) -> bool:
        return self.role == "host"

    def permission(self, name: str) -> bool:
        if self.is_host:
            return True
        return bool((self.settings.get("permissions") or {}).get(name, False))

    def sorted_classes(self) -> List[AnnotationClass]:
        return sorted(self.classes.values(), key=lambda c: (c.sort_order, c.name.lower()))

    def class_name(self, class_id: Optional[str]) -> str:
        c = self.classes.get(class_id or "")
        return c.name if c else "(deleted class)"
