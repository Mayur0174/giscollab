"""Initial QGIS Collab schema.

Revision ID: 0001_initial
Revises:
Create Date: 2026-12-10
"""
from alembic import op
import sqlalchemy as sa
from sqlalchemy.dialects import postgresql as pg

revision = "0001_initial"
down_revision = None
branch_labels = None
depends_on = None

UUID = pg.UUID(as_uuid=True)
TS = sa.DateTime(timezone=True)
NOW = sa.text("now()")


class Geometry(sa.types.UserDefinedType):
    cache_ok = True

    def get_col_spec(self, **kw):
        return "geometry(Geometry)"


def upgrade() -> None:
    op.execute("CREATE EXTENSION IF NOT EXISTS postgis")

    op.create_table(
        "rooms",
        sa.Column("id", UUID, primary_key=True),
        sa.Column("room_code", sa.String(5), nullable=False),
        sa.Column("project_name", sa.String(120), nullable=False),
        sa.Column("secret_key_hash", sa.Text, nullable=False),
        sa.Column("host_token_hash", sa.Text, nullable=False),
        sa.Column("key_version", sa.Integer, nullable=False, server_default="1"),
        sa.Column("created_at", TS, nullable=False, server_default=NOW),
        sa.Column("updated_at", TS, nullable=False, server_default=NOW),
        sa.Column("status", sa.String(16), nullable=False, server_default="open"),
        sa.Column("max_participants", sa.Integer, nullable=False, server_default="5"),
        sa.Column("project_crs", sa.String(32), nullable=False),
        sa.Column("srid", sa.Integer, nullable=False),
        sa.Column("project_settings", pg.JSONB, nullable=False, server_default=sa.text("'{}'::jsonb")),
        sa.Column("last_sequence", sa.BigInteger, nullable=False, server_default="0"),
        sa.CheckConstraint("room_code ~ '^[0-9]{5}$'", name="ck_rooms_room_code_format"),
        sa.CheckConstraint("status IN ('open','locked','closed','archived')", name="ck_rooms_status_valid"),
        sa.CheckConstraint("max_participants >= 1", name="ck_rooms_max_participants_positive"),
        sa.UniqueConstraint("room_code", name="uq_rooms_room_code"),
    )

    op.create_table(
        "participants",
        sa.Column("id", UUID, primary_key=True),
        sa.Column("room_id", UUID, sa.ForeignKey("rooms.id", ondelete="CASCADE"), nullable=False),
        sa.Column("display_name", sa.String(60), nullable=False),
        sa.Column("client_id", sa.String(64), nullable=True),
        sa.Column("session_id", UUID, nullable=True),
        sa.Column("role", sa.String(16), nullable=False, server_default="participant"),
        sa.Column("color", sa.String(7), nullable=False, server_default="#1f77b4"),
        sa.Column("joined_at", TS, nullable=False, server_default=NOW),
        sa.Column("last_seen_at", TS, nullable=False, server_default=NOW),
        sa.Column("connection_status", sa.String(16), nullable=False, server_default="offline"),
        sa.CheckConstraint("role IN ('host','participant')", name="ck_participants_role_valid"),
        sa.CheckConstraint(
            "connection_status IN ('online','offline','removed')",
            name="ck_participants_connection_status_valid",
        ),
    )
    op.create_index("ix_participants_room_id", "participants", ["room_id"])
    op.create_index(
        "ix_participants_room_client", "participants", ["room_id", "client_id"], unique=True,
        postgresql_where=sa.text("client_id IS NOT NULL"),
    )

    op.create_table(
        "sessions",
        sa.Column("id", UUID, primary_key=True),
        sa.Column("room_id", UUID, sa.ForeignKey("rooms.id", ondelete="CASCADE"), nullable=False),
        sa.Column("participant_id", UUID, sa.ForeignKey("participants.id", ondelete="CASCADE"), nullable=False),
        sa.Column("token_hash", sa.String(64), nullable=False),
        sa.Column("created_at", TS, nullable=False, server_default=NOW),
        sa.Column("expires_at", TS, nullable=False),
        sa.Column("revoked_at", TS, nullable=True),
        sa.Column("last_used_at", TS, nullable=True),
        sa.UniqueConstraint("token_hash", name="uq_sessions_token_hash"),
    )
    op.create_index("ix_sessions_room_id", "sessions", ["room_id"])
    op.create_index("ix_sessions_participant_id", "sessions", ["participant_id"])

    op.create_table(
        "annotation_classes",
        sa.Column("id", UUID, primary_key=True),
        sa.Column("room_id", UUID, sa.ForeignKey("rooms.id", ondelete="CASCADE"), nullable=False),
        sa.Column("name", sa.String(80), nullable=False),
        sa.Column("color", sa.String(9), nullable=False),
        sa.Column("fill_opacity", sa.Float, nullable=False, server_default="0.35"),
        sa.Column("outline_color", sa.String(9), nullable=False),
        sa.Column("geometry_type", sa.String(16), nullable=False, server_default="Polygon"),
        sa.Column("validation_rules", pg.JSONB, nullable=False, server_default=sa.text("'{}'::jsonb")),
        sa.Column("sort_order", sa.Integer, nullable=False, server_default="0"),
        sa.Column("created_at", TS, nullable=False, server_default=NOW),
        sa.Column("updated_at", TS, nullable=False, server_default=NOW),
        sa.Column("deleted_at", TS, nullable=True),
        sa.CheckConstraint("geometry_type IN ('Polygon')", name="ck_annotation_classes_geometry_type_valid"),
        sa.CheckConstraint("fill_opacity >= 0 AND fill_opacity <= 1", name="ck_annotation_classes_fill_opacity_range"),
    )
    op.create_index("ix_annotation_classes_room_id", "annotation_classes", ["room_id"])
    op.execute(
        "CREATE UNIQUE INDEX ix_annotation_classes_room_name ON annotation_classes "
        "(room_id, lower(name)) WHERE deleted_at IS NULL"
    )

    op.create_table(
        "features",
        sa.Column("id", UUID, primary_key=True),
        sa.Column("room_id", UUID, sa.ForeignKey("rooms.id", ondelete="CASCADE"), nullable=False),
        sa.Column("class_id", UUID, sa.ForeignKey("annotation_classes.id", ondelete="RESTRICT"), nullable=False),
        sa.Column("geom", Geometry(), nullable=False),
        sa.Column("attributes", pg.JSONB, nullable=False, server_default=sa.text("'{}'::jsonb")),
        sa.Column("version", sa.Integer, nullable=False, server_default="1"),
        sa.Column("created_by", UUID, sa.ForeignKey("participants.id", ondelete="SET NULL"), nullable=True),
        sa.Column("updated_by", UUID, sa.ForeignKey("participants.id", ondelete="SET NULL"), nullable=True),
        sa.Column("created_session_id", UUID, nullable=True),
        sa.Column("updated_session_id", UUID, nullable=True),
        sa.Column("created_at", TS, nullable=False, server_default=NOW),
        sa.Column("updated_at", TS, nullable=False, server_default=NOW),
        sa.Column("deleted_at", TS, nullable=True),
        sa.Column("deleted_by", UUID, nullable=True),
        sa.Column("last_revision", sa.BigInteger, nullable=False, server_default="0"),
        sa.CheckConstraint("version >= 1", name="ck_features_version_positive"),
        sa.CheckConstraint("ST_SRID(geom) > 0", name="ck_features_srid_set"),
    )
    op.create_index("ix_features_geom", "features", ["geom"], postgresql_using="gist")
    op.create_index("ix_features_class_id", "features", ["class_id"])
    op.create_index(
        "ix_features_room_live", "features", ["room_id"], postgresql_where=sa.text("deleted_at IS NULL")
    )
    op.create_index("ix_features_room_revision", "features", ["room_id", "last_revision"])

    op.create_table(
        "feature_locks",
        sa.Column("id", UUID, primary_key=True),
        sa.Column("feature_id", UUID, sa.ForeignKey("features.id", ondelete="CASCADE"), nullable=False),
        sa.Column("room_id", UUID, sa.ForeignKey("rooms.id", ondelete="CASCADE"), nullable=False),
        sa.Column("owner_session_id", UUID, sa.ForeignKey("sessions.id", ondelete="CASCADE"), nullable=False),
        sa.Column("owner_participant_id", UUID, sa.ForeignKey("participants.id", ondelete="CASCADE"), nullable=False),
        sa.Column("lock_token_hash", sa.String(64), nullable=False),
        sa.Column("acquired_at", TS, nullable=False, server_default=NOW),
        sa.Column("expires_at", TS, nullable=False),
        sa.UniqueConstraint("feature_id", name="uq_feature_locks_feature_id"),
    )
    op.create_index("ix_feature_locks_room_id", "feature_locks", ["room_id"])
    op.create_index("ix_feature_locks_expires_at", "feature_locks", ["expires_at"])

    op.create_table(
        "annotation_history",
        sa.Column("id", sa.BigInteger, primary_key=True, autoincrement=True),
        sa.Column("room_id", UUID, sa.ForeignKey("rooms.id", ondelete="CASCADE"), nullable=False),
        sa.Column("feature_id", UUID, sa.ForeignKey("features.id", ondelete="CASCADE"), nullable=False),
        sa.Column("operation_id", UUID, nullable=False),
        sa.Column("operation_type", sa.String(16), nullable=False),
        sa.Column("previous_geometry", Geometry(), nullable=True),
        sa.Column("new_geometry", Geometry(), nullable=True),
        sa.Column("previous_attributes", pg.JSONB, nullable=True),
        sa.Column("new_attributes", pg.JSONB, nullable=True),
        sa.Column("previous_class_id", UUID, nullable=True),
        sa.Column("new_class_id", UUID, nullable=True),
        sa.Column("participant_id", UUID, sa.ForeignKey("participants.id", ondelete="SET NULL"), nullable=True),
        sa.Column("session_id", UUID, nullable=True),
        sa.Column("created_at", TS, nullable=False, server_default=NOW),
        sa.Column("revision", sa.BigInteger, nullable=False),
        sa.Column("feature_version", sa.Integer, nullable=False),
        sa.CheckConstraint(
            "operation_type IN ('created','modified','deleted','restored','reclassified')",
            name="ck_annotation_history_operation_type_valid",
        ),
    )
    op.create_index("ix_annotation_history_feature_id", "annotation_history", ["feature_id"])
    op.create_index("ix_annotation_history_participant_id", "annotation_history", ["participant_id"])
    op.create_index("ix_annotation_history_room_created", "annotation_history", ["room_id", "id"])

    op.create_table(
        "room_events",
        sa.Column("id", sa.BigInteger, primary_key=True, autoincrement=True),
        sa.Column("room_id", UUID, sa.ForeignKey("rooms.id", ondelete="CASCADE"), nullable=False),
        sa.Column("sequence_number", sa.BigInteger, nullable=False),
        sa.Column("event_type", sa.String(48), nullable=False),
        sa.Column("payload", pg.JSONB, nullable=False),
        sa.Column("created_at", TS, nullable=False, server_default=NOW),
        sa.UniqueConstraint("room_id", "sequence_number", name="uq_room_events_room_seq"),
    )
    op.create_index("ix_room_events_created_at", "room_events", ["created_at"])

    op.create_table(
        "operations",
        sa.Column("room_id", UUID, sa.ForeignKey("rooms.id", ondelete="CASCADE"), nullable=False),
        sa.Column("operation_id", UUID, nullable=False),
        sa.Column("operation_type", sa.String(32), nullable=False),
        sa.Column("participant_id", UUID, nullable=True),
        sa.Column("status_code", sa.Integer, nullable=False),
        sa.Column("response", pg.JSONB, nullable=False),
        sa.Column("created_at", TS, nullable=False, server_default=NOW),
        sa.PrimaryKeyConstraint("room_id", "operation_id", name="pk_operations"),
    )
    op.create_index("ix_operations_created_at", "operations", ["created_at"])

    op.create_table(
        "auth_failures",
        sa.Column("id", sa.BigInteger, primary_key=True, autoincrement=True),
        sa.Column("scope", sa.String(8), nullable=False),
        sa.Column("key", sa.String(128), nullable=False),
        sa.Column("created_at", TS, nullable=False, server_default=NOW),
    )
    op.create_index("ix_auth_failures_scope_key_created", "auth_failures", ["scope", "key", "created_at"])

    op.create_table(
        "host_transfers",
        sa.Column("id", UUID, primary_key=True),
        sa.Column("room_id", UUID, sa.ForeignKey("rooms.id", ondelete="CASCADE"), nullable=False),
        sa.Column("from_participant_id", UUID, sa.ForeignKey("participants.id", ondelete="CASCADE"), nullable=False),
        sa.Column("to_participant_id", UUID, sa.ForeignKey("participants.id", ondelete="CASCADE"), nullable=False),
        sa.Column("created_at", TS, nullable=False, server_default=NOW),
        sa.Column("expires_at", TS, nullable=False),
        sa.Column("accepted_at", TS, nullable=True),
        sa.Column("cancelled_at", TS, nullable=True),
    )
    op.create_index("ix_host_transfers_room_id", "host_transfers", ["room_id"])


def downgrade() -> None:
    for table in (
        "host_transfers",
        "auth_failures",
        "operations",
        "room_events",
        "annotation_history",
        "feature_locks",
        "features",
        "annotation_classes",
        "sessions",
        "participants",
        "rooms",
    ):
        op.drop_table(table)
