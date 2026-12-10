"""Multi-user tests: five simultaneous clients, races, restarts."""
import threading
import time
import uuid
from concurrent.futures import ThreadPoolExecutor

import pytest

from conftest import ServerProcess
from helpers import ApiError, CollabClient, square

N = 5


def make_room(make_client, n=N, base_url=None):
    clients = [make_client(f"user{i}", base_url=base_url) for i in range(n)]
    code = clients[0].create_room(max_participants=n)["room"]["room_code"]
    for c in clients[1:]:
        c.join(code, "74829")
    for c in clients:
        c.connect()
    return clients, code


def collect_seq_events(client, count, timeout=15):
    out = []
    deadline = time.time() + timeout
    while len(out) < count and time.time() < deadline:
        try:
            m = client.events.get(timeout=max(0.05, deadline - time.time()))
        except Exception:
            break
        if m.get("seq") is not None:
            out.append(m)
    return out


def test_five_clients_simultaneous_creation_ordered_delivery(make_client):
    clients, _ = make_room(make_client)
    for c in clients:
        c.drain()
    per_client = 6
    barrier = threading.Barrier(N)

    def work(i):
        c = clients[i]
        barrier.wait()
        return [c.create_feature(square(i * 1000 + j * 20, 0, 10))["feature"]["id"] for j in range(per_client)]

    with ThreadPoolExecutor(N) as ex:
        results = list(ex.map(work, range(N)))
    all_ids = {fid for r in results for fid in r}
    assert len(all_ids) == N * per_client
    for c in clients:
        evs = collect_seq_events(c, N * per_client)
        seqs = [e["seq"] for e in evs]
        assert len(seqs) == N * per_client, f"{c.name} got {len(seqs)} events"
        assert seqs == sorted(seqs) and seqs == list(range(seqs[0], seqs[0] + len(seqs))), "gap-free ordered"
        assert {e["data"]["feature"]["id"] for e in evs} == all_ids
    assert len(clients[0].features()["features"]) == N * per_client


def test_live_vertex_broadcast_to_all(make_client):
    clients, _ = make_room(make_client)
    for c in clients:
        c.drain()
    drawings = {c.participant_id: str(uuid.uuid4()) for c in clients}
    for c in clients:
        c.send("drawing.started", {"drawing_id": drawings[c.participant_id], "vertices": []})
        for i in range(3):
            c.send("drawing.vertex_added", {"drawing_id": drawings[c.participant_id], "index": i, "x": i, "y": i})
    for c in clients:
        got = set()
        deadline = time.time() + 5
        while len(got) < (N - 1) * 3 and time.time() < deadline:
            m = c.events.get(timeout=5)
            if m["type"] == "drawing.vertex_added":
                got.add((m["data"]["drawing_id"], m["data"]["index"]))
        expected = {(d, i) for pid, d in drawings.items() if pid != c.participant_id for i in range(3)}
        assert got == expected


def test_concurrent_lock_attempts_single_winner(make_client):
    clients, _ = make_room(make_client)
    f = clients[0].create_feature(square(0, 0))["feature"]
    barrier = threading.Barrier(N)

    def attempt(c):
        barrier.wait()
        try:
            return ("ok", c.lock(f["id"]))
        except ApiError as e:
            return ("err", e.status)

    with ThreadPoolExecutor(N) as ex:
        res = list(ex.map(attempt, clients))
    winners = [r for r in res if r[0] == "ok"]
    assert len(winners) == 1, res
    assert all(r[1] == 423 for r in res if r[0] == "err")


def test_conflicting_modifications_one_wins(make_client):
    clients, _ = make_room(make_client)
    f = clients[0].create_feature(square(0, 0))["feature"]
    barrier = threading.Barrier(N)

    def modify(i):
        barrier.wait()
        try:
            return ("ok", clients[i].update_feature(f["id"], 1, attributes={"by": i}))
        except ApiError as e:
            return ("err", e.status, e.code)

    with ThreadPoolExecutor(N) as ex:
        res = list(ex.map(modify, range(N)))
    ok = [r for r in res if r[0] == "ok"]
    assert len(ok) == 1, res
    assert all(r[2] == "version_conflict" for r in res if r[0] == "err")
    final = clients[0].request("GET", f"/api/v1/rooms/{clients[0].room_code}/features/{f['id']}")
    assert final["version"] == 2


def test_simultaneous_deletions(make_client):
    clients, _ = make_room(make_client)
    f = clients[0].create_feature(square(0, 0))["feature"]
    barrier = threading.Barrier(N)

    def delete(c):
        barrier.wait()
        try:
            c.delete_feature(f["id"], 1)
            return "ok"
        except ApiError as e:
            return e.code

    with ThreadPoolExecutor(N) as ex:
        res = list(ex.map(delete, clients))
    assert res.count("ok") == 1, res
    assert all(r in ("feature_deleted", "version_conflict") for r in res if r != "ok")
    hist = clients[0].request("GET", f"/api/v1/rooms/{clients[0].room_code}/history", params={"feature_id": f["id"]})
    assert [h["operation_type"] for h in hist["entries"]].count("deleted") == 1


def test_concurrent_overlap_prevention(make_client):
    """Two users draw overlapping buildings at the same instant: only one is accepted."""
    clients, _ = make_room(make_client)
    barrier = threading.Barrier(N)

    def create(i):
        barrier.wait()
        try:
            clients[i].create_feature(square(i, i, 50), "Buildings")
            return "ok"
        except ApiError as e:
            return e.code

    with ThreadPoolExecutor(N) as ex:
        res = list(ex.map(create, range(N)))
    assert res.count("ok") == 1, res


def test_duplicate_retries_under_concurrency(make_client):
    clients, _ = make_room(make_client, n=1)
    c = clients[0]
    op = str(uuid.uuid4())
    barrier = threading.Barrier(6)

    def retry(_):
        barrier.wait()
        return c.create_feature(square(0, 0), op_id=op)["feature"]["id"]

    with ThreadPoolExecutor(6) as ex:
        ids = set(ex.map(retry, range(6)))
    assert len(ids) == 1
    assert len(c.features()["features"]) == 1


def test_client_disconnect_does_not_affect_others(make_client):
    clients, _ = make_room(make_client)
    clients[2].disconnect()
    clients[3].disconnect()
    clients[0].create_feature(square(0, 0))
    for c in (clients[1], clients[4]):
        c.wait_for("feature.created")


def test_server_restart_recovery_and_persistence(migrated_db):
    """Server restart (and 'next day' persistence, acceptance test 10)."""
    srv = ServerProcess()
    srv.start()
    a = CollabClient(srv.url, "Mayur")
    b = CollabClient(srv.url, "Chirag")
    try:
        code = a.create_room()["room"]["room_code"]
        b.join(code, "74829")
        a.connect()
        b.connect()
        f1 = a.create_feature(square(0, 0))["feature"]
        b.wait_for("feature.created")
        rev = b.revision

        srv.kill()  # crash
        for c in (a, b):
            c.wait_for("_closed", timeout=10)
        srv.start()  # backend restarts on another port
        a.base_url = b.base_url = srv.url
        a.http.base_url = b.http.base_url = srv.url

        # sessions survive restarts; clients reconnect and resync
        a.connect()
        b.connect(last_revision=rev)
        f2 = a.create_feature(square(100, 0))["feature"]
        got = b.wait_for("feature.created")
        assert got["data"]["feature"]["id"] == f2["id"] and got["seq"] == rev + 1

        # everyone leaves (closes QGIS); later they rejoin with the room key
        a.disconnect()
        b.disconnect()
        a2 = CollabClient(srv.url, "Mayur")
        a2.client_id = a.client_id
        a2.join(code, "74829", host_token=a.host_token)
        ids = {f["id"] for f in a2.features()["features"]}
        assert ids == {f1["id"], f2["id"]}
        a2.close()
    finally:
        a.close()
        b.close()
        srv.stop()


def test_room_capacity_race(make_client):
    host = make_client("Host")
    code = host.create_room(max_participants=3)["room"]["room_code"]
    joiners = [make_client(f"j{i}") for i in range(6)]
    barrier = threading.Barrier(6)

    def join(c):
        barrier.wait()
        try:
            c.join(code, "74829")
            return "ok"
        except ApiError as e:
            return e.code

    with ThreadPoolExecutor(6) as ex:
        res = list(ex.map(join, joiners))
    assert res.count("ok") == 2, res  # host + 2 = 3
    assert all(r == "room_full" for r in res if r != "ok")


@pytest.mark.parametrize("n_rooms", [3])
def test_rooms_are_isolated(make_client, n_rooms):
    rooms = []
    for r in range(n_rooms):
        clients, code = make_room(make_client, n=2)
        rooms.append(clients)
    rooms[0][0].create_feature(square(0, 0))
    rooms[0][1].wait_for("feature.created")
    for clients in rooms[1:]:
        for c in clients:
            assert not [m for m in c.drain() if m.get("type") == "feature.created"]
