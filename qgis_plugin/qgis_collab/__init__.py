"""QGIS Collab - real-time collaborative polygon annotation for QGIS."""


def classFactory(iface):  # noqa: N802 (QGIS API name)
    from .plugin import QgisCollabPlugin

    return QgisCollabPlugin(iface)
