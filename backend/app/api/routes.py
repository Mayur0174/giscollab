"""Versioned REST API (``/api/v1``)."""
from __future__ import annotations

import uuid
from typing import List, Optional

from fastapi import APIRouter, Body, Depends, Query, Request, Response
from fastapi.responses import JSONResponse
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.errors import bad_request
from app.config import APP_NAME, APP_VERSION, PROTOCOL_VERSION, get_settings
from app.database.session import get_db
from app.schemas.api import (
    ClassCreate,
    ClassOut,
    ClassUpdate,
    EventPage,
    FeatureCreate,
    FeatureDelete,
    FeatureMutationResult,
    FeatureOut,
    FeaturePage,
    FeatureRestore,
    FeatureUpdate,
    HistoryPage,
    HostTransferAccept,
    HostTransferRequest,
    ImportReport,
    ImportRequest,
    KeyRotate,
    LockOut,
    LockRenew,
    RasterUpdate,
    RoomClose,
    RoomCreate,
    RoomCreated,
    RoomDetail,
    RoomJoin,
    RoomJoined,
    RoomLookup,
    RoomPublic,
    RoomUpdate,
)
from app.security.auth import SessionContext, current_session, host_session, room_session
from app.services import classes as class_svc
from app.services import features as feature_svc
from app.services import history as history_svc
from app.services import locks as lock_svc
from app.services import rooms as room_svc
from app.services import transfer as transfer_svc
from app.services.features import _parse_bbox

router = APIRouter(prefix="/api/v1")


def client_ip(request: Request) -> str:
    return request.client.host if request.client else "unknown"


# ------------------------------------------------------------------- server
@router.get("/info", tags=["server"])
async def server_info():
    s = get_settings()
    return {
        "name": APP_NAME,
        "version": APP_VERSION,
        "protocol_version": PROTOCOL_VERSION,
        "limits": {
            "max_participants": s.max_participants_limit,
            "default_max_participants": s.default_max_participants,
            "max_message_bytes": s.ws_max_message_bytes,
            "lock_ttl_seconds": s.lock_ttl_seconds,
            "session_ttl_seconds": s.session_ttl_seconds,
        },
    }


# -------------------------------------------------------------------- rooms
@router.post("/rooms", status_code=201, response_model=RoomCreated, tags=["rooms"])
async def create_room(body: RoomCreate, request: Request, db: AsyncSession = Depends(get_db)):
    return await room_svc.create_room(db, body, client_ip(request))


@router.post("/rooms/lookup", response_model=RoomPublic, tags=["rooms"])
async def lookup_room(body: RoomLookup, request: Request, db: AsyncSession = Depends(get_db)):
    return await room_svc.lookup_room(db, body.room_code, client_ip(request))


@router.post("/rooms/join", response_model=RoomJoined, tags=["rooms"])
async def join_room(body: RoomJoin, request: Request, db: AsyncSession = Depends(get_db)):
    return await room_svc.join_room(db, body, client_ip(request))


@router.post("/rooms/{room_code}/leave", status_code=204, tags=["rooms"])
async def leave_room(ctx: SessionContext = Depends(room_session), db: AsyncSession = Depends(get_db)):
    await room_svc.leave_room(db, ctx)
    return Response(status_code=204)


@router.post("/sessions/refresh", tags=["rooms"])
async def refresh_session(ctx: SessionContext = Depends(current_session), db: AsyncSession = Depends(get_db)):
    return await room_svc.refresh_session(db, ctx)


@router.get("/rooms/{room_code}", response_model=RoomDetail, tags=["rooms"])
async def get_room(ctx: SessionContext = Depends(room_session), db: AsyncSession = Depends(get_db)):
    return await room_svc.get_room(db, ctx)


@router.patch("/rooms/{room_code}", response_model=RoomDetail, tags=["host"])
async def update_room(body: RoomUpdate, ctx: SessionContext = Depends(host_session), db: AsyncSession = Depends(get_db)):
    return await room_svc.update_room(db, ctx, body)


@router.put("/rooms/{room_code}/raster", response_model=RoomDetail, tags=["host"])
async def set_raster(body: RasterUpdate, ctx: SessionContext = Depends(host_session), db: AsyncSession = Depends(get_db)):
    return await room_svc.set_raster(db, ctx, body)


@router.post("/rooms/{room_code}/key", tags=["host"])
async def rotate_key(body: KeyRotate, ctx: SessionContext = Depends(host_session), db: AsyncSession = Depends(get_db)):
    return await room_svc.rotate_key(db, ctx, body)


@router.post("/rooms/{room_code}/close", tags=["host"])
async def close_room(body: RoomClose, ctx: SessionContext = Depends(host_session), db: AsyncSession = Depends(get_db)):
    return await room_svc.close_room(db, ctx, body.archive)


@router.post("/rooms/{room_code}/participants/{participant_id}/remove", status_code=204, tags=["host"])
async def remove_participant(
    participant_id: uuid.UUID, ctx: SessionContext = Depends(host_session), db: AsyncSession = Depends(get_db)
):
    await room_svc.remove_participant(db, ctx, participant_id)
    return Response(status_code=204)


@router.post("/rooms/{room_code}/host/transfer", tags=["host"])
async def offer_host_transfer(
    body: HostTransferRequest, ctx: SessionContext = Depends(host_session), db: AsyncSession = Depends(get_db)
):
    return await room_svc.offer_host_transfer(db, ctx, body.participant_id)


@router.post("/rooms/{room_code}/host/accept", tags=["host"])
async def accept_host_transfer(
    body: HostTransferAccept, ctx: SessionContext = Depends(room_session), db: AsyncSession = Depends(get_db)
):
    return await room_svc.accept_host_transfer(db, ctx, body.transfer_id)


# ------------------------------------------------------------------ classes
@router.get("/rooms/{room_code}/classes", response_model=List[ClassOut], tags=["classes"])
async def list_classes(ctx: SessionContext = Depends(room_session), db: AsyncSession = Depends(get_db)):
    from app.services.serializers import class_to_dict, list_classes

    return [class_to_dict(c) for c in await list_classes(db, ctx.room_id)]


@router.post("/rooms/{room_code}/classes", status_code=201, response_model=ClassOut, tags=["classes"])
async def create_class(body: ClassCreate, ctx: SessionContext = Depends(room_session), db: AsyncSession = Depends(get_db)):
    return await class_svc.create_class(db, ctx, body)


@router.patch("/rooms/{room_code}/classes/{class_id}", response_model=ClassOut, tags=["classes"])
async def update_class(
    class_id: uuid.UUID, body: ClassUpdate, ctx: SessionContext = Depends(room_session), db: AsyncSession = Depends(get_db)
):
    return await class_svc.update_class(db, ctx, class_id, body)


@router.delete("/rooms/{room_code}/classes/{class_id}", status_code=204, tags=["classes"])
async def delete_class(class_id: uuid.UUID, ctx: SessionContext = Depends(room_session), db: AsyncSession = Depends(get_db)):
    await class_svc.delete_class(db, ctx, class_id)
    return Response(status_code=204)


# ----------------------------------------------------------------- features
@router.get("/rooms/{room_code}/features", response_model=FeaturePage, tags=["features"])
async def list_features(
    bbox: Optional[str] = Query(default=None, description="xmin,ymin,xmax,ymax in the project CRS"),
    class_id: Optional[uuid.UUID] = None,
    cursor: Optional[str] = None,
    limit: int = Query(default=2000, ge=1, le=10000),
    include_deleted: bool = False,
    ctx: SessionContext = Depends(room_session),
    db: AsyncSession = Depends(get_db),
):
    return await feature_svc.list_features(db, ctx, bbox, class_id, cursor, limit, include_deleted)


@router.post("/rooms/{room_code}/features", response_model=FeatureMutationResult, status_code=201, tags=["features"])
async def create_feature(body: FeatureCreate, ctx: SessionContext = Depends(room_session), db: AsyncSession = Depends(get_db)):
    status, payload = await feature_svc.create_feature(db, ctx, body)
    return JSONResponse(status_code=status if not payload.get("duplicate") else 200, content=payload)


@router.get("/rooms/{room_code}/features/{feature_id}", response_model=FeatureOut, tags=["features"])
async def get_feature(feature_id: uuid.UUID, ctx: SessionContext = Depends(room_session), db: AsyncSession = Depends(get_db)):
    return await feature_svc.get_feature(db, ctx, feature_id)


@router.patch("/rooms/{room_code}/features/{feature_id}", response_model=FeatureMutationResult, tags=["features"])
async def update_feature(
    feature_id: uuid.UUID, body: FeatureUpdate, ctx: SessionContext = Depends(room_session), db: AsyncSession = Depends(get_db)
):
    status, payload = await feature_svc.update_feature(db, ctx, feature_id, body)
    return JSONResponse(status_code=status, content=payload)


@router.delete("/rooms/{room_code}/features/{feature_id}", response_model=FeatureMutationResult, tags=["features"])
async def delete_feature(
    feature_id: uuid.UUID,
    body: FeatureDelete = Body(...),
    ctx: SessionContext = Depends(room_session),
    db: AsyncSession = Depends(get_db),
):
    status, payload = await feature_svc.delete_feature(db, ctx, feature_id, body)
    return JSONResponse(status_code=status, content=payload)


@router.post("/rooms/{room_code}/features/{feature_id}/restore", response_model=FeatureMutationResult, tags=["features"])
async def restore_feature(
    feature_id: uuid.UUID, body: FeatureRestore, ctx: SessionContext = Depends(room_session), db: AsyncSession = Depends(get_db)
):
    status, payload = await feature_svc.restore_feature(db, ctx, feature_id, body)
    return JSONResponse(status_code=status, content=payload)


# -------------------------------------------------------------------- locks
@router.post("/features/{feature_id}/locks", response_model=LockOut, tags=["locks"])
async def acquire_lock(feature_id: uuid.UUID, ctx: SessionContext = Depends(current_session), db: AsyncSession = Depends(get_db)):
    return await lock_svc.acquire_lock(db, ctx, feature_id)


@router.post("/features/{feature_id}/locks/renew", response_model=LockOut, tags=["locks"])
async def renew_lock(
    feature_id: uuid.UUID, body: LockRenew, ctx: SessionContext = Depends(current_session), db: AsyncSession = Depends(get_db)
):
    return await lock_svc.renew_lock(db, ctx, feature_id, body.lock_token)


@router.delete("/features/{feature_id}/locks", status_code=204, tags=["locks"])
async def release_lock(
    feature_id: uuid.UUID,
    body: LockRenew = Body(...),
    ctx: SessionContext = Depends(current_session),
    db: AsyncSession = Depends(get_db),
):
    await lock_svc.release_lock(db, ctx, feature_id, body.lock_token)
    return Response(status_code=204)


@router.get("/rooms/{room_code}/locks", tags=["locks"])
async def list_locks(ctx: SessionContext = Depends(room_session), db: AsyncSession = Depends(get_db)):
    return await lock_svc.list_locks(db, ctx.room_id)


# ------------------------------------------------------------ history/events
@router.get("/rooms/{room_code}/history", response_model=HistoryPage, tags=["history"])
async def list_history(
    feature_id: Optional[uuid.UUID] = None,
    participant_id: Optional[uuid.UUID] = None,
    class_id: Optional[uuid.UUID] = None,
    operation_type: Optional[str] = Query(default=None, pattern="^(created|modified|deleted|restored|reclassified)$"),
    before: Optional[int] = None,
    limit: int = Query(default=100, ge=1, le=500),
    ctx: SessionContext = Depends(room_session),
    db: AsyncSession = Depends(get_db),
):
    return await history_svc.list_history(db, ctx, feature_id, participant_id, class_id, operation_type, before, limit)


@router.get("/rooms/{room_code}/events", response_model=EventPage, tags=["sync"])
async def list_events(
    after: int = Query(ge=0),
    limit: int = Query(default=1000, ge=1, le=5000),
    ctx: SessionContext = Depends(room_session),
    db: AsyncSession = Depends(get_db),
):
    page = await history_svc.events_after(db, ctx.room_id, after, limit)
    return {
        "events": [{"seq": e["seq"], "type": e["type"], "data": e["data"], "ts": e["ts"]} for e in page["events"]],
        "revision": page["revision"],
    }


# ------------------------------------------------------------ import/export
@router.get("/rooms/{room_code}/export", tags=["export"])
async def export_room(
    format: str = Query(default="geojson", pattern="^geojson$"),
    crs: str = Query(default="EPSG:4326"),
    class_ids: Optional[str] = Query(default=None, description="comma separated class IDs"),
    bbox: Optional[str] = Query(default=None, description="xmin,ymin,xmax,ymax in the project CRS"),
    feature_ids: Optional[str] = Query(default=None, description="comma separated feature IDs"),
    ctx: SessionContext = Depends(room_session),
    db: AsyncSession = Depends(get_db),
):
    def uuids(v: Optional[str]) -> Optional[List[uuid.UUID]]:
        if not v:
            return None
        try:
            return [uuid.UUID(x.strip()) for x in v.split(",") if x.strip()]
        except ValueError:
            raise bad_request("invalid_ids", "Invalid ID list.")

    fc = await transfer_svc.export_geojson(db, ctx, crs, uuids(class_ids), _parse_bbox(bbox), uuids(feature_ids))
    return JSONResponse(
        content=fc,
        media_type="application/geo+json",
        headers={"Content-Disposition": f'attachment; filename="qgis-collab-{ctx.room_code}.geojson"'},
    )


@router.post("/rooms/{room_code}/import", response_model=ImportReport, tags=["import"])
async def import_features(body: ImportRequest, ctx: SessionContext = Depends(room_session), db: AsyncSession = Depends(get_db)):
    return await transfer_svc.import_features(db, ctx, body)
