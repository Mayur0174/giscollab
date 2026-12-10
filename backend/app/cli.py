"""Administrator command-line tools.

Usage (inside the API container)::

    python -m app.cli list-rooms
    python -m app.cli reset-host 58321        # recover lost host access
    python -m app.cli close-room 58321 [--archive]
    python -m app.cli purge-room 58321 --yes  # permanently delete a room
    python -m app.cli stats
"""
from __future__ import annotations

import argparse
import asyncio
import sys

from sqlalchemy import select, text

from app.database.session import dispose_engine, get_sessionmaker
from app.models.base import utcnow
from app.models.tables import Room
from app.services.rooms import admin_reset_host


async def _list_rooms() -> None:
    async with get_sessionmaker()() as db:
        rows = (
            await db.execute(
                text(
                    "SELECT r.room_code, r.project_name, r.status, r.project_crs, r.created_at, r.updated_at, "
                    "(SELECT count(*) FROM features f WHERE f.room_id = r.id AND f.deleted_at IS NULL) "
                    "FROM rooms r ORDER BY r.created_at"
                )
            )
        ).all()
    print(f"{'ROOM':6} {'STATUS':9} {'CRS':11} {'FEATURES':>8}  UPDATED                     PROJECT")
    for code, name, status, crs, _created, updated, count in rows:
        print(f"{code:6} {status:9} {crs:11} {count:>8}  {updated.isoformat():27} {name}")


async def _reset_host(code: str) -> None:
    async with get_sessionmaker()() as db:
        token = await admin_reset_host(db, code)
    print("New host recovery token (shown once; give it to the new host over a secure channel):")
    print(token)
    print("In QGIS Collab: Join Room -> tick 'I am the host on a new computer (use a recovery token)' and paste it.")


async def _close_room(code: str, archive: bool) -> None:
    async with get_sessionmaker()() as db:
        room = (await db.execute(select(Room).where(Room.room_code == code))).scalar_one_or_none()
        if room is None:
            raise SystemExit(f"Room {code} not found")
        room.status = "archived" if archive else "closed"
        room.updated_at = utcnow()
        await db.execute(
            text("UPDATE sessions SET revoked_at = now() WHERE room_id = :r AND revoked_at IS NULL"), {"r": room.id}
        )
        await db.commit()
    print(f"Room {code} is now {'archived' if archive else 'closed'}.")


async def _purge_room(code: str) -> None:
    async with get_sessionmaker()() as db:
        n = (await db.execute(text("DELETE FROM rooms WHERE room_code = :c RETURNING id"), {"c": code})).all()
        await db.commit()
    print(f"Purged {len(n)} room(s). The room ID {code} can now be reused.")


async def _stats() -> None:
    async with get_sessionmaker()() as db:
        row = (
            await db.execute(
                text(
                    "SELECT (SELECT count(*) FROM rooms), (SELECT count(*) FROM rooms WHERE status='open'), "
                    "(SELECT count(*) FROM features WHERE deleted_at IS NULL), "
                    "(SELECT count(*) FROM participants WHERE connection_status='online')"
                )
            )
        ).one()
    print(f"rooms={row[0]} open_rooms={row[1]} live_features={row[2]} online_participants={row[3]}")


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(prog="python -m app.cli")
    sub = parser.add_subparsers(dest="cmd", required=True)
    sub.add_parser("list-rooms")
    sub.add_parser("stats")
    p = sub.add_parser("reset-host")
    p.add_argument("room_code")
    p = sub.add_parser("close-room")
    p.add_argument("room_code")
    p.add_argument("--archive", action="store_true")
    p = sub.add_parser("purge-room")
    p.add_argument("room_code")
    p.add_argument("--yes", action="store_true", help="confirm permanent deletion")
    args = parser.parse_args(argv)

    async def run():
        try:
            if args.cmd == "list-rooms":
                await _list_rooms()
            elif args.cmd == "stats":
                await _stats()
            elif args.cmd == "reset-host":
                await _reset_host(args.room_code)
            elif args.cmd == "close-room":
                await _close_room(args.room_code, args.archive)
            elif args.cmd == "purge-room":
                if not args.yes:
                    raise SystemExit("Refusing to purge without --yes")
                await _purge_room(args.room_code)
        finally:
            await dispose_engine()

    asyncio.run(run())
    return 0


if __name__ == "__main__":
    sys.exit(main())
