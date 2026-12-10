"""Versioned WebSocket protocol: client message schemas.

Envelope (client -> server)::

    {"v": 1, "type": "drawing.vertex_added", "id": "<uuid>", "data": {...}}

Envelope (server -> client)::

    {"v": 1, "type": "...", "id": "<uuid>", "room": "58321", "seq": 42 | null,
     "ts": "<server ISO time>", "sender": "<participant uuid>" | null, "data": {...}}

``seq`` is set only for committed, persisted events and is gap-free per
room.  Ephemeral events (cursors, live drawing, edit previews, presence)
have ``seq = null``.  Client timestamps are never trusted; the server stamps
``ts`` itself.
"""
from __future__ import annotations

import math
from typing import Any, Dict, List, Optional, Type
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field, field_validator

from app.schemas.common import GeoJSONGeometry

PROTOCOL_VERSION = 1
MAX_DRAWING_VERTICES = 5000


def _finite(v: float) -> float:
    if isinstance(v, bool) or not isinstance(v, (int, float)) or not math.isfinite(v) or abs(v) > 1e10:
        raise ValueError("coordinate must be a finite number")
    return float(v)


class _Msg(BaseModel):
    model_config = ConfigDict(extra="ignore")


class Point(_Msg):
    x: float
    y: float

    @field_validator("x", "y")
    @classmethod
    def _fx(cls, v: float) -> float:
        return _finite(v)


class AuthMsg(_Msg):
    token: str = Field(min_length=10, max_length=200)
    last_revision: Optional[int] = Field(default=None, ge=0)
    client: Optional[str] = Field(default=None, max_length=80)


class EmptyMsg(_Msg):
    pass


class CursorMoved(Point):
    pass


class DrawingStarted(_Msg):
    drawing_id: UUID
    class_id: Optional[UUID] = None
    vertices: List[List[float]] = Field(default_factory=list, max_length=MAX_DRAWING_VERTICES)

    @field_validator("vertices")
    @classmethod
    def _v(cls, v: List[List[float]]) -> List[List[float]]:
        return [[_finite(p[0]), _finite(p[1])] for p in v if isinstance(p, list) and len(p) >= 2]


class DrawingReset(DrawingStarted):
    pass


class VertexAdded(Point):
    drawing_id: UUID
    index: int = Field(ge=0, le=MAX_DRAWING_VERTICES)


class VertexRemoved(_Msg):
    drawing_id: UUID
    index: int = Field(ge=0, le=MAX_DRAWING_VERTICES)


class DrawingCursor(Point):
    drawing_id: UUID


class DrawingCompleted(_Msg):
    drawing_id: UUID
    feature_id: Optional[UUID] = None


class DrawingCancelled(_Msg):
    drawing_id: UUID
    reason: Optional[str] = Field(default=None, max_length=80)


class EditPreview(_Msg):
    feature_id: UUID
    geometry: GeoJSONGeometry


class EditPreviewCleared(_Msg):
    feature_id: UUID


class PresenceUpdate(_Msg):
    activity: str = Field(default="Idle", max_length=80)
    class_id: Optional[UUID] = None


class SyncRequest(_Msg):
    after: int = Field(ge=0)


CLIENT_MESSAGES: Dict[str, Type[_Msg]] = {
    "ping": EmptyMsg,
    "cursor.moved": CursorMoved,
    "cursor.hidden": EmptyMsg,
    "drawing.started": DrawingStarted,
    "drawing.reset": DrawingReset,
    "drawing.vertex_added": VertexAdded,
    "drawing.vertex_removed": VertexRemoved,
    "drawing.cursor_moved": DrawingCursor,
    "drawing.completed": DrawingCompleted,
    "drawing.cancelled": DrawingCancelled,
    "feature.edit_preview": EditPreview,
    "feature.edit_preview_cleared": EditPreviewCleared,
    "presence.update": PresenceUpdate,
    "sync.request": SyncRequest,
}


def parse_client_message(raw: Dict[str, Any]):
    """Validate a decoded client envelope.  Returns (type, id, model)."""
    if not isinstance(raw, dict):
        raise ValueError("message must be a JSON object")
    if raw.get("v") != PROTOCOL_VERSION:
        raise ValueError(f"unsupported protocol version {raw.get('v')!r}; expected {PROTOCOL_VERSION}")
    mtype = raw.get("type")
    if mtype not in CLIENT_MESSAGES:
        raise ValueError(f"unknown message type {mtype!r}")
    mid = raw.get("id")
    if mid is not None and (not isinstance(mid, str) or len(mid) > 64):
        raise ValueError("invalid message id")
    data = raw.get("data") or {}
    if not isinstance(data, dict):
        raise ValueError("data must be an object")
    return mtype, mid, CLIENT_MESSAGES[mtype].model_validate(data)
