"""Server-authoritative, time-limited, renewable feature editing leases."""
from __future__ import annotations

import logging
import uuid
from datetime import timedelta
from typing import Any, Dict, List, Tuple

from sqlalchemy import delete, select, text
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.errors import AppError, forbidden, gone, not_found
from app.config import get_settings
from app.models.base import utcnow
from app.models.tables import Feature, FeatureLock, Room
from app.security.auth import SessionContext
from app.security.keys import hash_token, new_token, tokens_equal
from app.services.geometry import room_settings

log = logging.getLogger("collab.locks")


async def _feature_for_session(db: AsyncSession, ctx: SessionContext, feature_id: uuid.UUID) -> Feature:
    feature = (await db.execute(select(Feature).where(Feature.id == feature_id))).scalar_one_or_none()
    if feature is None or feature.room_id != ctx.room_id:
        # Do not reveal features of other rooms.
        raise not_found("Annotation not found.", "feature_not_found")
    if feature.deleted_at is not None:
        raise gone("feature_deleted", "This annotation has been deleted.", feature_id=str(feature.id))
    return feature


async def _holder_name(db: AsyncSession, participant_id: uuid.UUID) -> str:
    return (
        await db.execute(text("SELECT display_name FROM participants WHERE id = :id"), {"id": participant_id})
    ).scalar() or "Another participant"


def _lock_out(lock: FeatureLock, name: str, token: str = None) -> Dict[str, Any]:
    return {
        "feature_id": str(lock.feature_id),
        "lock_token": token,
        "owner_participant_id": str(lock.owner_participant_id),
        "owner_display_name": name,
        "acquired_at": lock.acquired_at.isoformat(),
        "expires_at": lock.expires_at.isoformat(),
    }


async def acquire_lock(db: AsyncSession, ctx: SessionContext, feature_id: uuid.UUID) -> Dict[str, Any]:
    s = get_settings()
    feature = await _feature_for_session(db, ctx, feature_id)
    room = (await db.execute(select(Room).where(Room.id == ctx.room_id))).scalar_one()
    if not ctx.is_host and feature.created_by != ctx.participant_id:
        if not room_settings(room).permissions.edit_others:
            raise forbidden(
                "The host does not allow participants to edit annotations created by others.",
                "permission_denied",
            )
    now = utcnow()
    await db.execute(delete(FeatureLock).where(FeatureLock.feature_id == feature.id, FeatureLock.expires_at <= now))
    token = new_token()
    expires = now + timedelta(seconds=s.lock_ttl_seconds)
    stmt = (
        pg_insert(FeatureLock)
        .values(
            id=uuid.uuid4(),
            feature_id=feature.id,
            room_id=ctx.room_id,
            owner_session_id=ctx.session_id,
            owner_participant_id=ctx.participant_id,
            lock_token_hash=hash_token(token),
            acquired_at=now,
            expires_at=expires,
        )
        .on_conflict_do_nothing(index_elements=["feature_id"])
        .returning(FeatureLock.id)
    )
    inserted = (await db.execute(stmt)).scalar()
    lock = (
        await db.execute(select(FeatureLock).where(FeatureLock.feature_id == feature.id).with_for_update())
    ).scalar_one()
    if inserted is None:
        if lock.owner_session_id != ctx.session_id:
            name = await _holder_name(db, lock.owner_participant_id)
            details = {"owner_participant_id": str(lock.owner_participant_id), "owner_display_name": name,
                       "expires_at": lock.expires_at.isoformat()}
            await db.rollback()
            raise AppError(423, "feature_locked", f"{name} is currently editing this annotation.", details)
        # Re-acquire by the same session: rotate the token, extend the lease.
        lock.lock_token_hash = hash_token(token)
        lock.expires_at = expires
    await db.commit()
    from app.websocket.hub import hub

    hub.lock_acquired(ctx.room_id, feature.id, ctx.session_id, ctx.participant_id, lock.expires_at)
    log.debug("lock acquired feature=%s", feature.id)
    return _lock_out(lock, ctx.display_name, token) | {"feature_version": feature.version}


async def renew_lock(db: AsyncSession, ctx: SessionContext, feature_id: uuid.UUID, token: str) -> Dict[str, Any]:
    s = get_settings()
    await _feature_for_session(db, ctx, feature_id)
    lock = (
        await db.execute(select(FeatureLock).where(FeatureLock.feature_id == feature_id).with_for_update())
    ).scalar_one_or_none()
    now = utcnow()
    if (
        lock is None
        or lock.expires_at <= now
        or lock.owner_session_id != ctx.session_id
        or not tokens_equal(token, lock.lock_token_hash)
    ):
        await db.rollback()
        raise gone("lock_expired", "Your editing lock is no longer valid. Re-open the feature for editing.")
    hard_limit = lock.acquired_at + timedelta(seconds=s.lock_max_renewals_seconds)
    new_exp = min(now + timedelta(seconds=s.lock_ttl_seconds), hard_limit)
    if new_exp <= now:
        await db.delete(lock)
        await db.commit()
        raise gone("lock_expired", "The maximum editing time for this lock was reached.")
    lock.expires_at = new_exp
    await db.commit()
    from app.websocket.hub import hub

    hub.lock_acquired(ctx.room_id, feature_id, ctx.session_id, ctx.participant_id, new_exp, announce=False)
    return _lock_out(lock, ctx.display_name)


async def release_lock(db: AsyncSession, ctx: SessionContext, feature_id: uuid.UUID, token: str) -> None:
    feature = (await db.execute(select(Feature).where(Feature.id == feature_id))).scalar_one_or_none()
    if feature is None or feature.room_id != ctx.room_id:
        raise not_found("Annotation not found.", "feature_not_found")
    lock = (
        await db.execute(select(FeatureLock).where(FeatureLock.feature_id == feature_id).with_for_update())
    ).scalar_one_or_none()
    if lock is None:
        await db.rollback()
        return  # already released / expired: idempotent
    if lock.owner_session_id != ctx.session_id or not tokens_equal(token, lock.lock_token_hash):
        await db.rollback()
        raise forbidden("You do not hold the lock for this annotation.", "not_lock_owner")
    await db.delete(lock)
    await db.commit()
    from app.websocket.hub import hub

    hub.lock_released(ctx.room_id, feature_id, ctx.participant_id, reason="released")


async def list_locks(db: AsyncSession, room_id: uuid.UUID) -> List[Dict[str, Any]]:
    now = utcnow()
    rows = (
        await db.execute(
            text(
                "SELECT l.feature_id, l.owner_participant_id, p.display_name, l.acquired_at, l.expires_at "
                "FROM feature_locks l JOIN participants p ON p.id = l.owner_participant_id "
                "WHERE l.room_id = :rid AND l.expires_at > :now"
            ),
            {"rid": room_id, "now": now},
        )
    ).all()
    return [
        {
            "feature_id": str(r[0]),
            "owner_participant_id": str(r[1]),
            "owner_display_name": r[2],
            "acquired_at": r[3].isoformat(),
            "expires_at": r[4].isoformat(),
        }
        for r in rows
    ]


async def expire_locks(db: AsyncSession) -> List[Tuple[uuid.UUID, uuid.UUID, uuid.UUID]]:
    """Delete expired locks; returns (room_id, feature_id, participant_id)."""
    rows = (
        await db.execute(
            delete(FeatureLock)
            .where(FeatureLock.expires_at <= utcnow())
            .returning(FeatureLock.room_id, FeatureLock.feature_id, FeatureLock.owner_participant_id)
        )
    ).all()
    await db.commit()
    return [(r[0], r[1], r[2]) for r in rows]
