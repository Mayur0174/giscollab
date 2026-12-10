"""Server-authoritative room event sequencing.

Every committed change (feature create/update/delete, class and room
changes) is appended to ``room_events`` with a per-room, gap-free sequence
number allocated from ``rooms.last_sequence`` while the room row is locked
(``SELECT ... FOR UPDATE``).  The row lock serialises all writes in a room,
so sequence order equals commit order.  Events are published to live
WebSocket clients only *after* the transaction commits.
"""
from __future__ import annotations

import uuid
from typing import Any, Dict, List, Optional, Tuple

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.errors import AppError, not_found
from app.config import PROTOCOL_VERSION
from app.models.base import utcnow
from app.models.tables import Room, RoomEvent

PENDING_KEY = "collab_pending_events"


def make_envelope(
    event_type: str,
    room_code: str,
    data: Dict[str, Any],
    seq: Optional[int] = None,
    sender: Optional[uuid.UUID] = None,
) -> Dict[str, Any]:
    return {
        "v": PROTOCOL_VERSION,
        "type": event_type,
        "id": str(uuid.uuid4()),
        "room": room_code,
        "seq": seq,
        "ts": utcnow().isoformat(),
        "sender": str(sender) if sender else None,
        "data": data,
    }


async def lock_room(db: AsyncSession, room_id: uuid.UUID) -> Room:
    room = (
        await db.execute(select(Room).where(Room.id == room_id).with_for_update())
    ).scalar_one_or_none()
    if room is None:
        raise not_found("Room not found.", "room_not_found")
    if room.status in ("closed", "archived"):
        raise AppError(410, "room_closed", "This room has been closed by the host.")
    return room


async def append_event(
    db: AsyncSession,
    room: Room,
    event_type: str,
    data: Dict[str, Any],
    sender: Optional[uuid.UUID] = None,
) -> Dict[str, Any]:
    """Allocate the next sequence number and persist the event.

    ``room`` must have been loaded with :func:`lock_room` in the current
    transaction.
    """
    room.last_sequence = int(room.last_sequence) + 1
    seq = room.last_sequence
    envelope = make_envelope(event_type, room.room_code, data, seq=seq, sender=sender)
    db.add(
        RoomEvent(
            room_id=room.id,
            sequence_number=seq,
            event_type=event_type,
            payload=envelope,
            created_at=utcnow(),
        )
    )
    pending: List[Tuple[uuid.UUID, Dict[str, Any]]] = db.info.setdefault(PENDING_KEY, [])
    pending.append((room.id, envelope))
    return envelope


def queue_ephemeral(db: AsyncSession, room_id: uuid.UUID, envelope: Dict[str, Any]) -> None:
    """Queue an unsequenced broadcast to be sent after commit."""
    pending = db.info.setdefault(PENDING_KEY, [])
    pending.append((room_id, envelope))


async def commit_and_publish(db: AsyncSession) -> None:
    await db.commit()
    pending = db.info.pop(PENDING_KEY, [])
    if not pending:
        return
    from app.websocket.hub import hub

    for room_id, envelope in pending:
        if envelope.get("seq") is not None:
            hub.publish_committed(room_id, envelope)
        else:
            hub.broadcast(room_id, envelope)


async def rollback(db: AsyncSession) -> None:
    db.info.pop(PENDING_KEY, None)
    await db.rollback()
