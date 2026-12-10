"""In-process realtime hub.

Responsibilities:

* tracks connected clients per room;
* delivers committed (sequenced) events in strict sequence order, filling
  any gap from the database;
* relays ephemeral events (cursors, live drawings, edit previews, presence)
  with per-connection coalescing and bounded queues (backpressure);
* keeps in-memory live drawing sessions (expired when abandoned) and a
  cache of feature locks for authorising edit previews.

The hub assumes a single application process (the default deployment).
Correctness of committed data never depends on the hub: clients detect
sequence gaps and recover from the REST API.
"""
from __future__ import annotations

import asyncio
import json
import logging
import time
import uuid
from dataclasses import dataclass, field
from datetime import datetime
from typing import Any, Dict, List, Optional, Set

from app.config import get_settings
from app.models.base import utcnow
from app.services.events import make_envelope

log = logging.getLogger("collab.hub")

COALESCED_TYPES = {"cursor.moved", "drawing.cursor_moved", "feature.edit_preview"}


@dataclass
class Drawing:
    drawing_id: str
    participant_id: str
    class_id: Optional[str]
    vertices: List[List[float]] = field(default_factory=list)
    cursor: Optional[List[float]] = None
    started_at: str = field(default_factory=lambda: utcnow().isoformat())
    updated: float = field(default_factory=time.monotonic)

    def to_dict(self) -> Dict[str, Any]:
        return {
            "drawing_id": self.drawing_id,
            "participant_id": self.participant_id,
            "class_id": self.class_id,
            "vertices": self.vertices,
            "cursor": self.cursor,
            "started_at": self.started_at,
        }


@dataclass
class LockInfo:
    session_id: uuid.UUID
    participant_id: uuid.UUID
    expires_at: datetime


class Connection:
    def __init__(self, ws, ctx, state: "RoomState") -> None:
        s = get_settings()
        self.id = uuid.uuid4()
        self.ws = ws
        self.ctx = ctx
        self.state = state
        self.queue: asyncio.Queue = asyncio.Queue(maxsize=s.ws_outbound_queue_size)
        self.coalesce: Dict[Any, Dict[str, Any]] = {}
        self.closing = False
        self.min_seq = 0
        self.sender_task: Optional[asyncio.Task] = None
        self.last_session_check = time.monotonic()
        # token bucket for inbound rate limiting
        self.tokens = float(s.ws_messages_per_second * 2)
        self.last_refill = time.monotonic()
        self.rate_warned = False

    # inbound rate limiting --------------------------------------------------
    def allow_inbound(self) -> bool:
        s = get_settings()
        now = time.monotonic()
        self.tokens = min(float(s.ws_messages_per_second * 2), self.tokens + (now - self.last_refill) * s.ws_messages_per_second)
        self.last_refill = now
        if self.tokens >= 1:
            self.tokens -= 1
            return True
        return False

    # outbound ----------------------------------------------------------------
    def enqueue(self, envelope: Dict[str, Any], coalesce_key: Any = None) -> None:
        if self.closing:
            return
        if coalesce_key is not None:
            if coalesce_key in self.coalesce:
                self.coalesce[coalesce_key] = envelope  # replace stale update
                return
            self.coalesce[coalesce_key] = envelope
            item = ("c", coalesce_key)
        else:
            item = ("m", envelope)
        try:
            self.queue.put_nowait(item)
        except asyncio.QueueFull:
            if coalesce_key is not None:
                self.coalesce.pop(coalesce_key, None)
            if envelope.get("seq") is not None or envelope.get("type", "").startswith(("feature.", "room.", "class.")):
                log.warning("outbound queue overflow; closing slow client conn=%s", self.id)
                self.request_close(4008, "Client too slow; reconnect to resynchronise.")
            # ephemeral updates are simply dropped under backpressure

    def request_close(self, code: int, reason: str, final: Optional[Dict[str, Any]] = None) -> None:
        if self.closing:
            return
        self.closing = True
        while not self.queue.empty():
            try:
                self.queue.get_nowait()
            except asyncio.QueueEmpty:  # pragma: no cover
                break
        self.coalesce.clear()
        if final is not None:
            self.queue.put_nowait(("m", final))
        self.queue.put_nowait(("close", (code, reason)))

    async def send_now(self, envelope: Dict[str, Any]) -> None:
        await self.ws.send_text(json.dumps(envelope, separators=(",", ":"), default=str))

    async def sender(self) -> None:
        try:
            while True:
                kind, value = await self.queue.get()
                if kind == "close":
                    code, reason = value
                    try:
                        await self.ws.close(code=code, reason=reason[:120])
                    except Exception:
                        pass
                    return
                env = self.coalesce.pop(value, None) if kind == "c" else value
                if env is None:
                    continue
                seq = env.get("seq")
                if seq is not None and seq <= self.min_seq:
                    continue
                await self.send_now(env)
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            log.debug("sender stopped conn=%s: %s", self.id, exc)
            try:
                await self.ws.close(code=1011)
            except Exception:
                pass


class RoomState:
    def __init__(self, room_id: uuid.UUID, room_code: str, next_seq: int) -> None:
        self.room_id = room_id
        self.room_code = room_code
        self.connections: Dict[uuid.UUID, Connection] = {}
        self.next_seq = next_seq
        self.pending: Dict[int, Dict[str, Any]] = {}
        self.gap_task: Optional[asyncio.Task] = None
        self.drawings: Dict[str, Drawing] = {}
        self.locks: Dict[uuid.UUID, LockInfo] = {}
        self.presence: Dict[str, Dict[str, Any]] = {}

    def participant_connected(self, participant_id: uuid.UUID) -> bool:
        return any(c.ctx.participant_id == participant_id for c in self.connections.values())

    def presence_list(self) -> List[Dict[str, Any]]:
        connected = {str(c.ctx.participant_id) for c in self.connections.values()}
        return [p for pid, p in self.presence.items() if pid in connected]


class Hub:
    def __init__(self) -> None:
        self.rooms: Dict[uuid.UUID, RoomState] = {}
        self._activation_lock = asyncio.Lock()

    # ------------------------------------------------------------ activation
    async def activate(self, room_id: uuid.UUID, room_code: str) -> RoomState:
        async with self._activation_lock:
            state = self.rooms.get(room_id)
            if state is not None:
                return state
            from sqlalchemy import select

            from app.database.session import get_sessionmaker
            from app.models.tables import FeatureLock, Room

            async with get_sessionmaker()() as db:
                last = (await db.execute(select(Room.last_sequence).where(Room.id == room_id))).scalar_one()
                locks = (
                    await db.execute(
                        select(FeatureLock).where(FeatureLock.room_id == room_id, FeatureLock.expires_at > utcnow())
                    )
                ).scalars().all()
            state = RoomState(room_id, room_code, int(last) + 1)
            for lk in locks:
                state.locks[lk.feature_id] = LockInfo(lk.owner_session_id, lk.owner_participant_id, lk.expires_at)
            self.rooms[room_id] = state
            return state

    def register(self, conn: Connection) -> None:
        conn.state.connections[conn.id] = conn

    def unregister(self, conn: Connection) -> None:
        state = conn.state
        state.connections.pop(conn.id, None)
        if conn.sender_task and not conn.sender_task.done():
            conn.sender_task.cancel()
        if not state.connections and not state.drawings and not state.pending:
            # Room idle: drop its state; it is re-activated from the database.
            if state.gap_task and not state.gap_task.done():
                state.gap_task.cancel()
            self.rooms.pop(state.room_id, None)

    def connections_for_session(self, session_id: uuid.UUID) -> List[Connection]:
        return [c for st in self.rooms.values() for c in st.connections.values() if c.ctx.session_id == session_id]

    # ------------------------------------------------------ committed events
    def publish_committed(self, room_id: uuid.UUID, envelope: Dict[str, Any]) -> None:
        state = self.rooms.get(room_id)
        if state is None:
            return
        seq = int(envelope["seq"])
        if seq < state.next_seq:
            return
        state.pending[seq] = envelope
        self._flush(state)
        if state.pending and (state.gap_task is None or state.gap_task.done()):
            state.gap_task = asyncio.get_running_loop().create_task(self._fill_gap(state))

    def _flush(self, state: RoomState) -> None:
        while state.next_seq in state.pending:
            env = state.pending.pop(state.next_seq)
            state.next_seq += 1
            self._apply_side_effects(state, env)
            for conn in list(state.connections.values()):
                conn.enqueue(env)

    def _apply_side_effects(self, state: RoomState, env: Dict[str, Any]) -> None:
        etype = env.get("type")
        data = env.get("data") or {}
        if etype == "feature.deleted":
            fid = data.get("feature_id")
            if fid:
                state.locks.pop(uuid.UUID(fid), None)
        elif etype == "room.host_changed":
            for p in data.get("participants", []):
                pres = state.presence.get(p["id"])
                if pres:
                    pres["role"] = p["role"]

    async def _fill_gap(self, state: RoomState) -> None:
        try:
            await asyncio.sleep(0.3)
            if not state.pending:
                return
            upto = min(state.pending) - 1
            if upto < state.next_seq:
                self._flush(state)
                return
            from app.database.session import get_sessionmaker
            from app.services.history import events_range

            async with get_sessionmaker()() as db:
                missing = await events_range(db, state.room_id, state.next_seq - 1, upto)
            for env in missing:
                state.pending.setdefault(int(env["seq"]), env)
            if state.next_seq not in state.pending:
                # Events irrecoverable here: tell clients to resynchronise.
                log.error("unrecoverable sequence gap room=%s at %s", state.room_code, state.next_seq)
                state.next_seq = min(state.pending)
                self.broadcast(state.room_id, make_envelope(
                    "sync.snapshot_required", state.room_code, {"reason": "sequence_gap"}))
            self._flush(state)
            if state.pending:
                state.gap_task = asyncio.get_running_loop().create_task(self._fill_gap(state))
        except asyncio.CancelledError:
            raise
        except Exception:
            log.exception("gap fill failed room=%s", state.room_code)

    # ------------------------------------------------------ ephemeral events
    def broadcast(
        self,
        room_id: uuid.UUID,
        envelope: Dict[str, Any],
        exclude: Optional[uuid.UUID] = None,
        coalesce_key: Any = None,
    ) -> None:
        state = self.rooms.get(room_id)
        if state is None:
            return
        etype = envelope.get("type")
        if etype in ("feature.unlocked",):
            fid = envelope.get("data", {}).get("feature_id")
            if fid:
                state.locks.pop(uuid.UUID(fid), None)
        for conn in list(state.connections.values()):
            if exclude is not None and conn.id == exclude:
                continue
            conn.enqueue(envelope, coalesce_key)

    def send_to_participant(self, room_id: uuid.UUID, participant_id: uuid.UUID, envelope: Dict[str, Any]) -> None:
        state = self.rooms.get(room_id)
        if state is None:
            return
        for conn in list(state.connections.values()):
            if conn.ctx.participant_id == participant_id:
                conn.enqueue(envelope)

    def kick_session(self, session_id: uuid.UUID, code: int, reason: str) -> None:
        for conn in self.connections_for_session(session_id):
            final = make_envelope("session.revoked", conn.state.room_code, {"code": code, "reason": reason})
            conn.request_close(code, reason, final)

    def close_room(self, room_id: uuid.UUID, code: int, reason: str) -> None:
        state = self.rooms.get(room_id)
        if state is None:
            return
        for conn in list(state.connections.values()):
            final = make_envelope("room.closed", state.room_code, {"reason": reason})
            conn.request_close(code, reason, final)
        state.drawings.clear()

    # ------------------------------------------------------------------ locks
    def lock_acquired(
        self,
        room_id: uuid.UUID,
        feature_id: uuid.UUID,
        session_id: uuid.UUID,
        participant_id: uuid.UUID,
        expires_at: datetime,
        announce: bool = True,
    ) -> None:
        state = self.rooms.get(room_id)
        if state is None:
            return
        state.locks[feature_id] = LockInfo(session_id, participant_id, expires_at)
        if announce:
            self.broadcast(room_id, make_envelope(
                "feature.locked", state.room_code,
                {"feature_id": str(feature_id), "participant_id": str(participant_id),
                 "expires_at": expires_at.isoformat()},
                sender=participant_id))

    def lock_released(self, room_id: uuid.UUID, feature_id: uuid.UUID, participant_id: uuid.UUID, reason: str) -> None:
        state = self.rooms.get(room_id)
        if state is None:
            return
        state.locks.pop(feature_id, None)
        self.broadcast(room_id, make_envelope(
            "feature.unlocked", state.room_code,
            {"feature_id": str(feature_id), "participant_id": str(participant_id), "reason": reason},
            sender=participant_id))

    def forget_lock(self, room_id: uuid.UUID, feature_id: uuid.UUID) -> None:
        state = self.rooms.get(room_id)
        if state is not None:
            state.locks.pop(feature_id, None)

    def holds_lock(self, state: RoomState, feature_id: uuid.UUID, session_id: uuid.UUID) -> Optional[bool]:
        info = state.locks.get(feature_id)
        if info is None:
            return None
        return info.session_id == session_id and info.expires_at > utcnow()

    # --------------------------------------------------------------- presence
    def update_role(self, room_id: uuid.UUID, participant_id: uuid.UUID, role: str) -> None:
        state = self.rooms.get(room_id)
        if state is None:
            return
        for conn in state.connections.values():
            if conn.ctx.participant_id == participant_id:
                conn.ctx.role = role
        pres = state.presence.get(str(participant_id))
        if pres is not None:
            pres["role"] = role
            self.broadcast(room_id, make_envelope("participant.updated", state.room_code, dict(pres), sender=participant_id))

    # ------------------------------------------------------------ maintenance
    def expire_drawings(self) -> None:
        ttl = get_settings().drawing_expiry_seconds
        now = time.monotonic()
        for state in list(self.rooms.values()):
            for did, d in list(state.drawings.items()):
                if now - d.updated > ttl:
                    state.drawings.pop(did, None)
                    self.broadcast(state.room_id, make_envelope(
                        "drawing.expired", state.room_code,
                        {"drawing_id": did, "participant_id": d.participant_id}))
            if not state.connections and not state.drawings and not state.pending:
                self.rooms.pop(state.room_id, None)

    def stats(self) -> Dict[str, Any]:
        return {
            "rooms": len(self.rooms),
            "connections": sum(len(s.connections) for s in self.rooms.values()),
            "drawings": sum(len(s.drawings) for s in self.rooms.values()),
        }

    async def shutdown(self) -> None:
        for state in list(self.rooms.values()):
            for conn in list(state.connections.values()):
                conn.request_close(1012, "Server restarting; reconnecting automatically.")
        await asyncio.sleep(0.2)


hub = Hub()
