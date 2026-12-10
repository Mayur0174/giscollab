"""Check that the local satellite image matches the room's reference image.

Only metadata is compared/shared; the image is never uploaded.
"""
from __future__ import annotations

from qgis.core import QgsMapLayerProxyModel
from qgis.gui import QgsMapLayerComboBox
from qgis.PyQt.QtWidgets import QDialog, QHBoxLayout, QLabel, QPushButton, QTextBrowser, QVBoxLayout

from ..utils.compat import qt_enum
from ..utils.raster import compare_raster, raster_metadata
from .common import set_status, status_label

RASTER_FILTER = qt_enum(QgsMapLayerProxyModel, "Filter.RasterLayer", "RasterLayer")


def _describe(meta) -> str:
    if not meta:
        return "<i>none</i>"
    e = meta.get("extent") or [0, 0, 0, 0]
    return (f"{meta.get('name') or '(unnamed)'}<br>CRS: {meta.get('crs')}<br>"
            f"Size: {meta.get('width')} × {meta.get('height')} px, {meta.get('band_count')} band(s)<br>"
            f"Pixel size: {float(meta.get('pixel_size_x', 0)):.6g} × {float(meta.get('pixel_size_y', 0)):.6g}<br>"
            f"Extent: {e[0]:.6f}, {e[1]:.6f} – {e[2]:.6f}, {e[3]:.6f}")


class RasterDialog(QDialog):
    def __init__(self, controller, parent=None) -> None:
        super().__init__(parent)
        self.controller = controller
        self.setWindowTitle("Satellite image check")
        self.setMinimumWidth(520)
        lay = QVBoxLayout(self)
        lay.addWidget(QLabel("Your image stays on your computer. Only its metadata is compared with the room's "
                             "reference image."))
        row = QHBoxLayout()
        row.addWidget(QLabel("Your image layer"))
        self.combo = QgsMapLayerComboBox()
        self.combo.setFilters(RASTER_FILTER)
        row.addWidget(self.combo, 1)
        lay.addLayout(row)
        self.view = QTextBrowser()
        lay.addWidget(self.view)
        self.status = status_label()
        lay.addWidget(self.status)
        buttons = QHBoxLayout()
        self.set_btn = QPushButton("Set as the room's reference image")
        self.set_btn.setVisible(controller.room.is_host)
        self.set_btn.clicked.connect(self.set_reference)
        close = QPushButton("Close")
        close.clicked.connect(self.accept)
        buttons.addWidget(self.set_btn)
        buttons.addStretch(1)
        buttons.addWidget(close)
        lay.addLayout(buttons)
        self.combo.layerChanged.connect(self.check)
        controller.roomUpdated.connect(self.check)
        self.finished.connect(lambda _r: self._disconnect())
        self.check()

    def _disconnect(self) -> None:
        try:
            self.controller.roomUpdated.disconnect(self.check)
        except (TypeError, RuntimeError):
            pass

    def check(self, *_args) -> None:
        expected = self.controller.room.settings.get("raster") if self.controller.room else None
        layer = self.combo.currentLayer()
        actual = raster_metadata(layer) if layer is not None else None
        html = (f"<b>Room reference image</b><br>{_describe(expected)}<br><br>"
                f"<b>Your image</b><br>{_describe(actual)}")
        self.view.setHtml(html)
        if actual is None:
            set_status(self.status, "Load the satellite image in QGIS and select it above.", "info")
        elif not expected:
            set_status(self.status, "The host has not set a reference image yet." +
                       (" You can set yours as the reference." if self.controller.room.is_host else ""), "info")
        else:
            problems = compare_raster(expected, actual)
            if problems:
                set_status(self.status, "Mismatch: " + " ".join(problems), "warning")
            else:
                set_status(self.status, "Your image matches the room's reference image.", "success")

    def set_reference(self) -> None:
        layer = self.combo.currentLayer()
        if layer is None:
            return set_status(self.status, "Select an image layer first.", "warning")
        meta = raster_metadata(layer)
        if not meta["crs"].upper().startswith("EPSG:"):
            return set_status(self.status, "The image needs an EPSG coordinate system.", "warning")

        def done(res) -> None:
            if res.ok:
                set_status(self.status, "Reference image metadata saved for the room.", "success")
                self.check()
            else:
                set_status(self.status, res.user_message(), "warning")

        self.controller.set_raster(meta, done)
