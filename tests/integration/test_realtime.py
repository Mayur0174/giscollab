"""Real-time collaboration over real WebSockets (acceptance tests 3-9)."""
import json
import time
import uuid

import pytest

from helpers import ApiError, square


def room_pair(make_client):
    mayur = make_client("Mayur")
    code = mayur.create_room()["room"]["room_code"]
    chirag = make_client("Chirag")
    chirag.join(code, "74829")
    w1 = mayur.connect()
    w2 = chirag.connect()
    return mayur, chirag, w1, w2


def test_welcome_and_presence(make_client):
    mayur, chirag, w1, w2 = room_pair(make_client)
    assert w1["data"]["role"] == "host" and w2["data"]["role"] == "participant"
    assert w2["data"]["protocol_version"] == 1
    names = {p["display_name"] for p in w2["data"]["participants"]}
    assert names == {"Mayur", "Chirag"}
    joined = mayur.wait_for("participant.joined")
    assert joined["data"]["display_name"] == "Chirag" and joined["seq"] is None
    colors = {p["color"] for p in w2["data"]["participants"]}
    assert len(colors) == 2, "each participant gets a distinct colour"
    chirag.send("presence.update", {"activity": "Drawing Building"})
    upd = mayur.wait_for("participant.updated")
    assert upd["data"]["activity"] == "Drawing Building"
    chirag.disconnect()
    left = mayur.wait_for("participant.left")
    assert left["data"]["participant_id"] == chirag.participant_id


def test_live_drawing_is_seen_before_completion_and_commit_broadcast(make_client):
    """Acceptance tests 3 and 5."""
    mayur, chirag, _, _ = room_pair(make_client)
    did = str(uuid.uuid4())
    cls = mayur.class_id("Buildings")
    mayur.send("drawing.started", {"drawing_id": did, "class_id": cls, "vertices": []})
    started = chirag.wait_for("drawing.started")
    assert started["data"]["participant_id"] == mayur.participant_id and started["sender"] == mayur.participant_id

    pts = [(373000, 2046000), (373020, 2046000), (373020, 2046020)]
    for i, (x, y) in enumerate(pts):
        mayur.send("drawing.vertex_added", {"drawing_id": did, "index": i, "x": x, "y": y})
        v = chirag.wait_for("drawing.vertex_added")
        assert (v["data"]["x"], v["data"]["y"]) == (x, y) and v["data"]["vertex_count"] == i + 1
        mayur.send("drawing.cursor_moved", {"drawing_id": did, "x": x + 5, "y": y + 5})
        cm = chirag.wait_for("drawing.cursor_moved")
        assert cm["data"]["x"] == x + 5

    # undo last vertex while drawing
    mayur.send("drawing.vertex_removed", {"drawing_id": did, "index": 2})
    rm = chirag.wait_for("drawing.vertex_removed")
    assert rm["data"]["vertex_count"] == 2
    mayur.send("drawing.vertex_added", {"drawing_id": did, "index": 2, "x": 373020, "y": 2046020})
    chirag.wait_for("drawing.vertex_added")

    # out-of-sync index is rejected with a recovery hint
    mayur.send("drawing.vertex_added", {"drawing_id": did, "index": 9, "x": 1, "y": 1})
    err = mayur.wait_for("error")
    assert err["data"]["code"] == "drawing_out_of_sync" and err["data"]["expected_index"] == 3

    # commit
    geom = {"type": "Polygon", "coordinates": [[list(p) for p in pts] + [list(pts[0])]]}
    res = mayur.request("POST", f"/api/v1/rooms/{mayur.room_code}/features", json={
        "operation_id": str(uuid.uuid4()), "class_id": cls, "geometry": geom, "drawing_id": did})
    mayur.send("drawing.completed", {"drawing_id": did, "feature_id": res["feature"]["id"]})
    for c in (mayur, chirag):
        created = c.wait_for("feature.created")
        assert created["data"]["feature"]["id"] == res["feature"]["id"]
        assert created["seq"] == res["revision"]
        assert created["data"]["drawing_id"] == did
    done = chirag.wait_for("drawing.completed")
    assert done["data"]["feature_id"] == res["feature"]["id"]


def test_simultaneous_drawing(make_client):
    """Acceptance test 4."""
    mayur, chirag, _, _ = room_pair(make_client)
    d1, d2 = str(uuid.uuid4()), str(uuid.uuid4())
    mayur.send("drawing.started", {"drawing_id": d1, "vertices": [[0, 0]]})
    chirag.send("drawing.started", {"drawing_id": d2, "vertices": [[100, 100]]})
    assert chirag.wait_for("drawing.started")["data"]["drawing_id"] == d1
    assert mayur.wait_for("drawing.started")["data"]["drawing_id"] == d2
    mayur.send("drawing.vertex_added", {"drawing_id": d1, "index": 1, "x": 10, "y": 0})
    chirag.send("drawing.vertex_added", {"drawing_id": d2, "index": 1, "x": 110, "y": 100})
    assert chirag.wait_for("drawing.vertex_added")["data"]["drawing_id"] == d1
    assert mayur.wait_for("drawing.vertex_added")["data"]["drawing_id"] == d2
    # a participant cannot hijack another's drawing
    chirag.send("drawing.vertex_added", {"drawing_id": d1, "index": 2, "x": 5, "y": 5})
    assert chirag.wait_for("error")["data"]["code"] == "drawing_unknown"
    # cancellation removes the preview and saves nothing
    mayur.send("drawing.cancelled", {"drawing_id": d1})
    assert chirag.wait_for("drawing.cancelled")["data"]["drawing_id"] == d1
    assert mayur.features()["features"] == []


def test_late_joiner_receives_active_drawings_and_drawing_expiry(make_client):
    mayur = make_client("Mayur")
    code = mayur.create_room()["room"]["room_code"]
    mayur.connect()
    did = str(uuid.uuid4())
    mayur.send("drawing.started", {"drawing_id": did, "vertices": [[0, 0], [5, 0]]})
    time.sleep(0.3)
    late = make_client("Late")
    late.join(code, "74829")
    welcome = late.connect()
    drawings = welcome["data"]["drawings"]
    assert len(drawings) == 1 and drawings[0]["vertices"] == [[0, 0], [5, 0]]
    # abandoned drawings expire (test server: 4 s)
    exp = late.wait_for("drawing.expired", timeout=10)
    assert exp["data"]["drawing_id"] == did


def test_cursor_sharing_and_coalescing(make_client):
    mayur, chirag, _, _ = room_pair(make_client)
    for i in range(50):
        mayur.send("cursor.moved", {"x": 373000 + i, "y": 2046000})
    last = None
    deadline = time.time() + 3
    while time.time() < deadline:
        try:
            m = chirag.wait_for("cursor.moved", timeout=0.5)
            last = m
            if m["data"]["x"] == 373049:
                break
        except TimeoutError:
            break
    assert last is not None and last["data"]["x"] == 373049, "latest cursor position always delivered"
    assert last["data"]["participant_id"] == mayur.participant_id
    mayur.send("cursor.hidden", {})
    chirag.wait_for("cursor.hidden")


def test_live_editing_with_lock(make_client):
    """Acceptance test 6."""
    mayur, chirag, _, _ = room_pair(make_client)
    f = mayur.create_feature(square(0, 0, 10))["feature"]
    chirag.wait_for("feature.created")
    # preview without lock rejected
    chirag.send("feature.edit_preview", {"feature_id": f["id"], "geometry": square(0, 0, 12)})
    assert chirag.wait_for("error")["data"]["code"] == "lock_required"

    lock = chirag.lock(f["id"])
    locked = mayur.wait_for("feature.locked")
    assert locked["data"]["participant_id"] == chirag.participant_id
    moved = {"type": "Polygon", "coordinates": [[[0, 0], [15, 0], [10, 10], [0, 10], [0, 0]]]}
    chirag.send("feature.edit_preview", {"feature_id": f["id"], "geometry": moved})
    prev = mayur.wait_for("feature.edit_preview")
    assert prev["data"]["geometry"] == moved and prev["data"]["participant_id"] == chirag.participant_id
    # committed geometry unchanged until save
    assert mayur.request("GET", f"/api/v1/rooms/{mayur.room_code}/features/{f['id']}")["geometry"] == f["geometry"]
    chirag.update_feature(f["id"], 1, lock_token=lock["lock_token"], geometry=moved)
    upd = mayur.wait_for("feature.updated")
    assert upd["data"]["feature"]["geometry"] == moved and upd["data"]["feature"]["version"] == 2
    unl = mayur.wait_for("feature.unlocked")
    assert unl["data"]["feature_id"] == f["id"]
    chirag.wait_for("feature.updated")


def test_lock_contention_notification(make_client):
    """Acceptance test 7."""
    mayur, chirag, _, _ = room_pair(make_client)
    f = mayur.create_feature(square(0, 0))["feature"]
    mayur.lock(f["id"])
    with pytest.raises(ApiError) as ei:
        chirag.lock(f["id"])
    assert ei.value.status == 423
    assert "Mayur is currently editing" in ei.value.body["error"]["message"]


def test_deletion_sync(make_client):
    """Acceptance test 8."""
    mayur, chirag, _, _ = room_pair(make_client)
    f = mayur.create_feature(square(0, 0))["feature"]
    chirag.wait_for("feature.created")
    mayur.delete_feature(f["id"], 1)
    d = chirag.wait_for("feature.deleted")
    assert d["data"]["feature_id"] == f["id"] and d["seq"] > 0
    assert chirag.features()["features"] == []


def test_reconnection_replays_missed_events(make_client):
    """Acceptance test 9."""
    mayur, chirag, _, _ = room_pair(make_client)
    first = mayur.create_feature(square(0, 0))["feature"]
    chirag.wait_for("feature.created")
    rev = chirag.revision
    chirag.disconnect()
    ids = [mayur.create_feature(square(100 * (i + 1), 0))["feature"]["id"] for i in range(4)]
    mayur.delete_feature(first["id"], 1)
    welcome = chirag.connect(last_revision=rev)
    assert welcome["data"]["replayed"] == 5 and not welcome["data"]["snapshot_required"]
    msgs = []
    deadline = time.time() + 5
    while len(msgs) < 5 and time.time() < deadline:
        m = chirag.events.get(timeout=5)
        if m.get("seq") is not None:
            msgs.append(m)
    seqs = [m["seq"] for m in msgs]
    assert seqs == list(range(rev + 1, rev + 6)), "missed events replayed in order without gaps"
    created = [m["data"]["feature"]["id"] for m in msgs if m["type"] == "feature.created"]
    assert created == ids
    assert msgs[-1]["type"] == "feature.deleted"


def test_reconnect_with_pruned_events_requires_snapshot(make_client, db_exec):
    mayur, chirag, _, _ = room_pair(make_client)
    chirag.disconnect()
    for i in range(3):
        mayur.create_feature(square(100 * i, 0))
    db_exec("DELETE FROM room_events WHERE room_id = (SELECT id FROM rooms WHERE room_code=$1)", mayur.room_code)
    welcome = chirag.connect(last_revision=0)
    assert welcome["data"]["snapshot_required"] is True


def test_ws_auth_required_and_bad_token(make_client, server):
    from websockets.sync.client import connect

    c = make_client("C")
    code = c.create_room()["room"]["room_code"]
    url = server.url.replace("http://", "ws://") + f"/ws/v1/rooms/{code}"
    with connect(url) as ws:
        ws.send(json.dumps({"v": 1, "type": "ping", "data": {}}))
        msg = json.loads(ws.recv(timeout=5))
        assert msg["type"] == "error" and msg["data"]["code"] == "auth_required"
    with connect(url) as ws:
        ws.send(json.dumps({"v": 1, "type": "auth", "data": {"token": "x" * 43}}))
        msg = json.loads(ws.recv(timeout=5))
        assert msg["data"]["code"] == "invalid_session"
    other = make_client("Other")
    other.create_room()
    with connect(url) as ws:
        ws.send(json.dumps({"v": 1, "type": "auth", "data": {"token": other.token}}))
        msg = json.loads(ws.recv(timeout=5))
        assert msg["data"]["code"] == "wrong_room"


def test_invalid_messages_and_heartbeat(make_client):
    mayur, chirag, _, _ = room_pair(make_client)
    mayur.ws.send("not json")
    assert mayur.wait_for("error")["data"]["code"] == "invalid_message"
    mayur.ws.send(json.dumps({"v": 1, "type": "system.exec", "data": {"cmd": "rm -rf /"}}))
    assert mayur.wait_for("error")["data"]["code"] == "invalid_message"
    mayur.ws.send(json.dumps({"v": 99, "type": "ping", "data": {}}))
    assert mayur.wait_for("error")["data"]["code"] == "invalid_message"
    mayur.send("ping", {})
    pong = mayur.wait_for("pong")
    assert pong["data"]["revision"] >= 0


def test_kick_on_removal_and_room_close(make_client):
    host, p, _, _ = room_pair(make_client)
    host.request("POST", f"/api/v1/rooms/{host.room_code}/participants/{p.participant_id}/remove")
    revoked = p.wait_for("session.revoked")
    assert revoked["data"]["code"] == 4403
    p.wait_for("_closed")
    host.request("POST", f"/api/v1/rooms/{host.room_code}/close", json={})
    host.wait_for("room.closed")


def test_session_replaced_by_newer_connection(make_client):
    mayur, chirag, _, _ = room_pair(make_client)
    old_ws = chirag.ws
    old_events = chirag.events
    chirag.events = __import__("queue").Queue()
    chirag.connect()
    # old socket is closed with "replaced"
    deadline = time.time() + 5
    closed = None
    while time.time() < deadline:
        m = old_events.get(timeout=5)
        if m["type"] == "_closed":
            closed = m
            break
    assert closed is not None and closed["code"] == 4409
    del old_ws


def test_host_transfer_offer_delivered_over_ws(make_client):
    host, p, _, _ = room_pair(make_client)
    host.request("POST", f"/api/v1/rooms/{host.room_code}/host/transfer", json={"participant_id": p.participant_id})
    offer = p.wait_for("host.transfer_offered")
    p.request("POST", f"/api/v1/rooms/{host.room_code}/host/accept", json={"transfer_id": offer["data"]["transfer_id"]})
    ch = host.wait_for("room.host_changed")
    assert ch["data"]["host_participant_id"] == p.participant_id and ch["seq"] is not None


def test_room_settings_changes_are_broadcast(make_client):
    host, p, _, _ = room_pair(make_client)
    host.request("PATCH", f"/api/v1/rooms/{host.room_code}", json={"project_name": "Updated",
                                                                    "settings": {"cursor_rate_hz": 10}})
    upd = p.wait_for("room.updated")
    assert upd["data"]["project_name"] == "Updated" and upd["data"]["settings"]["cursor_rate_hz"] == 10
    cls = host.request("POST", f"/api/v1/rooms/{host.room_code}/classes", json={"name": "Water Bodies"})
    created = p.wait_for("class.created")
    assert created["data"]["class"]["id"] == cls["id"]
