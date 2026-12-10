"""ORM models for the QGIS Collab schema.

The schema itself is created by Alembic migrations (``backend/migrations``);
these classes mirror it for querying.
"""
from __future__ import annotations

import uuid
from datetime import datetime
from typing import Optional

from sqlalchemy import (
    BigInteger,
    Boolean,
    CheckConstraint,
    Float,
    ForeignKey,
    Index,
    Integer,
    String,
    Text,
    UniqueConstraint,
    text,
)
from sqlalchemy.dialects.postgresql import JSONB, UUID
from sqlalchemy.orm import Mapped, deferred, mapped_column

from app.models.base import Base, Geometry, TZDateTime, new_uuid, utcnow

ROOM_STATUSES = ("open", "locked", "closed", "archived")
ROLES = ("host", "participant")
HISTORY_OPERATIONS = ("created", "modified", "deleted", "restored", "reclassified")


class Room(Base):
    __tablename__ = "rooms"
    __table_args__ = (
        CheckConstraint("room_code ~ '^[0-9]{5}$'", name="room_code_format"),
        CheckConstraint("status IN ('open','locked','closed','archived')", name="status_valid"),
        CheckConstraint("max_participants >= 1", name="max_participants_positive"),
    )

    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=new_uuid)
    room_code: Mapped[str] = mapped_column(String(5), unique=True, nullable=False)
    project_name: Mapped[str] = mapped_column(String(120), nullable=False)
    secret_key_hash: Mapped[str] = mapped_column(Text, nullable=False)
    host_token_hash: Mapped[str] = mapped_column(Text, nullable=False)
    key_version: Mapped[int] = mapped_column(Integer, nullable=False, default=1)
    created_at: Mapped[datetime] = mapped_column(TZDateTime, nullable=False, default=utcnow)
    updated_at: Mapped[datetime] = mapped_column(TZDateTime, nullable=False, default=utcnow, onupdate=utcnow)
    status: Mapped[str] = mapped_column(String(16), nullable=False, default="open")
    max_participants: Mapped[int] = mapped_column(Integer, nullable=False, default=5)
    project_crs: Mapped[str] = mapped_column(String(32), nullable=False)
    srid: Mapped[int] = mapped_column(Integer, nullable=False)
    project_settings: Mapped[dict] = mapped_column(JSONB, nullable=False, default=dict)
    last_sequence: Mapped[int] = mapped_column(BigInteger, nullable=False, default=0)


class Participant(Base):
    __tablename__ = "participants"
    __table_args__ = (
        CheckConstraint("role IN ('host','participant')", name="role_valid"),
        CheckConstraint(
            "connection_status IN ('online','offline','removed')", name="connection_status_valid"
        ),
        Index("ix_participants_room_client", "room_id", "client_id", unique=True,
              postgresql_where=text("client_id IS NOT NULL")),
    )

    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=new_uuid)
    room_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), ForeignKey("rooms.id", ondelete="CASCADE"), nullable=False, index=True
    )
    display_name: Mapped[str] = mapped_column(String(60), nullable=False)
    client_id: Mapped[Optional[str]] = mapped_column(String(64), nullable=True)
    session_id: Mapped[Optional[uuid.UUID]] = mapped_column(UUID(as_uuid=True), nullable=True)
    role: Mapped[str] = mapped_column(String(16), nullable=False, default="participant")
    color: Mapped[str] = mapped_column(String(7), nullable=False, default="#1f77b4")
    joined_at: Mapped[datetime] = mapped_column(TZDateTime, nullable=False, default=utcnow)
    last_seen_at: Mapped[datetime] = mapped_column(TZDateTime, nullable=False, default=utcnow)
    connection_status: Mapped[str] = mapped_column(String(16), nullable=False, default="offline")


class Session(Base):
    __tablename__ = "sessions"

    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=new_uuid)
    room_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), ForeignKey("rooms.id", ondelete="CASCADE"), nullable=False, index=True
    )
    participant_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), ForeignKey("participants.id", ondelete="CASCADE"), nullable=False, index=True
    )
    token_hash: Mapped[str] = mapped_column(String(64), nullable=False, unique=True)
    created_at: Mapped[datetime] = mapped_column(TZDateTime, nullable=False, default=utcnow)
    expires_at: Mapped[datetime] = mapped_column(TZDateTime, nullable=False)
    revoked_at: Mapped[Optional[datetime]] = mapped_column(TZDateTime, nullable=True)
    last_used_at: Mapped[Optional[datetime]] = mapped_column(TZDateTime, nullable=True)


class AnnotationClass(Base):
    __tablename__ = "annotation_classes"
    __table_args__ = (
        Index("ix_annotation_classes_room_name", "room_id", text("lower(name)"), unique=True,
              postgresql_where=text("deleted_at IS NULL")),
        CheckConstraint("geometry_type IN ('Polygon')", name="geometry_type_valid"),
        CheckConstraint("fill_opacity >= 0 AND fill_opacity <= 1", name="fill_opacity_range"),
    )

    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=new_uuid)
    room_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), ForeignKey("rooms.id", ondelete="CASCADE"), nullable=False, index=True
    )
    name: Mapped[str] = mapped_column(String(80), nullable=False)
    color: Mapped[str] = mapped_column(String(9), nullable=False)
    fill_opacity: Mapped[float] = mapped_column(Float, nullable=False, default=0.35)
    outline_color: Mapped[str] = mapped_column(String(9), nullable=False)
    geometry_type: Mapped[str] = mapped_column(String(16), nullable=False, default="Polygon")
    validation_rules: Mapped[dict] = mapped_column(JSONB, nullable=False, default=dict)
    sort_order: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    created_at: Mapped[datetime] = mapped_column(TZDateTime, nullable=False, default=utcnow)
    updated_at: Mapped[datetime] = mapped_column(TZDateTime, nullable=False, default=utcnow, onupdate=utcnow)
    deleted_at: Mapped[Optional[datetime]] = mapped_column(TZDateTime, nullable=True)


class Feature(Base):
    __tablename__ = "features"
    __table_args__ = (
        Index("ix_features_geom", "geom", postgresql_using="gist"),
        Index("ix_features_room_live", "room_id", postgresql_where=text("deleted_at IS NULL")),
        Index("ix_features_room_revision", "room_id", "last_revision"),
        CheckConstraint("version >= 1", name="version_positive"),
    )

    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=new_uuid)
    room_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), ForeignKey("rooms.id", ondelete="CASCADE"), nullable=False
    )
    class_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), ForeignKey("annotation_classes.id", ondelete="RESTRICT"), nullable=False, index=True
    )
    geom = deferred(mapped_column(Geometry(), nullable=False))
    attributes: Mapped[dict] = mapped_column(JSONB, nullable=False, default=dict)
    version: Mapped[int] = mapped_column(Integer, nullable=False, default=1)
    created_by: Mapped[Optional[uuid.UUID]] = mapped_column(
        UUID(as_uuid=True), ForeignKey("participants.id", ondelete="SET NULL"), nullable=True
    )
    updated_by: Mapped[Optional[uuid.UUID]] = mapped_column(
        UUID(as_uuid=True), ForeignKey("participants.id", ondelete="SET NULL"), nullable=True
    )
    created_session_id: Mapped[Optional[uuid.UUID]] = mapped_column(UUID(as_uuid=True), nullable=True)
    updated_session_id: Mapped[Optional[uuid.UUID]] = mapped_column(UUID(as_uuid=True), nullable=True)
    created_at: Mapped[datetime] = mapped_column(TZDateTime, nullable=False, default=utcnow)
    updated_at: Mapped[datetime] = mapped_column(TZDateTime, nullable=False, default=utcnow)
    deleted_at: Mapped[Optional[datetime]] = mapped_column(TZDateTime, nullable=True)
    deleted_by: Mapped[Optional[uuid.UUID]] = mapped_column(UUID(as_uuid=True), nullable=True)
    last_revision: Mapped[int] = mapped_column(BigInteger, nullable=False, default=0)


class FeatureLock(Base):
    __tablename__ = "feature_locks"

    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=new_uuid)
    feature_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), ForeignKey("features.id", ondelete="CASCADE"), nullable=False, unique=True
    )
    room_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), ForeignKey("rooms.id", ondelete="CASCADE"), nullable=False, index=True
    )
    owner_session_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), ForeignKey("sessions.id", ondelete="CASCADE"), nullable=False
    )
    owner_participant_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), ForeignKey("participants.id", ondelete="CASCADE"), nullable=False
    )
    lock_token_hash: Mapped[str] = mapped_column(String(64), nullable=False)
    acquired_at: Mapped[datetime] = mapped_column(TZDateTime, nullable=False, default=utcnow)
    expires_at: Mapped[datetime] = mapped_column(TZDateTime, nullable=False, index=True)


class AnnotationHistory(Base):
    __tablename__ = "annotation_history"
    __table_args__ = (
        CheckConstraint(
            "operation_type IN ('created','modified','deleted','restored','reclassified')",
            name="operation_type_valid",
        ),
        Index("ix_annotation_history_room_created", "room_id", "id"),
    )

    id: Mapped[int] = mapped_column(BigInteger, primary_key=True, autoincrement=True)
    room_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), ForeignKey("rooms.id", ondelete="CASCADE"), nullable=False
    )
    feature_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), ForeignKey("features.id", ondelete="CASCADE"), nullable=False, index=True
    )
    operation_id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), nullable=False)
    operation_type: Mapped[str] = mapped_column(String(16), nullable=False)
    previous_geometry = deferred(mapped_column(Geometry(), nullable=True))
    new_geometry = deferred(mapped_column(Geometry(), nullable=True))
    previous_attributes: Mapped[Optional[dict]] = mapped_column(JSONB, nullable=True)
    new_attributes: Mapped[Optional[dict]] = mapped_column(JSONB, nullable=True)
    previous_class_id: Mapped[Optional[uuid.UUID]] = mapped_column(UUID(as_uuid=True), nullable=True)
    new_class_id: Mapped[Optional[uuid.UUID]] = mapped_column(UUID(as_uuid=True), nullable=True)
    participant_id: Mapped[Optional[uuid.UUID]] = mapped_column(
        UUID(as_uuid=True), ForeignKey("participants.id", ondelete="SET NULL"), nullable=True, index=True
    )
    session_id: Mapped[Optional[uuid.UUID]] = mapped_column(UUID(as_uuid=True), nullable=True)
    created_at: Mapped[datetime] = mapped_column(TZDateTime, nullable=False, default=utcnow)
    revision: Mapped[int] = mapped_column(BigInteger, nullable=False)
    feature_version: Mapped[int] = mapped_column(Integer, nullable=False)


class RoomEvent(Base):
    __tablename__ = "room_events"
    __table_args__ = (UniqueConstraint("room_id", "sequence_number", name="uq_room_events_room_seq"),)

    id: Mapped[int] = mapped_column(BigInteger, primary_key=True, autoincrement=True)
    room_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), ForeignKey("rooms.id", ondelete="CASCADE"), nullable=False
    )
    sequence_number: Mapped[int] = mapped_column(BigInteger, nullable=False)
    event_type: Mapped[str] = mapped_column(String(48), nullable=False)
    payload: Mapped[dict] = mapped_column(JSONB, nullable=False)
    created_at: Mapped[datetime] = mapped_column(TZDateTime, nullable=False, default=utcnow, index=True)


class Operation(Base):
    """Idempotency ledger: one row per client mutation operation ID."""

    __tablename__ = "operations"

    room_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), ForeignKey("rooms.id", ondelete="CASCADE"), primary_key=True
    )
    operation_id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True)
    operation_type: Mapped[str] = mapped_column(String(32), nullable=False)
    participant_id: Mapped[Optional[uuid.UUID]] = mapped_column(UUID(as_uuid=True), nullable=True)
    status_code: Mapped[int] = mapped_column(Integer, nullable=False)
    response: Mapped[dict] = mapped_column(JSONB, nullable=False)
    created_at: Mapped[datetime] = mapped_column(TZDateTime, nullable=False, default=utcnow, index=True)


class AuthFailure(Base):
    __tablename__ = "auth_failures"
    __table_args__ = (Index("ix_auth_failures_scope_key_created", "scope", "key", "created_at"),)

    id: Mapped[int] = mapped_column(BigInteger, primary_key=True, autoincrement=True)
    scope: Mapped[str] = mapped_column(String(8), nullable=False)
    key: Mapped[str] = mapped_column(String(128), nullable=False)
    created_at: Mapped[datetime] = mapped_column(TZDateTime, nullable=False, default=utcnow)


class HostTransfer(Base):
    __tablename__ = "host_transfers"

    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=new_uuid)
    room_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), ForeignKey("rooms.id", ondelete="CASCADE"), nullable=False, index=True
    )
    from_participant_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), ForeignKey("participants.id", ondelete="CASCADE"), nullable=False
    )
    to_participant_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), ForeignKey("participants.id", ondelete="CASCADE"), nullable=False
    )
    created_at: Mapped[datetime] = mapped_column(TZDateTime, nullable=False, default=utcnow)
    expires_at: Mapped[datetime] = mapped_column(TZDateTime, nullable=False)
    accepted_at: Mapped[Optional[datetime]] = mapped_column(TZDateTime, nullable=True)
    cancelled_at: Mapped[Optional[datetime]] = mapped_column(TZDateTime, nullable=True)


__all__ = [
    "Room",
    "Participant",
    "Session",
    "AnnotationClass",
    "Feature",
    "FeatureLock",
    "AnnotationHistory",
    "RoomEvent",
    "Operation",
    "AuthFailure",
    "HostTransfer",
]
