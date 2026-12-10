"""End-to-end REST tests against the real server + PostGIS."""
import uuid

import pytest

from helpers import ApiError, CollabClient, square


def expect_error(fn, status, code=None):
    with pytest.raises(ApiError) as ei:
        fn()
    assert ei.value.status == status, ei.value.body
    if code:
        assert ei.value.code == code, ei.value.body
    return ei.value


# ------------------------------------------------------------ Test 1 & 2
def test_room_creation_and_joining(make_client, db_exec):
    mayur = make_client("Mayur")
    created = mayur.create_room(key="74829")
    code = created["room"]["room_code"]
    assert len(code) == 5 and code.isdigit()
    assert created["host_token"] and created["room"]["role"] == "host"
    assert "secret_key" not in str(created["room"]).lower() or "74829" not in str(created)
    rows = db_exec("SELECT secret_key_hash, project_name FROM rooms WHERE room_code = $1", code, fetch=True)
    assert rows and rows[0]["project_name"] == "Pune Satellite Annotation"
    assert "74829" not in rows[0]["secret_key_hash"], "key stored hashed"

    chirag = make_client("Chirag")
    info = chirag.request("POST", "/api/v1/rooms/lookup", json={"room_code": code})
    assert info["project_name"] == "Pune Satellite Annotation"
    assert info["joinable"] and info["max_participants"] == 5
    assert set(info) == {"room_code", "project_name", "status", "joinable", "participant_count",
                         "max_participants", "availability"}, "lookup must not leak sensitive details"
    joined = chirag.join(code, "74829")
    assert joined["role"] == "participant"
    assert joined["room"]["room_code"] == code
    assert {c["name"] for c in joined["room"]["classes"]} == {"Buildings", "Vegetation"}


def test_join_errors(make_client):
    host = make_client("Host")
    code = host.create_room(key="11111", max_participants=2)["room"]["room_code"]
    c = make_client("C")
    expect_error(lambda: c.request("POST", "/api/v1/rooms/lookup", json={"room_code": "1234"}), 422, "validation_error")
    missing = "99999" if code != "99999" else "99998"
    expect_error(lambda: c.join(missing, "11111"), 404, "room_not_found")
    expect_error(lambda: c.join(code, "22222"), 403, "invalid_key")
    c.join(code, "11111")
    d = make_client("D")
    expect_error(lambda: d.join(code, "11111"), 403, "room_full")


def test_bruteforce_lockout_per_ip(make_client):
    host = make_client("Host")
    code = host.create_room(key="31337")["room"]["room_code"]
    attacker = make_client("Mallory")
    for i in range(5):
        expect_error(lambda: attacker.join(code, f"{10000 + i}"), 403, "invalid_key")
    err = expect_error(lambda: attacker.join(code, "31337"), 429, "too_many_attempts")
    assert err.body["error"]["details"]["retry_after"] > 0
    # a different IP with the right key still gets in
    friend = make_client("Friend")
    friend.join(code, "31337")


def test_room_level_lockout_against_distributed_attack(make_client):
    host = make_client("Host")
    code = host.create_room(key="27182")["room"]["room_code"]
    for i in range(20):
        a = CollabClient(host.base_url, f"bot{i}")
        try:
            expect_error(lambda: a.join(code, f"{20000 + i}"), 403, "invalid_key")
        finally:
            a.close()
    legit = make_client("Legit")
    expect_error(lambda: legit.join(code, "27182"), 429, "room_temporarily_locked")
    # the host capability bypasses the room-level lockout
    host2 = make_client("Host")
    host2.client_id = host.client_id
    host2.join(code, "27182", host_token=host.host_token)


def test_room_ids_unique_and_treated_as_strings(make_client, db_exec):
    c = make_client("Creator")
    codes = set()
    for _ in range(30):
        codes.add(c.create_room(key="12345")["room"]["room_code"])
    assert len(codes) == 30
    dup = db_exec("SELECT room_code, count(*) FROM rooms GROUP BY room_code HAVING count(*) > 1", fetch=True)
    assert not dup


# ---------------------------------------------------------- annotations
def test_feature_lifecycle_versions_history_and_idempotency(make_client):
    mayur = make_client("Mayur")
    code = mayur.create_room()["room"]["room_code"]
    op = str(uuid.uuid4())
    r1 = mayur.create_feature(square(373000, 2046000), "Buildings", op_id=op, attributes={"floors": 2})
    f = r1["feature"]
    assert f["version"] == 1 and r1["revision"] >= 1 and not r1["duplicate"]
    assert f["created_by_name"] == "Mayur"
    # retry the same operation (e.g. after a timeout): no duplicate polygon
    r2 = mayur.create_feature(square(373000, 2046000), "Buildings", op_id=op, attributes={"floors": 2})
    assert r2["duplicate"] and r2["feature"]["id"] == f["id"]
    assert len(mayur.features()["features"]) == 1

    # update with correct version
    u = mayur.update_feature(f["id"], 1, geometry=square(373000, 2046000, 12))
    assert u["feature"]["version"] == 2
    # stale version rejected
    err = expect_error(lambda: mayur.update_feature(f["id"], 1, attributes={"floors": 3}), 409, "version_conflict")
    assert err.body["error"]["details"]["current"]["version"] == 2
    # reclassify
    rc = mayur.update_feature(f["id"], 2, class_id=mayur.class_id("Vegetation"))
    assert rc["feature"]["class_id"] == mayur.class_id("Vegetation")
    # delete
    d = mayur.delete_feature(f["id"], 3)
    assert d["feature"]["deleted_at"] is not None
    assert mayur.features()["features"] == []
    expect_error(lambda: mayur.delete_feature(f["id"], 4), 410, "feature_deleted")
    # history
    h = mayur.request("GET", f"/api/v1/rooms/{code}/history", params={"feature_id": f["id"]})["entries"]
    assert [e["operation_type"] for e in h] == ["deleted", "reclassified", "modified", "created"]
    assert h[2]["previous_geometry"] and h[2]["new_geometry"]
    assert h[3]["new_attributes"] == {"floors": 2}
    # restore (undo delete) creates a new audited revision
    rs = mayur.request("POST", f"/api/v1/rooms/{code}/features/{f['id']}/restore",
                       json={"operation_id": str(uuid.uuid4()), "expected_version": 4})
    assert rs["feature"]["version"] == 5 and rs["feature"]["deleted_at"] is None
    # restore a historical version (the original geometry)
    created_entry = h[3]
    rs2 = mayur.request("POST", f"/api/v1/rooms/{code}/features/{f['id']}/restore",
                        json={"operation_id": str(uuid.uuid4()), "expected_version": 5, "history_id": created_entry["id"]})
    assert rs2["feature"]["geometry"] == created_entry["new_geometry"]
    assert rs2["feature"]["class_id"] == mayur.class_id("Buildings")
    h2 = mayur.request("GET", f"/api/v1/rooms/{code}/history", params={"feature_id": f["id"]})["entries"]
    assert len(h2) == 6 and h2[0]["operation_type"] == "restored", "history is append-only"


def test_geometry_validation(make_client):
    m = make_client("Mayur")
    m.create_room()
    bowtie = {"type": "Polygon", "coordinates": [[[0, 0], [10, 10], [10, 0], [0, 10], [0, 0]]]}
    err = expect_error(lambda: m.create_feature(bowtie), 422, "invalid_geometry")
    issue = err.body["error"]["details"]["issues"][0]
    assert issue["code"] == "self_intersection" and issue["location"] == [5, 5]
    collapsed = {"type": "Polygon", "coordinates": [[[0, 0], [0, 0], [10, 0], [0, 0]]]}
    expect_error(lambda: m.create_feature(collapsed), 422, "invalid_geometry")
    not_closed = {"type": "Polygon", "coordinates": [[[0, 0], [1, 0], [1, 1], [0, 1]]]}
    expect_error(lambda: m.create_feature(not_closed), 422, "validation_error")
    point = {"type": "Point", "coordinates": [0, 0]}
    expect_error(lambda: m.create_feature(point), 422, "validation_error")
    # duplicate consecutive vertices are normalised away, not rejected
    dupv = {"type": "Polygon", "coordinates": [[[0, 0], [10, 0], [10, 0], [10, 10], [0, 10], [0, 0]]]}
    ok = m.create_feature(dupv)
    assert len(ok["feature"]["geometry"]["coordinates"][0]) == 5


def test_overlap_rules_are_configurable(make_client):
    m = make_client("Mayur")
    m.create_room()
    m.create_feature(square(0, 0, 10), "Buildings")
    err = expect_error(lambda: m.create_feature(square(5, 5, 10), "Buildings"), 422, "invalid_geometry")
    assert err.body["error"]["details"]["issues"][0]["code"] == "overlap_not_allowed"
    # touching (shared edge) is fine
    m.create_feature(square(10, 0, 10), "Buildings")
    # vegetation may overlap buildings and itself
    m.create_feature(square(5, 5, 10), "Vegetation")
    m.create_feature(square(6, 6, 10), "Vegetation")


def test_geographic_crs_bounds(make_client):
    m = make_client("Geo")
    m.create_room(crs="EPSG:4326")
    m.create_feature(square(73.8, 18.5, 0.01))
    err = expect_error(lambda: m.create_feature(square(200, 18.5, 1)), 422, "invalid_geometry")
    assert err.body["error"]["details"]["issues"][0]["code"] == "coordinates_out_of_range"
    expect_error(lambda: make_client("X").create_room(crs="EPSG:999999"), 400, "unknown_crs")


# ----------------------------------------------------------- Test 7 locks
def test_locking_enforced_on_writes(make_client):
    mayur = make_client("Mayur")
    code = mayur.create_room()["room"]["room_code"]
    chirag = make_client("Chirag")
    chirag.join(code, "74829")
    f = mayur.create_feature(square(100, 100))["feature"]

    lock = chirag.lock(f["id"])
    assert lock["lock_token"] and lock["owner_display_name"] == "Chirag"
    err = expect_error(lambda: mayur.lock(f["id"]), 423, "feature_locked")
    assert err.body["error"]["details"]["owner_display_name"] == "Chirag"
    # writes by others are rejected while locked
    expect_error(lambda: mayur.update_feature(f["id"], 1, geometry=square(100, 100, 3)), 423, "feature_locked")
    expect_error(lambda: mayur.delete_feature(f["id"], 1), 423, "feature_locked")
    # wrong token rejected for the owner
    expect_error(lambda: chirag.update_feature(f["id"], 1, lock_token="x" * 43, geometry=square(100, 100, 3)),
                 403, "invalid_lock_token")
    # renew
    renewed = chirag.request("POST", f"/api/v1/features/{f['id']}/locks/renew", json={"lock_token": lock["lock_token"]})
    assert renewed["expires_at"] >= lock["expires_at"]
    # commit releases the lock
    u = chirag.update_feature(f["id"], 1, lock_token=lock["lock_token"], geometry=square(100, 100, 4))
    assert u["feature"]["version"] == 2 and u["feature"]["updated_by_name"] == "Chirag"
    second = mayur.lock(f["id"])
    mayur.unlock(f["id"], second["lock_token"])
    # release is idempotent
    mayur.unlock(f["id"], second["lock_token"])


def test_lock_expiry(make_client, db_exec):
    a = make_client("A")
    code = a.create_room()["room"]["room_code"]
    b = make_client("B")
    b.join(code, "74829")
    f = a.create_feature(square(0, 0))["feature"]
    lk = a.lock(f["id"])
    db_exec("UPDATE feature_locks SET expires_at = now() - interval '1 second' WHERE feature_id = $1",
            uuid.UUID(f["id"]))
    b_lock = b.lock(f["id"])  # abandoned lock expired automatically
    assert b_lock["owner_display_name"] == "B"
    expect_error(lambda: a.request("POST", f"/api/v1/features/{f['id']}/locks/renew",
                                   json={"lock_token": lk["lock_token"]}), 410, "lock_expired")


# -------------------------------------------------------- Test 12 security
def test_unauthorized_clients_are_rejected(make_client):
    owner = make_client("Owner")
    code = owner.create_room()["room"]["room_code"]
    f = owner.create_feature(square(0, 0))["feature"]
    anon = make_client("Anon")
    expect_error(lambda: anon.request("GET", f"/api/v1/rooms/{code}/features"), 401)
    anon.token = "forged-token-" + "x" * 30
    expect_error(lambda: anon.request("GET", f"/api/v1/rooms/{code}/features"), 401, "invalid_session")
    expect_error(lambda: anon.lock(f["id"]), 401)

    # member of another room cannot touch this room
    other = make_client("Other")
    other.create_room(key="55555")
    expect_error(lambda: other.request("GET", f"/api/v1/rooms/{code}/features"), 403, "wrong_room")
    expect_error(lambda: other.lock(f["id"]), 404, "feature_not_found")
    other.room_code = code
    other.room["classes"] = owner.room["classes"]
    expect_error(lambda: other.create_feature(square(50, 50)), 403, "wrong_room")
    expect_error(lambda: other.request("GET", f"/api/v1/rooms/{code}/export"), 403, "wrong_room")

    # participants cannot perform host operations
    p = make_client("Participant")
    p.join(code, "74829")
    expect_error(lambda: p.request("PATCH", f"/api/v1/rooms/{code}", json={"project_name": "Hacked"}), 403, "host_required")
    expect_error(lambda: p.request("POST", f"/api/v1/rooms/{code}/key", json={"new_secret_key": "00000"}), 403)
    expect_error(lambda: p.request("POST", f"/api/v1/rooms/{code}/close", json={}), 403)
    expect_error(lambda: p.request("POST", f"/api/v1/rooms/{code}/participants/{owner.participant_id}/remove"), 403)
    # knowing the room key does not grant host
    p2 = make_client("Pretender")
    j = p2.join(code, "74829", host_token="not-the-host-token-xxxxxxxxxxxxxxxx")
    assert j["role"] == "participant"


def test_permissions_enforced_server_side(make_client):
    host = make_client("Host")
    code = host.create_room()["room"]["room_code"]
    p = make_client("P")
    p.join(code, "74829")
    hf = host.create_feature(square(0, 0))["feature"]
    host.request("PATCH", f"/api/v1/rooms/{code}", json={"settings": {"permissions": {
        "edit_others": False, "delete_others": False, "export": False, "import_features": False,
        "restore_history": False, "manage_classes": False}}})
    expect_error(lambda: p.update_feature(hf["id"], 1, attributes={"x": 1}), 403, "permission_denied")
    expect_error(lambda: p.delete_feature(hf["id"], 1), 403, "permission_denied")
    expect_error(lambda: p.lock(hf["id"]), 403, "permission_denied")
    expect_error(lambda: p.request("GET", f"/api/v1/rooms/{code}/export"), 403, "permission_denied")
    expect_error(lambda: p.request("POST", f"/api/v1/rooms/{code}/classes", json={"name": "Roads"}), 403)
    # own features remain editable
    pf = p.create_feature(square(50, 50))["feature"]
    p.update_feature(pf["id"], 1, attributes={"ok": True})


# ------------------------------------------------------------ host controls
def test_host_controls(make_client):
    host = make_client("Host")
    code = host.create_room()["room"]["room_code"]
    p = make_client("P")
    p.join(code, "74829")
    d = host.request("PATCH", f"/api/v1/rooms/{code}", json={"project_name": "Renamed", "max_participants": 3,
                                                              "status": "locked"})
    assert d["project_name"] == "Renamed" and d["status"] == "locked" and d["max_participants"] == 3
    newcomer = make_client("New")
    expect_error(lambda: newcomer.join(code, "74829"), 403, "room_locked")
    host.request("PATCH", f"/api/v1/rooms/{code}", json={"status": "open"})
    expect_error(lambda: host.request("PATCH", f"/api/v1/rooms/{code}", json={"max_participants": 500}), 400)

    # change key; old key stops working
    host.request("POST", f"/api/v1/rooms/{code}/key", json={"new_secret_key": "24680"})
    expect_error(lambda: newcomer.join(code, "74829"), 403, "invalid_key")
    newcomer.join(code, "24680")

    # remove participant: session revoked and rejoin refused
    host.request("POST", f"/api/v1/rooms/{code}/participants/{p.participant_id}/remove")
    expect_error(lambda: p.features(), 401)
    expect_error(lambda: p.join(code, "24680"), 403, "participant_removed")

    # class management
    roads = host.request("POST", f"/api/v1/rooms/{code}/classes",
                         json={"name": "Roads", "color": "#ff7f00", "validation_rules": {"allow_self_overlap": True}})
    expect_error(lambda: host.request("POST", f"/api/v1/rooms/{code}/classes", json={"name": "roads"}), 409,
                 "duplicate_class")
    host.request("PATCH", f"/api/v1/rooms/{code}/classes/{roads['id']}", json={"color": "#000000"})
    host.room["classes"].append(roads)
    rf = host.create_feature(square(0, 0), "Roads")["feature"]
    expect_error(lambda: host.request("DELETE", f"/api/v1/rooms/{code}/classes/{roads['id']}"), 409, "class_in_use")
    host.delete_feature(rf["id"], 1)
    host.request("DELETE", f"/api/v1/rooms/{code}/classes/{roads['id']}")


def test_host_transfer(make_client):
    host = make_client("Host")
    code = host.create_room()["room"]["room_code"]
    p = make_client("P")
    p.join(code, "74829")
    offer = host.request("POST", f"/api/v1/rooms/{code}/host/transfer", json={"participant_id": p.participant_id})
    other = make_client("O")
    other.join(code, "74829")
    expect_error(lambda: other.request("POST", f"/api/v1/rooms/{code}/host/accept",
                                       json={"transfer_id": offer["transfer_id"]}), 404)
    res = p.request("POST", f"/api/v1/rooms/{code}/host/accept", json={"transfer_id": offer["transfer_id"]})
    assert res["role"] == "host" and res["host_token"]
    p.request("PATCH", f"/api/v1/rooms/{code}", json={"project_name": "New Host Name"})
    expect_error(lambda: host.request("PATCH", f"/api/v1/rooms/{code}", json={"project_name": "x"}), 403)
    # old host token no longer works
    h2 = make_client("Host")
    h2.client_id = host.client_id
    assert h2.join(code, "74829", host_token=host.host_token)["role"] == "participant"


def test_close_room(make_client):
    host = make_client("Host")
    code = host.create_room()["room"]["room_code"]
    p = make_client("P")
    p.join(code, "74829")
    host.request("POST", f"/api/v1/rooms/{code}/close", json={"archive": True})
    expect_error(lambda: p.features(), 401)
    expect_error(lambda: make_client("N").join(code, "74829"), 410, "room_closed")


def test_session_expiry_and_refresh(make_client, db_exec):
    c = make_client("C")
    c.create_room()
    r = c.request("POST", "/api/v1/sessions/refresh")
    assert r["expires_at"]
    db_exec("UPDATE sessions SET expires_at = now() - interval '1 minute' WHERE participant_id = $1",
            uuid.UUID(c.participant_id))
    expect_error(lambda: c.features(), 401, "session_expired")


# ------------------------------------------------------ Test 11 export/import
def test_export_geojson_and_filters(make_client):
    m = make_client("Mayur")
    code = m.create_room()["room"]["room_code"]
    b = m.create_feature(square(373000, 2046000), "Buildings", attributes={"name": "School", "id": "x"})["feature"]
    v = m.create_feature(square(373100, 2046100), "Vegetation")["feature"]
    gone_f = m.create_feature(square(373200, 2046200), "Vegetation")["feature"]
    m.delete_feature(gone_f["id"], 1)

    fc = m.request("GET", f"/api/v1/rooms/{code}/export")
    assert fc["type"] == "FeatureCollection" and len(fc["features"]) == 2
    assert "crs" not in fc, "RFC 7946 output is WGS84 without a crs member"
    props = {f["id"]: f["properties"] for f in fc["features"]}
    assert props[b["id"]]["class_name"] == "Buildings" and props[b["id"]]["name"] == "School"
    assert props[b["id"]]["attr_id"] == "x", "reserved attribute names are prefixed"
    assert props[b["id"]]["created_by"] == "Mayur" and props[b["id"]]["created_at"]
    lon, lat = fc["features"][0]["geometry"]["coordinates"][0][0]
    assert 70 < lon < 80 and 15 < lat < 25, "UTM 43N coordinates transformed to lon/lat"

    proj = m.request("GET", f"/api/v1/rooms/{code}/export", params={"crs": "project"})
    assert proj["crs"]["properties"]["name"].endswith("32643")
    assert proj["features"][0]["geometry"]["coordinates"][0][0] == [373000, 2046000]
    only_b = m.request("GET", f"/api/v1/rooms/{code}/export", params={"class_ids": m.class_id("Buildings")})
    assert [f["id"] for f in only_b["features"]] == [b["id"]]
    area = m.request("GET", f"/api/v1/rooms/{code}/export", params={"bbox": "373090,2046090,373200,2046150"})
    assert [f["id"] for f in area["features"]] == [v["id"]]
    sel = m.request("GET", f"/api/v1/rooms/{code}/export", params={"feature_ids": v["id"]})
    assert len(sel["features"]) == 1


def test_import_dry_run_duplicates_invalid_and_commit(make_client):
    m = make_client("Mayur")
    code = m.create_room()["room"]["room_code"]
    m.create_feature(square(373000, 2046000), "Vegetation")
    veg = m.class_id("Vegetation")
    features = [
        {"geometry": square(373000, 2046000), "class_id": veg, "source_id": "dup"},
        {"geometry": square(373500, 2046500), "class_id": veg, "source_id": "new1", "attributes": {"k": 1}},
        {"geometry": {"type": "Polygon", "coordinates": [[[0, 0], [10, 10], [10, 0], [0, 10], [0, 0]]]},
         "class_id": veg, "source_id": "bad"},
    ]
    body = {"operation_id": str(uuid.uuid4()), "source_srid": 32643, "source_name": "old.geojson",
            "features": features, "dry_run": True}
    rep = m.request("POST", f"/api/v1/rooms/{code}/import", json=body)
    assert rep["total"] == 3 and len(rep["invalid"]) == 1 and len(rep["duplicates"]) == 1 and rep["imported"] == 0
    assert len(m.features()["features"]) == 1, "dry run does not write"
    # aborted when invalid and not skipping
    body.update(dry_run=False)
    rep = m.request("POST", f"/api/v1/rooms/{code}/import", json=body)
    assert rep["imported"] == 0 and "error" in rep
    body.update(skip_invalid=True, operation_id=str(uuid.uuid4()))
    rep = m.request("POST", f"/api/v1/rooms/{code}/import", json=body)
    assert rep["imported"] == 1
    feats = m.features()["features"]
    assert len(feats) == 2
    imported = [f for f in feats if f["attributes"].get("import_source_id") == "new1"][0]
    assert imported["attributes"]["import_source"] == "old.geojson"
    # retry is idempotent
    rep2 = m.request("POST", f"/api/v1/rooms/{code}/import", json=body)
    assert rep2["imported"] == 1 and len(m.features()["features"]) == 2


def test_import_transforms_wgs84(make_client):
    m = make_client("Mayur")
    code = m.create_room()["room"]["room_code"]
    rep = m.request("POST", f"/api/v1/rooms/{code}/import", json={
        "operation_id": str(uuid.uuid4()), "source_srid": 4326, "dry_run": False,
        "features": [{"geometry": square(73.85, 18.52, 0.001), "class_id": m.class_id("Vegetation")}]})
    assert rep["imported"] == 1
    x, y = m.features()["features"][0]["geometry"]["coordinates"][0][0]
    assert 300000 < x < 500000 and 2000000 < y < 2100000


def test_viewport_feature_retrieval_and_paging(make_client):
    m = make_client("M")
    m.create_room()
    for i in range(7):
        m.create_feature(square(i * 100, 0, 10))
    page1 = m.features(limit=3)
    assert len(page1["features"]) == 3 and page1["next_cursor"]
    page2 = m.features(limit=3, cursor=page1["next_cursor"])
    page3 = m.features(limit=3, cursor=page2["next_cursor"])
    ids = [f["id"] for f in page1["features"] + page2["features"] + page3["features"]]
    assert len(set(ids)) == 7 and page3["next_cursor"] is None
    view = m.features(bbox="150,0,350,10")
    assert len(view["features"]) == 2


def test_events_endpoint_and_snapshot_required(make_client, db_exec):
    m = make_client("M")
    code = m.create_room()["room"]["room_code"]
    for i in range(3):
        m.create_feature(square(i * 100, 0))
    ev = m.request("GET", f"/api/v1/rooms/{code}/events", params={"after": 0})
    assert [e["seq"] for e in ev["events"]] == [1, 2, 3] and ev["revision"] == 3
    db_exec("DELETE FROM room_events WHERE sequence_number <= 2 AND room_id = (SELECT id FROM rooms WHERE room_code=$1)",
            code)
    expect_error(lambda: m.request("GET", f"/api/v1/rooms/{code}/events", params={"after": 0}), 410,
                 "snapshot_required")
    ok = m.request("GET", f"/api/v1/rooms/{code}/events", params={"after": 2})
    assert [e["seq"] for e in ok["events"]] == [3]


def test_raster_metadata(make_client):
    host = make_client("Host")
    code = host.create_room()["room"]["room_code"]
    meta = {"name": "pune.tif", "crs": "EPSG:32643", "extent": [373000, 2046000, 383000, 2056000],
            "width": 10000, "height": 10000, "pixel_size_x": 1.0, "pixel_size_y": 1.0, "band_count": 3,
            "fingerprint": "sha256:abc"}
    d = host.request("PUT", f"/api/v1/rooms/{code}/raster", json=meta)
    assert d["settings"]["raster"]["width"] == 10000
    host.request("PATCH", f"/api/v1/rooms/{code}", json={"settings": {"enforce_boundary": True}})
    host.create_feature(square(374000, 2047000), "Vegetation")
    err = expect_error(lambda: host.create_feature(square(372000, 2047000), "Vegetation"), 422)
    assert err.body["error"]["details"]["issues"][0]["code"] == "outside_boundary"


def test_health_endpoints(server):
    import httpx

    assert httpx.get(server.url + "/health/live").json()["status"] == "ok"
    r = httpx.get(server.url + "/health/ready").json()
    assert r["database"] == "up" and r["schema_revision"] == "0001_initial"
    info = httpx.get(server.url + "/api/v1/info").json()
    assert info["protocol_version"] == 1
