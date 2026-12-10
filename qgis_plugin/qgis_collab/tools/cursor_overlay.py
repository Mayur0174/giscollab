"""Teammates' live cursors drawn on the map canvas.

Cursor positions arrive in the room's canonical CRS and are projected to the
canvas CRS for display.  Cursors that stop updating are hidden after
``STALE_SECONDS``.
"""
from __future__ import annotations

import time
from typing import Callable, Dict, Optional, Tuple

from qgis.core import QgsPointXY
from qgis.gui import QgsMapCanvas, QgsMapCanvasItem
from qgis.PyQt.QtCore import QObject, QPointF, QRectF, Qt, QTimer
from qgis.PyQt.QtGui import QBrush, QColor, QFont, QFontMetrics, QPainter, QPainterPath, QPen

from ..utils.compat import qt_enum
from ..utils.crs import CrsBridge

STALE_SECONDS = 30
ANTIALIAS = qt_enum(QPainter, "RenderHint.Antialiasing", "Antialiasing")
NO_PEN = qt_enum(Qt, "PenStyle.NoPen", "NoPen")


class CursorItem(QgsMapCanvasItem):
    def __init__(self, canvas: QgsMapCanvas, name: str, color: str) -> None:
        super().__init__(canvas)
        self.canvas_ref = canvas
        self.name = name
        self.color = QColor(color)
        self.point: Optional[QgsPointXY] = None  # canvas CRS
        self.updated = time.monotonic()
        self.font = QFont()
        self.font.setPointSize(8)
        self.font.setBold(True)
        self.setZValue(1000)

    def set_label(self, name: str, color: str) -> None:
        self.name = name
        self.color = QColor(color)
        self.update()

    def set_point(self, pt: QgsPointXY) -> None:
        self.point = pt
        self.updated = time.monotonic()
        self.updatePosition()
        self.setVisible(True)

    def updatePosition(self) -> None:  # noqa: N802 (QGIS API)
        if self.point is not None:
            self.prepareGeometryChange()
            self.setPos(self.toCanvasCoordinates(self.point))

    def _label_rect(self) -> QRectF:
        fm = QFontMetrics(self.font)
        w = fm.horizontalAdvance(self.name) if hasattr(fm, "horizontalAdvance") else fm.width(self.name)
        return QRectF(14, 12, w + 10, fm.height() + 4)

    def boundingRect(self) -> QRectF:  # noqa: N802 (Qt API)
        return QRectF(-2, -2, 18, 20).united(self._label_rect()).adjusted(-2, -2, 2, 2)

    def paint(self, painter: QPainter, option=None, widget=None) -> None:
        painter.setRenderHint(ANTIALIAS, True)
        arrow = QPainterPath()
        arrow.moveTo(0, 0)
        arrow.lineTo(0, 16)
        arrow.lineTo(4.5, 12)
        arrow.lineTo(8, 19)
        arrow.lineTo(10.5, 18)
        arrow.lineTo(7, 11)
        arrow.lineTo(12.5, 11)
        arrow.closeSubpath()
        painter.setPen(QPen(QColor(255, 255, 255), 1.5))
        painter.setBrush(QBrush(self.color))
        painter.drawPath(arrow)
        rect = self._label_rect()
        painter.setPen(NO_PEN)
        painter.drawRoundedRect(rect, 3, 3)
        painter.setPen(QPen(QColor(255, 255, 255)))
        painter.setFont(self.font)
        painter.drawText(rect.adjusted(5, 2, -5, -2), qt_enum(Qt, "AlignmentFlag.AlignVCenter", "AlignVCenter"),
                         self.name)


class CursorOverlay(QObject):
    def __init__(self, canvas: QgsMapCanvas, bridge: CrsBridge,
                 participant_info: Callable[[str], Optional[Tuple[str, str]]],
                 parent: Optional[QObject] = None) -> None:
        super().__init__(parent)
        self.canvas = canvas
        self.bridge = bridge
        self.participant_info = participant_info  # pid -> (name, color) or None
        self.items: Dict[str, CursorItem] = {}
        self.canonical: Dict[str, Tuple[float, float]] = {}
        self.visible = True
        self._timer = QTimer(self)
        self._timer.setInterval(5000)
        self._timer.timeout.connect(self._hide_stale)
        self._timer.start()

    def set_visible(self, visible: bool) -> None:
        self.visible = visible
        for pid, item in self.items.items():
            item.setVisible(visible and pid in self.canonical)

    def update_cursor(self, pid: str, pos: Optional[Tuple[float, float]]) -> None:
        if not pid:
            return
        if pos is None:
            self.canonical.pop(pid, None)
            item = self.items.get(pid)
            if item is not None:
                item.setVisible(False)
            return
        info = self.participant_info(pid)
        if info is None:
            return
        self.canonical[pid] = (float(pos[0]), float(pos[1]))
        cpt = self.bridge.safe_to_canvas_point(QgsPointXY(pos[0], pos[1]))
        if cpt is None:
            return
        item = self.items.get(pid)
        if item is None:
            item = CursorItem(self.canvas, info[0], info[1])
            self.items[pid] = item
        else:
            item.set_label(info[0], info[1])
        item.set_point(cpt)
        item.setVisible(self.visible)

    def refresh_labels(self) -> None:
        for pid, item in self.items.items():
            info = self.participant_info(pid)
            if info is None:
                self.remove(pid)
            else:
                item.set_label(*info)

    def reproject(self) -> None:
        for pid, pos in list(self.canonical.items()):
            item = self.items.get(pid)
            cpt = self.bridge.safe_to_canvas_point(QgsPointXY(*pos))
            if item is not None and cpt is not None:
                item.point = cpt
                item.updatePosition()

    def _hide_stale(self) -> None:
        now = time.monotonic()
        for pid, item in self.items.items():
            if now - item.updated > STALE_SECONDS and item.isVisible():
                item.setVisible(False)
                self.canonical.pop(pid, None)

    def remove(self, pid: str) -> None:
        item = self.items.pop(pid, None)
        self.canonical.pop(pid, None)
        if item is not None:
            self.canvas.scene().removeItem(item)

    def clear(self) -> None:
        for pid in list(self.items):
            self.remove(pid)

    def dispose(self) -> None:
        self._timer.stop()
        self.clear()
