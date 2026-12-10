"""Annotation class management (sequenced and broadcast)."""
from __future__ import annotations

import uuid
from typing import Any, Dict

from sqlalchemy import func, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.errors import conflict, forbidden, not_found
from app.models.base import utcnow
from app.models.tables import AnnotationClass, Feature, Room
from app.schemas.api import ClassCreate, ClassUpdate
from app.security.auth import SessionContext
from app.services import events as ev
from app.services.geometry import room_settings
from app.services.rooms import _make_class, _outline_for
from app.services.serializers import class_to_dict


def _require_manage(ctx: SessionContext, room: Room) -> None:
    if ctx.is_host:
        return
    if not room_settings(room).permissions.manage_classes:
        raise forbidden("Only the host can manage annotation classes in this room.", "host_required")


async def _validate_refs(db: AsyncSession, room_id: uuid.UUID, rules: Dict[str, Any]) -> None:
    refs = rules.get("no_overlap_with") or []
    if not refs:
        return
    found = set(
        (
            await db.execute(
                select(AnnotationClass.id).where(
                    AnnotationClass.room_id == room_id,
                    AnnotationClass.id.in_([uuid.UUID(str(r)) for r in refs]),
                    AnnotationClass.deleted_at.is_(None),
                )
            )
        ).scalars()
    )
    missing = [str(r) for r in refs if uuid.UUID(str(r)) not in found]
    if missing:
        raise conflict("unknown_class", "Overlap rules reference classes that do not exist.", missing=missing)


async def create_class(db: AsyncSession, ctx: SessionContext, body: ClassCreate) -> Dict[str, Any]:
    room = await ev.lock_room(db, ctx.room_id)
    _require_manage(ctx, room)
    count = (
        await db.execute(
            select(func.count(AnnotationClass.id)).where(
                AnnotationClass.room_id == room.id, AnnotationClass.deleted_at.is_(None)
            )
        )
    ).scalar()
    if count >= 100:
        raise conflict("too_many_classes", "A room can have at most 100 annotation classes.")
    klass = _make_class(room.id, body, count)
    await _validate_refs(db, room.id, klass.validation_rules)
    db.add(klass)
    try:
        await db.flush()
    except IntegrityError:
        await ev.rollback(db)
        raise conflict("duplicate_class", f"A class named '{body.name}' already exists.")
    out = class_to_dict(klass)
    await ev.append_event(db, room, "class.created", {"class": out}, sender=ctx.participant_id)
    await ev.commit_and_publish(db)
    return out


async def update_class(db: AsyncSession, ctx: SessionContext, class_id: uuid.UUID, body: ClassUpdate) -> Dict[str, Any]:
    room = await ev.lock_room(db, ctx.room_id)
    _require_manage(ctx, room)
    klass = (
        await db.execute(
            select(AnnotationClass).where(
                AnnotationClass.id == class_id, AnnotationClass.room_id == room.id, AnnotationClass.deleted_at.is_(None)
            )
        )
    ).scalar_one_or_none()
    if klass is None:
        raise not_found("Annotation class not found.", "class_not_found")
    data = body.model_dump(exclude_unset=True)
    if "name" in data and data["name"]:
        klass.name = " ".join(data["name"].split())
    if data.get("color"):
        klass.color = data["color"]
        if not data.get("outline_color"):
            klass.outline_color = _outline_for(data["color"])
    if data.get("outline_color"):
        klass.outline_color = data["outline_color"]
    if data.get("fill_opacity") is not None:
        klass.fill_opacity = data["fill_opacity"]
    if data.get("sort_order") is not None:
        klass.sort_order = data["sort_order"]
    if body.validation_rules is not None:
        rules = body.validation_rules.model_dump(mode="json")
        await _validate_refs(db, room.id, rules)
        klass.validation_rules = rules
    klass.updated_at = utcnow()
    try:
        await db.flush()
    except IntegrityError:
        await ev.rollback(db)
        raise conflict("duplicate_class", "Another class already has that name.")
    out = class_to_dict(klass)
    await ev.append_event(db, room, "class.updated", {"class": out}, sender=ctx.participant_id)
    await ev.commit_and_publish(db)
    return out


async def delete_class(db: AsyncSession, ctx: SessionContext, class_id: uuid.UUID) -> None:
    room = await ev.lock_room(db, ctx.room_id)
    _require_manage(ctx, room)
    klass = (
        await db.execute(
            select(AnnotationClass).where(
                AnnotationClass.id == class_id, AnnotationClass.room_id == room.id, AnnotationClass.deleted_at.is_(None)
            )
        )
    ).scalar_one_or_none()
    if klass is None:
        raise not_found("Annotation class not found.", "class_not_found")
    in_use = (
        await db.execute(
            select(func.count(Feature.id)).where(Feature.class_id == klass.id, Feature.deleted_at.is_(None))
        )
    ).scalar()
    if in_use:
        raise conflict(
            "class_in_use",
            f"{in_use} annotation(s) still use this class. Reclassify or delete them first.",
            feature_count=in_use,
        )
    klass.deleted_at = utcnow()
    await ev.append_event(db, room, "class.deleted", {"class_id": str(klass.id)}, sender=ctx.participant_id)
    await ev.commit_and_publish(db)
