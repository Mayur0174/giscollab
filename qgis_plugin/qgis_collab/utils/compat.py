"""Compatibility shims across QGIS 3.28 - 3.x (Qt5) and Qt6 builds.

Version-dependent API lookups are isolated here so the rest of the plugin
can use a single spelling.
"""
from __future__ import annotations

from qgis.core import Qgis, QgsWkbTypes

QGIS_VERSION_INT = Qgis.QGIS_VERSION_INT


def _enum(new_owner, new_path, old_owner, old_name):
    obj = new_owner
    try:
        for part in new_path.split("."):
            obj = getattr(obj, part)
        return obj
    except AttributeError:
        return getattr(old_owner, old_name)


POLYGON_GEOMETRY = _enum(Qgis, "GeometryType.Polygon", QgsWkbTypes, "PolygonGeometry")
LINE_GEOMETRY = _enum(Qgis, "GeometryType.Line", QgsWkbTypes, "LineGeometry")
POINT_GEOMETRY = _enum(Qgis, "GeometryType.Point", QgsWkbTypes, "PointGeometry")

MSG_INFO = _enum(Qgis, "MessageLevel.Info", Qgis, "Info")
MSG_WARNING = _enum(Qgis, "MessageLevel.Warning", Qgis, "Warning")
MSG_CRITICAL = _enum(Qgis, "MessageLevel.Critical", Qgis, "Critical")
MSG_SUCCESS = _enum(Qgis, "MessageLevel.Success", Qgis, "Success")


def qt_enum(owner, scoped: str, flat: str):
    """Resolve a Qt enum that is scoped in Qt6/PyQt6 and flat in PyQt5."""
    obj = owner
    try:
        for part in scoped.split("."):
            obj = getattr(obj, part)
        return obj
    except AttributeError:
        return getattr(owner, flat)


def exec_dialog(dialog) -> int:
    """Run a modal dialog and schedule its deletion.

    ``exec_`` was removed in PyQt6. Dialogs are parented to the dock, so without ``deleteLater`` every
    dialog ever opened would stay alive (with its signal connections and any layers it holds) until the
    plugin unloads. Deletion is deferred to the event loop, so callers can still read the dialog's
    results right after this returns.
    """
    fn = getattr(dialog, "exec", None) or getattr(dialog, "exec_")
    try:
        return fn()
    finally:
        dialog.deleteLater()
