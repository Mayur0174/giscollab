"""Client-side synchronisation engine.

Responsibilities
----------------
* keep a local mirror of the authoritative annotations (``features``),
  applying committed server events strictly in sequence order;
* detect sequence gaps, stop applying, fetch the missing events (or a full
  snapshot) and resume;
* manage the WebSocket session: authentication, heartbeats, reconnection
  with exponential backoff, and resynchronisation after reconnecting;
* route ephemeral collaboration events (presence, cursors, live drawings,
  edit previews, locks) to the UI through Qt signals;
* run the durable mutation pipeline: persist -> send -> confirm, with
  idempotent retries and conflict reporting;
* collaborative-safe undo/redo through compensating server operations.

Everything runs on the GUI thread's event loop using asynchronous Qt
networking, so no call ever blocks QGIS.
"""
from __future__ import annotations

import json
import random
import time
import uuid
from typing import Any, Callable, Dict, List, Optional

from qgis.PyQt.QtCore import QObject, QTimer, pyqtSignal

from ..models.annotation import Annotation
from ..models.participant import Participant
from ..models.room import Room
from ..utils import logging as log
from .api_client import ApiClient, ApiResult
from .recovery_manager import STATUS_FAILED, STATUS_PENDING, STATUS_REJECTED, PendingOp, RecoveryManager
from .websocket_client import BaseTransport, create_transport, http_to_ws

PROTOCOL_VERSION = 1

STATE_DISCONNECTED = "Disconnected"
STATE_CONNECTING = "Connecting"
STATE_CONNECTED = "Connected"
STATE_RECONNECTING = "Reconnecting"
STATE_SYNCING = "Synchronizing"
STATE_CONFLICT = "Conflict detected"
STATE_SAVE_FAILED = "Save failed"

BACKOFF = [1, 2, 4, 8, 15, 30]
HEARTBEAT_MS = 15000
WATCHDOG_SECONDS = 45
RETRY_MS = 10000

SESSION_END_CODES = {4401: "expired", 4403: "removed", 4410: "closed", 4409: "replaced", 4400: "incompatible"}


class SyncManager(QObject):
    statusChanged = pyqtSignal(str, str)            # state, detail
    roomChanged = pyqtSignal()
    classesChanged = pyqtSignal()
    participantsChanged = pyqtSignal()
    snapshotLoaded = pyqtSignal()
    featureUpserted = pyqtSignal(object)            # Annotation
    featureRemoved = pyqtSignal(str)                # feature id
    remoteDrawing = pyqtSignal(str, object)         # event type, data dict
    remoteCursor = pyqtSignal(str, object)          # participant id, (x, y) | None
    editPreview = pyqtSignal(str, str, object)      # feature id, participant id, geometry dict | None
    lockChanged = pyqtSignal(str, object)           # feature id, participant id | None
    notification = pyqtSignal(str, str)             # message, level (info|success|warning|critical)
    hostTransferOffered = pyqtSignal(object)
    sessionEnded = pyqtSignal(str, str)             # reason code, message
    pendingChanged = pyqtSignal()
    operationRejected = pyqtSignal(object, object)  # PendingOp, ApiResult
    undoStackChanged = pyqtSignal()
    serverError = pyqtSignal(object)                # websocket error payload

    def __init__(self, api: ApiClient, recovery: RecoveryManager, parent: Optional[QObject] = None) -> None:
        super().__init__(parent)
        self.api = api
        self.recovery = recovery
        self.room: Optional[Room] = None
        self.server_url = ""
        self.token = ""
        self.features: Dict[str, Annotation] = {}
        self.tombstones: Dict[str, int] = {}
        self.participants: Dict[str, Participant] = {}
        self.remote_locks: Dict[str, str] = {}
        self.revision = 0
        self.snapshot_loaded = False
        self._syncing = False
        self._buffer: List[Dict[str, Any]] = []
        self._gap_fetching = False
        self._transport: Optional[BaseTransport] = None
        self._ws_open = False
        self._authenticated = False
        self._active = False
        self._attempt = 0
        self._last_error = ""
        self._attempt_error = False
        self._last_rx = time.monotonic()
        self._state = STATE_DISCONNECTED
        self._detail = ""
        self._conflict = False
        self._callbacks: Dict[str, Callable[[ApiResult], None]] = {}
        self._undo_info: Dict[str, Dict[str, Any]] = {}
        self._in_flight: set = set()
        self.undo_stack: List[Dict[str, Any]] = []
        self.redo_stack: List[Dict[str, Any]] = []
        self.on_welcome: Optional[Callable[[Dict[str, Any]], None]] = None

        self._heartbeat = QTimer(self)
        self._heartbeat.setInterval(HEARTBEAT_MS)
        self._heartbeat.timeout.connect(self._on_heartbeat)
        self._reconnect_timer = QTimer(self)
        self._reconnect_timer.setSingleShot(True)
        self._reconnect_timer.timeout.connect(self._connect_ws)
        self._retry_timer = QTimer(self)
        self._retry_timer.setInterval(RETRY_MS)
        self._retry_timer.timeout.connect(self.retry_failed)
        self._refresh_timer = QTimer(self)
        self._refresh_timer.setInterval(30 * 60 * 1000)
        self._refresh_timer.timeout.connect(self._refresh_session)

    # ================================================================ state
    @property
    def connected(self) -> bool:
        return self._ws_open and self._authenticated

    @property
    def state(self) -> str:
        return self._state

    def _set_state(self, state: str, detail: str = "") -> None:
        if (state, detail) != (self._state, self._detail):
            self._state, self._detail = state, detail
            self.statusChanged.emit(state, detail)

    def _update_status(self) -> None:
        if not self._active:
            self._set_state(STATE_DISCONNECTED)
            return
        if not self.connected:
            if self._attempt == 0 and not self.snapshot_loaded:
                self._set_state(STATE_CONNECTING)
            elif self._reconnect_timer.isActive() or self._transport is not None:
                detail = f"attempt {self._attempt}" if self._attempt else ""
                if self._last_error:
                    detail = f"{detail} – {self._last_error}" if detail else self._last_error
                self._set_state(STATE_RECONNECTING, detail)
            else:
                self._set_state(STATE_DISCONNECTED)
            return
        if self._syncing or self._gap_fetching:
            self._set_state(STATE_SYNCING)
            return
        if self._conflict:
            self._set_state(STATE_CONFLICT)
            return
        if self.room and self.recovery.list(self.server_url, self.room.room_code, [STATUS_FAILED]):
            self._set_state(STATE_SAVE_FAILED, "will retry automatically")
            return
        self._set_state(STATE_CONNECTED)

    def set_conflict(self, flag: bool) -> None:
        self._conflict = flag
        self._update_status()

    # ============================================================ lifecycle
    def start(self, room: Room, token: str, server_url: str) -> None:
        self.room = room
        self.token = token
        self.server_url = server_url
        self.api.token = token
        self.features.clear()
        self.tombstones.clear()
        self.participants = {}
        for p in room.participants_initial:
            part = Participant.from_presence({"participant_id": p["id"], **p})
            part.connected = p.get("connection_status") == "online"
            self.participants[part.id] = part
        self.remote_locks.clear()
        self.revision = 0
        self.snapshot_loaded = False
        self.undo_stack.clear()
        self.redo_stack.clear()
        self._active = True
        self._attempt = 0
        self._conflict = False
        self._update_status()
        self._refresh_timer.start()
        self._retry_timer.start()
        self.load_snapshot(after=self._connect_ws)

    def stop(self) -> None:
        """Stop syncing (pending operations stay in the recovery store)."""
        self._active = False
        self._heartbeat.stop()
        self._reconnect_timer.stop()
        self._retry_timer.stop()
        self._refresh_timer.stop()
        self._drop_transport(1000, "leaving")
        self._callbacks.clear()
        self._in_flight.clear()
        self._update_status()

    def _drop_transport(self, code: int = 1000, reason: str = "") -> None:
        t = self._transport
        self._transport = None
        self._ws_open = False
        self._authenticated = False
        if t is not None:
            try:
                t.disconnected.disconnect()
                t.textReceived.disconnect()
                t.connected.disconnect()
                t.errorOccurred.disconnect()
            except (TypeError, RuntimeError):
                pass
            try:
                if t.is_open():
                    t.close(code, reason)
                else:
                    t.abort()
            except RuntimeError:
                pass
            QTimer.singleShot(4000, t.deleteLater)

    # ============================================================= snapshot
    def load_snapshot(self, after: Optional[Callable[[], None]] = None) -> None:
        if self.room is None:
            return
        self._syncing = True
        self._update_status()
        collected: List[Dict[str, Any]] = []
        state = {"revision": None}
        code = self.room.room_code

        def page(cursor: Optional[str]) -> None:
            self.api.list_features(code, on_page, cursor=cursor)

        def on_page(res: ApiResult) -> None:
            if not self._active or self.room is None or self.room.room_code != code:
                return
            if not res.ok:
                self._syncing = False
                if self._session_error(res):
                    return
                self.notification.emit(f"Could not load annotations: {res.user_message()}", "warning")
                self._update_status()
                QTimer.singleShot(5000, lambda: self._active and self.load_snapshot(after))
                return
            if state["revision"] is None:
                state["revision"] = int(res.data["revision"])
            collected.extend(res.data["features"])
            if res.data.get("next_cursor"):
                page(res.data["next_cursor"])
                return
            self._install_snapshot(collected, state["revision"])
            if after:
                after()

        page(None)

    def _install_snapshot(self, features: List[Dict[str, Any]], revision: int) -> None:
        self.features = {}
        self.tombstones = {}
        for f in features:
            ann = Annotation.from_api(f)
            self.features[ann.id] = ann
        self.revision = revision
        self.snapshot_loaded = True
        self.snapshotLoaded.emit()
        buffered = sorted(self._buffer, key=lambda e: e["seq"])
        self._buffer = []
        self._syncing = False
        for env in buffered:
            self._on_committed(env)
        self._update_status()
        log.info(f"Snapshot loaded: {len(self.features)} annotations at revision {revision}")

    # ============================================================ websocket
    def _connect_ws(self) -> None:
        if not self._active or self.room is None:
            return
        self._drop_transport()
        self._attempt_error = False
        t = create_transport(self)
        self._transport = t
        t.connected.connect(lambda tr=t: self._on_ws_connected(tr))
        t.textReceived.connect(lambda text, tr=t: self._on_ws_text(tr, text))
        t.disconnected.connect(lambda code, reason, tr=t: self._on_ws_disconnected(tr, code, reason))
        t.errorOccurred.connect(lambda msg, tr=t: self._on_ws_error(tr, msg))
        url = http_to_ws(self.server_url) + f"/ws/v1/rooms/{self.room.room_code}"
        self._update_status()
        try:
            t.open(url)
        except Exception as exc:
            log.error(f"Cannot open WebSocket: {exc!r}")
            self._schedule_reconnect()

    def _on_ws_error(self, t: BaseTransport, msg: str) -> None:
        log.warning(f"WebSocket: {msg}")
        if t is self._transport and msg:
            self._last_error = msg
            self._attempt_error = True
            self._update_status()

    @property
    def last_error(self) -> str:
        """Why the live connection last failed (shown next to "Reconnecting")."""
        return self._last_error

    def _on_ws_connected(self, t: BaseTransport) -> None:
        if t is not self._transport:
            return
        self._ws_open = True
        self._last_rx = time.monotonic()
        auth = {"token": self.token, "client": "qgis-collab-plugin/1.0"}
        if self.snapshot_loaded:
            auth["last_revision"] = self.revision
        t.send_text(json.dumps({"v": PROTOCOL_VERSION, "type": "auth", "data": auth}))

    def _on_ws_disconnected(self, t: BaseTransport, code: int, reason: str) -> None:
        if t is not self._transport:
            return
        was_connected = self.connected
        self._transport = None
        self._ws_open = False
        self._authenticated = False
        self._heartbeat.stop()
        QTimer.singleShot(4000, t.deleteLater)
        if not self._active:
            return
        if code in SESSION_END_CODES:
            reason_code = SESSION_END_CODES[code]
            if reason_code == "replaced":
                msg = "This room was opened in another QGIS window with the same session."
            elif reason_code == "incompatible":
                msg = ("The server uses a different collaboration protocol version. "
                       "Update the QGIS Collab plugin (or ask the administrator to update the server).")
            else:
                msg = reason or "Your session has ended."
            self._end_session(reason_code, msg)
            return
        if not was_connected and not self._attempt_error:
            self._last_error = (f"the server closed the connection (code {code}{': ' + reason if reason else ''})"
                                if code not in (1005, 1006) else "the connection was closed before it was ready")
        if was_connected:
            self.notification.emit("Connection lost. Reconnecting…", "warning")
            for pid in list(self.participants):
                self.remoteCursor.emit(pid, None)
        self._schedule_reconnect()

    def _schedule_reconnect(self) -> None:
        if not self._active:
            return
        delay = BACKOFF[min(self._attempt, len(BACKOFF) - 1)]
        delay = delay * (0.8 + random.random() * 0.4)
        self._attempt += 1
        self._reconnect_timer.start(int(delay * 1000))
        self._update_status()

    def reconnect_now(self) -> None:
        if self._active:
            self._reconnect_timer.stop()
            self._attempt = max(self._attempt, 1)
            self._connect_ws()

    def _on_heartbeat(self) -> None:
        if not self.connected:
            return
        if time.monotonic() - self._last_rx > WATCHDOG_SECONDS:
            log.warning("No data from server for too long; reconnecting")
            t = self._transport
            if t is not None:
                t.abort()
            return
        self.send("ping", {})

    def send(self, mtype: str, data: Dict[str, Any]) -> bool:
        """Send an ephemeral collaboration message (dropped while offline)."""
        if not self.connected or self._transport is None:
            return False
        msg = {"v": PROTOCOL_VERSION, "type": mtype, "id": uuid.uuid4().hex, "data": data}
        return self._transport.send_text(json.dumps(msg, separators=(",", ":")))

    # ------------------------------------------------------------ dispatch
    def _on_ws_text(self, t: BaseTransport, text: str) -> None:
        if t is not self._transport:
            return
        self._last_rx = time.monotonic()
        try:
            env = json.loads(text)
        except ValueError:
            log.warning("Ignoring malformed message from server")
            return
        if not isinstance(env, dict) or env.get("v") != PROTOCOL_VERSION:
            log.warning("Ignoring message with unsupported protocol version")
            return
        mtype = env.get("type", "")
        try:
            if env.get("seq") is not None:
                self._on_committed(env)
            elif mtype == "welcome":
                self._on_welcome(env["data"])
            else:
                self._on_ephemeral(mtype, env)
        except Exception as exc:
            log.error(f"Error handling '{mtype}': {exc!r}")
            import traceback

            log.error(traceback.format_exc())

    def _on_welcome(self, data: Dict[str, Any]) -> None:
        self._authenticated = True
        self._attempt = 0
        self._last_error = ""
        self._heartbeat.start()
        reconnecting = self.snapshot_loaded and self.revision > 0
        if self.room:
            self.room.role = data.get("role", self.room.role)
        self.participants = {}
        for p in data.get("participants", []):
            part = Participant.from_presence(p)
            self.participants[part.id] = part
        self.participantsChanged.emit()
        self.remote_locks = {}
        for lk in data.get("locks", []):
            self.remote_locks[lk["feature_id"]] = lk["owner_participant_id"]
            self.lockChanged.emit(lk["feature_id"], lk["owner_participant_id"])
        my_id = self.room.participant_id if self.room else ""
        for d in data.get("drawings", []):
            if d.get("participant_id") != my_id:
                self.remoteDrawing.emit("drawing.state", d)
        if self.on_welcome:
            self.on_welcome(data)
        if data.get("snapshot_required"):
            self.notification.emit("Resynchronising all annotations…", "info")
            self.load_snapshot(after=self.replay_pending)
        else:
            if reconnecting:
                self.notification.emit("Reconnected. All changes are synchronised.", "success")
            self.replay_pending()
        self._update_status()

    def _on_ephemeral(self, mtype: str, env: Dict[str, Any]) -> None:
        data = env.get("data") or {}
        my_id = self.room.participant_id if self.room else ""
        if mtype == "pong":
            server_rev = int(data.get("revision", 0))
            if server_rev > self.revision and not self._syncing and not self._gap_fetching:
                self._fetch_missing()  # missed trailing events
            return
        if mtype in ("participant.joined", "participant.updated"):
            pid = data.get("participant_id")
            if not pid:
                return
            p = self.participants.get(pid)
            if p is None:
                p = Participant.from_presence(data)
                self.participants[pid] = p
                if mtype == "participant.joined" and pid != my_id:
                    self.notification.emit(f"{p.display_name} joined the room.", "info")
            else:
                p.update(data)
                p.connected = True
            if pid == my_id and self.room and data.get("role"):
                self.room.role = data["role"]
                self.roomChanged.emit()
            self.participantsChanged.emit()
            return
        if mtype in ("participant.left", "participant.removed"):
            pid = data.get("participant_id")
            p = self.participants.pop(pid, None)
            self.remoteCursor.emit(pid, None)
            if p is not None:
                verb = "was removed by the host" if mtype == "participant.removed" else "left the room"
                self.notification.emit(f"{p.display_name} {verb}.", "info")
            self.participantsChanged.emit()
            return
        if mtype == "cursor.moved":
            pid = data.get("participant_id")
            p = self.participants.get(pid)
            if p is not None:
                p.cursor = (data["x"], data["y"])
                p.cursor_time = time.monotonic()
            self.remoteCursor.emit(pid, (data["x"], data["y"]))
            return
        if mtype == "cursor.hidden":
            self.remoteCursor.emit(data.get("participant_id"), None)
            return
        if mtype.startswith("drawing."):
            if mtype == "drawing.cursor_moved":
                pid = data.get("participant_id")
                self.remoteCursor.emit(pid, (data["x"], data["y"]))
            self.remoteDrawing.emit(mtype, data)
            return
        if mtype == "feature.locked":
            self.remote_locks[data["feature_id"]] = data["participant_id"]
            self.lockChanged.emit(data["feature_id"], data["participant_id"])
            return
        if mtype == "feature.unlocked":
            self.remote_locks.pop(data["feature_id"], None)
            self.lockChanged.emit(data["feature_id"], None)
            self.editPreview.emit(data["feature_id"], data.get("participant_id", ""), None)
            return
        if mtype == "feature.edit_preview":
            self.editPreview.emit(data["feature_id"], data["participant_id"], data["geometry"])
            return
        if mtype == "feature.edit_preview_cleared":
            self.editPreview.emit(data["feature_id"], data["participant_id"], None)
            return
        if mtype == "host.transfer_offered":
            self.hostTransferOffered.emit(data)
            return
        if mtype == "session.revoked":
            self._end_session(SESSION_END_CODES.get(int(data.get("code", 4401)), "expired"),
                              data.get("reason") or "Your session was revoked.")
            return
        if mtype == "room.closed":
            self._end_session("closed", "The host closed this room.")
            return
        if mtype == "sync.snapshot_required":
            self.load_snapshot(after=self.replay_pending)
            return
        if mtype == "error":
            code = data.get("code")
            if code in ("drawing_out_of_sync", "drawing_unknown", "lock_required"):
                self.serverError.emit(data)
            elif code == "rate_limited":
                log.warning("Server rate-limited live updates")
            else:
                log.warning(f"Server reported: {data.get('code')}: {data.get('message')}")
                self.serverError.emit(data)
            return

    # ====================================================== committed events
    def _on_committed(self, env: Dict[str, Any]) -> None:
        seq = int(env["seq"])
        if self._syncing or self._gap_fetching:
            self._buffer.append(env)
            return
        if seq <= self.revision:
            return  # duplicate
        if seq > self.revision + 1:
            log.warning(f"Sequence gap detected (have {self.revision}, got {seq}); fetching missing events")
            self._buffer.append(env)
            self._fetch_missing()
            return
        self._apply(env)
        self.revision = seq

    def _fetch_missing(self) -> None:
        if self.room is None or self._gap_fetching:
            return
        self._gap_fetching = True
        self._update_status()
        code = self.room.room_code

        def done(res: ApiResult) -> None:
            self._gap_fetching = False
            if not self._active or self.room is None or self.room.room_code != code:
                return
            if res.status == 410:
                self.load_snapshot(after=self.replay_pending)
                return
            if not res.ok:
                if self._session_error(res):
                    return
                QTimer.singleShot(3000, self._fetch_missing)
                self._update_status()
                return
            events = [
                {"v": PROTOCOL_VERSION, "seq": e["seq"], "type": e["type"], "data": e["data"], "ts": e["ts"]}
                for e in res.data["events"]
            ]
            buffered = self._buffer
            self._buffer = []
            for env in sorted(events + buffered, key=lambda e: e["seq"]):
                self._on_committed(env)
            if self._buffer and not self._gap_fetching:
                self.load_snapshot(after=self.replay_pending)
            self._update_status()

        self.api.events_after(code, self.revision, done)

    def _apply(self, env: Dict[str, Any]) -> None:
        mtype = env["type"]
        data = env.get("data") or {}
        if mtype in ("feature.created", "feature.updated"):
            self._upsert(data["feature"])
        elif mtype == "feature.deleted":
            feat = data.get("feature") or {}
            self._remove(data["feature_id"], int(data.get("version", feat.get("version", 0))))
        elif mtype == "features.bulk_imported":
            self.notification.emit(f"{data.get('count')} annotations were imported; reloading.", "info")
            QTimer.singleShot(0, lambda: self.load_snapshot(after=self.replay_pending))
        elif mtype in ("class.created", "class.updated"):
            if self.room:
                from ..models.annotation import AnnotationClass

                c = AnnotationClass.from_api(data["class"])
                self.room.classes[c.id] = c
                self.classesChanged.emit()
        elif mtype == "class.deleted":
            if self.room:
                self.room.classes.pop(data["class_id"], None)
                self.classesChanged.emit()
        elif mtype == "room.updated":
            if self.room:
                self.room.apply_public_update(data)
                self.roomChanged.emit()
        elif mtype == "room.key_rotated":
            msg = "The host changed the room key."
            if data.get("sessions_revoked"):
                msg += " Other participants must rejoin with the new key."
            self.notification.emit(msg, "info")
        elif mtype == "room.host_changed":
            if self.room:
                for p in data.get("participants", []):
                    part = self.participants.get(p["id"])
                    if part:
                        part.role = p["role"]
                    if p["id"] == self.room.participant_id:
                        self.room.role = p["role"]
                new_host = self.participants.get(data.get("host_participant_id"))
                if new_host:
                    self.notification.emit(f"{new_host.display_name} is now the host.", "info")
                self.participantsChanged.emit()
                self.roomChanged.emit()
        elif mtype == "room.closed":
            self._end_session("closed", "The host closed this room.")

    def _upsert(self, fdata: Dict[str, Any]) -> None:
        ann = Annotation.from_api(fdata)
        if ann.deleted_at:
            self._remove(ann.id, ann.version)
            return
        tomb = self.tombstones.get(ann.id)
        if tomb is not None and tomb >= ann.version:
            return
        cur = self.features.get(ann.id)
        if cur is not None and cur.version >= ann.version:
            return
        self.tombstones.pop(ann.id, None)
        self.features[ann.id] = ann
        self.featureUpserted.emit(ann)

    def _remove(self, fid: str, version: int) -> None:
        cur = self.features.get(fid)
        if cur is not None and version and cur.version > version:
            return
        self.tombstones[fid] = max(version, self.tombstones.get(fid, 0))
        if self.features.pop(fid, None) is not None:
            self.featureRemoved.emit(fid)

    # ============================================================ sessions
    def _session_error(self, res: ApiResult) -> bool:
        if res.status == 401 or res.error_code in ("session_expired", "session_revoked", "participant_removed"):
            reason = "removed" if res.error_code == "participant_removed" else "expired"
            self._end_session(reason, res.message or "Your session has expired. Please rejoin the room.")
            return True
        if res.status == 410 and res.error_code == "room_closed":
            self._end_session("closed", res.message)
            return True
        return False

    def _end_session(self, reason: str, message: str) -> None:
        if not self._active:
            return
        log.info(f"Session ended: {reason}")
        self.stop()
        self.sessionEnded.emit(reason, message)

    def _refresh_session(self) -> None:
        def done(res: ApiResult) -> None:
            if not res.ok:
                self._session_error(res)

        self.api.refresh_session(done)

    # ======================================================= mutation pipeline
    def _room_path(self) -> str:
        return f"/api/v1/rooms/{self.room.room_code}"

    def create_feature(self, class_id: str, geometry: Dict[str, Any], attributes: Optional[Dict[str, Any]] = None,
                       drawing_id: Optional[str] = None, callback: Optional[Callable[[ApiResult], None]] = None,
                       record_undo: bool = True) -> str:
        payload = {"operation_id": str(uuid.uuid4()), "class_id": class_id, "geometry": geometry,
                   "attributes": attributes or {}}
        if drawing_id:
            payload["drawing_id"] = drawing_id
        return self._submit("create", payload, None, callback, {"record": record_undo})

    def update_feature(self, feature_id: str, expected_version: int, geometry: Optional[Dict[str, Any]] = None,
                       class_id: Optional[str] = None, attributes: Optional[Dict[str, Any]] = None,
                       lock_token: Optional[str] = None, release_lock: bool = True,
                       callback: Optional[Callable[[ApiResult], None]] = None, record_undo: bool = True,
                       compensating: bool = False) -> str:
        payload: Dict[str, Any] = {"operation_id": str(uuid.uuid4()), "expected_version": expected_version,
                                   "release_lock": release_lock}
        if geometry is not None:
            payload["geometry"] = geometry
        if class_id is not None:
            payload["class_id"] = class_id
        if attributes is not None:
            payload["attributes"] = attributes
        if lock_token:
            payload["lock_token"] = lock_token
        before = self.features.get(feature_id)
        info = {"record": record_undo, "before": before.state() if before else None, "compensating": compensating}
        return self._submit("update", payload, feature_id, callback, info)

    def delete_feature(self, feature_id: str, expected_version: int, lock_token: Optional[str] = None,
                       callback: Optional[Callable[[ApiResult], None]] = None, record_undo: bool = True,
                       compensating: bool = False) -> str:
        payload: Dict[str, Any] = {"operation_id": str(uuid.uuid4()), "expected_version": expected_version}
        if lock_token:
            payload["lock_token"] = lock_token
        before = self.features.get(feature_id)
        info = {"record": record_undo, "before": before.state() if before else None, "compensating": compensating}
        return self._submit("delete", payload, feature_id, callback, info)

    def restore_feature(self, feature_id: str, expected_version: int, history_id: Optional[int] = None,
                        callback: Optional[Callable[[ApiResult], None]] = None, record_undo: bool = True,
                        compensating: bool = False) -> str:
        payload: Dict[str, Any] = {"operation_id": str(uuid.uuid4()), "expected_version": expected_version}
        if history_id is not None:
            payload["history_id"] = history_id
        before = self.features.get(feature_id)
        info = {"record": record_undo, "before": before.state() if before else None, "compensating": compensating}
        return self._submit("restore", payload, feature_id, callback, info)

    def _submit(self, kind: str, payload: Dict[str, Any], feature_id: Optional[str],
                callback: Optional[Callable[[ApiResult], None]], undo_info: Dict[str, Any]) -> str:
        op_id = payload["operation_id"]
        # Persist BEFORE sending: survives crashes, timeouts and restarts.
        self.recovery.add(self.server_url, self.room.room_code, kind, op_id, payload, feature_id)
        if callback:
            self._callbacks[op_id] = callback
        self._undo_info[op_id] = undo_info
        self.pendingChanged.emit()
        self._send_op(self.recovery.get(op_id))
        return op_id

    def _send_op(self, op: Optional[PendingOp]) -> None:
        if op is None or self.room is None or op.op_id in self._in_flight:
            return
        base = self._room_path()
        if op.kind == "create":
            method, path = "POST", f"{base}/features"
        elif op.kind == "update":
            method, path = "PATCH", f"{base}/features/{op.feature_id}"
        elif op.kind == "delete":
            method, path = "DELETE", f"{base}/features/{op.feature_id}"
        elif op.kind == "restore":
            method, path = "POST", f"{base}/features/{op.feature_id}/restore"
        else:
            log.error(f"Unknown pending operation kind {op.kind}")
            self.recovery.remove(op.op_id)
            return
        self._in_flight.add(op.op_id)
        self.undoStackChanged.emit()
        self.api.request(method, path, op.payload, lambda res, o=op: self._on_op_result(o, res))

    def _on_op_result(self, op: PendingOp, res: ApiResult) -> None:
        self._in_flight.discard(op.op_id)
        if not self._in_flight:
            self.undoStackChanged.emit()
        cb = self._callbacks.pop(op.op_id, None)
        undo_info = self._undo_info.pop(op.op_id, {"record": False})
        if res.ok:
            self.recovery.remove(op.op_id)
            feat = (res.data or {}).get("feature")
            if feat:
                self._upsert(feat)
                if undo_info.get("record"):
                    self._record_undo(op, feat, undo_info.get("before"))
            self.pendingChanged.emit()
            self._update_status()
        elif res.retryable and res.error_code != "cancelled":
            self.recovery.mark(op.op_id, STATUS_FAILED, res.user_message())
            # keep undo info so a later successful retry can still be undone
            self._undo_info[op.op_id] = undo_info
            self.pendingChanged.emit()
            self._update_status()
        elif self._session_error(res):
            self.recovery.mark(op.op_id, STATUS_PENDING, res.message, bump=False)
        elif undo_info.get("compensating"):
            # Undo/redo refused (e.g. a teammate changed the feature): report via
            # the callback only; nothing is queued, the teammate's work is kept.
            self.recovery.remove(op.op_id)
            self.pendingChanged.emit()
        else:
            self.recovery.mark(op.op_id, STATUS_REJECTED, res.message)
            if res.error_code == "version_conflict":
                self.set_conflict(True)
            self.pendingChanged.emit()
            self.operationRejected.emit(self.recovery.get(op.op_id) or op, res)
            self._update_status()
        if cb:
            cb(res)

    def replay_pending(self) -> None:
        """Resend operations left over from disconnections, timeouts or crashes."""
        if self.room is None:
            return
        for op in self.recovery.list(self.server_url, self.room.room_code, [STATUS_PENDING, STATUS_FAILED]):
            if op.op_id in self._in_flight:
                continue
            if op.op_id not in self._callbacks and "lock_token" in op.payload and op.kind in ("update", "delete"):
                # Operation from an earlier session: its lock token is no longer
                # valid.  The server still enforces foreign locks and versions.
                payload = dict(op.payload)
                payload.pop("lock_token", None)
                self.recovery.update_payload(op.op_id, payload)
                op = self.recovery.get(op.op_id)
            self._send_op(op)

    def retry_failed(self) -> None:
        if self.room is None or not self._active:
            return
        failed = self.recovery.list(self.server_url, self.room.room_code, [STATUS_FAILED])
        for op in failed:
            self._send_op(op)

    def retry_op(self, op_id: str) -> None:
        op = self.recovery.get(op_id)
        if op is None:
            return
        self.recovery.mark(op_id, STATUS_PENDING, None, bump=False)
        payload = dict(op.payload)
        payload.pop("lock_token", None)
        if op.kind in ("update", "delete", "restore") and op.feature_id in self.features:
            payload["expected_version"] = self.features[op.feature_id].version
        payload["operation_id"] = str(uuid.uuid4())  # a new attempt after a rejection is a new operation
        self.recovery.remove(op_id)
        self._submit(op.kind, payload, op.feature_id, None, {"record": True, "before": None})

    def discard_op(self, op_id: str) -> None:
        self.recovery.remove(op_id)
        self._callbacks.pop(op_id, None)
        self._undo_info.pop(op_id, None)
        if self.room and not self.recovery.list(self.server_url, self.room.room_code, [STATUS_REJECTED]):
            self._conflict = False
        self.pendingChanged.emit()
        self._update_status()

    def pending_ops(self, statuses: Optional[List[str]] = None) -> List[PendingOp]:
        if self.room is None:
            return []
        return self.recovery.list(self.server_url, self.room.room_code, statuses)

    # =========================================================== undo / redo
    def _record_undo(self, op: PendingOp, feat: Dict[str, Any], before: Optional[Dict[str, Any]]) -> None:
        ann = Annotation.from_api(feat)
        after = None if ann.deleted_at else ann.state()
        if op.kind == "create":
            before = None
        self.undo_stack.append({"feature_id": ann.id, "before": before, "after": after, "version": ann.version})
        if len(self.undo_stack) > 200:
            self.undo_stack.pop(0)
        self.redo_stack.clear()
        self.undoStackChanged.emit()

    @property
    def has_in_flight(self) -> bool:
        """True while one of this user's changes awaits the server's answer."""
        return bool(self._in_flight)

    def can_undo(self) -> bool:
        return bool(self.undo_stack) and not self._in_flight

    def can_redo(self) -> bool:
        return bool(self.redo_stack) and not self._in_flight

    def _busy(self, label: str, callback) -> bool:
        # The undo stack only records confirmed changes: undoing while a change
        # is still in flight would target the previous action instead.
        if not self._in_flight:
            return False
        msg = f"Please wait until your last change is saved, then {label} again."
        self.notification.emit(msg, "info")
        if callback:
            callback(False, msg)
        return True

    def undo(self, callback: Optional[Callable[[bool, str], None]] = None) -> None:
        if self.undo_stack and not self._busy("undo", callback):
            self._transition(self.undo_stack.pop(), forward=False, callback=callback)
            self.undoStackChanged.emit()

    def redo(self, callback: Optional[Callable[[bool, str], None]] = None) -> None:
        if self.redo_stack and not self._busy("redo", callback):
            self._transition(self.redo_stack.pop(), forward=True, callback=callback)
            self.undoStackChanged.emit()

    def _transition(self, entry: Dict[str, Any], forward: bool, callback) -> None:
        fid = entry["feature_id"]
        leaving = entry["before"] if forward else entry["after"]
        target = entry["after"] if forward else entry["before"]
        version = entry["version"]
        current = self.features.get(fid)
        current_version = current.version if current else self.tombstones.get(fid)
        label = "redo" if forward else "undo"
        if current_version is not None and current_version != version:
            who = current.updated_by_name if current else "another participant"
            msg = f"Cannot {label}: the annotation was changed by {who or 'another participant'} since your edit."
            self.notification.emit(msg, "warning")
            if callback:
                callback(False, msg)
            return

        def done(res: ApiResult) -> None:
            if res.ok:
                new_version = res.data["feature"]["version"]
                new_entry = dict(entry, version=new_version)
                (self.undo_stack if forward else self.redo_stack).append(new_entry)
                self.undoStackChanged.emit()
                if callback:
                    callback(True, "")
            else:
                if res.error_code == "version_conflict":
                    msg = f"Cannot {label}: a teammate changed this annotation. Their work was kept."
                elif res.error_code == "feature_locked":
                    msg = f"Cannot {label}: {res.message}"
                    (self.redo_stack if forward else self.undo_stack).append(entry)  # allow retry later
                    self.undoStackChanged.emit()
                else:
                    msg = f"Cannot {label}: {res.user_message()}"
                self.notification.emit(msg, "warning")
                if callback:
                    callback(False, msg)

        if target is None:
            self.delete_feature(fid, version, callback=done, record_undo=False, compensating=True)
        elif leaving is None:
            self.restore_feature(fid, version, callback=done, record_undo=False, compensating=True)
        else:
            self.update_feature(fid, version, geometry=target["geometry"], class_id=target["class_id"],
                                attributes=target["attributes"], callback=done, record_undo=False,
                                compensating=True)
