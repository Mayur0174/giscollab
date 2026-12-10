"""Local QGIS layers mirroring the authoritative annotation model.

Two display modes map onto the same central model without duplicating
features:

* ``single``    - one layer with a categorised renderer by class (Mode A);
* ``per_class`` - one layer per annotation class (Mode B).

Layers are memory layers in the room's canonical CRS (QGIS reprojects them
on the fly).  Updates from the server are incremental (add / change / delete
individual features through the data provider), so the map extent,
unrelated layers and any active map tool are left undisturbed and no
"unsaved edits" state is created.

While in a room the annotation layers can be edited with QGIS's own editing
tools; :mod:`native_editing` turns each completed QGIS edit into a server
operation.  Feature attributes other than the class and the free-form
attributes are read-only.
"""
from __future__ import annotations

import json
from typing import Dict, List, Optional, Tuple

from qgis.core import (
    QgsCategorizedSymbolRenderer,
    QgsEditFormConfig,
    QgsEditorWidgetSetup,
    QgsFeature,
    QgsField,
    QgsFields,
    QgsFillSymbol,
    QgsGeometry,
    QgsLayerTreeGroup,
    QgsPointXY,
    QgsProject,
    QgsRectangle,
    QgsRendererCategory,
    QgsSingleSymbolRenderer,
    QgsSpatialIndex,
    QgsVectorLayer,
)
from qgis.PyQt.QtCore import QObject, QVariant, pyqtSignal
from qgis.PyQt.QtGui import QColor

from ..models.annotation import Annotation, AnnotationClass
from ..models.room import Room
from ..utils import logging as log
from ..utils.geometry import geojson_to_geometry

FIELD_DEFS = [
    ("fid", QVariant.String),
    ("class_id", QVariant.String),
    ("class_name", QVariant.String),
    ("version", QVariant.Int),
    ("created_by", QVariant.String),
    ("updated_by", QVariant.String),
    ("created_at", QVariant.String),
    ("updated_at", QVariant.String),
    ("attributes", QVariant.String),
]

LAYER_PROP = "qgis_collab/role"


def _fields() -> QgsFields:
    fields = QgsFields()
    for name, typ in FIELD_DEFS:
        fields.append(QgsField(name, typ))
    return fields


def _symbol(klass: Optional[AnnotationClass], pending: bool = False) -> QgsFillSymbol:
    color = QColor(klass.color if klass else "#888888")
    outline = QColor(klass.outline_color if klass else "#555555")
    fill = QColor(color)
    fill.setAlphaF(max(0.0, min(1.0, klass.fill_opacity if klass else 0.3)))
    props = {
        "color": f"{fill.red()},{fill.green()},{fill.blue()},{fill.alpha()}",
        "outline_color": f"{outline.red()},{outline.green()},{outline.blue()},255",
        "outline_width": "0.6",
        "outline_style": "dash" if pending else "solid",
        "style": "solid",
    }
    if pending:
        props["color"] = "255,165,0,60"
        props["outline_color"] = "255,120,0,255"
        props["outline_width"] = "0.9"
    return QgsFillSymbol.createSimple(props)


EDITABLE_FIELDS = ("class_id", "attributes")


class LayerManager(QObject):
    layerCreated = pyqtSignal(object)   # QgsVectorLayer (annotation layer)
    layerRemoved = pyqtSignal(str)      # layer id

    def __init__(self, project: Optional[QgsProject] = None, parent: Optional[QObject] = None) -> None:
        super().__init__(parent)
        self.project = project or QgsProject.instance()
        self.room: Optional[Room] = None
        self.mode = "single"
        self.group: Optional[QgsLayerTreeGroup] = None
        self.layers: Dict[str, QgsVectorLayer] = {}   # key: "__all__" or class id
        self.pending_layer: Optional[QgsVectorLayer] = None
        self._index: Dict[str, Tuple[str, int]] = {}  # feature id -> (layer key, qgs fid)
        self._rev: Dict[Tuple[str, int], str] = {}    # (layer key, qgs fid) -> feature id
        self._spatial = QgsSpatialIndex()
        self._sid: Dict[str, int] = {}                # feature id -> spatial index id
        self._sid_rev: Dict[int, str] = {}
        self._geoms: Dict[str, QgsGeometry] = {}      # canonical geometries (for hit tests)
        self._next_sid = 1

    # ---------------------------------------------------------------- setup
    def setup(self, room: Room, mode: str) -> None:
        self.teardown()
        self.room = room
        self.mode = mode if mode in ("single", "per_class") else "single"
        root = self.project.layerTreeRoot()
        name = f"QGIS Collab – {room.project_name} ({room.room_code})"
        self.group = root.insertGroup(0, name)
        self._create_layers()
        self._create_pending_layer()

    def _crs_uri(self) -> str:
        return f"Polygon?crs={self.room.project_crs}"

    def _new_layer(self, name: str, key: str) -> QgsVectorLayer:
        layer = QgsVectorLayer(self._crs_uri(), name, "memory")
        layer.dataProvider().addAttributes(_fields().toList())
        layer.updateFields()
        layer.setCustomProperty(LAYER_PROP, key)
        layer.setCustomProperty("skipMemoryLayersCheck", 1)
        self._configure_form(layer)
        self.project.addMapLayer(layer, False)
        self.group.addLayer(layer)
        self.layerCreated.emit(layer)
        return layer

    def _configure_form(self, layer: QgsVectorLayer) -> None:
        """No attribute pop-up when digitizing; the class is a drop-down; bookkeeping fields are read-only."""
        cfg = layer.editFormConfig()
        cfg.setSuppress(QgsEditFormConfig.SuppressOn)
        for i, f in enumerate(layer.fields()):
            cfg.setReadOnly(i, f.name() not in EDITABLE_FIELDS)
        layer.setEditFormConfig(cfg)
        self._class_widget(layer)

    def _class_widget(self, layer: QgsVectorLayer) -> None:
        if self.room is None:
            return
        idx = layer.fields().indexOf("class_id")
        if idx < 0:
            return
        values = [{k.name: k.id} for k in self.room.sorted_classes()]
        layer.setEditorWidgetSetup(idx, QgsEditorWidgetSetup("ValueMap", {"map": values}))

    # ------------------------------------------------------ native editing
    def key_of(self, layer: QgsVectorLayer) -> Optional[str]:
        key = layer.customProperty(LAYER_PROP)
        return key if key in self.layers and self.layers[key] is layer else None

    def annotation_id_at(self, key: str, qfid: int) -> Optional[str]:
        return self._rev.get((key, qfid))

    def local_ref(self, feature_id: str) -> Optional[Tuple[str, int]]:
        return self._index.get(feature_id)

    def forget(self, feature_id: str) -> None:
        """Drop the bookkeeping for a feature that QGIS already removed from the layer."""
        entry = self._index.pop(feature_id, None)
        if entry is not None:
            self._rev.pop(entry, None)
        self._spatial_drop(feature_id)

    def delete_local(self, key: str, qfid: int) -> None:
        """Remove a feature from a layer without touching the annotation model (e.g. a temporary copy)."""
        layer = self.layers.get(key)
        if layer is not None:
            layer.dataProvider().deleteFeatures([qfid])
            self._touched(layer)

    def _touched(self, layer: QgsVectorLayer) -> None:
        """Changes made through the data provider bypass the layer's edit signals: refresh caches."""
        layer.updateExtents()
        if layer.isEditable():
            layer.dataChanged.emit()  # snapping / vertex tool indexes are rebuilt from this
        layer.triggerRepaint()

    def _create_layers(self) -> None:
        if self.mode == "single":
            layer = self._new_layer(f"{self.room.project_name} annotations", "__all__")
            self.layers["__all__"] = layer
            self.apply_styles()
        else:
            for klass in self.room.sorted_classes():
                self._ensure_class_layer(klass)

    def _ensure_class_layer(self, klass: AnnotationClass) -> QgsVectorLayer:
        layer = self.layers.get(klass.id)
        if layer is None:
            layer = self._new_layer(klass.name, klass.id)
            self.layers[klass.id] = layer
        layer.setName(klass.name)
        layer.setRenderer(QgsSingleSymbolRenderer(_symbol(klass)))
        layer.triggerRepaint()
        return layer

    def _create_pending_layer(self) -> None:
        layer = QgsVectorLayer(self._crs_uri(), "Unsaved annotations (pending sync)", "memory")
        layer.dataProvider().addAttributes([QgsField("op_id", QVariant.String), QgsField("status", QVariant.String),
                                            QgsField("class_name", QVariant.String)])
        layer.updateFields()
        layer.setCustomProperty(LAYER_PROP, "__pending__")
        layer.setCustomProperty("skipMemoryLayersCheck", 1)
        layer.setReadOnly(True)
        layer.setRenderer(QgsSingleSymbolRenderer(_symbol(None, pending=True)))
        self.project.addMapLayer(layer, False)
        self.group.insertLayer(0, layer)
        self.pending_layer = layer

    def apply_styles(self) -> None:
        if self.room is None:
            return
        if self.mode == "single":
            layer = self.layers.get("__all__")
            if layer is None:
                return
            cats = [QgsRendererCategory(k.id, _symbol(k), k.name) for k in self.room.sorted_classes()]
            renderer = QgsCategorizedSymbolRenderer("class_id", cats)
            layer.setRenderer(renderer)
            self._class_widget(layer)
            layer.triggerRepaint()
        else:
            for klass in self.room.sorted_classes():
                self._class_widget(self._ensure_class_layer(klass))
            for key in [k for k in self.layers if k not in self.room.classes]:
                layer = self.layers[key]
                if layer.featureCount() == 0:
                    self._remove_layer(key)

    def set_mode(self, mode: str, features: List[Annotation]) -> None:
        if self.room is None or mode == self.mode:
            return
        room = self.room
        self.setup(room, mode)
        self.rebuild(features)

    def teardown(self) -> None:
        for key in list(self.layers):
            self._remove_layer(key)
        if self.pending_layer is not None:
            try:
                self.project.removeMapLayer(self.pending_layer.id())
            except RuntimeError:
                pass
        self.pending_layer = None
        if self.group is not None:
            try:
                parent = self.group.parent()
                if parent is not None:
                    parent.removeChildNode(self.group)
            except RuntimeError:
                pass
        self.group = None
        self._reset_index()

    def _remove_layer(self, key: str) -> None:
        layer = self.layers.pop(key, None)
        if layer is not None:
            try:
                lid = layer.id()
                if layer.isEditable():
                    layer.rollBack()
                self.layerRemoved.emit(lid)
                self.project.removeMapLayer(lid)
            except RuntimeError:
                pass

    def _reset_index(self) -> None:
        self._index.clear()
        self._rev.clear()
        self._spatial = QgsSpatialIndex()
        self._sid.clear()
        self._sid_rev.clear()
        self._geoms.clear()

    def all_layers(self) -> List[QgsVectorLayer]:
        return list(self.layers.values())

    # ------------------------------------------------------------- features
    def _layer_key(self, ann: Annotation) -> str:
        return "__all__" if self.mode == "single" else ann.class_id

    def _layer_for(self, ann: Annotation) -> Optional[QgsVectorLayer]:
        key = self._layer_key(ann)
        layer = self.layers.get(key)
        if layer is None and self.mode == "per_class" and self.room:
            klass = self.room.classes.get(ann.class_id) or AnnotationClass(ann.class_id, "(deleted class)")
            layer = self._ensure_class_layer(klass)
        return layer

    def _attrs(self, ann: Annotation) -> list:
        return [
            ann.id,
            ann.class_id,
            self.room.class_name(ann.class_id) if self.room else "",
            ann.version,
            ann.created_by_name or "",
            ann.updated_by_name or "",
            ann.created_at,
            ann.updated_at,
            json.dumps(ann.attributes, ensure_ascii=False),
        ]

    def rebuild(self, features: List[Annotation]) -> None:
        for layer in self.layers.values():
            dp = layer.dataProvider()
            dp.truncate()
        self._reset_index()
        batches: Dict[str, List[Tuple[Annotation, QgsFeature]]] = {}
        for ann in features:
            layer = self._layer_for(ann)
            if layer is None:
                continue
            f = QgsFeature(layer.fields())
            f.setAttributes(self._attrs(ann))
            geom = geojson_to_geometry(ann.geometry)
            f.setGeometry(geom)
            batches.setdefault(self._layer_key(ann), []).append((ann, f))
        for key, items in batches.items():
            layer = self.layers[key]
            ok, added = layer.dataProvider().addFeatures([f for _, f in items])
            if not ok:
                log.error(f"Failed to load features into layer {layer.name()}")
                continue
            for (ann, _), f in zip(items, added):
                self._index[ann.id] = (key, f.id())
                self._rev[(key, f.id())] = ann.id
                self._spatial_put(ann.id, f.geometry())
        for layer in self.layers.values():
            self._touched(layer)

    def upsert(self, ann: Annotation) -> None:
        layer = self._layer_for(ann)
        if layer is None:
            return
        key = self._layer_key(ann)
        geom = geojson_to_geometry(ann.geometry)
        existing = self._index.get(ann.id)
        if existing is not None and existing[0] != key:
            self.remove(ann.id)
            existing = None
        dp = layer.dataProvider()
        if existing is None:
            f = QgsFeature(layer.fields())
            f.setAttributes(self._attrs(ann))
            f.setGeometry(geom)
            ok, added = dp.addFeatures([f])
            if not ok or not added:
                log.error(f"Could not add annotation {ann.id} to the local layer")
                return
            self._index[ann.id] = (key, added[0].id())
            self._rev[(key, added[0].id())] = ann.id
        else:
            qfid = existing[1]
            dp.changeGeometryValues({qfid: geom})
            attrs = self._attrs(ann)
            dp.changeAttributeValues({qfid: {i: v for i, v in enumerate(attrs)}})
        self._spatial_put(ann.id, geom)
        self._touched(layer)

    def remove(self, feature_id: str) -> None:
        entry = self._index.pop(feature_id, None)
        self._spatial_drop(feature_id)
        if entry is None:
            return
        self._rev.pop(entry, None)
        layer = self.layers.get(entry[0])
        if layer is not None:
            layer.dataProvider().deleteFeatures([entry[1]])
            self._touched(layer)

    # -------------------------------------------------------- spatial index
    def _spatial_put(self, fid: str, geom: QgsGeometry) -> None:
        self._spatial_drop(fid)
        sid = self._next_sid
        self._next_sid += 1
        f = QgsFeature(sid)
        f.setGeometry(geom)
        self._spatial.addFeature(f)
        self._sid[fid] = sid
        self._sid_rev[sid] = fid
        self._geoms[fid] = QgsGeometry(geom)

    def _spatial_drop(self, fid: str) -> None:
        sid = self._sid.pop(fid, None)
        if sid is None:
            return
        g = self._geoms.pop(fid, None)
        f = QgsFeature(sid)
        if g is not None:
            f.setGeometry(g)
            self._spatial.deleteFeature(f)
        self._sid_rev.pop(sid, None)

    def features_at(self, point: QgsPointXY, tolerance: float) -> List[str]:
        """Feature IDs whose polygon contains or is near ``point`` (canonical CRS)."""
        rect = QgsRectangle(point.x() - tolerance, point.y() - tolerance, point.x() + tolerance, point.y() + tolerance)
        pt_geom = QgsGeometry.fromPointXY(point)
        hits: List[Tuple[float, float, str]] = []
        for sid in self._spatial.intersects(rect):
            fid = self._sid_rev.get(sid)
            g = self._geoms.get(fid)
            if g is None:
                continue
            if g.contains(pt_geom):
                hits.append((0.0, g.area(), fid))
            else:
                d = g.distance(pt_geom)
                if d <= tolerance:
                    hits.append((d, g.area(), fid))
        hits.sort()  # closest first, then smallest polygon
        return [h[2] for h in hits]

    def geometry(self, feature_id: str) -> Optional[QgsGeometry]:
        g = self._geoms.get(feature_id)
        return QgsGeometry(g) if g is not None else None

    def selected_feature_ids(self) -> List[str]:
        ids: List[str] = []
        for layer in self.layers.values():
            for f in layer.getSelectedFeatures():
                ids.append(f["fid"])
        return ids

    def feature_count(self) -> int:
        return len(self._index)

    # -------------------------------------------------------- pending layer
    def set_pending(self, items: List[Tuple[str, str, str, QgsGeometry]]) -> None:
        """Replace the pending-sync overlay: (op_id, status, class_name, geometry)."""
        if self.pending_layer is None:
            return
        dp = self.pending_layer.dataProvider()
        dp.truncate()
        feats = []
        for op_id, status, cname, geom in items:
            f = QgsFeature(self.pending_layer.fields())
            f.setAttributes([op_id, status, cname])
            f.setGeometry(geom)
            feats.append(f)
        if feats:
            dp.addFeatures(feats)
        self.pending_layer.updateExtents()
        self.pending_layer.triggerRepaint()
