"""Request / response schemas for the REST API."""
from __future__ import annotations

from datetime import datetime
from typing import Any, Dict, List, Literal, Optional
from uuid import UUID

from pydantic import BaseModel, Field, field_validator

from app.schemas.common import (
    HEX_COLOR,
    GeoJSONGeometry,
    RasterMetadata,
    RoomSettings,
    RoomSettingsPatch,
    StrictModel,
    ValidationRules,
    validate_crs,
    validate_display_name,
    validate_project_name,
)


def _five_digits(v: str, what: str) -> str:
    if not isinstance(v, str) or len(v) != 5 or not v.isdigit() or not v.isascii():
        raise ValueError(f"{what} must be exactly five digits")
    return v


def _attributes(v: Dict[str, Any]) -> Dict[str, Any]:
    if v is None:
        return {}
    if len(v) > 100:
        raise ValueError("Too many attributes (max 100)")
    import json

    if len(json.dumps(v)) > 32 * 1024:
        raise ValueError("Attributes too large (max 32 KiB)")
    for k in v:
        if not isinstance(k, str) or not (1 <= len(k) <= 64):
            raise ValueError("Attribute names must be 1-64 characters")
    return v


# --------------------------------------------------------------------- classes
class ClassCreate(StrictModel):
    name: str = Field(min_length=1, max_length=80)
    color: str = "#e31a1c"
    fill_opacity: float = Field(default=0.35, ge=0, le=1)
    outline_color: Optional[str] = None
    geometry_type: Literal["Polygon"] = "Polygon"
    validation_rules: ValidationRules = Field(default_factory=ValidationRules)
    sort_order: int = 0

    @field_validator("name")
    @classmethod
    def _name(cls, v: str) -> str:
        v = " ".join(v.split())
        if not v:
            raise ValueError("Class name required")
        return v

    @field_validator("color", "outline_color")
    @classmethod
    def _color(cls, v: Optional[str]) -> Optional[str]:
        if v is not None and not HEX_COLOR.match(v):
            raise ValueError("Colours must be #RRGGBB or #RRGGBBAA")
        return v


class ClassUpdate(StrictModel):
    name: Optional[str] = Field(default=None, min_length=1, max_length=80)
    color: Optional[str] = None
    fill_opacity: Optional[float] = Field(default=None, ge=0, le=1)
    outline_color: Optional[str] = None
    validation_rules: Optional[ValidationRules] = None
    sort_order: Optional[int] = None

    @field_validator("color", "outline_color")
    @classmethod
    def _color(cls, v: Optional[str]) -> Optional[str]:
        if v is not None and not HEX_COLOR.match(v):
            raise ValueError("Colours must be #RRGGBB or #RRGGBBAA")
        return v


class ClassOut(BaseModel):
    id: UUID
    name: str
    color: str
    fill_opacity: float
    outline_color: str
    geometry_type: str
    validation_rules: Dict[str, Any]
    sort_order: int
    created_at: datetime
    updated_at: datetime


# ----------------------------------------------------------------------- rooms
class RoomCreate(StrictModel):
    project_name: str
    display_name: str
    secret_key: str
    max_participants: int = Field(default=5, ge=1)
    project_crs: str = "EPSG:4326"
    client_id: Optional[str] = Field(default=None, max_length=64)
    classes: List[ClassCreate] = Field(default_factory=list, max_length=100)
    settings: Optional[RoomSettings] = None

    @field_validator("project_name")
    @classmethod
    def _pn(cls, v: str) -> str:
        return validate_project_name(v)

    @field_validator("display_name")
    @classmethod
    def _dn(cls, v: str) -> str:
        return validate_display_name(v)

    @field_validator("project_crs")
    @classmethod
    def _crs(cls, v: str) -> str:
        return validate_crs(v)

    @field_validator("secret_key")
    @classmethod
    def _key(cls, v: str) -> str:
        return _five_digits(v, "Room secret key")


class RoomLookup(StrictModel):
    room_code: str

    @field_validator("room_code")
    @classmethod
    def _code(cls, v: str) -> str:
        return _five_digits(v, "Room ID")


class RoomJoin(StrictModel):
    room_code: str
    secret_key: str
    display_name: str
    host_token: Optional[str] = Field(default=None, max_length=200)
    client_id: Optional[str] = Field(default=None, max_length=64)

    @field_validator("display_name")
    @classmethod
    def _dn(cls, v: str) -> str:
        return validate_display_name(v)

    @field_validator("room_code")
    @classmethod
    def _code(cls, v: str) -> str:
        return _five_digits(v, "Room ID")

    @field_validator("secret_key")
    @classmethod
    def _key(cls, v: str) -> str:
        return _five_digits(v, "Room secret key")


class RoomUpdate(StrictModel):
    project_name: Optional[str] = None
    max_participants: Optional[int] = Field(default=None, ge=1)
    status: Optional[Literal["open", "locked"]] = None
    settings: Optional[RoomSettingsPatch] = None

    @field_validator("project_name")
    @classmethod
    def _pn(cls, v: Optional[str]) -> Optional[str]:
        return None if v is None else validate_project_name(v)


class KeyRotate(StrictModel):
    new_secret_key: str
    revoke_sessions: bool = False

    @field_validator("new_secret_key")
    @classmethod
    def _key(cls, v: str) -> str:
        return _five_digits(v, "Room secret key")


class RoomClose(StrictModel):
    archive: bool = False


class HostTransferRequest(StrictModel):
    participant_id: UUID


class HostTransferAccept(StrictModel):
    transfer_id: UUID


class ParticipantOut(BaseModel):
    id: UUID
    display_name: str
    role: str
    color: str
    joined_at: datetime
    last_seen_at: datetime
    connection_status: str


class SessionOut(BaseModel):
    token: str
    expires_at: datetime
    participant_id: UUID
    session_id: UUID


class RoomPublic(BaseModel):
    room_code: str
    project_name: str
    status: str
    joinable: bool
    participant_count: int
    max_participants: int
    availability: str


class RoomDetail(BaseModel):
    id: UUID
    room_code: str
    project_name: str
    status: str
    max_participants: int
    project_crs: str
    srid: int
    settings: Dict[str, Any]
    revision: int
    created_at: datetime
    updated_at: datetime
    classes: List[ClassOut]
    participants: List[ParticipantOut]
    role: str
    participant_id: UUID


class RoomCreated(BaseModel):
    room: RoomDetail
    session: SessionOut
    host_token: str


class RoomJoined(BaseModel):
    room: RoomDetail
    session: SessionOut
    role: str


# -------------------------------------------------------------------- features
class FeatureCreate(StrictModel):
    operation_id: UUID
    class_id: UUID
    geometry: GeoJSONGeometry
    attributes: Dict[str, Any] = Field(default_factory=dict)
    drawing_id: Optional[UUID] = None

    @field_validator("attributes")
    @classmethod
    def _a(cls, v):
        return _attributes(v)


class FeatureUpdate(StrictModel):
    operation_id: UUID
    expected_version: int = Field(ge=1)
    lock_token: Optional[str] = Field(default=None, max_length=200)
    geometry: Optional[GeoJSONGeometry] = None
    class_id: Optional[UUID] = None
    attributes: Optional[Dict[str, Any]] = None
    release_lock: bool = True

    @field_validator("attributes")
    @classmethod
    def _attrs(cls, v):
        return None if v is None else _attributes(v)


class FeatureDelete(StrictModel):
    operation_id: UUID
    expected_version: int = Field(ge=1)
    lock_token: Optional[str] = Field(default=None, max_length=200)


class FeatureRestore(StrictModel):
    operation_id: UUID
    expected_version: int = Field(ge=1)
    history_id: Optional[int] = None


class FeatureOut(BaseModel):
    id: UUID
    class_id: UUID
    geometry: Dict[str, Any]
    attributes: Dict[str, Any]
    version: int
    created_by: Optional[UUID]
    created_by_name: Optional[str] = None
    updated_by: Optional[UUID]
    updated_by_name: Optional[str] = None
    created_at: datetime
    updated_at: datetime
    deleted_at: Optional[datetime] = None
    revision: int


class FeatureMutationResult(BaseModel):
    feature: FeatureOut
    revision: int
    operation_id: UUID
    duplicate: bool = False


class FeaturePage(BaseModel):
    features: List[FeatureOut]
    revision: int
    next_cursor: Optional[str] = None
    srid: int


# ----------------------------------------------------------------------- locks
class LockRenew(StrictModel):
    lock_token: str = Field(max_length=200)


class LockOut(BaseModel):
    feature_id: UUID
    lock_token: Optional[str] = None
    owner_participant_id: UUID
    owner_display_name: str
    acquired_at: datetime
    expires_at: datetime


# --------------------------------------------------------------------- history
class HistoryOut(BaseModel):
    id: int
    feature_id: UUID
    operation_id: UUID
    operation_type: str
    previous_geometry: Optional[Dict[str, Any]]
    new_geometry: Optional[Dict[str, Any]]
    previous_attributes: Optional[Dict[str, Any]]
    new_attributes: Optional[Dict[str, Any]]
    previous_class_id: Optional[UUID]
    new_class_id: Optional[UUID]
    participant_id: Optional[UUID]
    participant_name: Optional[str]
    created_at: datetime
    revision: int
    feature_version: int


class HistoryPage(BaseModel):
    entries: List[HistoryOut]
    next_before: Optional[int] = None


# ----------------------------------------------------------------- import etc.
class ImportFeature(StrictModel):
    geometry: GeoJSONGeometry
    class_id: UUID
    attributes: Dict[str, Any] = Field(default_factory=dict)
    source_id: Optional[str] = Field(default=None, max_length=200)

    @field_validator("attributes")
    @classmethod
    def _a(cls, v):
        return _attributes(v)


class ImportRequest(StrictModel):
    operation_id: UUID
    source_srid: int = Field(gt=0)
    source_name: Optional[str] = Field(default=None, max_length=200)
    features: List[ImportFeature] = Field(min_length=1)
    dry_run: bool = True
    skip_duplicates: bool = True
    skip_invalid: bool = False


class ImportIssue(BaseModel):
    index: int
    source_id: Optional[str]
    code: str
    message: str


class ImportReport(BaseModel):
    total: int
    valid: int
    invalid: List[ImportIssue]
    duplicates: List[ImportIssue]
    imported: int
    dry_run: bool
    revision: Optional[int] = None
    error: Optional[str] = None


class RasterUpdate(RasterMetadata):
    pass


class EventOut(BaseModel):
    seq: int
    type: str
    data: Dict[str, Any]
    ts: datetime


class EventPage(BaseModel):
    events: List[EventOut]
    revision: int
