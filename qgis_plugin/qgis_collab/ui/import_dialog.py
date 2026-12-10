"""Import polygons from a file or a loaded layer into the room.

Flow: choose source -> confirm its CRS -> map features to classes ->
preview (server dry run: validation + duplicate detection) -> import.
"""
from __future__ import annotations

import datetime
import uuid
from typing import Any, Dict, List, Optional, Tuple

from qgis.core import (
    QgsCoordinateTransform,
    QgsCsException,
    QgsFeatureRequest,
    QgsGeometry,
    QgsMapLayerProxyModel,
    QgsProject,
    QgsVectorLayer,
    QgsWkbTypes,
)
from qgis.gui import QgsFieldComboBox, QgsFileWidget, QgsMapLayerComboBox, QgsProjectionSelectionWidget
from qgis.PyQt.QtCore import QVariant
from qgis.PyQt.QtWidgets import (
    QCheckBox,
    QComboBox,
    QDialog,
    QFormLayout,
    QGroupBox,
    QHBoxLayout,
    QLabel,
    QPushButton,
    QRadioButton,
    QTableWidget,
    QTableWidgetItem,
    QTextBrowser,
    QVBoxLayout,
)

from ..utils.compat import POLYGON_GEOMETRY, qt_enum
from ..utils.crs import describe_crs, epsg_code
from ..utils.geometry import geometry_to_geojson
from .common import set_status, status_label

MAX_IMPORT = 20000
POLYGON_FILTER = qt_enum(QgsMapLayerProxyModel, "Filter.PolygonLayer", "PolygonLayer")


def json_safe(value: Any) -> Any:
    if value is None or isinstance(value, (bool, int, float, str)):
        if isinstance(value, float) and value != value:  # NaN
            return None
        return value
    if isinstance(value, QVariant):
        return None if value.isNull() else json_safe(value.value())
    if isinstance(value, (datetime.date, datetime.datetime, datetime.time)):
        return value.isoformat()
    for attr in ("toString",):
        if hasattr(value, attr):
            try:
                return value.toString(1) if "Date" in type(value).__name__ else value.toString()
            except TypeError:
                return value.toString()
    return str(value)


class ImportDialog(QDialog):
    def __init__(self, controller, parent=None) -> None:
        super().__init__(parent)
        self.controller = controller
        self.layer: Optional[QgsVectorLayer] = None
        self._file_layer: Optional[QgsVectorLayer] = None
        self._payload: Optional[Tuple[List[Dict[str, Any]], int, str]] = None
        self._import_op: Optional[str] = None
        self.setWindowTitle("Import annotations")
        self.resize(620, 640)
        lay = QVBoxLayout(self)

        src = QGroupBox("1. Source")
        sl = QFormLayout(src)
        self.use_layer = QRadioButton("Loaded layer")
        self.use_file = QRadioButton("File (GeoJSON, GeoPackage, Shapefile…)")
        self.use_layer.setChecked(True)
        self.layer_combo = QgsMapLayerComboBox()
        self.layer_combo.setFilters(POLYGON_FILTER)
        exclude = [lyr for lyr in controller.layers.all_layers()]
        if controller.layers.pending_layer is not None:
            exclude.append(controller.layers.pending_layer)
        self.layer_combo.setExceptedLayerList(exclude)
        self.file = QgsFileWidget()
        self.file.setFilter("Vector files (*.geojson *.json *.gpkg *.shp *.kml *.fgb);;All files (*)")
        sl.addRow(self.use_layer, self.layer_combo)
        sl.addRow(self.use_file, self.file)
        self.source_info = QLabel("")
        sl.addRow(self.source_info)
        lay.addWidget(src)

        crs_box = QGroupBox("2. Coordinate system")
        cl = QFormLayout(crs_box)
        self.crs = QgsProjectionSelectionWidget()
        cl.addRow("Source CRS", self.crs)
        self.crs_ok = QCheckBox("I confirm this is the coordinate system of the source data")
        cl.addRow(self.crs_ok)
        cl.addRow(QLabel(f"Annotations are stored in {controller.room.project_crs}; the server reprojects."))
        lay.addWidget(crs_box)

        cls_box = QGroupBox("3. Classes")
        kl = QVBoxLayout(cls_box)
        row = QHBoxLayout()
        self.map_fixed = QRadioButton("Put everything in")
        self.fixed_class = QComboBox()
        for c in controller.room.sorted_classes():
            self.fixed_class.addItem(c.name, c.id)
        row.addWidget(self.map_fixed)
        row.addWidget(self.fixed_class)
        row.addStretch(1)
        kl.addLayout(row)
        row2 = QHBoxLayout()
        self.map_field = QRadioButton("Use the attribute")
        self.field = QgsFieldComboBox()
        row2.addWidget(self.map_field)
        row2.addWidget(self.field)
        row2.addStretch(1)
        kl.addLayout(row2)
        self.map_fixed.setChecked(True)
        self.mapping = QTableWidget(0, 2)
        self.mapping.setHorizontalHeaderLabels(["Value", "Class"])
        self.mapping.horizontalHeader().setStretchLastSection(True)
        kl.addWidget(self.mapping)
        lay.addWidget(cls_box)

        opts = QHBoxLayout()
        self.copy_attrs = QCheckBox("Copy attributes")
        self.copy_attrs.setChecked(True)
        self.skip_dup = QCheckBox("Skip duplicates")
        self.skip_dup.setChecked(True)
        self.skip_invalid = QCheckBox("Skip invalid polygons")
        self.skip_invalid.setChecked(True)
        for w in (self.copy_attrs, self.skip_dup, self.skip_invalid):
            opts.addWidget(w)
        lay.addLayout(opts)

        self.report = QTextBrowser()
        self.report.setMaximumHeight(140)
        lay.addWidget(self.report)
        self.status = status_label()
        lay.addWidget(self.status)
        buttons = QHBoxLayout()
        buttons.addStretch(1)
        close = QPushButton("Close")
        close.clicked.connect(self.reject)
        self.preview_btn = QPushButton("Preview")
        self.preview_btn.clicked.connect(lambda: self.run(True))
        self.import_btn = QPushButton("Import")
        self.import_btn.setEnabled(False)
        self.import_btn.clicked.connect(lambda: self.run(False))
        for b in (close, self.preview_btn, self.import_btn):
            buttons.addWidget(b)
        lay.addLayout(buttons)

        self.layer_combo.layerChanged.connect(self._source_changed)
        self.file.fileChanged.connect(self._file_changed)
        self.use_layer.toggled.connect(self._source_changed)
        self.field.fieldChanged.connect(self._fill_mapping)
        self.map_field.toggled.connect(self._fill_mapping)
        for sig in (self.crs.crsChanged, self.map_fixed.toggled, self.fixed_class.currentIndexChanged,
                    self.copy_attrs.toggled):
            sig.connect(self._invalidate)
        self._source_changed()
        self.finished.connect(self._release)

    def _release(self, *_args) -> None:
        """Close the source file when the dialog closes (keeps no file handle open, e.g. on Windows)."""
        self.layer = None
        self._file_layer = None

    # --------------------------------------------------------------- source
    def _file_changed(self, path: str) -> None:
        self._file_layer = None
        if path:
            lyr = QgsVectorLayer(path, "import", "ogr")
            if lyr.isValid():
                self._file_layer = lyr
            else:
                set_status(self.status, "The file could not be opened as a vector layer.", "warning")
        self.use_file.setChecked(True)
        self._source_changed()

    def _source_changed(self, *_args) -> None:
        self.layer = self._file_layer if self.use_file.isChecked() else self.layer_combo.currentLayer()
        self._invalidate()
        if self.layer is None:
            self.source_info.setText("No source selected.")
            self.field.setLayer(None)
            return
        if QgsWkbTypes.geometryType(self.layer.wkbType()) != POLYGON_GEOMETRY:
            self.source_info.setText("The source does not contain polygons.")
            self.layer = None
            return
        self.source_info.setText(f"{self.layer.featureCount()} feature(s), {describe_crs(self.layer.crs())}")
        self.crs.setCrs(self.layer.crs())
        self.crs_ok.setChecked(False)
        self.field.setLayer(self.layer)
        self._fill_mapping()

    def _fill_mapping(self, *_args) -> None:
        self._invalidate()
        self.mapping.setRowCount(0)
        if self.layer is None or not self.map_field.isChecked() or not self.field.currentField():
            return
        idx = self.layer.fields().indexOf(self.field.currentField())
        values = sorted({str(v) for v in self.layer.uniqueValues(idx, 200)})
        lower = {c.name.lower(): c.id for c in self.controller.room.sorted_classes()}
        for v in values:
            r = self.mapping.rowCount()
            self.mapping.insertRow(r)
            self.mapping.setItem(r, 0, QTableWidgetItem(v))
            combo = QComboBox()
            combo.addItem("(skip)", None)
            for c in self.controller.room.sorted_classes():
                combo.addItem(c.name, c.id)
            if v.lower() in lower:
                combo.setCurrentIndex(combo.findData(lower[v.lower()]))
            combo.currentIndexChanged.connect(self._invalidate)
            self.mapping.setCellWidget(r, 1, combo)

    def _invalidate(self, *_args) -> None:
        self._payload = None
        self._import_op = None
        self.import_btn.setEnabled(False)

    # -------------------------------------------------------------- payload
    def _build(self) -> Optional[Tuple[List[Dict[str, Any]], int, str]]:
        if self.layer is None:
            set_status(self.status, "Choose a polygon layer or file.", "warning")
            return None
        crs = self.crs.crs()
        if not crs.isValid():
            set_status(self.status, "The source has no coordinate system: choose one.", "warning")
            return None
        if not self.crs_ok.isChecked():
            set_status(self.status, "Confirm the source coordinate system first.", "warning")
            return None
        room = self.controller.room
        srid = epsg_code(crs)
        xform = None
        if srid is None:  # no EPSG code: reproject locally to the room CRS
            xform = QgsCoordinateTransform(crs, self.controller.bridge.canonical, QgsProject.instance())
            srid = room.srid
        mapping: Dict[str, Optional[str]] = {}
        field_name = None
        if self.map_field.isChecked():
            field_name = self.field.currentField()
            if not field_name:
                set_status(self.status, "Choose the attribute that holds the class.", "warning")
                return None
            for r in range(self.mapping.rowCount()):
                mapping[self.mapping.item(r, 0).text()] = self.mapping.cellWidget(r, 1).currentData()
        else:
            if self.fixed_class.currentData() is None:
                set_status(self.status, "Create a class first.", "warning")
                return None
        features: List[Dict[str, Any]] = []
        skipped = 0
        names = self.layer.fields().names()
        for f in self.layer.getFeatures(QgsFeatureRequest()):
            if len(features) >= MAX_IMPORT:
                set_status(self.status, f"Only the first {MAX_IMPORT} features can be imported at once.", "warning")
                break
            g = QgsGeometry(f.geometry())
            if g.isNull() or g.isEmpty():
                skipped += 1
                continue
            if field_name:
                class_id = mapping.get(str(f[field_name]))
            else:
                class_id = self.fixed_class.currentData()
            if not class_id:
                skipped += 1
                continue
            try:
                abstract = g.get()
                abstract.dropZValue()
                abstract.dropMValue()
                if QgsWkbTypes.isCurvedType(g.wkbType()):
                    g = QgsGeometry(g.constGet().segmentize())
                if xform is not None:
                    g.transform(xform)
                geojson = geometry_to_geojson(g)
            except (ValueError, QgsCsException):
                # Not convertible (e.g. empty after reprojection): skip it like a feature without geometry.
                skipped += 1
                continue
            attrs = {}
            if self.copy_attrs.isChecked():
                attrs = {n: json_safe(f[n]) for n in names if n != field_name}
            features.append({"geometry": geojson, "class_id": class_id, "attributes": attrs,
                             "source_id": str(f.id())})
        if not features:
            set_status(self.status, "Nothing to import (no features with a mapped class).", "warning")
            return None
        name = self.layer.name() if self.use_layer.isChecked() else self.file.filePath()
        if skipped:
            set_status(self.status, f"{skipped} feature(s) without geometry or class will be skipped.", "info")
        return features, srid, name

    def run(self, dry_run: bool) -> None:
        if not self.controller.room.permission("import_features"):
            return set_status(self.status, "The host does not allow participants to import.", "warning")
        if self._payload is None or dry_run:
            self._payload = self._build()
        if self._payload is None:
            return
        features, srid, name = self._payload
        if not dry_run and self._import_op is None:
            self._import_op = str(uuid.uuid4())
        op_id = self._import_op if not dry_run else str(uuid.uuid4())
        self.preview_btn.setEnabled(False)
        self.import_btn.setEnabled(False)
        set_status(self.status, "Checking with the server…" if dry_run else "Importing…")

        def done(res) -> None:
            self.preview_btn.setEnabled(True)
            if not res.ok:
                self.import_btn.setEnabled(not dry_run and self._payload is not None)
                return set_status(self.status, res.user_message(), "warning")
            self._show_report(res.data)
            if dry_run:
                self.import_btn.setEnabled(res.data.get("valid", 0) > 0 or bool(res.data.get("duplicates")))
            else:
                self._invalidate()
                set_status(self.status, f"Imported {res.data.get('imported', 0)} annotation(s).", "success")

        self.controller.import_features(features, srid, name, dry_run, self.skip_dup.isChecked(),
                                        self.skip_invalid.isChecked(), done, op_id)

    def _show_report(self, rep: Dict[str, Any]) -> None:
        lines = [f"<b>{'Preview' if rep.get('dry_run') else 'Import'}</b>: {rep.get('total')} feature(s), "
                 f"{rep.get('valid')} valid, {len(rep.get('invalid') or [])} invalid, "
                 f"{len(rep.get('duplicates') or [])} duplicate(s)."]
        if not rep.get("dry_run"):
            lines.append(f"Imported: {rep.get('imported')}")
        if rep.get("error"):
            lines.append(f"<span style='color:#c62828'>{rep['error']}</span>")
        for issue in (rep.get("invalid") or [])[:50]:
            lines.append(f"Invalid #{issue['index']} (source id {issue.get('source_id')}): {issue['message']}")
        for issue in (rep.get("duplicates") or [])[:20]:
            lines.append(f"Duplicate #{issue['index']} (source id {issue.get('source_id')}): {issue['message']}")
        self.report.setHtml("<br>".join(lines))
