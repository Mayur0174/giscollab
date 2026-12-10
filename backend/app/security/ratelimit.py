"""Rate limiting and failed-attempt tracking.

Two mechanisms are used:

* An in-process sliding-window limiter for request rates (cheap, per IP).
* A database-backed failure ledger (``auth_failures``) for wrong room keys
  and unknown room lookups.  It survives restarts and drives temporary
  lockouts per client IP and per room.
"""
from __future__ import annotations

import time
from collections import defaultdict, deque
from datetime import timedelta
from typing import Deque, Dict, Optional, Tuple

from sqlalchemy import delete, func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.config import get_settings
from app.models.base import utcnow
from app.models.tables import AuthFailure


class SlidingWindowLimiter:
    def __init__(self) -> None:
        self._hits: Dict[Tuple[str, str], Deque[float]] = defaultdict(deque)

    def hit(self, bucket: str, key: str, limit: int, window: float = 60.0) -> Optional[float]:
        """Record a hit.  Returns ``None`` if allowed, else seconds to wait."""
        now = time.monotonic()
        q = self._hits[(bucket, key)]
        while q and now - q[0] > window:
            q.popleft()
        if len(q) >= limit:
            return max(1.0, window - (now - q[0]))
        q.append(now)
        return None

    def purge(self, window: float = 3600.0) -> None:
        now = time.monotonic()
        for k in list(self._hits.keys()):
            q = self._hits[k]
            while q and now - q[0] > window:
                q.popleft()
            if not q:
                del self._hits[k]

    def reset(self) -> None:
        self._hits.clear()


limiter = SlidingWindowLimiter()


async def record_failure(db: AsyncSession, scope: str, key: str) -> None:
    db.add(AuthFailure(scope=scope, key=key, created_at=utcnow()))


async def failure_lockout(db: AsyncSession, scope: str, key: str) -> Optional[int]:
    """Return remaining lockout seconds for ``scope``/``key`` or ``None``."""
    s = get_settings()
    if scope == "ip":
        threshold, window = s.failed_attempts_per_ip, s.failed_attempts_window_seconds
    else:
        threshold, window = s.failed_attempts_per_room, s.room_lockout_window_seconds
    since = utcnow() - timedelta(seconds=window)
    row = (
        await db.execute(
            select(func.count(AuthFailure.id), func.max(AuthFailure.created_at)).where(
                AuthFailure.scope == scope, AuthFailure.key == key, AuthFailure.created_at >= since
            )
        )
    ).one()
    count, last = row
    if count >= threshold and last is not None:
        remaining = int((last + timedelta(seconds=s.lockout_seconds) - utcnow()).total_seconds())
        if remaining > 0:
            return remaining
    return None


async def clear_failures(db: AsyncSession, scope: str, key: str) -> None:
    await db.execute(delete(AuthFailure).where(AuthFailure.scope == scope, AuthFailure.key == key))
