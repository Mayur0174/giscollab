"""Propagation latency measurement for small live events.

Target (from the requirements): sub-200 ms propagation for small live
events under suitable network conditions.  This test measures it on the
local machine (loopback network), so it validates server-side overhead
rather than internet latency.
"""
import statistics
import time
import uuid

from helpers import square


def _room(make_client, n=5):
    clients = [make_client(f"p{i}") for i in range(n)]
    code = clients[0].create_room(max_participants=n)["room"]["room_code"]
    for c in clients[1:]:
        c.join(code, "74829")
    for c in clients:
        c.connect()
    for c in clients:
        c.drain()
    return clients


def test_vertex_event_propagation_latency(make_client):
    clients = _room(make_client)
    sender, receivers = clients[0], clients[1:]
    did = str(uuid.uuid4())
    sender.send("drawing.started", {"drawing_id": did, "vertices": []})
    for r in receivers:
        r.wait_for("drawing.started")
    latencies = []
    for i in range(100):
        t0 = time.perf_counter()
        sender.send("drawing.vertex_added", {"drawing_id": did, "index": i, "x": float(i), "y": 0.0})
        for r in receivers:
            m = r.wait_for("drawing.vertex_added", predicate=lambda m, i=i: m["data"]["index"] == i)
            latencies.append((m["_recv"] - t0) * 1000)
        time.sleep(0.01)
    p50 = statistics.median(latencies)
    p95 = sorted(latencies)[int(len(latencies) * 0.95)]
    print(f"\nvertex propagation over loopback, 4 receivers: p50={p50:.1f} ms p95={p95:.1f} ms max={max(latencies):.1f} ms")
    assert p95 < 200


def test_cursor_stream_at_20hz_with_five_users(make_client):
    clients = _room(make_client)
    duration = 3.0
    start = time.perf_counter()
    sent = 0
    while time.perf_counter() - start < duration:
        for c in clients:
            c.send("cursor.moved", {"x": time.perf_counter(), "y": 1.0})
            sent += 1
        time.sleep(0.05)  # 20 Hz per participant
    time.sleep(0.5)
    for c in clients:
        cursors = [m for m in c.drain() if m.get("type") == "cursor.moved"]
        senders = {m["data"]["participant_id"] for m in cursors}
        assert len(senders) == 4, "every other participant's cursor is received"
        assert not [m for m in c.all_events if m.get("type") == "error"], "no rate limiting at 20 Hz"
    print(f"\nsent {sent} cursor updates from 5 users at 20 Hz without errors")


def test_commit_propagation_latency(make_client):
    clients = _room(make_client)
    lat = []
    for i in range(20):
        t0 = time.perf_counter()
        clients[0].create_feature(square(i * 50, 0, 10))
        for r in clients[1:]:
            m = r.wait_for("feature.created")
            lat.append((m["_recv"] - t0) * 1000)
    p95 = sorted(lat)[int(len(lat) * 0.95)]
    print(f"\ncommit -> broadcast (incl. validation + DB transaction): median={statistics.median(lat):.1f} ms p95={p95:.1f} ms")
    assert p95 < 500
