"""Authoritative feature mutations: create, update, delete, restore.

Every mutation:

1. checks the idempotency ledger (``operations``) for the client's
   operation ID and replays the stored response for retries;
2. locks the room row (serialising writes, allocating revisions);
3. enforces permissions, feature locks and optimistic version checks;
4. validates geometry in PostGIS;
5. writes the feature, a history row, a sequenced room event and the
   operation record in one transaction;
6. publishes the committed event to connected clients after commit.
"""
from __future__ import annotations

import json
import logging
import uuid
from typing import Any, Dict, List, Optional, Tuple

from sqlalchemy import insert, select, text
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.errors import AppError, bad_request, conflict, forbidden, gone, not_found
from app.models.base import utcnow
from app.models.tables import (
    AnnotationClass,
    AnnotationHistory,
    Feature,
    FeatureLock,
    Operation,
    Room,
)
from app.schemas.api import FeatureCreate, FeatureDelete, FeatureRestore, FeatureUpdate
from app.security.auth import SessionContext
from app.security.keys import tokens_equal
from app.services import events as ev
from app.services.geometry import raise_if_invalid, room_settings, validate_geometry
from app.services.serializers import FEATURE_SELECT, feature_row_to_dict, load_feature

log = logging.getLogger("collab.features")


# ---------------------------------------------------------------- idempotency
async def _replay(db: AsyncSession, ctx: SessionContext, op_id: uuid.UUID) -> Optional[Tuple[int, Dict[str, Any]]]:
    op = (
        await db.execute(
            select(Operation).where(Operation.room_id == ctx.room_id, Operation.operation_id == op_id)
        )
    ).scalar_one_or_none()
    if op is None:
        return None
    if op.participant_id is not None and op.participant_id != ctx.participant_id:
        raise conflict("operation_id_conflict", "This operation ID was already used by another participant.")
    response = dict(op.response)
    response["duplicate"] = True
    return op.status_code, response


async def _run_idempotent(db: AsyncSession, ctx: SessionContext, op_id: uuid.UUID, op_type: str, fn) -> Tuple[int, Dict[str, Any]]:
    replay = await _replay(db, ctx, op_id)
    if replay is not None:
        await db.rollback()
        return replay
    try:
        status, response = await fn()
        db.add(
            Operation(
                room_id=ctx.room_id,
                operation_id=op_id,
                operation_type=op_type,
                participant_id=ctx.participant_id,
                status_code=status,
                response=response,
                created_at=utcnow(),
            )
        )
        await ev.commit_and_publish(db)
        return status, response
    except IntegrityError:
        await ev.rollback(db)
        replay = await _replay(db, ctx, op_id)
        if replay is not None:
            return replay
        raise
    except BaseException:
        await ev.rollback(db)
        raise


# -------------------------------------------------------------------- helpers
async def _get_class(db: AsyncSession, room_id: uuid.UUID, class_id: uuid.UUID) -> AnnotationClass:
    klass = (
        await db.execute(
            select(AnnotationClass).where(
                AnnotationClass.id == class_id,
                AnnotationClass.room_id == room_id,
                AnnotationClass.deleted_at.is_(None),
            )
        )
    ).scalar_one_or_none()
    if klass is None:
        raise bad_request("unknown_class", "The selected annotation class does not exist in this room.")
    return klass


async def _lock_feature(db: AsyncSession, room_id: uuid.UUID, feature_id: uuid.UUID) -> Feature:
    feature = (
        await db.execute(
            select(Feature).where(Feature.id == feature_id, Feature.room_id == room_id).with_for_update()
        )
    ).scalar_one_or_none()
    if feature is None:
        raise not_found("Annotation not found.", "feature_not_found")
    return feature


async def _feature_geojson(db: AsyncSession, feature_id: uuid.UUID) -> Dict[str, Any]:
    gj = (
        await db.execute(text("SELECT ST_AsGeoJSON(geom, 15, 0) FROM features WHERE id = :id"), {"id": feature_id})
    ).scalar()
    return json.loads(gj)


async def check_write_lock(
    db: AsyncSession, ctx: SessionContext, feature_id: uuid.UUID, lock_token: Optional[str]
) -> Optional[FeatureLock]:
    """Enforce feature locks for a write.  Returns the caller's lock, if any."""
    lock = (
        await db.execute(
            select(FeatureLock).where(FeatureLock.feature_id == feature_id).with_for_update()
        )
    ).scalar_one_or_none()
    now = utcnow()
    if lock is not None and lock.expires_at <= now:
        await db.delete(lock)
        await db.flush()
        lock = None
    if lock is None:
        if lock_token:
            raise gone("lock_expired", "Your editing lock expired. Re-open the feature for editing.")
        return None
    if lock.owner_session_id != ctx.session_id:
        holder = (
            await db.execute(text("SELECT display_name FROM participants WHERE id = :id"), {"id": lock.owner_participant_id})
        ).scalar()
        raise AppError(
            423,
            "feature_locked",
            f"{holder or 'Another participant'} is currently editing this annotation.",
            {"owner_participant_id": str(lock.owner_participant_id), "owner_display_name": holder,
             "expires_at": lock.expires_at.isoformat()},
        )
    if lock_token and not tokens_equal(lock_token, lock.lock_token_hash):
        raise forbidden("The lock token is not valid for this feature.", "invalid_lock_token")
    return lock


def _check_permission(ctx: SessionContext, room: Room, feature: Feature, action: str) -> None:
    if ctx.is_host or feature.created_by == ctx.participant_id:
        return
    perms = room_settings(room).permissions
    allowed = {"edit": perms.edit_others, "delete": perms.delete_others, "restore": perms.restore_history}[action]
    if not allowed:
        raise forbidden(
            f"The host does not allow participants to {action} annotations created by others.",
            "permission_denied",
        )


async def _history(
    db: AsyncSession,
    ctx: SessionContext,
    feature: Feature,
    op_id: uuid.UUID,
    op_type: str,
    revision: int,
    prev_geom: Optional[str],
    new_geom: Optional[str],
    prev_attrs: Optional[Dict[str, Any]],
    new_attrs: Optional[Dict[str, Any]],
    prev_class: Optional[uuid.UUID],
    new_class: Optional[uuid.UUID],
    srid: int,
) -> None:
    def geom_expr(gj: Optional[str]):
        if gj is None:
            return None
        return text_geom(gj, srid)

    await db.execute(
        insert(AnnotationHistory).values(
            room_id=ctx.room_id,
            feature_id=feature.id,
            operation_id=op_id,
            operation_type=op_type,
            previous_geometry=geom_expr(prev_geom),
            new_geometry=geom_expr(new_geom),
            previous_attributes=prev_attrs,
            new_attributes=new_attrs,
            previous_class_id=prev_class,
            new_class_id=new_class,
            participant_id=ctx.participant_id,
            session_id=ctx.session_id,
            created_at=utcnow(),
            revision=revision,
            feature_version=feature.version,
        )
    )


def text_geom(gj: str, srid: int):
    from sqlalchemy import func, literal

    return func.ST_SetSRID(func.ST_GeomFromGeoJSON(literal(gj)), srid)


def _mutation_response(feature: Dict[str, Any], revision: int, op_id: uuid.UUID) -> Dict[str, Any]:
    return {"feature": feature, "revision": revision, "operation_id": str(op_id), "duplicate": False}


# --------------------------------------------------------------------- create
async def create_feature(db: AsyncSession, ctx: SessionContext, body: FeatureCreate) -> Tuple[int, Dict[str, Any]]:
    async def run():
        room = await ev.lock_room(db, ctx.room_id)
        klass = await _get_class(db, room.id, body.class_id)
        result = await validate_geometry(db, room, klass, body.geometry.to_geojson())
        raise_if_invalid(result)
        now = utcnow()
        fid = uuid.uuid4()
        await db.execute(
            insert(Feature).values(
                id=fid,
                room_id=room.id,
                class_id=klass.id,
                geom=text_geom(result.geojson, room.srid),
                attributes=body.attributes,
                version=1,
                created_by=ctx.participant_id,
                updated_by=ctx.participant_id,
                created_session_id=ctx.session_id,
                updated_session_id=ctx.session_id,
                created_at=now,
                updated_at=now,
                last_revision=0,
            )
        )
        feature = (await db.execute(select(Feature).where(Feature.id == fid))).scalar_one()
        out = await load_feature(db, fid)
        envelope = await ev.append_event(
            db, room, "feature.created",
            {"feature": out, "drawing_id": str(body.drawing_id) if body.drawing_id else None,
             "operation_id": str(body.operation_id)},
            sender=ctx.participant_id,
        )
        revision = envelope["seq"]
        feature.last_revision = revision
        out["revision"] = revision
        envelope["data"]["feature"]["revision"] = revision
        await _history(db, ctx, feature, body.operation_id, "created", revision, None, result.geojson,
                       None, body.attributes, None, klass.id, room.srid)
        await db.flush()
        return 201, _mutation_response(out, revision, body.operation_id)

    return await _run_idempotent(db, ctx, body.operation_id, "create", run)


# --------------------------------------------------------------------- update
async def update_feature(
    db: AsyncSession, ctx: SessionContext, feature_id: uuid.UUID, body: FeatureUpdate
) -> Tuple[int, Dict[str, Any]]:
    if body.geometry is None and body.class_id is None and body.attributes is None:
        raise bad_request("empty_update", "Nothing to update.")

    async def run():
        room = await ev.lock_room(db, ctx.room_id)
        feature = await _lock_feature(db, room.id, feature_id)
        if feature.deleted_at is not None:
            raise gone("feature_deleted", "This annotation has been deleted.", feature_id=str(feature.id))
        lock = await check_write_lock(db, ctx, feature.id, body.lock_token)
        _check_permission(ctx, room, feature, "edit")
        if feature.version != body.expected_version:
            current = await load_feature(db, feature.id)
            raise conflict(
                "version_conflict",
                "This annotation was changed by someone else. Review the latest version before saving.",
                current=current, expected_version=body.expected_version,
            )
        prev_geom = (
            await db.execute(text("SELECT ST_AsGeoJSON(geom, 15, 0) FROM features WHERE id = :id"), {"id": feature.id})
        ).scalar()
        prev_attrs = dict(feature.attributes or {})
        prev_class = feature.class_id

        new_class_id = body.class_id or feature.class_id
        klass = await _get_class(db, room.id, new_class_id)
        geom_changed = body.geometry is not None
        class_changed = new_class_id != feature.class_id
        new_geom = prev_geom
        if geom_changed or class_changed:
            source = body.geometry.to_geojson() if geom_changed else json.loads(prev_geom)
            result = await validate_geometry(db, room, klass, source, exclude_feature_id=feature.id)
            raise_if_invalid(result)
            new_geom = result.geojson
            if geom_changed:
                await db.execute(
                    Feature.__table__.update()
                    .where(Feature.id == feature.id)
                    .values(geom=text_geom(new_geom, room.srid))
                )
        new_attrs = body.attributes if body.attributes is not None else prev_attrs

        feature.class_id = new_class_id
        feature.attributes = new_attrs
        feature.version += 1
        feature.updated_by = ctx.participant_id
        feature.updated_session_id = ctx.session_id
        feature.updated_at = utcnow()
        await db.flush()
        out = await load_feature(db, feature.id)
        envelope = await ev.append_event(
            db, room, "feature.updated",
            {"feature": out, "operation_id": str(body.operation_id),
             "previous_version": body.expected_version},
            sender=ctx.participant_id,
        )
        revision = envelope["seq"]
        feature.last_revision = revision
        out["revision"] = revision
        envelope["data"]["feature"]["revision"] = revision
        op_type = "reclassified" if class_changed and not geom_changed else "modified"
        await _history(db, ctx, feature, body.operation_id, op_type, revision, prev_geom,
                       new_geom if geom_changed else prev_geom, prev_attrs, new_attrs, prev_class,
                       new_class_id, room.srid)
        if lock is not None and body.release_lock:
            await db.delete(lock)
            ev.queue_ephemeral(db, room.id, ev.make_envelope(
                "feature.unlocked", room.room_code,
                {"feature_id": str(feature.id), "participant_id": str(ctx.participant_id), "reason": "committed"},
                sender=ctx.participant_id))
            from app.websocket.hub import hub

            hub.forget_lock(room.id, feature.id)
        await db.flush()
        return 200, _mutation_response(out, revision, body.operation_id)

    return await _run_idempotent(db, ctx, body.operation_id, "update", run)


# --------------------------------------------------------------------- delete
async def delete_feature(
    db: AsyncSession, ctx: SessionContext, feature_id: uuid.UUID, body: FeatureDelete
) -> Tuple[int, Dict[str, Any]]:
    async def run():
        room = await ev.lock_room(db, ctx.room_id)
        feature = await _lock_feature(db, room.id, feature_id)
        if feature.deleted_at is not None:
            raise gone("feature_deleted", "This annotation has already been deleted.", feature_id=str(feature.id))
        lock = await check_write_lock(db, ctx, feature.id, body.lock_token)
        _check_permission(ctx, room, feature, "delete")
        if feature.version != body.expected_version:
            current = await load_feature(db, feature.id)
            raise conflict(
                "version_conflict",
                "This annotation was changed by someone else since you last saw it.",
                current=current, expected_version=body.expected_version,
            )
        prev_geom = (
            await db.execute(text("SELECT ST_AsGeoJSON(geom, 15, 0) FROM features WHERE id = :id"), {"id": feature.id})
        ).scalar()
        now = utcnow()
        feature.deleted_at = now
        feature.deleted_by = ctx.participant_id
        feature.version += 1
        feature.updated_by = ctx.participant_id
        feature.updated_session_id = ctx.session_id
        feature.updated_at = now
        await db.flush()
        out = await load_feature(db, feature.id)
        envelope = await ev.append_event(
            db, room, "feature.deleted",
            {"feature_id": str(feature.id), "version": feature.version, "class_id": str(feature.class_id),
             "operation_id": str(body.operation_id), "feature": out},
            sender=ctx.participant_id,
        )
        revision = envelope["seq"]
        feature.last_revision = revision
        out["revision"] = revision
        await _history(db, ctx, feature, body.operation_id, "deleted", revision, prev_geom, None,
                       dict(feature.attributes or {}), None, feature.class_id, None, room.srid)
        if lock is not None:
            await db.delete(lock)
            from app.websocket.hub import hub

            hub.forget_lock(room.id, feature.id)
        await db.flush()
        return 200, _mutation_response(out, revision, body.operation_id)

    return await _run_idempotent(db, ctx, body.operation_id, "delete", run)


# -------------------------------------------------------------------- restore
async def restore_feature(
    db: AsyncSession, ctx: SessionContext, feature_id: uuid.UUID, body: FeatureRestore
) -> Tuple[int, Dict[str, Any]]:
    """Undelete a feature and/or restore it to a historical state.

    Restoration never rewrites history: it creates a new audited revision.
    """

    async def run():
        room = await ev.lock_room(db, ctx.room_id)
        feature = await _lock_feature(db, room.id, feature_id)
        await check_write_lock(db, ctx, feature.id, None)
        _check_permission(ctx, room, feature, "restore")
        if feature.version != body.expected_version:
            current = await load_feature(db, feature.id)
            raise conflict(
                "version_conflict",
                "This annotation was changed by someone else since you last saw it.",
                current=current, expected_version=body.expected_version,
            )
        prev_geom = (
            await db.execute(text("SELECT ST_AsGeoJSON(geom, 15, 0) FROM features WHERE id = :id"), {"id": feature.id})
        ).scalar()
        prev_attrs = dict(feature.attributes or {})
        prev_class = feature.class_id
        was_deleted = feature.deleted_at is not None

        target_geom = prev_geom
        target_attrs = prev_attrs
        target_class = feature.class_id
        if body.history_id is not None:
            h = (
                await db.execute(
                    text(
                        "SELECT ST_AsGeoJSON(COALESCE(new_geometry, previous_geometry), 15, 0) AS g, "
                        "COALESCE(new_attributes, previous_attributes) AS a, "
                        "COALESCE(new_class_id, previous_class_id) AS c "
                        "FROM annotation_history WHERE id = :id AND feature_id = :fid AND room_id = :rid"
                    ),
                    {"id": body.history_id, "fid": feature.id, "rid": room.id},
                )
            ).mappings().first()
            if h is None:
                raise not_found("History entry not found for this annotation.", "history_not_found")
            target_geom, target_attrs, target_class = h["g"], h["a"] or {}, h["c"] or feature.class_id
        elif not was_deleted:
            raise bad_request("nothing_to_restore", "The annotation is not deleted; choose a history entry to restore.")

        klass = await _get_class(db, room.id, target_class)
        result = await validate_geometry(db, room, klass, json.loads(target_geom), exclude_feature_id=feature.id)
        raise_if_invalid(result)
        await db.execute(
            Feature.__table__.update().where(Feature.id == feature.id).values(geom=text_geom(result.geojson, room.srid))
        )
        feature.deleted_at = None
        feature.deleted_by = None
        feature.class_id = target_class
        feature.attributes = target_attrs
        feature.version += 1
        feature.updated_by = ctx.participant_id
        feature.updated_session_id = ctx.session_id
        feature.updated_at = utcnow()
        await db.flush()
        out = await load_feature(db, feature.id)
        envelope = await ev.append_event(
            db, room, "feature.created" if was_deleted else "feature.updated",
            {"feature": out, "operation_id": str(body.operation_id), "restored": True},
            sender=ctx.participant_id,
        )
        revision = envelope["seq"]
        feature.last_revision = revision
        out["revision"] = revision
        envelope["data"]["feature"]["revision"] = revision
        await _history(db, ctx, feature, body.operation_id, "restored", revision,
                       None if was_deleted else prev_geom, result.geojson,
                       None if was_deleted else prev_attrs, target_attrs,
                       None if was_deleted else prev_class, target_class, room.srid)
        await db.flush()
        return 200, _mutation_response(out, revision, body.operation_id)

    return await _run_idempotent(db, ctx, body.operation_id, "restore", run)


# ---------------------------------------------------------------------- reads
def _parse_bbox(bbox: Optional[str]) -> Optional[List[float]]:
    if not bbox:
        return None
    try:
        vals = [float(v) for v in bbox.split(",")]
    except ValueError:
        raise bad_request("invalid_bbox", "bbox must be 'xmin,ymin,xmax,ymax'.")
    if len(vals) != 4 or vals[0] > vals[2] or vals[1] > vals[3]:
        raise bad_request("invalid_bbox", "bbox must be 'xmin,ymin,xmax,ymax'.")
    return vals


async def list_features(
    db: AsyncSession,
    ctx: SessionContext,
    bbox: Optional[str],
    class_id: Optional[uuid.UUID],
    cursor: Optional[str],
    limit: int,
    include_deleted: bool = False,
) -> Dict[str, Any]:
    await db.connection(execution_options={"isolation_level": "REPEATABLE READ"})
    room = (await db.execute(select(Room).where(Room.id == ctx.room_id))).scalar_one()
    where = ["f.room_id = :room_id"]
    params: Dict[str, Any] = {"room_id": room.id, "limit": limit + 1, "srid": room.srid}
    if not include_deleted:
        where.append("f.deleted_at IS NULL")
    box = _parse_bbox(bbox)
    if box:
        where.append("f.geom && ST_MakeEnvelope(:xmin, :ymin, :xmax, :ymax, :srid)")
        params.update(xmin=box[0], ymin=box[1], xmax=box[2], ymax=box[3])
    if class_id:
        where.append("f.class_id = :class_id")
        params["class_id"] = class_id
    if cursor:
        try:
            params["cursor"] = uuid.UUID(cursor)
        except ValueError:
            raise bad_request("invalid_cursor", "Invalid page cursor.")
        where.append("f.id > :cursor")
    sql = FEATURE_SELECT + " WHERE " + " AND ".join(where) + " ORDER BY f.id LIMIT :limit"
    rows = (await db.execute(text(sql), params)).all()
    feats = [feature_row_to_dict(r) for r in rows[:limit]]
    next_cursor = feats[-1]["id"] if len(rows) > limit else None
    revision = room.last_sequence
    await db.commit()
    return {"features": feats, "revision": revision, "next_cursor": next_cursor, "srid": room.srid}


async def get_feature(db: AsyncSession, ctx: SessionContext, feature_id: uuid.UUID) -> Dict[str, Any]:
    out = await load_feature(db, feature_id)
    if out is None:
        raise not_found("Annotation not found.", "feature_not_found")
    room_id = (await db.execute(select(Feature.room_id).where(Feature.id == feature_id))).scalar()
    if room_id != ctx.room_id:
        raise not_found("Annotation not found.", "feature_not_found")
    return out
