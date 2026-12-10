"""GeoJSON import and export."""
from __future__ import annotations

import json
import uuid
from typing import Any, Dict, List, Optional

from sqlalchemy import insert, select, text
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.errors import bad_request, forbidden
from app.config import get_settings
from app.models.base import utcnow
from app.models.tables import AnnotationClass, Feature, Operation, Room
from app.schemas.api import ImportRequest
from app.security.auth import SessionContext
from app.services import events as ev
from app.services.features import _history, _replay, text_geom
from app.services.geometry import room_settings, srid_exists, validate_geometry
from app.services.serializers import load_feature

BULK_EVENT_THRESHOLD = 200

_TRANSFORM_SQL = text(
    "SELECT ST_AsGeoJSON(ST_Transform(ST_SetSRID(ST_Force2D(ST_GeomFromGeoJSON(:gj)), CAST(:src AS integer)), CAST(:dst AS integer)), 15, 0)"
)

_DUPLICATE_SQL = text(
    """
    WITH g AS (SELECT ST_SetSRID(ST_GeomFromGeoJSON(:gj), :srid) AS g)
    SELECT f.id::text FROM features f, g
    WHERE f.room_id = :rid AND f.deleted_at IS NULL AND f.class_id = :cid
      AND f.geom && g.g
      AND (ST_Equals(f.geom, g.g)
           OR ST_Area(ST_SymDifference(f.geom, g.g)) <= 0.001 * GREATEST(ST_Area(g.g), 1e-12))
    LIMIT 1
    """
)


async def import_features(db: AsyncSession, ctx: SessionContext, body: ImportRequest) -> Dict[str, Any]:
    s = get_settings()
    if len(body.features) > s.max_import_features:
        raise bad_request("too_many_features", f"Imports are limited to {s.max_import_features} features.")
    if not body.dry_run:
        replay = await _replay(db, ctx, body.operation_id)
        if replay is not None:
            await db.rollback()
            return replay[1]

    room = await ev.lock_room(db, ctx.room_id)
    if not ctx.is_host and not room_settings(room).permissions.import_features:
        raise forbidden("The host has not allowed participants to import annotations.", "permission_denied")
    if not await srid_exists(db, body.source_srid):
        raise bad_request("unknown_crs", f"EPSG:{body.source_srid} is not known to the server.")

    classes = {
        c.id: c
        for c in (
            await db.execute(
                select(AnnotationClass).where(AnnotationClass.room_id == room.id, AnnotationClass.deleted_at.is_(None))
            )
        ).scalars()
    }
    invalid: List[Dict[str, Any]] = []
    duplicates: List[Dict[str, Any]] = []
    created: List[Dict[str, Any]] = []
    now = utcnow()

    for idx, item in enumerate(body.features):
        klass = classes.get(item.class_id)
        if klass is None:
            invalid.append({"index": idx, "source_id": item.source_id, "code": "unknown_class",
                            "message": "Mapped class does not exist."})
            continue
        gj = json.dumps(item.geometry.to_geojson())
        try:
            async with db.begin_nested():
                if body.source_srid != room.srid:
                    gj = (await db.execute(_TRANSFORM_SQL, {"gj": gj, "src": body.source_srid, "dst": room.srid})).scalar()
        except Exception:
            invalid.append({"index": idx, "source_id": item.source_id, "code": "transform_failed",
                            "message": "Coordinates could not be transformed to the project CRS."})
            continue
        result = await validate_geometry(db, room, klass, json.loads(gj))
        if not result.ok:
            first = result.issues[0]
            invalid.append({"index": idx, "source_id": item.source_id, "code": first.code, "message": first.message})
            continue
        dup = (await db.execute(_DUPLICATE_SQL, {"gj": result.geojson, "srid": room.srid, "rid": room.id, "cid": klass.id})).scalar()
        if dup:
            duplicates.append({"index": idx, "source_id": item.source_id, "code": "duplicate",
                               "message": f"Matches existing annotation {dup}."})
            if body.skip_duplicates:
                continue
        attrs = dict(item.attributes)
        if body.source_name:
            attrs.setdefault("import_source", body.source_name)
        if item.source_id:
            attrs.setdefault("import_source_id", item.source_id)
        fid = uuid.uuid4()
        await db.execute(
            insert(Feature).values(
                id=fid, room_id=room.id, class_id=klass.id, geom=text_geom(result.geojson, room.srid),
                attributes=attrs, version=1, created_by=ctx.participant_id, updated_by=ctx.participant_id,
                created_session_id=ctx.session_id, updated_session_id=ctx.session_id,
                created_at=now, updated_at=now, last_revision=0,
            )
        )
        created.append({"id": fid, "geojson": result.geojson, "attrs": attrs, "class_id": klass.id})

    report: Dict[str, Any] = {
        "total": len(body.features),
        "valid": len(body.features) - len(invalid),
        "invalid": invalid,
        "duplicates": duplicates,
        "imported": 0,
        "dry_run": body.dry_run,
        "revision": None,
    }
    if body.dry_run or (invalid and not body.skip_invalid) or not created:
        await ev.rollback(db)
        if not body.dry_run and invalid and not body.skip_invalid:
            report["error"] = "Import aborted: some features are invalid. Fix them or choose to skip invalid features."
        return report

    bulk = len(created) > BULK_EVENT_THRESHOLD
    last_rev = None
    for c in created:
        feature = (await db.execute(select(Feature).where(Feature.id == c["id"]))).scalar_one()
        if bulk:
            room.last_sequence = int(room.last_sequence)  # revision assigned below
        else:
            out = await load_feature(db, c["id"])
            env = await ev.append_event(
                db, room, "feature.created",
                {"feature": out, "operation_id": str(body.operation_id), "imported": True},
                sender=ctx.participant_id,
            )
            env["data"]["feature"]["revision"] = env["seq"]
            feature.last_revision = env["seq"]
            last_rev = env["seq"]
        await _history(db, ctx, feature, body.operation_id, "created", last_rev or room.last_sequence + 1,
                       None, c["geojson"], None, c["attrs"], None, c["class_id"], room.srid)
    if bulk:
        env = await ev.append_event(
            db, room, "features.bulk_imported",
            {"count": len(created), "operation_id": str(body.operation_id)},
            sender=ctx.participant_id,
        )
        last_rev = env["seq"]
        await db.execute(
            Feature.__table__.update()
            .where(Feature.id.in_([c["id"] for c in created]))
            .values(last_revision=last_rev)
        )
    report["imported"] = len(created)
    report["revision"] = last_rev
    db.add(
        Operation(
            room_id=room.id, operation_id=body.operation_id, operation_type="import",
            participant_id=ctx.participant_id, status_code=200, response=report, created_at=utcnow(),
        )
    )
    await ev.commit_and_publish(db)
    return report


_RESERVED = {"id", "class_id", "class_name", "version", "created_by", "updated_by", "created_at", "updated_at"}


async def export_geojson(
    db: AsyncSession,
    ctx: SessionContext,
    crs: str,
    class_ids: Optional[List[uuid.UUID]],
    bbox: Optional[List[float]],
    feature_ids: Optional[List[uuid.UUID]],
) -> Dict[str, Any]:
    room = (await db.execute(select(Room).where(Room.id == ctx.room_id))).scalar_one()
    if not ctx.is_host and not room_settings(room).permissions.export:
        raise forbidden("The host has not allowed participants to export annotations.", "permission_denied")
    if crs not in ("EPSG:4326", "project"):
        raise bad_request("invalid_crs", "crs must be 'EPSG:4326' or 'project'.")
    out_srid = 4326 if crs == "EPSG:4326" else room.srid
    where = ["f.room_id = :rid", "f.deleted_at IS NULL"]
    params: Dict[str, Any] = {"rid": room.id, "out": out_srid, "srid": room.srid}
    if class_ids:
        where.append("f.class_id = ANY(:cids)")
        params["cids"] = class_ids
    if feature_ids:
        where.append("f.id = ANY(:fids)")
        params["fids"] = feature_ids
    if bbox:
        where.append("ST_Intersects(f.geom, ST_MakeEnvelope(:x0, :y0, :x1, :y1, :srid))")
        params.update(x0=bbox[0], y0=bbox[1], x1=bbox[2], y1=bbox[3])
    geom_expr = "f.geom" if out_srid == room.srid else "ST_Transform(f.geom, CAST(:out AS integer))"
    sql = f"""
        SELECT f.id, f.class_id, c.name, ST_AsGeoJSON({geom_expr}, 15, 0), f.attributes, f.version,
               pc.display_name, pu.display_name, f.created_at, f.updated_at
        FROM features f
        JOIN annotation_classes c ON c.id = f.class_id
        LEFT JOIN participants pc ON pc.id = f.created_by
        LEFT JOIN participants pu ON pu.id = f.updated_by
        WHERE {' AND '.join(where)}
        ORDER BY f.created_at, f.id
    """
    rows = (await db.execute(text(sql), params)).all()
    features = []
    for r in rows:
        props: Dict[str, Any] = {
            "id": str(r[0]),
            "class_id": str(r[1]),
            "class_name": r[2],
            "version": r[5],
            "created_by": r[6],
            "updated_by": r[7],
            "created_at": r[8].isoformat(),
            "updated_at": r[9].isoformat(),
        }
        for k, v in (r[4] or {}).items():
            props[("attr_" + k) if k in _RESERVED else k] = v
        features.append({"type": "Feature", "id": str(r[0]), "geometry": json.loads(r[3]), "properties": props})
    fc: Dict[str, Any] = {
        "type": "FeatureCollection",
        "name": room.project_name,
        "features": features,
        "qgis_collab": {
            "room_code": room.room_code,
            "project_name": room.project_name,
            "project_crs": room.project_crs,
            "revision": room.last_sequence,
            "exported_at": utcnow().isoformat(),
            "feature_count": len(features),
        },
    }
    if out_srid != 4326:
        fc["crs"] = {"type": "name", "properties": {"name": f"urn:ogc:def:crs:EPSG::{out_srid}"}}
    return fc
