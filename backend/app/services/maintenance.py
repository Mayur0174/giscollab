"""Periodic background maintenance."""
from __future__ import annotations

import asyncio
import logging
import time
from datetime import timedelta

from sqlalchemy import text

from app.config import get_settings
from app.database.session import get_sessionmaker
from app.models.base import utcnow
from app.security.ratelimit import limiter

log = logging.getLogger("collab.maintenance")


async def expire_locks_once() -> int:
    from app.services.locks import expire_locks
    from app.websocket.hub import hub

    async with get_sessionmaker()() as db:
        expired = await expire_locks(db)
    for room_id, feature_id, participant_id in expired:
        hub.lock_released(room_id, feature_id, participant_id, reason="expired")
    return len(expired)


async def prune_once() -> None:
    s = get_settings()
    now = utcnow()
    async with get_sessionmaker()() as db:
        await db.execute(
            text(
                """
                DELETE FROM room_events e
                USING rooms r
                WHERE e.room_id = r.id
                  AND (e.created_at < :cutoff OR e.sequence_number <= r.last_sequence - :keep)
                """
            ),
            {"cutoff": now - timedelta(days=s.event_retention_days), "keep": s.event_retention_max_per_room},
        )
        await db.execute(text("DELETE FROM auth_failures WHERE created_at < :c"), {"c": now - timedelta(days=1)})
        await db.execute(text("DELETE FROM operations WHERE created_at < :c"), {"c": now - timedelta(days=30)})
        await db.execute(
            text("DELETE FROM sessions WHERE expires_at < :c OR revoked_at < :c"), {"c": now - timedelta(days=30)}
        )
        await db.execute(
            text(
                "UPDATE participants SET connection_status = 'offline' "
                "WHERE connection_status = 'online' AND last_seen_at < :c"
            ),
            {"c": now - timedelta(minutes=5)},
        )
        await db.commit()
    limiter.purge()


async def maintenance_loop(stop: asyncio.Event) -> None:
    from app.websocket.hub import hub

    s = get_settings()
    last_lock = 0.0
    last_prune = 0.0
    while not stop.is_set():
        try:
            hub.expire_drawings()
            now = time.monotonic()
            if now - last_lock >= 10:
                last_lock = now
                await expire_locks_once()
            if now - last_prune >= 600:
                last_prune = now
                await prune_once()
        except Exception:
            log.exception("maintenance iteration failed")
        try:
            await asyncio.wait_for(stop.wait(), timeout=s.maintenance_interval_seconds)
        except asyncio.TimeoutError:
            pass
