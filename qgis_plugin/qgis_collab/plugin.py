"""QGIS plugin entry point."""
from __future__ import annotations

import os

from qgis.core import QgsApplication, QgsProject
from qgis.PyQt.QtCore import Qt
from qgis.PyQt.QtGui import QIcon
from qgis.PyQt.QtWidgets import QAction

from .utils import logging as log
from .utils.compat import qt_enum

MENU = "&QGIS Collab"
RIGHT_DOCK = qt_enum(Qt, "DockWidgetArea.RightDockWidgetArea", "RightDockWidgetArea")


class QgisCollabPlugin:
    def __init__(self, iface) -> None:
        self.iface = iface
        self.action: QAction = None
        self.help_action: QAction = None
        self.controller = None
        self.dock = None
        self.plugin_dir = os.path.dirname(__file__)

    # ------------------------------------------------------------- QGIS API
    def initGui(self) -> None:  # noqa: N802 (QGIS API)
        icon = QIcon(os.path.join(self.plugin_dir, "resources", "icon.svg"))
        self.action = QAction(icon, "QGIS Collab", self.iface.mainWindow())
        self.action.setCheckable(True)
        self.action.setToolTip("QGIS Collab – real-time collaborative annotation")
        self.action.toggled.connect(self.toggle_dock)
        self.iface.addToolBarIcon(self.action)
        self.iface.addPluginToMenu(MENU, self.action)
        self.help_action = QAction("Help", self.iface.mainWindow())
        self.help_action.triggered.connect(self.show_help)
        self.iface.addPluginToMenu(MENU, self.help_action)
        QgsProject.instance().cleared.connect(self._on_project_cleared)
        app = QgsApplication.instance()
        if app is not None:
            app.aboutToQuit.connect(self._on_quit)

    def unload(self) -> None:
        try:
            QgsProject.instance().cleared.disconnect(self._on_project_cleared)
        except (TypeError, RuntimeError):
            pass
        app = QgsApplication.instance()
        if app is not None:
            try:
                app.aboutToQuit.disconnect(self._on_quit)
            except (TypeError, RuntimeError):
                pass
        self._shutdown()
        if self.dock is not None:
            self.iface.removeDockWidget(self.dock)
            self.dock.deleteLater()
            self.dock = None
        for action in (self.action, self.help_action):
            if action is not None:
                self.iface.removePluginMenu(MENU, action)
                self.iface.removeToolBarIcon(action)
                action.deleteLater()
        self.action = self.help_action = None

    # -------------------------------------------------------------- helpers
    def _ensure(self) -> None:
        if self.controller is None:
            from .controller import CollabController
            from .ui.main_dock import MainDock

            self.controller = CollabController(self.iface)
            self.dock = MainDock(self.controller, self.iface, self.iface.mainWindow())
            self.dock.visibilityChanged.connect(self._dock_visibility)
            self.iface.addDockWidget(RIGHT_DOCK, self.dock)

    def toggle_dock(self, show: bool) -> None:
        if show:
            self._ensure()
        if self.dock is not None:
            self.dock.setVisible(show)

    def _dock_visibility(self, visible: bool) -> None:
        if self.action is not None and self.action.isChecked() != visible:
            self.action.blockSignals(True)
            self.action.setChecked(visible)
            self.action.blockSignals(False)

    def show_help(self) -> None:
        self._ensure()
        self.dock.setVisible(True)
        self.dock.open_help()

    def _on_project_cleared(self) -> None:
        # The annotation layers belong to the project being closed: leave the
        # room cleanly (pending changes stay in the local recovery store).
        if self.controller is not None and self.controller.in_room:
            log.info("Project closed: leaving the collaboration room")
            self.controller.leave_room(notify_server=True)

    def _on_quit(self) -> None:
        self._shutdown()

    def _shutdown(self) -> None:
        if self.controller is not None:
            try:
                self.controller.shutdown()
            except Exception as exc:  # pragma: no cover - best effort on exit
                log.warning(f"Error while shutting down: {exc!r}")
            self.controller.deleteLater()
            self.controller = None
