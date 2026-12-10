"""Unit tests for security primitives, schemas and protocol parsing."""
import os
import re

import pytest

os.environ.setdefault("COLLAB_SECRET_PEPPER", "unit-test-pepper-0123456789abcdef0123")

from app.logging_config import redact  # noqa: E402
from app.schemas.api import FeatureCreate, RoomCreate, RoomJoin  # noqa: E402
from app.schemas.common import GeoJSONGeometry, RoomSettings, ValidationRules  # noqa: E402
from app.security import keys  # noqa: E402
from app.security.ratelimit import SlidingWindowLimiter  # noqa: E402
from app.websocket.protocol import parse_client_message  # noqa: E402
from pydantic import ValidationError  # noqa: E402


# --------------------------------------------------------------- room keys
def test_room_key_hash_roundtrip_and_salt():
    h1 = keys.hash_room_key("74829")
    h2 = keys.hash_room_key("74829")
    assert h1 != h2, "each hash must use a fresh random salt"
    assert "74829" not in h1, "key must never be stored in plaintext"
    assert keys.verify_room_key("74829", h1)
    assert keys.verify_room_key("74829", h2)
    assert not keys.verify_room_key("74828", h1)
    assert not keys.verify_room_key("7482", h1)
    assert not keys.verify_room_key("abcde", h1)


def test_room_key_hash_depends_on_pepper(monkeypatch):
    h = keys.hash_room_key("12345")
    from app.config import get_settings

    monkeypatch.setattr(get_settings(), "secret_pepper", "a-different-pepper-value-0123456789")
    assert not keys.verify_room_key("12345", h)


def test_room_key_rejects_bad_format():
    with pytest.raises(ValueError):
        keys.hash_room_key("1234")
    with pytest.raises(ValueError):
        keys.hash_room_key("１２３４５")  # full-width digits


def test_verify_handles_corrupt_hash():
    assert not keys.verify_room_key("12345", "garbage")
    assert not keys.verify_room_key("12345", "bcrypt$1$2$3$4$5")


def test_tokens_have_high_entropy_and_are_hashed():
    t1, t2 = keys.new_token(), keys.new_token()
    assert t1 != t2 and len(t1) >= 40
    h = keys.hash_token(t1)
    assert h != t1 and re.fullmatch(r"[0-9a-f]{64}", h)
    assert keys.tokens_equal(t1, h)
    assert not keys.tokens_equal(t2, h)


def test_room_code_validation_preserves_leading_zeros():
    assert keys.is_valid_room_code("00042")
    assert not keys.is_valid_room_code("42")
    assert not keys.is_valid_room_code("123456")
    data = RoomJoin(room_code="00042", secret_key="00001", display_name="Chirag")
    assert data.room_code == "00042" and data.secret_key == "00001"


def test_room_join_schema_rejects_non_digit_ids():
    for bad in ("1234", "12a45", "123456", " 1234"):
        with pytest.raises(ValidationError):
            RoomJoin(room_code=bad, secret_key="12345", display_name="x")


def test_room_create_schema_validation():
    ok = RoomCreate(project_name="  Pune   Project ", display_name="Mayur", secret_key="74829", project_crs="epsg:32643")
    assert ok.project_name == "Pune Project" and ok.project_crs == "EPSG:32643"
    with pytest.raises(ValidationError):
        RoomCreate(project_name="P", display_name="M", secret_key="7482")
    with pytest.raises(ValidationError):
        RoomCreate(project_name="P", display_name="M", secret_key="74829", project_crs="WGS84")
    with pytest.raises(ValidationError):
        RoomCreate(project_name="", display_name="M", secret_key="74829")


# --------------------------------------------------------------- geometry
def test_geojson_structure_validation():
    g = GeoJSONGeometry.model_validate(
        {"type": "Polygon", "coordinates": [[[0, 0, 5], [1, 0, 5], [1, 1, 5], [0, 0, 5]]]}
    )
    assert g.to_geojson()["coordinates"][0][0] == [0.0, 0.0], "Z values are stripped"
    bad_cases = [
        {"type": "Point", "coordinates": [0, 0]},
        {"type": "Polygon", "coordinates": [[[0, 0], [1, 0], [0, 0]]]},  # too few positions
        {"type": "Polygon", "coordinates": [[[0, 0], [1, 0], [1, 1], [0, 1]]]},  # not closed
        {"type": "Polygon", "coordinates": [[[0, 0], [float("nan"), 0], [1, 1], [0, 0]]]},
        {"type": "Polygon", "coordinates": [[[0, 0], [float("inf"), 0], [1, 1], [0, 0]]]},
        {"type": "Polygon", "coordinates": [[[0, 0], ["1", 0], [1, 1], [0, 0]]]},
        {"type": "Polygon", "coordinates": []},
    ]
    for case in bad_cases:
        with pytest.raises(ValidationError):
            GeoJSONGeometry.model_validate(case)


def test_feature_create_attribute_limits():
    import uuid

    geom = {"type": "Polygon", "coordinates": [[[0, 0], [1, 0], [1, 1], [0, 0]]]}
    FeatureCreate(operation_id=uuid.uuid4(), class_id=uuid.uuid4(), geometry=geom, attributes={"a": 1})
    with pytest.raises(ValidationError):
        FeatureCreate(operation_id=uuid.uuid4(), class_id=uuid.uuid4(), geometry=geom,
                      attributes={f"k{i}": i for i in range(200)})
    with pytest.raises(ValidationError):
        FeatureCreate(operation_id=uuid.uuid4(), class_id=uuid.uuid4(), geometry=geom, attributes={"x": "y" * 40000})


def test_validation_rules_and_settings_defaults():
    r = ValidationRules()
    assert r.allow_self_overlap is True, "overlaps must not be universally prohibited"
    with pytest.raises(ValidationError):
        ValidationRules(min_vertices=10, max_vertices=5)
    s = RoomSettings()
    assert s.permissions.import_features is False
    assert s.offline_editing == "create_only"


# ---------------------------------------------------------------- protocol
def test_protocol_parsing_and_versioning():
    t, mid, m = parse_client_message({"v": 1, "type": "drawing.vertex_added", "id": "abc",
                                       "data": {"drawing_id": "8f8a3f0e-0f43-4b53-9e43-1b7d3a3b6a5e",
                                                "index": 0, "x": 1.5, "y": 2.5}})
    assert t == "drawing.vertex_added" and m.x == 1.5
    with pytest.raises(ValueError):
        parse_client_message({"v": 2, "type": "ping", "data": {}})
    with pytest.raises(ValueError):
        parse_client_message({"v": 1, "type": "exec.code", "data": {}})
    with pytest.raises(ValueError):
        parse_client_message({"v": 1, "type": "ping", "id": "x" * 100})
    with pytest.raises(ValidationError):
        parse_client_message({"v": 1, "type": "cursor.moved", "data": {"x": "1", "y": None}})
    with pytest.raises(ValueError):
        parse_client_message(["not", "an", "object"])


# ------------------------------------------------------------ rate limiter
def test_sliding_window_limiter():
    lim = SlidingWindowLimiter()
    for _ in range(3):
        assert lim.hit("b", "k", 3, window=60) is None
    wait = lim.hit("b", "k", 3, window=60)
    assert wait is not None and wait > 0
    assert lim.hit("b", "other", 3, window=60) is None


def test_log_redaction():
    line = 'join {"secret_key": "74829", "token": "abcdefghijkl"} Authorization: Bearer xyz.abc'
    out = redact(line)
    assert "74829" not in out and "abcdefghijkl" not in out and "xyz.abc" not in out
