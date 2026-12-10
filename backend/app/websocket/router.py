"""WebSocket endpoint ``/ws/v1/rooms/{room_code}``.

Authentication: the first message must be ``{"type": "auth", "v": 1,
"data": {"token": "...", "last_revision": N}}`` sent within a few seconds of
connecting.  The session token is therefore never placed in the URL.
"""
from __future__ import annotations

import asyncio
import json
import logging
import time
import uuid
from typing import Any, Dict, Optional

from fastapi import APIRouter, WebSocket
from pydantic import ValidationError
from sqlalchemy import update
from starlette.websockets import WebSocketDisconnect, WebSocketState

from app.api.errors import AppError
from app.config import PROTOCOL_VERSION, get_settings
from app.database.session import get_sessionmaker
from app.models.base import utcnow
from app.models.tables import FeatureLock, Participant
from app.security.auth import resolve_session
from app.services.events import make_envelope
from app.services.history import events_range, min_retained_seq
from app.websocket.hub import COALESCED_TYPES, Connection, Drawing, RoomState, hub
from app.websocket.protocol import MAX_DRAWING_VERTICES, AuthMsg, parse_client_message

log = logging.getLogger("collab.ws")
router = APIRouter()

MAX_DRAWINGS_PER_PARTICIPANT = 3


def _error(code: str, message: str, room: str = "", **details: Any) -> Dict[str, Any]:
    return make_envelope("error", room, {"code": code, "message": message, **details})


async def _set_presence_db(participant_id: uuid.UUID, status: str) -> None:
    try:
        async with get_sessionmaker()() as db:
            await db.execute(
                update(Participant)
                .where(Participant.id == participant_id, Participant.connection_status != "removed")
                .values(connection_status=status, last_seen_at=utcnow())
            )
            await db.commit()
    except Exception:
        log.exception("failed to update presence")


@router.websocket("/ws/v1/rooms/{room_code}")
async def room_socket(ws: WebSocket, room_code: str) -> None:
    s = get_settings()
    await ws.accept()

    # ---------------------------------------------------------- authenticate
    try:
        first = await asyncio.wait_for(ws.receive_text(), timeout=s.ws_auth_timeout_seconds)
        raw = json.loads(first)
        if raw.get("type") != "auth":
            raise ValueError("first message must be auth")
        if raw.get("v") != PROTOCOL_VERSION:
            await ws.send_text(json.dumps(_error("unsupported_protocol", f"Server speaks protocol v{PROTOCOL_VERSION}.")))
            await ws.close(code=4400)
            return
        auth = AuthMsg.model_validate(raw.get("data") or {})
    except (asyncio.TimeoutError, ValueError, ValidationError, KeyError, TypeError, json.JSONDecodeError):
        try:
            await ws.send_text(json.dumps(_error("auth_required", "Authenticate first.")))
            await ws.close(code=4401)
        except Exception:
            pass
        return
    except WebSocketDisconnect:
        return

    try:
        async with get_sessionmaker()() as db:
            ctx = await resolve_session(db, auth.token)
    except AppError as exc:
        await ws.send_text(json.dumps(_error(exc.code, exc.message)))
        await ws.close(code=4410 if exc.code == "room_closed" else 4401)
        return
    if ctx.room_code != room_code:
        await ws.send_text(json.dumps(_error("wrong_room", "Session does not grant access to this room.")))
        await ws.close(code=4403)
        return

    state = await hub.activate(ctx.room_id, ctx.room_code)
    # One connection per session: replace stale ones (e.g. after network switch).
    for old in hub.connections_for_session(ctx.session_id):
        old.request_close(4409, "Replaced by a newer connection.")

    conn = Connection(ws, ctx, state)
    boundary = state.next_seq - 1  # all events <= boundary were already delivered live
    hub.register(conn)
    conn.min_seq = boundary

    replay = []
    snapshot_required = False
    if auth.last_revision is not None and auth.last_revision != boundary:
        if auth.last_revision > boundary:
            snapshot_required = True
        else:
            async with get_sessionmaker()() as db:
                min_seq = await min_retained_seq(db, ctx.room_id)
                if min_seq is None or min_seq > auth.last_revision + 1:
                    snapshot_required = True
                else:
                    replay = await events_range(db, ctx.room_id, auth.last_revision, boundary)
                    if len(replay) != boundary - auth.last_revision:
                        snapshot_required, replay = True, []

    pid = str(ctx.participant_id)
    state.presence[pid] = {
        "participant_id": pid,
        "display_name": ctx.display_name,
        "color": ctx.color,
        "role": ctx.role,
        "activity": "Idle",
        "class_id": None,
        "cursor": None,
    }
    async with get_sessionmaker()() as db:
        from app.services.locks import list_locks

        locks = await list_locks(db, ctx.room_id)

    welcome = make_envelope(
        "welcome",
        ctx.room_code,
        {
            "protocol_version": PROTOCOL_VERSION,
            "participant_id": pid,
            "session_id": str(ctx.session_id),
            "role": ctx.role,
            "revision": boundary,
            "replayed": len(replay),
            "snapshot_required": snapshot_required,
            "participants": state.presence_list(),
            "drawings": [d.to_dict() for d in state.drawings.values()],
            "locks": locks,
            "server_time": utcnow().isoformat(),
            "heartbeat_seconds": 15,
            "idle_timeout_seconds": s.ws_idle_timeout_seconds,
            "max_message_bytes": s.ws_max_message_bytes,
        },
    )
    try:
        await conn.send_now(welcome)
        for env in replay:
            await conn.send_now(env)
    except Exception:
        hub.unregister(conn)
        return
    conn.sender_task = asyncio.get_running_loop().create_task(conn.sender())
    await _set_presence_db(ctx.participant_id, "online")
    hub.broadcast(state.room_id, make_envelope("participant.joined", ctx.room_code, state.presence[pid],
                                               sender=ctx.participant_id), exclude=conn.id)
    log.info("ws connected room=%s participant=%s", ctx.room_code, pid)

    try:
        await _receive_loop(ws, conn, state)
    finally:
        hub.unregister(conn)
        if not state.participant_connected(ctx.participant_id):
            pres = state.presence.pop(pid, None)
            await _set_presence_db(ctx.participant_id, "offline")
            hub.broadcast(state.room_id, make_envelope(
                "participant.left", ctx.room_code,
                {"participant_id": pid, "display_name": pres["display_name"] if pres else ctx.display_name},
                sender=ctx.participant_id))
        if ws.application_state != WebSocketState.DISCONNECTED:
            try:
                await ws.close()
            except Exception:
                pass
        log.info("ws disconnected room=%s participant=%s", ctx.room_code, pid)


async def _receive_loop(ws: WebSocket, conn: Connection, state: RoomState) -> None:
    s = get_settings()
    while True:
        try:
            message = await asyncio.wait_for(ws.receive(), timeout=s.ws_idle_timeout_seconds)
        except asyncio.TimeoutError:
            conn.request_close(4002, "Heartbeat timeout.")
            await asyncio.sleep(0.05)
            return
        except (WebSocketDisconnect, RuntimeError):
            return
        if message["type"] == "websocket.disconnect":
            return
        text = message.get("text")
        if text is None:
            if message.get("bytes") is not None:
                conn.enqueue(_error("binary_not_supported", "Only JSON text frames are supported.", state.room_code))
            continue
        if len(text) > s.ws_max_message_bytes:
            conn.enqueue(_error("message_too_large", "Message exceeds the maximum size.", state.room_code))
            continue
        if conn.closing:
            return
        if not conn.allow_inbound():
            if not conn.rate_warned:
                conn.rate_warned = True
                conn.enqueue(_error("rate_limited", "Too many messages; some updates were dropped.", state.room_code))
            continue
        conn.rate_warned = False
        try:
            raw = json.loads(text)
            mtype, mid, msg = parse_client_message(raw)
        except (ValueError, ValidationError, json.JSONDecodeError) as exc:
            conn.enqueue(_error("invalid_message", str(exc)[:300], state.room_code))
            continue
        try:
            await _handle(conn, state, mtype, mid, msg)
        except _SessionInvalid as exc:
            conn.request_close(exc.code, exc.message, _error(exc.err_code, exc.message, state.room_code))
            await asyncio.sleep(0.05)
            return
        except Exception:
            log.exception("error handling %s", mtype)
            conn.enqueue(_error("server_error", "The server could not process the message.", state.room_code))


class _SessionInvalid(Exception):
    def __init__(self, code: int, err_code: str, message: str) -> None:
        self.code, self.err_code, self.message = code, err_code, message


async def _periodic_session_check(conn: Connection) -> None:
    if time.monotonic() - conn.last_session_check < 60:
        return
    conn.last_session_check = time.monotonic()
    try:
        async with get_sessionmaker()() as db:
            from sqlalchemy import select

            from app.models.tables import Session

            sess = (await db.execute(select(Session).where(Session.id == conn.ctx.session_id))).scalar_one_or_none()
            now = utcnow()
            if sess is None or sess.revoked_at is not None:
                raise _SessionInvalid(4401, "session_revoked", "Your session was revoked. Please rejoin.")
            if sess.expires_at <= now:
                raise _SessionInvalid(4401, "session_expired", "Your session expired. Please rejoin the room.")
            await db.execute(
                update(Participant).where(Participant.id == conn.ctx.participant_id).values(last_seen_at=now)
            )
            await db.commit()
    except _SessionInvalid:
        raise
    except Exception:
        log.exception("session check failed")


def _env(conn: Connection, state: RoomState, mtype: str, data: Dict[str, Any]) -> Dict[str, Any]:
    return make_envelope(mtype, state.room_code, data, sender=conn.ctx.participant_id)


async def _handle(conn: Connection, state: RoomState, mtype: str, mid: Optional[str], msg) -> None:
    pid = str(conn.ctx.participant_id)
    pres = state.presence.get(pid)

    if mtype == "ping":
        await _periodic_session_check(conn)
        conn.enqueue(_env(conn, state, "pong", {"revision": state.next_seq - 1, "server_time": utcnow().isoformat()}))
        return

    if mtype == "presence.update":
        if pres is not None:
            pres["activity"] = msg.activity
            pres["class_id"] = str(msg.class_id) if msg.class_id else None
            hub.broadcast(state.room_id, _env(conn, state, "participant.updated", dict(pres)), exclude=conn.id)
        return

    if mtype == "cursor.moved":
        if pres is not None:
            pres["cursor"] = [msg.x, msg.y]
        hub.broadcast(state.room_id, _env(conn, state, "cursor.moved", {"participant_id": pid, "x": msg.x, "y": msg.y}),
                      exclude=conn.id, coalesce_key=("cursor", pid))
        return

    if mtype == "cursor.hidden":
        if pres is not None:
            pres["cursor"] = None
        hub.broadcast(state.room_id, _env(conn, state, "cursor.hidden", {"participant_id": pid}), exclude=conn.id)
        return

    if mtype in ("drawing.started", "drawing.reset"):
        did = str(msg.drawing_id)
        existing = state.drawings.get(did)
        if existing is not None and existing.participant_id != pid:
            conn.enqueue(_error("drawing_conflict", "Drawing ID already in use.", state.room_code))
            return
        own = [d for d in state.drawings.values() if d.participant_id == pid and d.drawing_id != did]
        if len(own) >= MAX_DRAWINGS_PER_PARTICIPANT:
            oldest = min(own, key=lambda d: d.updated)
            state.drawings.pop(oldest.drawing_id, None)
            hub.broadcast(state.room_id, _env(conn, state, "drawing.cancelled",
                                              {"drawing_id": oldest.drawing_id, "participant_id": pid, "reason": "superseded"}))
        d = Drawing(did, pid, str(msg.class_id) if msg.class_id else None, list(msg.vertices))
        state.drawings[did] = d
        out_type = "drawing.started" if mtype == "drawing.started" else "drawing.state"
        hub.broadcast(state.room_id, _env(conn, state, out_type, d.to_dict()), exclude=conn.id)
        return

    if mtype in ("drawing.vertex_added", "drawing.vertex_removed", "drawing.cursor_moved",
                 "drawing.completed", "drawing.cancelled"):
        did = str(msg.drawing_id)
        d = state.drawings.get(did)
        if d is None or d.participant_id != pid:
            if mtype not in ("drawing.completed", "drawing.cancelled"):
                conn.enqueue(_error("drawing_unknown", "Unknown drawing; send drawing.reset.", state.room_code,
                                    drawing_id=did))
            return
        d.updated = time.monotonic()
        if mtype == "drawing.vertex_added":
            if msg.index != len(d.vertices):
                conn.enqueue(_error("drawing_out_of_sync", "Vertex index mismatch; send drawing.reset.",
                                    state.room_code, drawing_id=did, expected_index=len(d.vertices)))
                return
            if len(d.vertices) >= MAX_DRAWING_VERTICES:
                conn.enqueue(_error("drawing_too_large", "Too many vertices.", state.room_code, drawing_id=did))
                return
            d.vertices.append([msg.x, msg.y])
            hub.broadcast(state.room_id, _env(conn, state, mtype, {
                "drawing_id": did, "participant_id": pid, "index": msg.index, "x": msg.x, "y": msg.y,
                "vertex_count": len(d.vertices)}), exclude=conn.id)
        elif mtype == "drawing.vertex_removed":
            if not d.vertices or msg.index != len(d.vertices) - 1:
                conn.enqueue(_error("drawing_out_of_sync", "Vertex index mismatch; send drawing.reset.",
                                    state.room_code, drawing_id=did, expected_index=len(d.vertices) - 1))
                return
            d.vertices.pop()
            hub.broadcast(state.room_id, _env(conn, state, mtype, {
                "drawing_id": did, "participant_id": pid, "index": msg.index, "vertex_count": len(d.vertices)}),
                exclude=conn.id)
        elif mtype == "drawing.cursor_moved":
            d.cursor = [msg.x, msg.y]
            if pres is not None:
                pres["cursor"] = [msg.x, msg.y]
            hub.broadcast(state.room_id, _env(conn, state, mtype, {
                "drawing_id": did, "participant_id": pid, "x": msg.x, "y": msg.y,
                "vertex_count": len(d.vertices)}), exclude=conn.id, coalesce_key=("dcursor", did))
        else:
            state.drawings.pop(did, None)
            data = {"drawing_id": did, "participant_id": pid}
            if mtype == "drawing.completed" and msg.feature_id:
                data["feature_id"] = str(msg.feature_id)
            if mtype == "drawing.cancelled":
                data["reason"] = msg.reason or "cancelled"
            hub.broadcast(state.room_id, _env(conn, state, mtype, data), exclude=conn.id)
        return

    if mtype in ("feature.edit_preview", "feature.edit_preview_cleared"):
        fid = msg.feature_id
        holds = hub.holds_lock(state, fid, conn.ctx.session_id)
        if holds is None:
            async with get_sessionmaker()() as db:
                from sqlalchemy import select

                lk = (await db.execute(select(FeatureLock).where(FeatureLock.feature_id == fid))).scalar_one_or_none()
            if lk is not None and lk.expires_at > utcnow():
                hub.lock_acquired(state.room_id, fid, lk.owner_session_id, lk.owner_participant_id,
                                  lk.expires_at, announce=False)
                holds = lk.owner_session_id == conn.ctx.session_id
            else:
                holds = False
        if not holds:
            conn.enqueue(_error("lock_required", "Acquire the feature lock before broadcasting edits.",
                                state.room_code, feature_id=str(fid)))
            return
        if mtype == "feature.edit_preview":
            hub.broadcast(state.room_id, _env(conn, state, mtype, {
                "feature_id": str(fid), "participant_id": pid, "geometry": msg.geometry.to_geojson()}),
                exclude=conn.id, coalesce_key=("edit", str(fid)))
        else:
            hub.broadcast(state.room_id, _env(conn, state, mtype, {"feature_id": str(fid), "participant_id": pid}),
                          exclude=conn.id)
        return

    if mtype == "sync.request":
        async with get_sessionmaker()() as db:
            min_seq = await min_retained_seq(db, state.room_id)
            upto = state.next_seq - 1
            if msg.after >= upto:
                conn.enqueue(_env(conn, state, "sync.events", {"events": [], "revision": upto}))
                return
            if min_seq is None or min_seq > msg.after + 1:
                conn.enqueue(_env(conn, state, "sync.snapshot_required", {"revision": upto, "reason": "pruned"}))
                return
            events = await events_range(db, state.room_id, msg.after, min(upto, msg.after + 1000))
        conn.enqueue(_env(conn, state, "sync.events", {"events": events, "revision": upto}))
        return


assert COALESCED_TYPES  # imported for documentation of coalesced message types
