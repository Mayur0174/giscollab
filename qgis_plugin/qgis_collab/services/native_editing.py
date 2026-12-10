"""Use QGIS's own editing tools on the shared annotation layers.

The annotation layers can be put in edit mode like any other QGIS layer (the pencil "Toggle Editing" button,
or *Edit with QGIS tools* in the QGIS Collab panel). Every QGIS editing tool then works on them: Add Polygon
with snapping and advanced digitizing, the Vertex tool, Reshape, Split, Merge, Add/Fill Ring, Delete Part,
Move, Rotate, Offset, Simplify, the attribute table, copy & paste, and so on.

How it stays collaborative:

1. QGIS reports each change through the layer's edit signals (feature added / geometry changed / feature
   deleted / attribute changed). Changes that belong to one user action (for example a split, which changes
   one feature and adds others) arrive in the same Qt event, so they are collected and handled together
   right after that event.
2. The layer's edit buffer is then committed to the local memory layer (editing stays on), so the user sees
   the result at once.
3. Each change is sent to the server as a normal operation: create, update with the version the user
   edited, or delete. They go through the same queue as the plugin's own tools, so they are retried after
   network failures and can be undone with the plugin's Undo button (QGIS's own undo history is cleared at
   each save).
4. If the server refuses a change (a teammate is editing that polygon with the plugin's Edit tool, someone
   changed it a moment earlier, the shape is invalid or overlaps when that is not allowed, the user lacks
   permission), the local feature is put back to the server's version and the reason is shown.

New polygons get the class chosen in the QGIS Collab panel, unless the class was set in the attribute form.
Polygons that come out of a split keep the class of the original.
"""
from __future__ import annotations

import json
from typing import Callable, Dict, List, Optional, Set, Tuple

from qgis.core import QgsFeature, QgsFeatureRequest, QgsGeometry, QgsVectorLayer
from qgis.PyQt.QtCore import QObject, QTimer, pyqtSignal

from ..utils import logging as log
from ..utils.geometry import geometry_to_geojson
from .layer_manager import LayerManager

LOCK_ERRORS = ("feature_locked", "lock_expired", "invalid_lock_token", "not_lock_owner")


class _Changes:
    def __init__(self) -> None:
        self.added: Set[int] = set()
        self.geometry: Set[int] = set()
        self.attrs: Dict[int, Set[int]] = {}
        self.deleted: Set[int] = set()

    def empty(self) -> bool:
        return not (self.added or self.geometry or self.attrs or self.deleted)


class NativeEditSync(QObject):
    """Turns QGIS edit-buffer changes on the annotation layers into server operations."""

    message = pyqtSignal(str, str)  # text, level
    editingChanged = pyqtSignal(bool)  # True while an annotation layer is in QGIS edit mode

    def __init__(self, layers: LayerManager, sync, active_class: Callable[[], Optional[str]],
                 parent: Optional[QObject] = None) -> None:
        super().__init__(parent)
        self.layers = layers
        self.sync = sync
        self.active_class = active_class
        self._changes: Dict[str, _Changes] = {}       # layer key -> changes
        self._hooked: Dict[str, Tuple[QgsVectorLayer, list]] = {}  # layer id -> (layer, connections)
        self._busy = False                            # committing / reverting: ignore our own signals
        self._flush_timer = QTimer(self)
        self._flush_timer.setSingleShot(True)
        self._flush_timer.setInterval(0)
        self._flush_timer.timeout.connect(self.flush)
        self._temp: Dict[str, Tuple[str, int]] = {}  # create op id -> (layer key, local fid of the user's copy)
        self._ops: Set[str] = set()                  # operations sent from here and not yet answered
        layers.layerCreated.connect(self.attach)
        layers.layerRemoved.connect(self.detach)
        for layer in layers.all_layers():
            self.attach(layer)

    # ------------------------------------------------------------ wiring
    def attach(self, layer: QgsVectorLayer) -> None:
        lid = layer.id()
        if lid in self._hooked:
            return
        conns = [
            (layer.featureAdded, lambda fid, ly=layer: self._on_added(ly, fid)),
            (layer.featureDeleted, lambda fid, ly=layer: self._on_deleted(ly, fid)),
            (layer.geometryChanged, lambda fid, _g, ly=layer: self._on_geometry(ly, fid)),
            (layer.attributeValueChanged, lambda fid, idx, _v, ly=layer: self._on_attr(ly, fid, idx)),
            (layer.editingStarted, lambda ly=layer: self._on_editing_started(ly)),
            (layer.editingStopped, lambda: self.editingChanged.emit(self.editing())),
        ]
        for sig, slot in conns:
            sig.connect(slot)
        self._hooked[lid] = (layer, conns)

    def detach(self, layer_id: str) -> None:
        entry = self._hooked.pop(layer_id, None)
        if entry is None:
            return
        _layer, conns = entry
        for sig, slot in conns:
            try:
                sig.disconnect(slot)
            except (TypeError, RuntimeError):
                pass

    def shutdown(self) -> None:
        self._flush_timer.stop()
        for lid in list(self._hooked):
            self.detach(lid)
        self._changes.clear()
        self._temp.clear()
        self._ops.clear()

    def start_editing(self, iface) -> Optional[QgsVectorLayer]:
        """Make the (first) annotation layer active and editable so the QGIS tools apply to it."""
        layers = self.layers.all_layers()
        if not layers:
            return None
        target = layers[0]
        try:
            current = iface.activeLayer()
            if current in layers:
                target = current
        except Exception:
            pass
        if not target.isEditable():
            target.startEditing()
        try:
            iface.setActiveLayer(target)
        except Exception:
            pass
        return target

    def stop_editing(self) -> None:
        self.flush()
        for layer in self.layers.all_layers():
            if layer.isEditable():
                self._busy = True
                try:
                    layer.commitChanges(True)
                finally:
                    self._busy = False

    # ------------------------------------------------------------ signals
    def _bucket(self, layer: QgsVectorLayer) -> Optional[_Changes]:
        if self._busy:
            return None
        key = self.layers.key_of(layer)
        if key is None:
            return None
        self._flush_timer.start()
        return self._changes.setdefault(key, _Changes())

    def _on_editing_started(self, layer: QgsVectorLayer) -> None:
        self.editingChanged.emit(True)

    def editing(self) -> bool:
        return any(layer.isEditable() for layer in self.layers.all_layers())

    def _on_added(self, layer: QgsVectorLayer, fid: int) -> None:
        b = self._bucket(layer)
        if b is not None:
            b.added.add(fid)

    def _on_deleted(self, layer: QgsVectorLayer, fid: int) -> None:
        b = self._bucket(layer)
        if b is None:
            return
        if fid in b.added:  # added and removed again before it was saved
            b.added.discard(fid)
            b.geometry.discard(fid)
            b.attrs.pop(fid, None)
            return
        b.deleted.add(fid)

    def _on_geometry(self, layer: QgsVectorLayer, fid: int) -> None:
        b = self._bucket(layer)
        if b is not None and fid not in b.added:
            b.geometry.add(fid)

    def _on_attr(self, layer: QgsVectorLayer, fid: int, idx: int) -> None:
        b = self._bucket(layer)
        if b is not None and fid not in b.added:
            b.attrs.setdefault(fid, set()).add(idx)

    # -------------------------------------------------------------- flush
    def flush(self) -> None:
        """Commit the collected QGIS edits locally and send them to the server."""
        self._flush_timer.stop()
        if self._busy:
            return
        pending, self._changes = self._changes, {}
        for key, ch in pending.items():
            layer = self.layers.layers.get(key)
            if layer is None or ch.empty():
                continue
            if getattr(layer, "isEditCommandActive", lambda: False)():
                # Still inside a QGIS edit command: try again once it has finished.
                self._changes[key] = ch
                self._flush_timer.start(50)
                continue
            try:
                self._flush_layer(key, layer, ch)
            except Exception as exc:  # never leave QGIS in a broken edit state because of a bug here
                log.error(f"Could not process a QGIS edit: {exc!r}")
                import traceback

                log.error(traceback.format_exc())
                self.message.emit("A QGIS edit could not be processed; reloading the annotations.", "warning")
                self._busy = True
                try:
                    layer.rollBack(False)
                finally:
                    self._busy = False
                self.sync.load_snapshot()

    def _flush_layer(self, key: str, layer: QgsVectorLayer, ch: _Changes) -> None:
        # Deleted / changed features that map to annotations (ids are taken before committing).
        deleted = [(fid, self.layers.annotation_id_at(key, fid)) for fid in ch.deleted]
        changed: Dict[str, Set[str]] = {}
        for fid in ch.geometry:
            ann_id = self.layers.annotation_id_at(key, fid)
            if ann_id:
                changed.setdefault(ann_id, set()).add("geometry")
        names = [f.name() for f in layer.fields()]
        for fid, idxs in ch.attrs.items():
            ann_id = self.layers.annotation_id_at(key, fid)
            if ann_id:
                for i in idxs:
                    if 0 <= i < len(names):
                        changed.setdefault(ann_id, set()).add(names[i])

        # Commit the edit buffer to the local layer; QGIS keeps the layer in edit mode.
        added_features: List[QgsFeature] = []

        def grab(_layer_id, features) -> None:
            added_features.extend(QgsFeature(f) for f in features)

        layer.committedFeaturesAdded.connect(grab)
        self._busy = True
        try:
            ok = layer.commitChanges(False)
        finally:
            self._busy = False
            try:
                layer.committedFeaturesAdded.disconnect(grab)
            except (TypeError, RuntimeError):
                pass
        if not ok:
            errors = "; ".join(layer.commitErrors())
            log.error(f"Local commit failed: {errors}")
            self._busy = True
            try:
                layer.rollBack(False)
            finally:
                self._busy = False
            self.message.emit("The edit could not be applied to the local layer and was undone.", "warning")
            return

        for fid, ann_id in deleted:
            if ann_id:
                self._send_delete(key, ann_id)
        for ann_id, what in changed.items():
            self._send_update(key, ann_id, what)
        for f in added_features:
            self._send_create(key, layer, f)

    # ------------------------------------------------------------ helpers
    def _restore(self, ann_id: str) -> None:
        """Put a feature back to the server's version (or remove it if it no longer exists)."""
        ann = self.sync.features.get(ann_id)
        self._busy = True
        try:
            if ann is None or ann.deleted_at:
                self.layers.remove(ann_id)
            else:
                self.layers.upsert(ann)
        finally:
            self._busy = False

    def _can_edit_existing(self, ann_id: str) -> Optional[str]:
        """Return a reason when an existing annotation cannot be changed right now, else None.

        The server enforces this too (versions and locks); checking here just avoids a round trip.
        """
        owner = self.sync.remote_locks.get(ann_id)
        me = self.sync.room.participant_id if self.sync.room else None
        if owner and owner != me:
            p = self.sync.participants.get(owner)
            who = p.display_name if p else "A teammate"
            return f"{who} is editing this annotation right now."
        return None

    def _feature(self, key: str, ann_id: str) -> Optional[QgsFeature]:
        ref = self.layers.local_ref(ann_id)
        layer = self.layers.layers.get(key)
        if ref is None or layer is None:
            return None
        feats = list(layer.dataProvider().getFeatures(QgsFeatureRequest(ref[1])))
        return feats[0] if feats else None

    def _refused(self, ann_id: Optional[str], res, what: str) -> None:
        if res.error_code == "invalid_geometry":
            issues = (res.details or {}).get("issues") or []
            reason = issues[0].get("message") if issues else res.message
        else:
            reason = res.user_message()
        self.message.emit(f"{what} was not saved: {reason}", "warning")
        if ann_id:
            self._restore(ann_id)

    def owns(self, op_id: str) -> bool:
        """True for operations whose refusal is reported here (the controller then stays quiet)."""
        return op_id in self._ops

    def _track(self, op_id: str) -> List[str]:
        self._ops.add(op_id)
        return [op_id]

    def _finished(self, op_ref: List[str], res) -> None:
        if op_ref:
            self._ops.discard(op_ref[0])
            if not res.ok and not res.retryable:
                # Resolved here (the layer is put back), so it must not also wait in the review queue.
                self.sync.discard_op(op_ref[0])

    # -------------------------------------------------------------- create
    def _send_create(self, key: str, layer: QgsVectorLayer, f: QgsFeature) -> None:
        local = (key, f.id())
        geom = QgsGeometry(f.geometry())
        names = [fl.name() for fl in layer.fields()]
        attrs = dict(zip(names, f.attributes()))
        room = self.sync.room
        class_id = attrs.get("class_id") if attrs.get("class_id") in (room.classes if room else {}) else None
        if class_id is None and key != "__all__":
            class_id = key  # one layer per class
        if class_id is None:
            class_id = self.active_class()
        try:
            gj = geometry_to_geojson(geom)
        except ValueError as exc:
            self.layers.delete_local(*local)
            self.message.emit(f"The new polygon was not saved: {exc}.", "warning")
            return
        if not class_id:
            self.layers.delete_local(*local)
            self.message.emit("Create an annotation class first (Classes… in the QGIS Collab panel).", "warning")
            return
        if not self.sync.connected and room is not None and \
                (room.settings or {}).get("offline_editing", "create_only") == "disabled":
            self.layers.delete_local(*local)
            self.message.emit("Editing while offline is disabled for this room.", "warning")
            return
        extra = attrs.get("attributes")
        try:
            extra = json.loads(extra) if isinstance(extra, str) and extra.strip() else {}
            if not isinstance(extra, dict):
                extra = {}
        except ValueError:
            extra = {}
        op_ref: List[str] = []

        def done(res) -> None:
            # The user's local copy is replaced: by the server's version (it arrives as a normal update), or,
            # while the save is queued for retry, by the "unsynchronised changes" layer.
            entry = self._temp.pop(op_ref[0], None) if op_ref else None
            if entry is not None:
                self.layers.delete_local(*entry)
            self._finished(op_ref, res)
            if not res.ok and not res.retryable:
                self._refused(None, res, "The new polygon")

        op_ref.extend(self._track(self.sync.create_feature(class_id, gj, extra, callback=done)))
        if op_ref[0] in self._ops:  # result not yet in
            self._temp[op_ref[0]] = local

    # -------------------------------------------------------------- update
    def _send_update(self, key: str, ann_id: str, what: Set[str]) -> None:
        ann = self.sync.features.get(ann_id)
        if ann is None:
            self._restore(ann_id)
            return
        reason = self._can_edit_existing(ann_id)
        if reason:
            self.message.emit(reason + " Your change was undone.", "warning")
            self._restore(ann_id)
            return
        geometry = class_id = attributes = None
        f = self._feature(key, ann_id)
        if f is None:
            self._restore(ann_id)
            return
        if "geometry" in what:
            try:
                geometry = geometry_to_geojson(QgsGeometry(f.geometry()))
            except ValueError as exc:
                self.message.emit(f"The change was not saved: {exc}.", "warning")
                self._restore(ann_id)
                return
        if "class_id" in what:
            cid = f["class_id"]
            if cid in self.sync.room.classes and cid != ann.class_id:
                class_id = cid
        if "attributes" in what:
            raw = f["attributes"]
            try:
                parsed = json.loads(raw) if isinstance(raw, str) and raw.strip() else {}
                if isinstance(parsed, dict):
                    attributes = parsed
                else:
                    raise ValueError
            except ValueError:
                self.message.emit("The 'attributes' field must contain a JSON object, e.g. {\"note\": \"x\"}.",
                                  "warning")
        if geometry is None and class_id is None and attributes is None:
            self._restore(ann_id)  # read-only field edited, or nothing valid: show the server's values again
            return
        op_ref: List[str] = []

        def done(res) -> None:
            self._finished(op_ref, res)
            if res.ok:
                return
            if res.retryable:
                self.message.emit("The connection dropped; your edit is queued and will be retried.", "warning")
                return
            if res.error_code == "version_conflict":
                self.message.emit("A teammate changed this annotation a moment before you; their version is "
                                  "shown. Repeat your edit if it is still needed.", "warning")
                self.sync.load_snapshot()  # the local copy may be stale too (e.g. while the live channel is down)
            else:
                self._refused(ann_id, res, "The change")

        op_ref.extend(self._track(self.sync.update_feature(ann_id, ann.version, geometry=geometry,
                                                           class_id=class_id, attributes=attributes,
                                                           callback=done)))

    # -------------------------------------------------------------- delete
    def _send_delete(self, key: str, ann_id: str) -> None:
        ann = self.sync.features.get(ann_id)
        self.layers.forget(ann_id)
        if ann is None:
            return
        reason = self._can_edit_existing(ann_id)
        if reason:
            self.message.emit(reason + " The annotation was not deleted.", "warning")
            self._restore(ann_id)
            return
        op_ref: List[str] = []

        def done(res) -> None:
            self._finished(op_ref, res)
            if res.ok or res.retryable:
                return
            if res.error_code == "version_conflict":
                self.message.emit("A teammate changed this annotation a moment before you, so it was not "
                                  "deleted. Delete it again if it is still needed.", "warning")
                self.sync.load_snapshot()
            else:
                self._refused(ann_id, res, "The deletion")

        op_ref.extend(self._track(self.sync.delete_feature(ann_id, ann.version, callback=done)))
