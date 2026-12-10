"""Headless end-to-end tests of the QGIS plugin against a live backend.

Runs inside QGIS's own Python (it needs ``qgis.core``/``qgis.gui``), so it is
a standalone script rather than a pytest module.  ``test_plugin_suite.py``
starts a server and runs this script in a subprocess.

    QT_QPA_PLATFORM=offscreen python3 tests/plugin/qgis_plugin_suite.py http://127.0.0.1:8765

Two plugin instances (two controllers, each with its own map canvas and
settings) share one QGIS application.  They talk to the server exactly as two
separate desktops would: over HTTP and WebSocket, asynchronously on the Qt
event loop.  Client A's canvas uses the room CRS (EPSG:3857); client B's
canvas uses EPSG:4326 so every live message crosses a CRS transformation.
"""
from __future__ import annotations

import json
import os
import sys
import tempfile
import time
import traceback
import uuid
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "qgis_plugin"))

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
_profile = tempfile.mkdtemp(prefix="qgis-collab-test-profile-")
os.environ["QGIS_CUSTOM_CONFIG_PATH"] = _profile

from qgis.core import (  # noqa: E402
    QgsApplication,
    QgsCoordinateReferenceSystem,
    QgsPointXY,
    QgsProject,
    QgsRectangle,
    QgsVectorLayer,
)

APP = QgsApplication([], True)
APP.initQgis()

if os.environ.get("COLLAB_TEST_EXTRA_CA"):
    # Test-only: trust a private CA (e.g. Caddy's local CA for https://localhost).
    from qgis.PyQt.QtNetwork import QSslCertificate, QSslConfiguration

    _cfg = QSslConfiguration.defaultConfiguration()
    _cfg.setCaCertificates(_cfg.caCertificates() + QSslCertificate.fromPath(os.environ["COLLAB_TEST_EXTRA_CA"]))
    QSslConfiguration.setDefaultConfiguration(_cfg)

from qgis.gui import QgsMapCanvas, QgsMapMouseEvent  # noqa: E402
from qgis.PyQt.QtCore import QEvent, QPointF, Qt  # noqa: E402
from qgis.PyQt.QtGui import QMouseEvent  # noqa: E402

from qgis_collab.controller import TOOL_DELETE, TOOL_DRAW, TOOL_EDIT, TOOL_NONE, CollabController  # noqa: E402
from qgis_collab.services.recovery_manager import STATUS_REJECTED  # noqa: E402
from qgis_collab.services.session_manager import SessionManager, normalize_server_url  # noqa: E402
from qgis_collab.utils.compat import qt_enum  # noqa: E402
from qgis_collab.utils.geometry import geojson_to_geometry  # noqa: E402

SERVER = sys.argv[1] if len(sys.argv) > 1 else os.environ.get("COLLAB_TEST_SERVER", "http://127.0.0.1:8765")
LEFT = qt_enum(Qt, "MouseButton.LeftButton", "LeftButton")
RIGHT = qt_enum(Qt, "MouseButton.RightButton", "RightButton")
NO_MOD = qt_enum(Qt, "KeyboardModifier.NoModifier", "NoModifier")
RELEASE = qt_enum(QEvent, "Type.MouseButtonRelease", "MouseButtonRelease")
MOVE = qt_enum(QEvent, "Type.MouseMove", "MouseMove")
ROOM_CRS = "EPSG:3857"
X0, Y0 = 8_200_000.0, 2_100_000.0  # somewhere in India, Web Mercator metres


# ----------------------------------------------------------------- helpers
class IsolatedSettings(SessionManager):
    """Per-client settings: separate client ID / name / host tokens."""

    def __init__(self, client_id: str, server: str) -> None:
        super().__init__()
        self._cid = client_id
        self._url = normalize_server_url(server)
        self._name = ""
        self._tokens = {}

    @property
    def client_id(self) -> str:
        return self._cid

    @property
    def server_url(self) -> str:
        return self._url

    @server_url.setter
    def server_url(self, url: str) -> None:
        self._url = normalize_server_url(url)

    @property
    def display_name(self) -> str:
        return self._name

    @display_name.setter
    def display_name(self, v: str) -> None:
        self._name = v

    def store_host_token(self, server, room_code, token):
        self._tokens[(server, room_code)] = token
        return True, "stored (test)"

    def load_host_token(self, server, room_code):
        return self._tokens.get((server, room_code))

    def has_host_token(self, server, room_code):
        return (server, room_code) in self._tokens

    def forget_host_token(self, server, room_code):
        self._tokens.pop((server, room_code), None)


def make_iface(crs: str) -> mock.MagicMock:
    canvas = QgsMapCanvas()
    canvas.resize(800, 600)
    canvas.setDestinationCrs(QgsCoordinateReferenceSystem(crs))
    canvas.show()
    iface = mock.MagicMock()
    iface.mapCanvas.return_value = canvas
    iface.mainWindow.return_value = None
    return iface


def wait_until(cond, timeout=10.0, what="condition"):
    end = time.monotonic() + timeout
    while time.monotonic() < end:
        APP.processEvents()
        try:
            if cond():
                return True
        except Exception:
            pass
        time.sleep(0.005)
    raise AssertionError(f"timed out waiting for {what}")


def pump(seconds: float) -> None:
    end = time.monotonic() + seconds
    while time.monotonic() < end:
        APP.processEvents()
        time.sleep(0.005)


def call(fn, *args, timeout=15.0, **kwargs):
    """Call an async controller method taking a callback; wait for the result."""
    import inspect

    box = []
    cb = lambda *res: box.append(res)  # noqa: E731
    params = inspect.signature(fn).parameters
    if "callback" in params:
        fn(*args, callback=cb, **kwargs)
    elif "cb" in params:
        fn(*args, cb=cb, **kwargs)
    else:
        fn(*args, cb, **kwargs)
    wait_until(lambda: box, timeout, f"callback of {getattr(fn, '__name__', fn)}")
    return box[0] if len(box[0]) > 1 else box[0][0]


def zoom_to(ctrl: CollabController, x: float, y: float, half: float = 400.0) -> None:
    """Center the client's canvas on a room-CRS point."""
    c = ctrl.canvas
    p1 = ctrl.bridge.to_canvas_point(QgsPointXY(x - half, y - half))
    p2 = ctrl.bridge.to_canvas_point(QgsPointXY(x + half, y + half))
    c.setExtent(QgsRectangle(p1, p2))
    c.refresh()
    APP.processEvents()


def mouse(ctrl: CollabController, kind, x: float, y: float, button=LEFT) -> QgsMapMouseEvent:
    """Build a real QgsMapMouseEvent at room-CRS coordinates (x, y)."""
    canvas_pt = ctrl.bridge.to_canvas_point(QgsPointXY(x, y))
    px = ctrl.canvas.getCoordinateTransform().transform(canvas_pt)
    buttons = button if kind != MOVE else qt_enum(Qt, "MouseButton.NoButton", "NoButton")
    ev = QMouseEvent(kind, QPointF(px.x(), px.y()), button if kind != MOVE else buttons, buttons, NO_MOD)
    return QgsMapMouseEvent(ctrl.canvas, ev)


def square(cx, cy, s):
    return [[cx, cy], [cx + s, cy], [cx + s, cy + s], [cx, cy + s], [cx, cy]]


def poly(cx, cy, s):
    return {"type": "Polygon", "coordinates": [square(cx, cy, s)]}


# ------------------------------------------------------------------ state
class S:
    a: CollabController = None
    b: CollabController = None
    room_code = ""
    key = "04821"
    messages = {"a": [], "b": []}
    feature_id = ""


def setup_clients():
    tmp = tempfile.mkdtemp(prefix="collab-recovery-")
    S.a = CollabController(make_iface(ROOM_CRS), recovery_path=os.path.join(tmp, "a.sqlite"),
                           settings=IsolatedSettings("client-a-" + uuid.uuid4().hex[:8], SERVER))
    S.b = CollabController(make_iface("EPSG:4326"), recovery_path=os.path.join(tmp, "b.sqlite"),
                           settings=IsolatedSettings("client-b-" + uuid.uuid4().hex[:8], SERVER))
    S.a.message.connect(lambda t, lvl: S.messages["a"].append((lvl, t)))
    S.b.message.connect(lambda t, lvl: S.messages["b"].append((lvl, t)))


# ------------------------------------------------------------------- tests
def test_server_reachable():
    res = call(S.a.test_connection, SERVER)
    assert res.ok, res.message
    assert res.data["protocol_version"] == 1


def test_host_token_auth_storage():
    """The real SessionManager stores the host token in the QGIS auth DB."""
    am = QgsApplication.authManager()
    assert am is not None and not am.isDisabled(), "QGIS auth manager unavailable"
    am.setMasterPassword("collab-test-master", True)
    sm = SessionManager()
    ok, msg = sm.store_host_token("https://collab.test", "01234", "secret-host-token-value")
    assert ok, msg
    assert sm.has_host_token("https://collab.test", "01234")
    assert sm.load_host_token("https://collab.test", "01234") == "secret-host-token-value"
    sm.forget_host_token("https://collab.test", "01234")
    assert not sm.has_host_token("https://collab.test", "01234")


def test_create_room_and_enter():
    classes = [{"name": "Building", "color": "#e31a1c"}, {"name": "Road", "color": "#ff7f00"}]
    res, stored, _msg = call(S.a.create_room, "Plugin E2E", "Alice", S.key, 5, ROOM_CRS, classes, "single")
    assert res.ok, res.message
    assert stored
    S.room_code = res.data["room"]["room_code"]
    assert len(S.room_code) == 5 and S.room_code.isdigit()
    S.a.enter_room(res.data["room"], res.data["session"])
    wait_until(lambda: S.a.connected, what="A connected")
    assert S.a.room.is_host
    assert S.a.layers.layers, "annotation layer created"
    assert QgsProject.instance().layerTreeRoot().findGroup(
        f"QGIS Collab – Plugin E2E ({S.room_code})") is not None


def test_lookup_and_join():
    res = call(S.b.lookup_room, S.room_code)
    assert res.ok and res.data["joinable"], res.message
    res = call(S.b.join_room, S.room_code, S.key, "Bob")
    assert res.ok, res.message
    assert res.data["role"] == "participant"
    S.b.enter_room(res.data["room"], res.data["session"])
    wait_until(lambda: S.b.connected, what="B connected")
    wait_until(lambda: len(S.a.sync.participants) == 2 and len(S.b.sync.participants) == 2, what="presence")


def test_wrong_key_rejected():
    res = call(S.b.api.join_room, {"room_code": S.room_code, "secret_key": "99999", "display_name": "Mallory"})
    assert res.status == 403 and res.error_code == "invalid_key", (res.status, res.error_code)


def test_live_cursor_crosses_crs():
    zoom_to(S.a, X0, Y0)
    zoom_to(S.b, X0, Y0)
    pid_a = S.a.room.participant_id
    S.a.canvas.xyCoordinates.emit(S.a.bridge.to_canvas_point(QgsPointXY(X0 + 10, Y0 + 20)))
    wait_until(lambda: pid_a in S.b.cursors.canonical, what="A's cursor at B")
    x, y = S.b.cursors.canonical[pid_a]
    assert abs(x - (X0 + 10)) < 1e-3 and abs(y - (Y0 + 20)) < 1e-3, (x, y)
    item = S.b.cursors.items[pid_a]
    assert item.isVisible() and item.name == "Alice"


def test_live_drawing_with_mouse_events():
    a, b = S.a, S.b
    a.set_active_class(next(iter(a.room.sorted_classes())).id)
    a.set_tool(TOOL_DRAW)
    assert a.tool == TOOL_DRAW and a.canvas.mapTool() is a.draw_tool
    pts = [(X0, Y0), (X0 + 100, Y0), (X0 + 100, Y0 + 100)]
    for x, y in pts:
        a.draw_tool.canvasReleaseEvent(mouse(a, RELEASE, x, y))
    assert a.draw_tool.is_drawing() and len(a.draw_tool.vertices) == 3
    did = a.draw_tool.drawing_id
    wait_until(lambda: len(b.previews.drawing_vertices(did)) == 3, what="B sees 3 vertices")
    px = a.canvas.mapUnitsPerPixel()  # mouse events are quantised to whole pixels
    for (ex, ey), (gx, gy) in zip(pts, b.previews.drawing_vertices(did)):
        assert abs(ex - gx) <= px and abs(ey - gy) <= px, ((ex, ey), (gx, gy), px)
    # rubber band follows the mouse
    a.draw_tool.canvasMoveEvent(mouse(a, MOVE, X0 + 20, Y0 + 150))
    wait_until(lambda: b.previews.drawings[did].cursor is not None, what="drawing cursor at B")
    # Backspace semantics: remove the last vertex, then add it back
    a.draw_tool.remove_last_vertex()
    wait_until(lambda: len(b.previews.drawing_vertices(did)) == 2, what="vertex removal at B")
    a.draw_tool.canvasReleaseEvent(mouse(a, RELEASE, X0 + 100, Y0 + 100))
    a.draw_tool.canvasReleaseEvent(mouse(a, RELEASE, X0, Y0 + 100))
    wait_until(lambda: len(b.previews.drawing_vertices(did)) == 4, what="4 vertices at B")
    # draft is persisted while drawing
    assert a.recovery.load_draft(a.server_url, a.room.room_code)["drawing_id"] == did
    # right click finishes
    a.draw_tool.canvasReleaseEvent(mouse(a, RELEASE, X0, Y0 + 100, RIGHT))
    wait_until(lambda: len(a.sync.features) == 1 and len(b.sync.features) == 1, what="committed feature")
    wait_until(lambda: did not in b.previews.drawings, what="B preview removed")
    S.feature_id = next(iter(a.sync.features))
    assert b.layers.feature_count() == 1 and a.layers.feature_count() == 1
    ann = b.sync.features[S.feature_id]
    assert ann.created_by_name == "Alice" and ann.version == 1
    area = geojson_to_geometry(ann.geometry).area()
    assert abs(area - 10000.0) <= 4 * 100 * px, (area, ann.geometry)
    assert a.recovery.load_draft(a.server_url, a.room.room_code) is None, "draft cleared after commit"


def test_invalid_polygon_is_kept_for_fixing():
    a = S.a
    before = len(a.sync.features)
    for x, y in [(X0 + 300, Y0), (X0 + 400, Y0 + 100), (X0 + 400, Y0), (X0 + 300, Y0 + 100)]:  # bow-tie
        a.draw_tool.add_vertex((x, y))
    a.draw_tool.finish()
    pump(0.3)
    assert a.draw_tool.is_drawing(), "drawing re-opened for fixing"
    assert len(a.sync.features) == before
    assert any("ntersect" in t or "nvalid" in t for _lvl, t in S.messages["a"][-3:]), S.messages["a"][-3:]
    assert a.highlighter.band.numberOfVertices() > 0
    a.draw_tool.cancel()
    a.set_tool(TOOL_NONE)
    assert a.tool == TOOL_NONE


def test_collaborative_edit_with_lock_and_preview():
    a, b = S.a, S.b
    fid = S.feature_id
    b.set_tool(TOOL_EDIT)
    assert b.tool == TOOL_EDIT
    b.edit_tool.canvasReleaseEvent(mouse(b, RELEASE, X0 + 50, Y0 + 50))  # click inside the polygon
    wait_until(lambda: b.edit_tool.feature_id == fid, what="B lock + edit")
    wait_until(lambda: a.sync.remote_locks.get(fid) == b.room.participant_id, what="A sees lock")
    # A cannot lock it now
    a.set_tool(TOOL_EDIT)
    a.edit_tool.lockRequested.emit(fid)
    pump(0.3)
    assert a.edit_tool.feature_id is None
    assert any("Bob is editing" in t for _l, t in S.messages["a"][-3:]), S.messages["a"][-3:]
    a.set_tool(TOOL_NONE)
    # B drags a vertex (canvas CRS is EPSG:4326 at B)
    target = b.bridge.to_canvas_point(QgsPointXY(X0 + 150, Y0 + 150))
    idx = b.edit_tool._vertex_near(b.bridge.to_canvas_point(QgsPointXY(X0 + 100, Y0 + 100)))
    assert idx is not None
    b.edit_tool.move_vertex(idx, target)
    wait_until(lambda: fid in a.previews.edits, what="edit preview at A")
    # insert a vertex on an edge and save
    edge = b.bridge.to_canvas_point(QgsPointXY(X0 + 50, Y0))
    assert b.edit_tool.insert_vertex(edge)
    gj = b.edit_tool.canonical_geojson()
    b.edit_tool.commitRequested.emit(fid, gj)
    wait_until(lambda: a.sync.features[fid].version == 2, what="A receives version 2")
    wait_until(lambda: fid not in a.sync.remote_locks, what="lock released")
    wait_until(lambda: fid not in a.previews.edits, what="preview cleared")
    ring = a.sync.features[fid].geometry["coordinates"][0]
    assert any(abs(px - (X0 + 150)) < 0.01 and abs(py - (Y0 + 150)) < 0.01 for px, py in ring), ring
    assert len(ring) == 6  # 5 distinct + closing
    assert b.edit_tool.feature_id is None
    assert not b.locks.holds(fid)
    b.set_tool(TOOL_NONE)


def test_edit_refused_when_lock_lost():
    """A's lock disappears and B takes it: A's save is refused in the editor,
    A keeps the geometry, and nothing is left in A's review queue."""
    a, b = S.a, S.b
    fid = S.feature_id
    a.set_tool(TOOL_EDIT)
    a.edit_tool.lockRequested.emit(fid)
    wait_until(lambda: a.edit_tool.feature_id == fid, what="A editing")
    token = a.locks.token(fid)
    # the lock vanishes on the server (as if expired) while A still believes it holds it
    res = call(a.api.request, "DELETE", f"/api/v1/features/{fid}/locks", {"lock_token": token})
    assert res.ok, res.message
    res = call(b.locks.acquire, fid)
    assert res.ok, res.message
    v = a.edit_tool.geom.vertexAt(0)
    a.edit_tool.move_vertex(0, QgsPointXY(v.x() + 5, v.y() + 5))
    S.messages["a"].clear()
    a.edit_tool.commitRequested.emit(fid, a.edit_tool.canonical_geojson())
    wait_until(lambda: any("Press Enter to try again" in t for _l, t in S.messages["a"]), what="refusal shown")
    assert a.edit_tool.feature_id == fid and a.edit_tool.dirty, "geometry kept for retry"
    assert not a.pending_ops(), [op.status for op in a.pending_ops()]
    assert not any("Unsynchronised" in t for _l, t in S.messages["a"]), S.messages["a"]
    assert a.sync.state == "Connected"
    call(b.locks.release, fid)
    a.edit_tool.cancelRequested.emit(fid)
    a.set_tool(TOOL_NONE)


def test_version_conflict_goes_to_review():
    a, b = S.a, S.b
    fid = S.feature_id
    stale = a.sync.features[fid].version - 1  # deliberately stale
    res = call(b.sync.update_feature, fid, stale, poly(X0, Y0, 80))  # positional geometry
    assert res.error_code == "version_conflict", res.error_code
    rejected = [op for op in b.pending_ops() if op.status == STATUS_REJECTED]
    assert len(rejected) == 1
    assert b.sync.state == "Conflict detected"
    b.discard_op(rejected[0].op_id)
    assert not b.pending_ops()
    assert b.sync.state == "Connected"


def test_delete_and_undo():
    a, b = S.a, S.b
    fid = S.feature_id
    a.set_tool(TOOL_DELETE)
    assert a.tool == TOOL_DELETE
    picked = []
    a.pick_tool.picked.connect(picked.append)
    a.pick_tool.canvasReleaseEvent(mouse(a, RELEASE, X0 + 20, Y0 + 20))
    assert picked == [fid]
    a.delete_features(picked)
    wait_until(lambda: fid not in b.sync.features and b.layers.feature_count() == 0, what="delete at B")
    a.set_tool(TOOL_NONE)
    # B can see the broadcast before A's own confirmation arrives; until then
    # undo is unavailable (it would otherwise target A's previous action).
    wait_until(a.sync.can_undo, what="undo available")
    top = a.sync.undo_stack[-1]
    assert top["feature_id"] == fid and top["after"] is None, top
    a.undo()  # compensating restore
    wait_until(lambda: fid in b.sync.features, what="undo restores at B")
    assert b.layers.feature_count() == 1
    # B may see the broadcast before A's own HTTP response arrives; like the
    # Redo button, wait until A's redo stack is populated.
    wait_until(a.sync.can_redo, what="redo available")
    a.redo()  # delete again
    wait_until(lambda: fid not in b.sync.features, what="redo deletes at B")
    wait_until(a.sync.can_undo, what="undo available")
    a.undo()
    wait_until(lambda: fid in b.sync.features, what="restored again")


def test_undo_refuses_to_overwrite_teammate():
    a, b = S.a, S.b
    # A creates a feature, B modifies it, A's undo must not delete B's newer work
    done = []
    a.sync.create_feature(a.active_class_id, poly(X0 + 1000, Y0, 50), callback=done.append)
    wait_until(lambda: done, what="A create")
    fid = done[0].data["feature"]["id"]
    wait_until(lambda: fid in b.sync.features, what="B has it")
    res = call(b.sync.update_feature, fid, b.sync.features[fid].version, poly(X0 + 1000, Y0, 60))
    assert res.ok, res.message
    wait_until(lambda: a.sync.features[fid].version == 2, what="A sees B's edit")
    results = []
    a.sync.undo(callback=lambda ok, msg: results.append((ok, msg)))
    wait_until(lambda: results, what="undo result")
    assert results[0][0] is False and "changed" in results[0][1], results
    assert fid in b.sync.features and b.sync.features[fid].version == 2


def test_offline_create_then_sync():
    a, b = S.a, S.b
    # simulate a network outage for B: API and WebSocket point to a dead port
    dead = "http://127.0.0.1:9"
    b.api.set_base_url(dead)
    real_ws = b.sync._connect_ws

    def blocked_connect():
        b.sync._attempt += 1
        b.sync._schedule_reconnect()

    b.sync._connect_ws = blocked_connect
    b.sync._drop_transport(4000, "test outage")
    b.sync._ws_open = False
    b.sync._authenticated = False
    b.sync._update_status()
    wait_until(lambda: not b.connected, what="B offline")
    before = len(a.sync.features)
    b.set_tool(TOOL_DRAW)  # create-only offline mode is allowed
    assert b.tool == TOOL_DRAW
    for x, y in [(X0 + 2000, Y0), (X0 + 2100, Y0), (X0 + 2100, Y0 + 80)]:
        b.draw_tool.add_vertex((x, y))
    b.draw_tool.finish()
    wait_until(lambda: len(b.pending_ops()) == 1, what="queued offline")
    pump(0.5)
    assert len(a.sync.features) == before
    b.set_tool(TOOL_NONE)
    # editing is refused while offline
    b.set_tool(TOOL_EDIT)
    assert b.tool == TOOL_NONE
    # network returns
    b.sync._connect_ws = real_ws
    b.api.set_base_url(SERVER)
    b.sync.reconnect_now()
    wait_until(lambda: b.connected, timeout=20, what="B reconnected")
    wait_until(lambda: not b.pending_ops(), timeout=20, what="pending op replayed")
    wait_until(lambda: len(a.sync.features) == before + 1, what="A receives offline annotation")


def test_reconnect_catches_up_missed_events():
    a, b = S.a, S.b
    b.sync._drop_transport(4000, "test drop")
    b.sync._ws_open = False
    b.sync._authenticated = False
    # while B's socket is down, A creates two annotations
    for i in range(2):
        call(a.sync.create_feature, a.active_class_id, poly(X0 + 3000 + i * 200, Y0, 50))
    b.sync.reconnect_now()
    wait_until(lambda: b.connected, timeout=20, what="B reconnected")
    wait_until(lambda: set(b.sync.features) == set(a.sync.features), timeout=10, what="B caught up")
    assert b.sync.revision == a.sync.revision


def test_host_settings_propagate():
    a, b = S.a, S.b
    res = call(a.update_room, {"settings": {"cursor_rate_hz": 12, "snapping": {"enabled": True, "tolerance_px": 7,
                                                                               "mode": "vertex"}}})
    assert res.ok, res.message
    wait_until(lambda: b.room.settings.get("cursor_rate_hz") == 12, what="B gets settings")
    assert QgsProject.instance().snappingConfig().tolerance() == 7.0


def test_class_management():
    a, b = S.a, S.b
    res = call(a.create_class, {"name": "Water", "color": "#1f78b4"})
    assert res.ok, res.message
    wait_until(lambda: any(c.name == "Water" for c in b.room.classes.values()), what="class at B")
    # per-class layer mode on B (local override) rebuilds layers
    b.set_layer_mode_override("per_class")
    assert b.layers.mode == "per_class"
    assert b.layers.feature_count() == len(b.sync.features)
    b.set_layer_mode_override("")
    assert b.layers.mode == "single"


def _local_geometry(ctrl, fid):
    from qgis.core import QgsFeatureRequest

    key, qfid = ctrl.layers.local_ref(fid)
    layer = ctrl.layers.layers[key]
    return layer, qfid, next(layer.getFeatures(QgsFeatureRequest(qfid))).geometry()


def _layer_matches_model(ctrl):
    live = [f for f in ctrl.sync.features.values() if not f.deleted_at]
    return sum(lyr.featureCount() for lyr in ctrl.layers.all_layers()) == len(live)


def test_native_qgis_editing_tools():
    """QGIS's own editing tools on the shared layer: add, reshape, split, attribute change, delete and the
    refusals (teammate's lock, invalid shape) all reach the server and the other client."""
    from qgis.core import QgsFeature, QgsGeometry

    a, b = S.a, S.b
    gx, gy = X0 + 5000, Y0
    assert a.start_native_editing()
    layer = a.layers.all_layers()[0]
    assert layer.isEditable() and a.native_editing()
    # 1. Add Polygon tool: a new feature in the edit buffer
    before = set(b.sync.features)
    S.messages["a"].clear()
    layer.beginEditCommand("Add feature")
    f = QgsFeature(layer.fields())
    f.setGeometry(geojson_to_geometry(poly(gx, gy, 100)))
    assert layer.addFeature(f)
    layer.endEditCommand()
    wait_until(lambda: len(set(b.sync.features) - before) == 1, what="B receives the QGIS-drawn polygon")
    (fid,) = set(b.sync.features) - before
    assert b.sync.features[fid].class_id == a.active_class_id
    wait_until(lambda: _layer_matches_model(a), what="A's layer holds one copy of each annotation")
    assert layer.isEditable(), "edit mode stays on"
    # 2. Reshape / vertex tool: the geometry of an existing feature changes
    _l, qfid, _g = _local_geometry(a, fid)
    layer.beginEditCommand("Reshape")
    assert layer.changeGeometry(qfid, geojson_to_geometry(poly(gx, gy, 200)))
    layer.endEditCommand()
    wait_until(lambda: b.sync.features[fid].version == 2, what="B receives the reshape")
    assert abs(b.sync.features[fid].geometry["coordinates"][0][2][0] - (gx + 200)) < 0.01
    # 3. Split Features tool: one feature becomes two; both keep the class
    n = len(b.sync.features)
    from qgis.core import QgsPointXY as P

    layer.selectByIds([qfid])
    layer.beginEditCommand("Split")
    res = layer.splitFeatures([P(gx + 100, gy - 50), P(gx + 100, gy + 250)], False)
    layer.endEditCommand()
    layer.removeSelection()
    assert int(res) == 0, f"split result {res}"
    wait_until(lambda: len(b.sync.features) == n + 1 and b.sync.features[fid].version == 3,
               what="B receives both halves")
    halves = [x for x in b.sync.features.values() if x.id == fid or x.id not in before | {fid}]
    assert len(halves) == 2 and all(h.class_id == a.active_class_id for h in halves), halves
    areas = sorted(geojson_to_geometry(h.geometry).area() for h in halves)
    assert abs(areas[0] - 20000) < 1 and abs(areas[1] - 20000) < 1, areas
    wait_until(lambda: _layer_matches_model(a), what="A's layer consistent after split")
    other = next(h.id for h in halves if h.id != fid)
    # 4. Attribute table / form: change the class
    road = next(c.id for c in a.room.sorted_classes() if c.id != a.active_class_id)
    _l, qfid, _g = _local_geometry(a, other)
    layer.changeAttributeValue(qfid, layer.fields().indexOf("class_id"), road)
    wait_until(lambda: b.sync.features[other].class_id == road, what="B receives the class change")
    # 5. Plugin Undo works for QGIS-tool edits
    wait_until(a.sync.can_undo, what="undo available")
    a.undo()
    wait_until(lambda: b.sync.features[other].class_id == a.active_class_id, what="undo reaches B")
    # 6. A teammate is editing the polygon with the plugin's Edit tool: the QGIS edit is put back
    res = call(b.locks.acquire, fid)
    assert res.ok, res.message
    wait_until(lambda: a.sync.remote_locks.get(fid) == b.room.participant_id, what="A sees B's lock")
    _l, qfid, g_before = _local_geometry(a, fid)
    S.messages["a"].clear()
    layer.changeGeometry(qfid, geojson_to_geometry(poly(gx, gy, 300)))
    wait_until(lambda: any("Bob is editing" in t for _l2, t in S.messages["a"]), what="lock refusal shown")
    pump(0.2)
    assert _local_geometry(a, fid)[2].equals(g_before), "A's layer shows the server version again"
    assert b.sync.features[fid].version == 3
    call(b.locks.release, fid)
    wait_until(lambda: fid not in a.sync.remote_locks, what="lock released")
    # 7. The server refuses an invalid shape (self-intersection): reverted, explained, not left queued
    _l, qfid, g_before = _local_geometry(a, fid)
    S.messages["a"].clear()
    bowtie = {"type": "Polygon", "coordinates": [[[gx, gy], [gx + 100, gy + 200], [gx + 100, gy],
                                                  [gx, gy + 200], [gx, gy]]]}
    layer.changeGeometry(qfid, geojson_to_geometry(bowtie))
    wait_until(lambda: any("was not saved" in t for _l2, t in S.messages["a"]), what="invalid shape refused")
    pump(0.2)
    assert _local_geometry(a, fid)[2].equals(g_before)
    assert not a.pending_ops(), [op.status for op in a.pending_ops()]
    assert not any("Unsynchronised" in t for _l2, t in S.messages["a"]), S.messages["a"]
    # 8. Delete Selected
    _l, qfid, _g = _local_geometry(a, other)
    layer.beginEditCommand("Delete")
    assert layer.deleteFeature(qfid)
    layer.endEditCommand()
    wait_until(lambda: other not in b.sync.features, what="B sees the deletion")
    wait_until(lambda: _layer_matches_model(a), what="A consistent after delete")
    # 9. Remote changes still arrive while A is in edit mode
    res = call(b.sync.update_feature, fid, b.sync.features[fid].version, poly(gx, gy, 150))
    assert res.ok, res.message
    wait_until(lambda: abs(_local_geometry(a, fid)[2].boundingBox().xMaximum() - (gx + 150)) < 0.01,
               what="A's editable layer shows B's change")
    assert layer.isEditable()
    a.stop_native_editing()
    assert not layer.isEditable() and not a.native_editing()
    assert not a.pending_ops()
    assert b.layers.feature_count() == len([x for x in b.sync.features.values() if not x.deleted_at])
    # 10. One layer per class: a polygon added to the "Road" layer becomes a Road
    a.set_layer_mode_override("per_class")
    wait_until(lambda: road in a.layers.layers, what="per-class layers")
    assert a.start_native_editing()
    road_layer = a.layers.layers[road]
    road_layer.startEditing()
    before = set(b.sync.features)
    f = QgsFeature(road_layer.fields())
    f.setGeometry(QgsGeometry(geojson_to_geometry(poly(gx + 1000, gy, 80))))
    road_layer.beginEditCommand("Add feature")
    assert road_layer.addFeature(f)
    road_layer.endEditCommand()
    wait_until(lambda: len(set(b.sync.features) - before) == 1, what="B receives the Road polygon")
    (rid,) = set(b.sync.features) - before
    assert b.sync.features[rid].class_id == road
    wait_until(lambda: _layer_matches_model(a), what="per-class layers consistent")
    a.stop_native_editing()
    a.set_layer_mode_override("")
    # tidy up: remove the polygons used here
    for x in (fid, rid):
        call(a.sync.delete_feature, x, a.sync.features[x].version)
    wait_until(lambda: fid not in b.sync.features and rid not in b.sync.features, what="cleanup")


def test_export_geojson_and_gpkg():
    from qgis_collab.ui.export_dialog import write_gpkg

    a = S.a
    res = call(a.export_geojson, "EPSG:4326")
    assert res.ok, res.message
    fc = res.data
    assert fc["type"] == "FeatureCollection" and len(fc["features"]) == len(a.sync.features)
    lon, lat = fc["features"][0]["geometry"]["coordinates"][0][0]
    assert 60 < lon < 90 and 0 < lat < 40, (lon, lat)
    out = os.path.join(tempfile.mkdtemp(), "export.gpkg")
    assert write_gpkg(fc, out, "collab") is None
    lyr = QgsVectorLayer(out, "check", "ogr")
    assert lyr.isValid() and lyr.featureCount() == len(fc["features"])
    # Shapefile (and the "Shapefile + GeoJSON" pair uses the same writer)
    from qgis_collab.ui.export_dialog import write_shapefile

    shp = os.path.join(tempfile.mkdtemp(), "annotations.shp")
    assert write_shapefile(fc, shp) is None
    for ext in (".shp", ".shx", ".dbf", ".prj"):
        assert os.path.exists(shp[:-4] + ext), ext
    lyr = QgsVectorLayer(shp, "shp", "ogr")
    assert lyr.isValid() and lyr.featureCount() == len(fc["features"])
    names = [f.name() for f in lyr.fields()]
    assert "class_name" in names and "class_id" in names, names
    assert lyr.crs().authid() == "EPSG:4326", lyr.crs().authid()


def test_import_dry_run_and_real():
    a, b = S.a, S.b
    class_id = a.active_class_id
    feats = [{"geometry": poly(X0 + 5000, Y0, 40), "class_id": class_id, "attributes": {"src": "file"},
              "source_id": "1"},
             {"geometry": {"type": "Polygon", "coordinates": [[[X0, Y0], [X0 + 1, Y0 + 1], [X0 + 1, Y0],
                                                                [X0, Y0 + 1], [X0, Y0]]]},
              "class_id": class_id, "attributes": {}, "source_id": "2"}]
    rep = call(a.import_features, feats, 3857, "test.geojson", True, True, True, operation_id=str(uuid.uuid4()))
    assert rep.ok and rep.data["valid"] == 1 and len(rep.data["invalid"]) == 1 and rep.data["imported"] == 0
    before = len(b.sync.features)
    rep = call(a.import_features, feats, 3857, "test.geojson", False, True, True, operation_id=str(uuid.uuid4()))
    assert rep.ok and rep.data["imported"] == 1, rep.data
    wait_until(lambda: len(b.sync.features) == before + 1, what="import at B")


def test_history_and_restore():
    a = S.a
    fid = S.feature_id
    res = call(a.history, feature_id=fid)
    assert res.ok, res.message
    ops = [e["operation_type"] for e in res.data["entries"]]
    assert "created" in ops and "modified" in ops and "deleted" in ops, ops
    created = [e for e in res.data["entries"] if e["operation_type"] == "created"][0]
    version_before = a.sync.features[fid].version
    res = call(a.restore_revision, fid, int(created["id"]))
    assert res.ok, res.message
    wait_until(lambda: S.b.sync.features[fid].version == version_before + 1, what="restore at B")
    ring = S.b.sync.features[fid].geometry["coordinates"][0]
    assert len(ring) == 5, ring  # back to the original square


def test_dock_and_dialogs_build():
    from qgis_collab.ui.class_manager import ClassManagerDialog
    from qgis_collab.ui.export_dialog import ExportDialog
    from qgis_collab.ui.history_dialog import HistoryDialog
    from qgis_collab.ui.import_dialog import ImportDialog
    from qgis_collab.ui.main_dock import MainDock
    from qgis_collab.ui.raster_dialog import RasterDialog
    from qgis_collab.ui.room_settings import RoomSettingsDialog

    dock = MainDock(S.a, S.a.iface)
    dock._on_room_entered()
    assert dock.stack.currentIndex() == 1
    assert dock.participants.count() == 2
    assert dock.class_combo.count() == len(S.a.room.classes)
    assert dock.settings_btn.isVisibleTo(dock) or not dock.isVisible()
    for cls in (RoomSettingsDialog, ClassManagerDialog, ExportDialog, ImportDialog, RasterDialog):
        dlg = cls(S.a)
        dlg.close()
    h = HistoryDialog(S.a)
    wait_until(lambda: h.table.rowCount() > 0, what="history rows")
    h.close()
    dock.deleteLater()


def test_plugin_load_unload():
    import qgis_collab

    iface = make_iface(ROOM_CRS)
    plugin = qgis_collab.classFactory(iface)
    plugin.initGui()
    assert iface.addToolBarIcon.called and iface.addPluginToMenu.called
    plugin.toggle_dock(True)
    assert plugin.dock is not None and plugin.controller is not None
    plugin.unload()
    assert plugin.controller is None and plugin.dock is None
    assert iface.removeToolBarIcon.called


def test_remove_participant_ends_session():
    a, b = S.a, S.b
    left = []
    b.roomLeft.connect(lambda reason, msg: left.append(reason))
    res = call(a.remove_participant, b.room.participant_id)
    assert res.ok, res.message
    wait_until(lambda: left, what="B session ended")
    assert left[0] == "removed", left
    assert b.room is None and not b.layers.layers
    wait_until(lambda: len(a.sync.participants) == 1, what="A sees B gone")


def test_leave_and_rejoin_host():
    a = S.a
    a.leave_room()
    assert a.room is None
    res = call(a.join_room, S.room_code, S.key, "Alice")
    assert res.ok, res.message
    assert res.data["role"] == "host", "host token restores host role"
    a.enter_room(res.data["room"], res.data["session"])
    wait_until(lambda: a.connected and a.sync.snapshot_loaded, what="A back in room")
    assert len(a.sync.features) >= 4


TESTS = [
    test_server_reachable,
    test_host_token_auth_storage,
    test_create_room_and_enter,
    test_lookup_and_join,
    test_wrong_key_rejected,
    test_live_cursor_crosses_crs,
    test_live_drawing_with_mouse_events,
    test_invalid_polygon_is_kept_for_fixing,
    test_collaborative_edit_with_lock_and_preview,
    test_edit_refused_when_lock_lost,
    test_version_conflict_goes_to_review,
    test_delete_and_undo,
    test_undo_refuses_to_overwrite_teammate,
    test_offline_create_then_sync,
    test_reconnect_catches_up_missed_events,
    test_host_settings_propagate,
    test_class_management,
    test_native_qgis_editing_tools,
    test_export_geojson_and_gpkg,
    test_import_dry_run_and_real,
    test_history_and_restore,
    test_dock_and_dialogs_build,
    test_plugin_load_unload,
    test_remove_participant_ends_session,
    test_leave_and_rejoin_host,
]


def main() -> int:
    setup_clients()
    results = []
    for t in TESTS:
        start = time.monotonic()
        try:
            t()
            results.append((t.__name__, "PASS", time.monotonic() - start, ""))
            print(f"PASS  {t.__name__} ({time.monotonic() - start:.2f}s)", flush=True)
        except Exception as exc:
            results.append((t.__name__, "FAIL", time.monotonic() - start, repr(exc)))
            print(f"FAIL  {t.__name__}: {exc!r}", flush=True)
            traceback.print_exc()
            for who in ("a", "b"):
                print(f"      recent messages {who}: {S.messages[who][-4:]}", flush=True)
    try:
        for c in (S.a, S.b):
            if c is not None:
                c.shutdown()
        pump(0.3)
    except Exception:
        traceback.print_exc()
    failed = [r for r in results if r[1] == "FAIL"]
    print(json.dumps({"passed": len(results) - len(failed), "failed": len(failed),
                      "failures": [r[0] for r in failed]}))
    return 1 if failed else 0


if __name__ == "__main__":
    code = main()
    APP.exitQgis()
    sys.exit(code)
