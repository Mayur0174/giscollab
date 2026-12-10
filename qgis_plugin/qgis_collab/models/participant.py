"""Participant presence model."""
from __future__ import annotations

import time
from dataclasses import dataclass, field
from typing import Any, Dict, Optional, Tuple


@dataclass
class Participant:
    id: str
    display_name: str
    color: str = "#1f77b4"
    role: str = "participant"
    activity: str = "Idle"
    class_id: Optional[str] = None
    cursor: Optional[Tuple[float, float]] = None
    cursor_time: float = field(default_factory=time.monotonic)
    connected: bool = True

    @classmethod
    def from_presence(cls, d: Dict[str, Any]) -> "Participant":
        cur = d.get("cursor")
        return cls(
            id=d.get("participant_id") or d.get("id"),
            display_name=d.get("display_name", "?"),
            color=d.get("color") or "#1f77b4",
            role=d.get("role", "participant"),
            activity=d.get("activity") or "Idle",
            class_id=d.get("class_id"),
            cursor=(float(cur[0]), float(cur[1])) if cur else None,
        )

    def update(self, d: Dict[str, Any]) -> None:
        for key in ("display_name", "color", "role", "activity"):
            if d.get(key):
                setattr(self, key, d[key])
        if "class_id" in d:
            self.class_id = d.get("class_id")
