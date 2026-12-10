"""Room lifecycle: creation, lookup, join, leave and host operations."""
from __future__ import annotations

import asyncio
import logging
import secrets
import uuid
from datetime import timedelta
from typing import Any, Dict, Optional, Tuple

from sqlalchemy import func, select, text, update
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.errors import AppError, bad_request, conflict, forbidden, not_found, too_many
from app.config import get_settings
from app.models.base import utcnow
from app.models.tables import (
    AnnotationClass,
    FeatureLock,
    HostTransfer,
    Participant,
    Room,
    Session,
)
from app.schemas.api import ClassCreate, KeyRotate, RoomCreate, RoomJoin, RoomUpdate
from app.schemas.common import RasterMetadata, RoomSettings
from app.security import ratelimit
from app.security.auth import SessionContext
from app.security.keys import client_fingerprint, hash_room_key, hash_token, new_token, tokens_equal, verify_room_key
from app.services import events as ev
from app.services.geometry import room_settings, srid_exists
from app.services.serializers import (
    active_participants,
    class_to_dict,
    participant_to_dict,
    room_detail,
    room_public_settings,
)

log = logging.getLogger("collab.rooms")

PARTICIPANT_COLORS = [
    "#e6194b", "#3cb44b", "#4363d8", "#f58231", "#911eb4",
    "#42d4f4", "#f032e6", "#9a6324", "#469990", "#800000",
    "#808000", "#000075",
]


class RoomIdExhausted(Exception):
    pass


def _outline_for(color: str) -> str:
    return color[:7]


async def _allocate_room(db: AsyncSession, values: Dict[str, Any]) -> uuid.UUID:
    """Insert a room with a fresh, unique 5-digit code (race-safe)."""
    for _ in range(25):
        code = f"{secrets.randbelow(100000):05d}"
        stmt = (
            pg_insert(Room)
            .values(room_code=code, **values)
            .on_conflict_do_nothing(index_elements=["room_code"])
            .returning(Room.id)
        )
        room_id = (await db.execute(stmt)).scalar()
        if room_id is not None:
            return room_id
    # Dense ID space: pick uniformly from the remaining free codes.
    while True:
        code = (
            await db.execute(
                text(
                    "SELECT lpad(n::text, 5, '0') FROM generate_series(0, 99999) AS n "
                    "WHERE NOT EXISTS (SELECT 1 FROM rooms r WHERE r.room_code = lpad(n::text, 5, '0')) "
                    "ORDER BY random() LIMIT 1"
                )
            )
        ).scalar()
        if code is None:
            raise RoomIdExhausted()
        stmt = (
            pg_insert(Room)
            .values(room_code=code, **values)
            .on_conflict_do_nothing(index_elements=["room_code"])
            .returning(Room.id)
        )
        room_id = (await db.execute(stmt)).scalar()
        if room_id is not None:
            return room_id


async def _new_session(db: AsyncSession, room: Room, participant: Participant) -> Tuple[Session, str]:
    s = get_settings()
    token = new_token()
    now = utcnow()
    sess = Session(
        id=uuid.uuid4(),
        room_id=room.id,
        participant_id=participant.id,
        token_hash=hash_token(token),
        created_at=now,
        expires_at=now + timedelta(seconds=s.session_ttl_seconds),
        last_used_at=now,
    )
    db.add(sess)
    participant.session_id = sess.id
    return sess, token


def _session_out(sess: Session, token: str) -> Dict[str, Any]:
    return {
        "token": token,
        "expires_at": sess.expires_at.isoformat(),
        "participant_id": str(sess.participant_id),
        "session_id": str(sess.id),
    }


async def _pick_color(db: AsyncSession, room_id: uuid.UUID, exclude: Optional[uuid.UUID] = None) -> str:
    used = {p.color for p in await active_participants(db, room_id) if p.id != exclude}
    for c in PARTICIPANT_COLORS:
        if c not in used:
            return c
    return PARTICIPANT_COLORS[secrets.randbelow(len(PARTICIPANT_COLORS))]


def _make_class(room_id: uuid.UUID, body: ClassCreate, order: int) -> AnnotationClass:
    now = utcnow()
    return AnnotationClass(
        id=uuid.uuid4(),
        room_id=room_id,
        name=body.name,
        color=body.color,
        fill_opacity=body.fill_opacity,
        outline_color=body.outline_color or _outline_for(body.color),
        geometry_type=body.geometry_type,
        validation_rules=body.validation_rules.model_dump(mode="json"),
        sort_order=body.sort_order or order,
        created_at=now,
        updated_at=now,
    )


# --------------------------------------------------------------------- create
async def create_room(db: AsyncSession, body: RoomCreate, client_ip: str) -> Dict[str, Any]:
    s = get_settings()
    wait = ratelimit.limiter.hit("create", client_ip, s.rate_create_per_minute)
    if wait:
        raise too_many("Too many rooms created from this address. Please wait.", int(wait))
    if body.max_participants > s.max_participants_limit:
        raise bad_request(
            "max_participants_too_high",
            f"This server allows at most {s.max_participants_limit} participants per room.",
            limit=s.max_participants_limit,
        )
    srid = int(body.project_crs.split(":")[1])
    if not await srid_exists(db, srid):
        raise bad_request("unknown_crs", f"The CRS {body.project_crs} is not known to the server.")

    settings = body.settings or RoomSettings()
    key_hash = await asyncio.to_thread(hash_room_key, body.secret_key)
    host_token = new_token()
    now = utcnow()
    try:
        room_id = await _allocate_room(
            db,
            {
                "id": uuid.uuid4(),
                "project_name": body.project_name,
                "secret_key_hash": key_hash,
                "host_token_hash": hash_token(host_token),
                "key_version": 1,
                "created_at": now,
                "updated_at": now,
                "status": "open",
                "max_participants": body.max_participants,
                "project_crs": body.project_crs,
                "srid": srid,
                "project_settings": settings.model_dump(mode="json"),
                "last_sequence": 0,
            },
        )
    except RoomIdExhausted:
        await db.rollback()
        raise AppError(
            503,
            "room_ids_exhausted",
            "All 100,000 room IDs are in use. Ask the administrator to archive or purge old rooms.",
        )
    room = (await db.execute(select(Room).where(Room.id == room_id))).scalar_one()

    seen = set()
    for i, c in enumerate(body.classes):
        if c.name.lower() in seen:
            raise bad_request("duplicate_class", f"Duplicate class name '{c.name}'.")
        seen.add(c.name.lower())
        db.add(_make_class(room.id, c, i))

    participant = Participant(
        id=uuid.uuid4(),
        room_id=room.id,
        display_name=body.display_name,
        client_id=body.client_id,
        role="host",
        color=PARTICIPANT_COLORS[0],
        joined_at=now,
        last_seen_at=now,
        connection_status="offline",
    )
    db.add(participant)
    await db.flush()
    sess, token = await _new_session(db, room, participant)
    await db.flush()
    detail = await room_detail(db, room, "host", participant.id)
    await db.commit()
    log.info("room created code=%s participants_max=%s", room.room_code, room.max_participants)
    return {"room": detail, "session": _session_out(sess, token), "host_token": host_token}


# --------------------------------------------------------------------- lookup
def _availability(room: Room, active: int) -> Tuple[bool, str]:
    if room.status in ("closed", "archived"):
        return False, "closed"
    if room.status == "locked":
        return False, "locked"
    if active >= room.max_participants:
        return False, "full"
    return True, "open"


async def lookup_room(db: AsyncSession, code: str, client_ip: str) -> Dict[str, Any]:
    s = get_settings()
    wait = ratelimit.limiter.hit("lookup", client_ip, s.rate_lookup_per_minute)
    if wait:
        raise too_many("Too many room lookups. Please wait a moment.", int(wait))
    ipkey = client_fingerprint(client_ip)
    remaining = await ratelimit.failure_lockout(db, "ip", ipkey)
    if remaining:
        raise too_many(
            "Too many failed attempts from this network. Try again later.", remaining, "too_many_attempts"
        )
    room = (await db.execute(select(Room).where(Room.room_code == code))).scalar_one_or_none()
    if room is None:
        await ratelimit.record_failure(db, "ip", ipkey)
        await db.commit()
        raise not_found("No room exists with that Room ID.", "room_not_found")
    active = len(await active_participants(db, room.id))
    joinable, availability = _availability(room, active)
    return {
        "room_code": room.room_code,
        "project_name": room.project_name,
        "status": room.status,
        "joinable": joinable,
        "participant_count": active,
        "max_participants": room.max_participants,
        "availability": availability,
    }


# ----------------------------------------------------------------------- join
async def join_room(db: AsyncSession, body: RoomJoin, client_ip: str) -> Dict[str, Any]:
    s = get_settings()
    wait = ratelimit.limiter.hit("join", client_ip, s.rate_join_per_minute)
    if wait:
        raise too_many("Too many join attempts. Please wait a moment.", int(wait))
    ipkey = client_fingerprint(client_ip)
    remaining = await ratelimit.failure_lockout(db, "ip", ipkey)
    if remaining:
        raise too_many(
            "Too many failed attempts from this network. Try again later.", remaining, "too_many_attempts"
        )

    room = (await db.execute(select(Room).where(Room.room_code == body.room_code))).scalar_one_or_none()
    if room is None:
        await ratelimit.record_failure(db, "ip", ipkey)
        await db.commit()
        raise not_found("No room exists with that Room ID.", "room_not_found")
    roomkey = str(room.id)

    host_ok = bool(body.host_token) and tokens_equal(body.host_token or "", room.host_token_hash)
    if not host_ok:
        remaining = await ratelimit.failure_lockout(db, "room", roomkey)
        if remaining:
            raise too_many(
                "This room is temporarily protected after repeated failed attempts. Try again later.",
                remaining,
                "room_temporarily_locked",
            )

    key_ok = await asyncio.to_thread(verify_room_key, body.secret_key, room.secret_key_hash)
    if not key_ok:
        await ratelimit.record_failure(db, "ip", ipkey)
        await ratelimit.record_failure(db, "room", roomkey)
        await db.commit()
        log.warning("failed room key attempt room=%s", room.room_code)
        raise forbidden("The room key is incorrect.", "invalid_key")
    if body.host_token and not host_ok:
        await ratelimit.record_failure(db, "ip", ipkey)

    if room.status in ("closed", "archived"):
        raise AppError(410, "room_closed", "This room has been closed by the host.")
    # Serialise joins per room to enforce capacity without races.
    room = (await db.execute(select(Room).where(Room.id == room.id).with_for_update())).scalar_one()

    participant: Optional[Participant] = None
    if body.client_id:
        participant = (
            await db.execute(
                select(Participant).where(Participant.room_id == room.id, Participant.client_id == body.client_id)
            )
        ).scalar_one_or_none()
        if participant is not None and participant.connection_status == "removed":
            raise forbidden("The host removed you from this room.", "participant_removed")

    if room.status == "locked" and not host_ok and participant is None:
        raise forbidden("The host has locked this room; new participants cannot join.", "room_locked")

    active = [p for p in await active_participants(db, room.id) if participant is None or p.id != participant.id]
    if len(active) >= room.max_participants and not host_ok:
        raise forbidden(
            f"The room is full ({room.max_participants} participants).",
            "room_full",
            max_participants=room.max_participants,
        )

    now = utcnow()
    if participant is None:
        participant = Participant(
            id=uuid.uuid4(),
            room_id=room.id,
            display_name=body.display_name,
            client_id=body.client_id,
            role="participant",
            color=await _pick_color(db, room.id),
            joined_at=now,
            last_seen_at=now,
            connection_status="offline",
        )
        db.add(participant)
        await db.flush()
    else:
        participant.display_name = body.display_name
        participant.last_seen_at = now
        if participant.color in {p.color for p in active}:
            participant.color = await _pick_color(db, room.id, exclude=participant.id)
        # One live session per participant: revoke older sessions.
        old = list(
            (
                await db.execute(
                    select(Session.id).where(Session.participant_id == participant.id, Session.revoked_at.is_(None))
                )
            ).scalars()
        )
        if old:
            await db.execute(update(Session).where(Session.id.in_(old)).values(revoked_at=now))
            from app.websocket.hub import hub

            for sid in old:
                hub.kick_session(sid, 4409, "Session replaced by a newer login.")

    if host_ok:
        await db.execute(
            update(Participant)
            .where(Participant.room_id == room.id, Participant.id != participant.id, Participant.role == "host")
            .values(role="participant")
        )
        participant.role = "host"
    elif participant.role == "host":
        # Host privileges require the host capability, not just the room key.
        participant.role = "participant"

    sess, token = await _new_session(db, room, participant)
    await ratelimit.clear_failures(db, "ip", ipkey)
    await db.flush()
    detail = await room_detail(db, room, participant.role, participant.id)
    await db.commit()
    log.info("participant joined room=%s role=%s", room.room_code, participant.role)
    return {"room": detail, "session": _session_out(sess, token), "role": participant.role}


# ---------------------------------------------------------------------- leave
async def leave_room(db: AsyncSession, ctx: SessionContext) -> None:
    now = utcnow()
    await db.execute(update(Session).where(Session.id == ctx.session_id).values(revoked_at=now))
    await db.execute(
        update(Participant)
        .where(Participant.id == ctx.participant_id)
        .values(connection_status="offline", last_seen_at=now - timedelta(hours=1), session_id=None)
    )
    released = await _release_session_locks(db, ctx.session_id)
    await db.commit()
    from app.websocket.hub import hub

    for fid in released:
        hub.lock_released(ctx.room_id, fid, ctx.participant_id, reason="left")
    hub.kick_session(ctx.session_id, 4000, "Left the room.")


async def _release_session_locks(db: AsyncSession, session_id: uuid.UUID) -> list:
    rows = (
        await db.execute(
            select(FeatureLock.feature_id).where(FeatureLock.owner_session_id == session_id)
        )
    ).scalars().all()
    if rows:
        await db.execute(FeatureLock.__table__.delete().where(FeatureLock.owner_session_id == session_id))
    return list(rows)


async def refresh_session(db: AsyncSession, ctx: SessionContext) -> Dict[str, Any]:
    s = get_settings()
    sess = (await db.execute(select(Session).where(Session.id == ctx.session_id))).scalar_one()
    now = utcnow()
    hard_limit = sess.created_at + timedelta(seconds=s.session_max_lifetime_seconds)
    new_exp = min(now + timedelta(seconds=s.session_ttl_seconds), hard_limit)
    if new_exp <= now:
        raise AppError(401, "session_expired", "Your session reached its maximum lifetime. Please join again.")
    sess.expires_at = new_exp
    await db.commit()
    return {"expires_at": new_exp.isoformat(), "session_id": str(sess.id)}


# ---------------------------------------------------------------- room detail
async def get_room(db: AsyncSession, ctx: SessionContext) -> Dict[str, Any]:
    room = (await db.execute(select(Room).where(Room.id == ctx.room_id))).scalar_one()
    return await room_detail(db, room, ctx.role, ctx.participant_id)


# ------------------------------------------------------------- host: update
async def update_room(db: AsyncSession, ctx: SessionContext, body: RoomUpdate) -> Dict[str, Any]:
    s = get_settings()
    room = await ev.lock_room(db, ctx.room_id)
    changed = False
    if body.project_name is not None and body.project_name != room.project_name:
        room.project_name = body.project_name
        changed = True
    if body.max_participants is not None:
        if body.max_participants > s.max_participants_limit:
            raise bad_request(
                "max_participants_too_high",
                f"This server allows at most {s.max_participants_limit} participants per room.",
                limit=s.max_participants_limit,
            )
        room.max_participants = body.max_participants
        changed = True
    if body.status is not None and body.status != room.status:
        room.status = body.status
        changed = True
    if body.settings is not None:
        current = room_settings(room).model_dump(mode="json")
        patch = body.settings.model_dump(mode="json", exclude_unset=True, exclude_none=True)
        clear_boundary = patch.pop("clear_boundary", False)
        for k, v in patch.items():
            current[k] = v
        if clear_boundary:
            current["boundary"] = None
        room.project_settings = RoomSettings.model_validate(current).model_dump(mode="json")
        changed = True
    if changed:
        room.updated_at = utcnow()
        await ev.append_event(db, room, "room.updated", room_public_settings(room), sender=ctx.participant_id)
    detail = await room_detail(db, room, ctx.role, ctx.participant_id)
    await ev.commit_and_publish(db)
    return detail


async def set_raster(db: AsyncSession, ctx: SessionContext, meta: RasterMetadata) -> Dict[str, Any]:
    room = await ev.lock_room(db, ctx.room_id)
    current = room_settings(room).model_dump(mode="json")
    current["raster"] = meta.model_dump(mode="json")
    room.project_settings = RoomSettings.model_validate(current).model_dump(mode="json")
    room.updated_at = utcnow()
    await ev.append_event(db, room, "room.updated", room_public_settings(room), sender=ctx.participant_id)
    detail = await room_detail(db, room, ctx.role, ctx.participant_id)
    await ev.commit_and_publish(db)
    return detail


async def rotate_key(db: AsyncSession, ctx: SessionContext, body: KeyRotate) -> Dict[str, Any]:
    room = await ev.lock_room(db, ctx.room_id)
    room.secret_key_hash = await asyncio.to_thread(hash_room_key, body.new_secret_key)
    room.key_version += 1
    room.updated_at = utcnow()
    revoked = []
    if body.revoke_sessions:
        revoked = list(
            (
                await db.execute(
                    select(Session.id).where(
                        Session.room_id == room.id,
                        Session.revoked_at.is_(None),
                        Session.id != ctx.session_id,
                    )
                )
            ).scalars()
        )
        if revoked:
            await db.execute(update(Session).where(Session.id.in_(revoked)).values(revoked_at=utcnow()))
    await ev.append_event(
        db, room, "room.key_rotated", {"key_version": room.key_version, "sessions_revoked": bool(revoked)},
        sender=ctx.participant_id,
    )
    await ev.commit_and_publish(db)
    from app.websocket.hub import hub

    for sid in revoked:
        hub.kick_session(sid, 4401, "The host changed the room key. Please rejoin with the new key.")
    log.info("room key rotated room=%s revoked=%d", room.room_code, len(revoked))
    return {"key_version": room.key_version, "sessions_revoked": len(revoked)}


async def close_room(db: AsyncSession, ctx: SessionContext, archive: bool) -> Dict[str, Any]:
    room = await ev.lock_room(db, ctx.room_id)
    room.status = "archived" if archive else "closed"
    room.updated_at = utcnow()
    await db.execute(
        update(Session).where(Session.room_id == room.id, Session.revoked_at.is_(None)).values(revoked_at=utcnow())
    )
    await db.execute(FeatureLock.__table__.delete().where(FeatureLock.room_id == room.id))
    await db.execute(
        update(Participant)
        .where(Participant.room_id == room.id, Participant.connection_status == "online")
        .values(connection_status="offline")
    )
    await ev.append_event(db, room, "room.closed", {"status": room.status}, sender=ctx.participant_id)
    await ev.commit_and_publish(db)
    from app.websocket.hub import hub

    hub.close_room(room.id, 4410, "The host closed this room.")
    log.info("room closed room=%s status=%s", room.room_code, room.status)
    return {"status": room.status}


async def remove_participant(db: AsyncSession, ctx: SessionContext, participant_id: uuid.UUID) -> None:
    if participant_id == ctx.participant_id:
        raise bad_request("cannot_remove_self", "The host cannot remove themselves; transfer host or leave instead.")
    p = (
        await db.execute(
            select(Participant).where(Participant.id == participant_id, Participant.room_id == ctx.room_id)
        )
    ).scalar_one_or_none()
    if p is None:
        raise not_found("Participant not found in this room.", "participant_not_found")
    now = utcnow()
    p.connection_status = "removed"
    p.role = "participant"
    sessions = list(
        (
            await db.execute(
                select(Session.id).where(Session.participant_id == p.id, Session.revoked_at.is_(None))
            )
        ).scalars()
    )
    if sessions:
        await db.execute(update(Session).where(Session.id.in_(sessions)).values(revoked_at=now))
    locks = list(
        (await db.execute(select(FeatureLock.feature_id).where(FeatureLock.owner_participant_id == p.id))).scalars()
    )
    if locks:
        await db.execute(FeatureLock.__table__.delete().where(FeatureLock.owner_participant_id == p.id))
    await db.commit()
    from app.websocket.hub import hub

    for fid in locks:
        hub.lock_released(ctx.room_id, fid, p.id, reason="removed")
    for sid in sessions:
        hub.kick_session(sid, 4403, "The host removed you from this room.")
    hub.broadcast(
        ctx.room_id,
        ev.make_envelope("participant.removed", ctx.room_code, {"participant_id": str(p.id)}, sender=ctx.participant_id),
    )
    log.info("participant removed room=%s", ctx.room_code)


# ------------------------------------------------------------ host transfer
async def offer_host_transfer(db: AsyncSession, ctx: SessionContext, target_id: uuid.UUID) -> Dict[str, Any]:
    if target_id == ctx.participant_id:
        raise bad_request("invalid_target", "You are already the host.")
    target = (
        await db.execute(select(Participant).where(Participant.id == target_id, Participant.room_id == ctx.room_id))
    ).scalar_one_or_none()
    if target is None or target.connection_status == "removed":
        raise not_found("Participant not found in this room.", "participant_not_found")
    now = utcnow()
    await db.execute(
        update(HostTransfer)
        .where(HostTransfer.room_id == ctx.room_id, HostTransfer.accepted_at.is_(None), HostTransfer.cancelled_at.is_(None))
        .values(cancelled_at=now)
    )
    t = HostTransfer(
        id=uuid.uuid4(),
        room_id=ctx.room_id,
        from_participant_id=ctx.participant_id,
        to_participant_id=target.id,
        created_at=now,
        expires_at=now + timedelta(seconds=get_settings().host_transfer_ttl_seconds),
    )
    db.add(t)
    await db.commit()
    from app.websocket.hub import hub

    hub.send_to_participant(
        ctx.room_id,
        target.id,
        ev.make_envelope(
            "host.transfer_offered",
            ctx.room_code,
            {"transfer_id": str(t.id), "from_participant_id": str(ctx.participant_id),
             "from_display_name": ctx.display_name, "expires_at": t.expires_at.isoformat()},
            sender=ctx.participant_id,
        ),
    )
    return {"transfer_id": str(t.id), "expires_at": t.expires_at.isoformat(), "to_participant_id": str(target.id)}


async def accept_host_transfer(db: AsyncSession, ctx: SessionContext, transfer_id: uuid.UUID) -> Dict[str, Any]:
    room = await ev.lock_room(db, ctx.room_id)
    t = (
        await db.execute(
            select(HostTransfer).where(HostTransfer.id == transfer_id, HostTransfer.room_id == room.id).with_for_update()
        )
    ).scalar_one_or_none()
    now = utcnow()
    if t is None or t.to_participant_id != ctx.participant_id:
        raise not_found("Host transfer offer not found.", "transfer_not_found")
    if t.accepted_at or t.cancelled_at or t.expires_at <= now:
        raise conflict("transfer_expired", "This host transfer offer is no longer valid.")
    old_host = (await db.execute(select(Participant).where(Participant.id == t.from_participant_id))).scalar_one()
    if old_host.role != "host":
        raise conflict("transfer_invalid", "The offering participant is no longer the host.")
    new_host = (await db.execute(select(Participant).where(Participant.id == ctx.participant_id))).scalar_one()
    old_host.role = "participant"
    new_host.role = "host"
    host_token = new_token()
    room.host_token_hash = hash_token(host_token)
    room.updated_at = now
    t.accepted_at = now
    await ev.append_event(
        db, room, "room.host_changed",
        {"host_participant_id": str(new_host.id), "previous_host_participant_id": str(old_host.id),
         "participants": [participant_to_dict(old_host), participant_to_dict(new_host)]},
        sender=ctx.participant_id,
    )
    await ev.commit_and_publish(db)
    from app.websocket.hub import hub

    hub.update_role(room.id, old_host.id, "participant")
    hub.update_role(room.id, new_host.id, "host")
    log.info("host transferred room=%s", room.room_code)
    return {"host_token": host_token, "role": "host"}


# --------------------------------------------------------------- admin (CLI)
async def admin_reset_host(db: AsyncSession, code: str) -> str:
    room = (await db.execute(select(Room).where(Room.room_code == code).with_for_update())).scalar_one_or_none()
    if room is None:
        raise ValueError(f"Room {code} not found")
    token = new_token()
    room.host_token_hash = hash_token(token)
    room.updated_at = utcnow()
    await db.execute(update(Participant).where(Participant.room_id == room.id, Participant.role == "host").values(role="participant"))
    await db.commit()
    return token
