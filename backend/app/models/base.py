"""Declarative base and shared column types."""
from __future__ import annotations

import uuid
from datetime import datetime, timezone

from sqlalchemy import DateTime, MetaData
from sqlalchemy.orm import DeclarativeBase
from sqlalchemy.types import UserDefinedType

NAMING_CONVENTION = {
    "ix": "ix_%(column_0_label)s",
    "uq": "uq_%(table_name)s_%(column_0_name)s",
    "ck": "ck_%(table_name)s_%(constraint_name)s",
    "fk": "fk_%(table_name)s_%(column_0_name)s_%(referred_table_name)s",
    "pk": "pk_%(table_name)s",
}


class Base(DeclarativeBase):
    metadata = MetaData(naming_convention=NAMING_CONVENTION)


def utcnow() -> datetime:
    return datetime.now(timezone.utc)


def new_uuid() -> uuid.UUID:
    return uuid.uuid4()


class Geometry(UserDefinedType):
    """PostGIS ``geometry`` column without a fixed SRID typmod.

    Rooms use different canonical CRSs, so the SRID is stored per row and
    enforced by the service layer (``ST_SRID(geom) = rooms.srid``).  Values
    are always written through explicit PostGIS constructors and read via
    ``ST_AsGeoJSON``; the raw column is never loaded implicitly.
    """

    cache_ok = True

    def get_col_spec(self, **kw):  # noqa: D401
        return "geometry(Geometry)"


TZDateTime = DateTime(timezone=True)
