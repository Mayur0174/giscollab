"""Annotation history and event log queries."""
from __future__ import annotations

import json
import uuid
from typing import Any, Dict, List, Optional

from sqlalchemy import func, select, text
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.errors import gone
from app.models.tables import Room, RoomEvent
from app.security.auth import SessionContext


async def list_history(
    db: AsyncSession,
    ctx: SessionContext,
    feature_id: Optional[uuid.UUID],
    participant_id: Optional[uuid.UUID],
    class_id: Optional[uuid.UUID],
    operation_type: Optional[str],
    before: Optional[int],
    limit: int,
) -> Dict[str, Any]:
    where = ["h.room_id = :rid"]
    params: Dict[str, Any] = {"rid": ctx.room_id, "limit": limit + 1}
    if feature_id:
        where.append("h.feature_id = :fid")
        params["fid"] = feature_id
    if participant_id:
        where.append("h.participant_id = :pid")
        params["pid"] = participant_id
    if class_id:
        where.append("(h.new_class_id = :cid OR h.previous_class_id = :cid)")
        params["cid"] = class_id
    if operation_type:
        where.append("h.operation_type = :op")
        params["op"] = operation_type
    if before:
        where.append("h.id < :before")
        params["before"] = before
    sql = f"""
        SELECT h.id, h.feature_id, h.operation_id, h.operation_type,
               ST_AsGeoJSON(h.previous_geometry, 15, 0) AS pg, ST_AsGeoJSON(h.new_geometry, 15, 0) AS ng,
               h.previous_attributes, h.new_attributes, h.previous_class_id, h.new_class_id,
               h.participant_id, p.display_name, h.created_at, h.revision, h.feature_version
        FROM annotation_history h
        LEFT JOIN participants p ON p.id = h.participant_id
        WHERE {' AND '.join(where)}
        ORDER BY h.id DESC
        LIMIT :limit
    """
    rows = (await db.execute(text(sql), params)).all()
    entries: List[Dict[str, Any]] = []
    for r in rows[:limit]:
        entries.append(
            {
                "id": r[0],
                "feature_id": str(r[1]),
                "operation_id": str(r[2]),
                "operation_type": r[3],
                "previous_geometry": json.loads(r[4]) if r[4] else None,
                "new_geometry": json.loads(r[5]) if r[5] else None,
                "previous_attributes": r[6],
                "new_attributes": r[7],
                "previous_class_id": str(r[8]) if r[8] else None,
                "new_class_id": str(r[9]) if r[9] else None,
                "participant_id": str(r[10]) if r[10] else None,
                "participant_name": r[11],
                "created_at": r[12].isoformat(),
                "revision": r[13],
                "feature_version": r[14],
            }
        )
    next_before = entries[-1]["id"] if len(rows) > limit else None
    return {"entries": entries, "next_before": next_before}


async def events_after(db: AsyncSession, room_id: uuid.UUID, after: int, limit: int) -> Dict[str, Any]:
    room = (await db.execute(select(Room).where(Room.id == room_id))).scalar_one()
    if after >= room.last_sequence:
        return {"events": [], "revision": room.last_sequence}
    min_seq = (
        await db.execute(select(func.min(RoomEvent.sequence_number)).where(RoomEvent.room_id == room_id))
    ).scalar()
    if min_seq is None or min_seq > after + 1:
        raise gone(
            "snapshot_required",
            "Missed events are no longer available; a full resynchronisation is required.",
            revision=room.last_sequence,
        )
    rows = (
        await db.execute(
            select(RoomEvent.payload)
            .where(RoomEvent.room_id == room_id, RoomEvent.sequence_number > after)
            .order_by(RoomEvent.sequence_number)
            .limit(limit)
        )
    ).scalars().all()
    return {"events": list(rows), "revision": room.last_sequence}


async def events_range(db: AsyncSession, room_id: uuid.UUID, after: int, upto: int) -> List[Dict[str, Any]]:
    rows = (
        await db.execute(
            select(RoomEvent.payload)
            .where(
                RoomEvent.room_id == room_id,
                RoomEvent.sequence_number > after,
                RoomEvent.sequence_number <= upto,
            )
            .order_by(RoomEvent.sequence_number)
        )
    ).scalars().all()
    return list(rows)


async def min_retained_seq(db: AsyncSession, room_id: uuid.UUID) -> Optional[int]:
    return (
        await db.execute(select(func.min(RoomEvent.sequence_number)).where(RoomEvent.room_id == room_id))
    ).scalar()
