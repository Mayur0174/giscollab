"""Session authentication for REST and WebSocket requests."""
from __future__ import annotations

import uuid
from dataclasses import dataclass
from datetime import timedelta
from typing import Optional

from fastapi import Depends, Request
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.errors import AppError, forbidden, unauthorized
from app.database.session import get_db
from app.models.base import utcnow
from app.models.tables import Participant, Room, Session
from app.security.keys import hash_token


@dataclass
class SessionContext:
    session_id: uuid.UUID
    participant_id: uuid.UUID
    room_id: uuid.UUID
    room_code: str
    role: str
    display_name: str
    color: str
    room_status: str

    @property
    def is_host(self) -> bool:
        return self.role == "host"


def bearer_token(request: Request) -> Optional[str]:
    header = request.headers.get("authorization", "")
    if header.lower().startswith("bearer "):
        token = header[7:].strip()
        return token or None
    return None


async def resolve_session(db: AsyncSession, token: str, touch: bool = True) -> SessionContext:
    """Validate a raw session token and return its context, or raise."""
    if not token or len(token) > 200:
        raise unauthorized()
    row = (
        await db.execute(
            select(Session, Participant, Room)
            .join(Participant, Participant.id == Session.participant_id)
            .join(Room, Room.id == Session.room_id)
            .where(Session.token_hash == hash_token(token))
        )
    ).first()
    if row is None:
        raise unauthorized("Session not recognised. Please join the room again.", "invalid_session")
    sess, participant, room = row
    now = utcnow()
    if sess.revoked_at is not None:
        raise unauthorized("This session has been revoked. Please join the room again.", "session_revoked")
    if sess.expires_at <= now:
        raise unauthorized("Your session has expired. Please join the room again.", "session_expired")
    if participant.connection_status == "removed":
        raise unauthorized("You were removed from this room by the host.", "participant_removed")
    if room.status in ("closed", "archived"):
        raise AppError(410, "room_closed", "This room has been closed by the host.")
    if touch and (sess.last_used_at is None or now - sess.last_used_at > timedelta(seconds=60)):
        sess.last_used_at = now
        await db.commit()
    return SessionContext(
        session_id=sess.id,
        participant_id=participant.id,
        room_id=room.id,
        room_code=room.room_code,
        role=participant.role,
        display_name=participant.display_name,
        color=participant.color,
        room_status=room.status,
    )


async def current_session(request: Request, db: AsyncSession = Depends(get_db)) -> SessionContext:
    token = bearer_token(request)
    if token is None:
        raise unauthorized()
    return await resolve_session(db, token)


async def room_session(
    room_code: str, ctx: SessionContext = Depends(current_session)
) -> SessionContext:
    """Session that must belong to the room named in the path."""
    if ctx.room_code != room_code:
        raise forbidden("Your session does not grant access to this room.", "wrong_room")
    return ctx


async def host_session(ctx: SessionContext = Depends(room_session)) -> SessionContext:
    if not ctx.is_host:
        raise forbidden("Only the room host can perform this action.", "host_required")
    return ctx
