"""Export annotations to GeoJSON, Shapefile or GeoPackage.

The server produces GeoJSON (in WGS 84 or the room CRS); Shapefile and GeoPackage
output is written locally with ``QgsVectorFileWriter`` from that GeoJSON.
"""
from __future__ import annotations

import json
import os
import tempfile
from typing import List, Optional

from qgis.core import QgsCoordinateTransformContext, QgsVectorFileWriter, QgsVectorLayer
from qgis.gui import QgsFileWidget
from qgis.PyQt.QtWidgets import (
    QButtonGroup,
    QComboBox,
    QDialog,
    QFormLayout,
    QHBoxLayout,
    QListWidget,
    QListWidgetItem,
    QPushButton,
    QRadioButton,
    QVBoxLayout,
)

from ..utils.compat import qt_enum
from .common import color_icon, set_status, status_label
from .class_manager import CHECKABLE, CHECKED

SAVE_FILE = qt_enum(QgsFileWidget, "StorageMode.SaveFile", "SaveFile")


def write_geojson(fc: dict, path: str) -> None:
    with open(path, "w", encoding="utf-8") as fh:
        json.dump(fc, fh, ensure_ascii=False)


FORMATS = [
    # key, label, extension, file filter
    ("geojson", "GeoJSON (.geojson)", ".geojson", "GeoJSON (*.geojson)"),
    ("shp", "ESRI Shapefile (.shp)", ".shp", "ESRI Shapefile (*.shp)"),
    ("shp+geojson", "Shapefile + GeoJSON (both, same name)", ".shp", "ESRI Shapefile (*.shp)"),
    ("gpkg", "GeoPackage (.gpkg)", ".gpkg", "GeoPackage (*.gpkg)"),
]
EXTENSIONS = {k: ext for k, _l, ext, _f in FORMATS}
FILTERS = {k: flt for k, _l, _e, flt in FORMATS}


def write_gpkg(fc: dict, path: str, layer_name: str) -> Optional[str]:
    """Convert a GeoJSON FeatureCollection to GeoPackage. Returns an error message or None."""
    return write_ogr(fc, path, "GPKG", layer_name)


def write_shapefile(fc: dict, path: str) -> Optional[str]:
    """Convert a GeoJSON FeatureCollection to an ESRI Shapefile (.shp/.shx/.dbf/.prj/.cpg).

    Shapefile limits apply: field names longer than 10 characters are shortened and text longer than 254
    characters is cut. Returns an error message or None.
    """
    return write_ogr(fc, path, "ESRI Shapefile", os.path.splitext(os.path.basename(path))[0])


def write_ogr(fc: dict, path: str, driver: str, layer_name: str) -> Optional[str]:
    """Convert a GeoJSON FeatureCollection with an OGR driver. Returns an error message or None."""
    fd, tmp = tempfile.mkstemp(suffix=".geojson")
    os.close(fd)
    try:
        write_geojson(fc, tmp)
        src = QgsVectorLayer(tmp, "export", "ogr")
        if not src.isValid():
            return "Could not read the exported data."
        opts = QgsVectorFileWriter.SaveVectorOptions()
        opts.driverName = driver
        opts.layerName = layer_name
        opts.fileEncoding = "UTF-8"
        if src.featureCount() == 0 and driver == "ESRI Shapefile":
            return "There is nothing to export (a Shapefile cannot be empty and untyped)."
        res = QgsVectorFileWriter.writeAsVectorFormatV3(src, path, QgsCoordinateTransformContext(), opts)
        err, msg = res[0], res[1] if len(res) > 1 else ""
        if err != QgsVectorFileWriter.NoError:
            return msg or f"{driver} export failed."
        return None
    finally:
        try:
            os.remove(tmp)
        except OSError:
            pass


class ExportDialog(QDialog):
    def __init__(self, controller, parent=None) -> None:
        super().__init__(parent)
        self.controller = controller
        room = controller.room
        self.setWindowTitle("Export annotations")
        self.setMinimumWidth(480)
        lay = QVBoxLayout(self)
        form = QFormLayout()
        self.fmt = QComboBox()
        for key, label, _ext, _flt in FORMATS:
            self.fmt.addItem(label, key)
        self.fmt.currentIndexChanged.connect(self._fmt_changed)
        form.addRow("Format", self.fmt)
        self.crs = QComboBox()
        self.crs.addItem(f"Room CRS ({room.project_crs})", "project")
        self.crs.addItem("WGS 84 (EPSG:4326)", "EPSG:4326")
        form.addRow("Coordinate system", self.crs)
        self.file = QgsFileWidget()
        self.file.setStorageMode(SAVE_FILE)
        self.file.setFilter("GeoJSON (*.geojson)")
        form.addRow("Save to", self.file)
        lay.addLayout(form)

        self.scope_group = QButtonGroup(self)
        srow = QHBoxLayout()
        self.scope_all = QRadioButton("All annotations")
        self.scope_sel = QRadioButton("Selected annotations")
        self.scope_ext = QRadioButton("Visible map extent")
        self.scope_all.setChecked(True)
        for i, b in enumerate((self.scope_all, self.scope_sel, self.scope_ext)):
            self.scope_group.addButton(b, i)
            srow.addWidget(b)
        lay.addLayout(srow)
        self.classes = QListWidget()
        for c in room.sorted_classes():
            item = QListWidgetItem(color_icon(c.color), c.name)
            item.setData(256, c.id)
            item.setFlags(item.flags() | CHECKABLE)
            item.setCheckState(CHECKED)
            self.classes.addItem(item)
        lay.addWidget(self.classes)
        self.status = status_label()
        lay.addWidget(self.status)
        row = QHBoxLayout()
        row.addStretch(1)
        close = QPushButton("Close")
        close.clicked.connect(self.reject)
        self.go = QPushButton("Export")
        self.go.clicked.connect(self.export)
        row.addWidget(close)
        row.addWidget(self.go)
        lay.addLayout(row)

    def _fmt_changed(self) -> None:
        fmt = self.fmt.currentData()
        self.file.setFilter(FILTERS[fmt])
        path = self.file.filePath()
        if path:
            base = os.path.splitext(path)[0]
            self.file.setFilePath(base + EXTENSIONS[fmt])

    def _class_ids(self) -> Optional[List[str]]:
        ids, total = [], self.classes.count()
        for i in range(total):
            item = self.classes.item(i)
            if item.checkState() == CHECKED:
                ids.append(item.data(256))
        return None if len(ids) == total else ids

    def export(self) -> None:
        c = self.controller
        if not c.room.permission("export"):
            return set_status(self.status, "The host does not allow participants to export.", "warning")
        path = self.file.filePath().strip()
        if not path:
            return set_status(self.status, "Choose where to save the file.", "warning")
        fmt = self.fmt.currentData()
        ext = EXTENSIONS[fmt]
        if not path.lower().endswith(ext):
            path += ext
        class_ids = self._class_ids()
        if class_ids == []:
            return set_status(self.status, "Select at least one class.", "warning")
        feature_ids = bbox = None
        if self.scope_sel.isChecked():
            feature_ids = c.selected_ids()
            if not feature_ids:
                return set_status(self.status, "No annotations are selected.", "warning")
        elif self.scope_ext.isChecked():
            r = c.bridge.to_canonical_rect(c.canvas.extent())
            bbox = [r.xMinimum(), r.yMinimum(), r.xMaximum(), r.yMaximum()]
        crs = self.crs.currentData()
        self.go.setEnabled(False)
        set_status(self.status, "Exporting…")

        def done(res) -> None:
            self.go.setEnabled(True)
            if not res.ok:
                return set_status(self.status, res.user_message(), "warning")
            fc = res.data
            n = len(fc.get("features", []))
            written = [path]
            try:
                if fmt == "gpkg":
                    err = write_gpkg(fc, path, f"collab_{c.room.room_code}")
                elif fmt in ("shp", "shp+geojson"):
                    err = write_shapefile(fc, path)
                    if not err and fmt == "shp+geojson":
                        written.append(os.path.splitext(path)[0] + ".geojson")
                        write_geojson(fc, written[-1])
                else:
                    err = None
                    write_geojson(fc, path)
                if err:
                    return set_status(self.status, err, "warning")
            except OSError as exc:
                return set_status(self.status, f"Could not write the file: {exc}", "warning")
            set_status(self.status, f"Exported {n} annotation(s) to {' and '.join(written)}", "success")

        c.export_geojson(crs, done, class_ids=class_ids, feature_ids=feature_ids, bbox=bbox)
