"""Helpers converting database rows into API payloads."""
from __future__ import annotations

import json
import uuid
from datetime import timedelta
from typing import Any, Dict, List, Optional, Sequence

from sqlalchemy import and_, or_, select, text
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.base import utcnow
from app.models.tables import AnnotationClass, Participant, Room, Session
from app.services.geometry import room_settings

ACTIVE_GRACE_SECONDS = 120

FEATURE_SELECT = """
    SELECT f.id, f.class_id, ST_AsGeoJSON(f.geom, 15, 0) AS geometry, f.attributes, f.version,
           f.created_by, pc.display_name AS created_by_name,
           f.updated_by, pu.display_name AS updated_by_name,
           f.created_at, f.updated_at, f.deleted_at, f.last_revision
    FROM features f
    LEFT JOIN participants pc ON pc.id = f.created_by
    LEFT JOIN participants pu ON pu.id = f.updated_by
"""


def feature_row_to_dict(row: Any) -> Dict[str, Any]:
    m = row._mapping if hasattr(row, "_mapping") else row
    return {
        "id": str(m["id"]),
        "class_id": str(m["class_id"]),
        "geometry": json.loads(m["geometry"]) if m["geometry"] else None,
        "attributes": m["attributes"] or {},
        "version": m["version"],
        "created_by": str(m["created_by"]) if m["created_by"] else None,
        "created_by_name": m["created_by_name"],
        "updated_by": str(m["updated_by"]) if m["updated_by"] else None,
        "updated_by_name": m["updated_by_name"],
        "created_at": m["created_at"].isoformat(),
        "updated_at": m["updated_at"].isoformat(),
        "deleted_at": m["deleted_at"].isoformat() if m["deleted_at"] else None,
        "revision": m["last_revision"],
    }


async def load_feature(db: AsyncSession, feature_id: uuid.UUID) -> Optional[Dict[str, Any]]:
    row = (await db.execute(text(FEATURE_SELECT + " WHERE f.id = :id"), {"id": feature_id})).first()
    return feature_row_to_dict(row) if row else None


def class_to_dict(c: AnnotationClass) -> Dict[str, Any]:
    return {
        "id": str(c.id),
        "name": c.name,
        "color": c.color,
        "fill_opacity": c.fill_opacity,
        "outline_color": c.outline_color,
        "geometry_type": c.geometry_type,
        "validation_rules": c.validation_rules or {},
        "sort_order": c.sort_order,
        "created_at": c.created_at.isoformat(),
        "updated_at": c.updated_at.isoformat(),
    }


def participant_to_dict(p: Participant) -> Dict[str, Any]:
    return {
        "id": str(p.id),
        "display_name": p.display_name,
        "role": p.role,
        "color": p.color,
        "joined_at": p.joined_at.isoformat(),
        "last_seen_at": p.last_seen_at.isoformat(),
        "connection_status": p.connection_status,
    }


async def list_classes(db: AsyncSession, room_id: uuid.UUID) -> List[AnnotationClass]:
    return list(
        (
            await db.execute(
                select(AnnotationClass)
                .where(AnnotationClass.room_id == room_id, AnnotationClass.deleted_at.is_(None))
                .order_by(AnnotationClass.sort_order, AnnotationClass.name)
            )
        ).scalars()
    )


def _active_participant_clause(now):
    grace = now - timedelta(seconds=ACTIVE_GRACE_SECONDS)
    return and_(
        Participant.connection_status != "removed",
        or_(
            Participant.connection_status == "online",
            and_(
                Participant.last_seen_at >= grace,
                select(Session.id)
                .where(
                    Session.participant_id == Participant.id,
                    Session.revoked_at.is_(None),
                    Session.expires_at > now,
                )
                .exists(),
            ),
        ),
    )


async def active_participants(db: AsyncSession, room_id: uuid.UUID) -> List[Participant]:
    now = utcnow()
    return list(
        (
            await db.execute(
                select(Participant)
                .where(Participant.room_id == room_id, _active_participant_clause(now))
                .order_by(Participant.joined_at)
            )
        ).scalars()
    )


def room_settings_dict(room: Room) -> Dict[str, Any]:
    return room_settings(room).model_dump(mode="json")


async def room_detail(db: AsyncSession, room: Room, role: str, participant_id: uuid.UUID) -> Dict[str, Any]:
    classes = await list_classes(db, room.id)
    participants = await active_participants(db, room.id)
    return {
        "id": str(room.id),
        "room_code": room.room_code,
        "project_name": room.project_name,
        "status": room.status,
        "max_participants": room.max_participants,
        "project_crs": room.project_crs,
        "srid": room.srid,
        "settings": room_settings_dict(room),
        "revision": room.last_sequence,
        "created_at": room.created_at.isoformat(),
        "updated_at": room.updated_at.isoformat(),
        "classes": [class_to_dict(c) for c in classes],
        "participants": [participant_to_dict(p) for p in participants],
        "role": role,
        "participant_id": str(participant_id),
    }


def room_public_settings(room: Room) -> Dict[str, Any]:
    return {
        "project_name": room.project_name,
        "status": room.status,
        "max_participants": room.max_participants,
        "settings": room_settings_dict(room),
    }


def ids(values: Sequence[Any]) -> List[str]:
    return [str(v) for v in values]
