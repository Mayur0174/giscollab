"""Click through every dock action and dialog of the plugin and report errors.

Run with the QGIS Python against a live development server::

    python3 qgis_ui_exercise.py http://127.0.0.1:8765

Every modal call (dialogs, message boxes, colour and file pickers) is replaced by a non-blocking stub that
records the dialog instead of showing it. Then:

* every dock method that takes no arguments is called, in three states: not in a room, member, host;
* every dialog that a dock action opened is exercised the same way (its accept/apply/refresh slots run with
  the values it was pre-filled with);
* the Create and Join dialogs are also filled in with valid values and accepted for real.

Any exception, whether raised directly or inside a Qt slot (reported through ``sys.excepthook``), counts as a
failure. So does any warning or critical message the plugin writes to the QGIS message log about an
unexpected error.
"""
from __future__ import annotations

import inspect
import json
import os
import sys
import tempfile
import traceback
import uuid

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from qgis_plugin_suite import APP, ROOM_CRS, SERVER, IsolatedSettings, call, make_iface, pump, wait_until  # noqa: E402  (importing it creates the QgsApplication)

from qgis.core import Qgis, QgsApplication  # noqa: E402
from qgis.PyQt.QtGui import QColor  # noqa: E402
from qgis.PyQt.QtWidgets import QColorDialog, QDialog, QFileDialog, QInputDialog, QMessageBox  # noqa: E402

from qgis_collab.controller import CollabController  # noqa: E402
from qgis_collab.services.session_manager import SessionManager  # noqa: E402
from qgis_collab.ui.main_dock import MainDock  # noqa: E402

ERRORS: list = []
OPENED: list = []
TMP = tempfile.mkdtemp(prefix="collab-ui-")
CONTEXT = {"where": ""}


def record(kind, detail):
    ERRORS.append({"where": CONTEXT["where"], "kind": kind, "detail": detail})
    print(f"  !! {CONTEXT['where']}: {kind}: {detail.splitlines()[-1] if detail else ''}", flush=True)


def excepthook(etype, value, tb):
    record("exception in Qt slot", "".join(traceback.format_exception(etype, value, tb)))


sys.excepthook = excepthook


def on_log(message, tag, level):
    if tag == "QGIS Collab" and level in (Qgis.Warning, Qgis.Critical) and (
            "Traceback" in message or "Error" in message or "error" in message.lower() and "unexpected" in message):
        record("logged error", message)


QgsApplication.messageLog().messageReceived.connect(on_log)


# ------------------------------------------------------------- modal stubs
DRIVERS = {}


def fake_exec(self, *a, **k):
    OPENED.append(self)
    driver = DRIVERS.get(type(self).__name__)
    if driver is not None:
        return driver(self)
    return 0


for cls in (QDialog, QMessageBox):
    for name in ("exec", "exec_"):
        if hasattr(cls, name):
            setattr(cls, name, fake_exec)

QMessageBox.question = staticmethod(lambda *a, **k: QMessageBox.Yes)
QMessageBox.information = staticmethod(lambda *a, **k: QMessageBox.Ok)
QMessageBox.warning = staticmethod(lambda *a, **k: QMessageBox.Ok)
QMessageBox.critical = staticmethod(lambda *a, **k: QMessageBox.Ok)
QColorDialog.getColor = staticmethod(lambda *a, **k: QColor("#3366cc"))
QFileDialog.getSaveFileName = staticmethod(lambda *a, **k: (os.path.join(TMP, "out.geojson"), ""))
QFileDialog.getOpenFileName = staticmethod(lambda *a, **k: (os.path.join(TMP, "out.geojson"), ""))
QFileDialog.getExistingDirectory = staticmethod(lambda *a, **k: TMP)
QInputDialog.getText = staticmethod(lambda *a, **k: ("Exercise", True))
QInputDialog.getItem = staticmethod(lambda parent, title, label, items, *a, **k: (items[0] if items else "", True))
QInputDialog.getInt = staticmethod(lambda *a, **k: (3, True))

# Run these last (or not at all) because they end the state being exercised.
LAST = ("delete_selected", "leave", "close_room", "shutdown", "unload", "closeEvent", "rotate", "transfer", "remove_participant",
        "_on_room_left", "reject", "done", "accept")
SKIP = {"deleteLater", "close", "show", "hide", "exec", "exec_", "showEvent", "hideEvent"}


def own_methods(obj):
    seen, out = set(), []
    for klass in type(obj).__mro__:
        if not klass.__module__.startswith("qgis_collab"):
            continue
        for name, val in vars(klass).items():
            if (name in seen or name.startswith("__") or name in SKIP or name.endswith(("_page", "_tab"))
                    or not inspect.isfunction(val)):
                continue
            seen.add(name)
            out.append(name)
    return sorted(out, key=lambda n: (any(n.startswith(p) or p in n for p in LAST), n))


def exercise(obj, label, depth=0, exclude=()):
    skipped = []
    for name in own_methods(obj):
        if name in exclude:
            continue
        fn = getattr(obj, name)
        try:
            params = [p for p in inspect.signature(fn).parameters.values()
                      if p.default is p.empty and p.kind in (p.POSITIONAL_ONLY, p.POSITIONAL_OR_KEYWORD)]
        except (TypeError, ValueError):
            continue
        if params:
            skipped.append(name)
            continue
        CONTEXT["where"] = f"{label}.{name}()"
        before = len(OPENED)
        try:
            fn()
        except RuntimeError as exc:
            record("exception", traceback.format_exc())
            if "has been deleted" in str(exc):
                break
        except Exception:
            record("exception", traceback.format_exc())
        pump(0.15)
        if depth == 0:
            for dlg in OPENED[before:]:
                if isinstance(dlg, QMessageBox):
                    continue
                exercise(dlg, f"{label}.{name}() -> {type(dlg).__name__}", depth + 1)
                try:
                    dlg.deleteLater()
                except RuntimeError:
                    pass
    return skipped


def new_controller(name, crs=ROOM_CRS, real_settings=False):
    """real_settings: use the plugin's own SessionManager (QgsSettings + QGIS auth database), as in QGIS."""
    tmp = tempfile.mkdtemp(prefix="collab-ui-rec-")
    settings = None
    if real_settings:
        am = QgsApplication.authManager()
        if not am.masterPasswordIsSet():
            am.setMasterPassword("collab-test-master", True)
        settings = SessionManager()
        settings.server_url = SERVER
        settings.allow_insecure = True
    else:
        settings = IsolatedSettings(f"ui-{name}-" + uuid.uuid4().hex[:8], SERVER)
    return CollabController(make_iface(crs), recovery_path=os.path.join(tmp, f"{name}.sqlite"), settings=settings)


def drive_create(dlg):
    dlg.project_name.setText("UI exercise")
    dlg.display_name.setText("Hosting Hana")
    dlg.key.setText("13579")
    dlg.key2.setText("13579")
    dlg.create()
    try:
        wait_until(lambda: dlg.result_data is not None, 15, "room created in dialog")
    except AssertionError:
        record("create dialog", "no result: " + dlg.form_status.text())
        return 0
    return 1


def drive_join(dlg):
    dlg.code.setText(JOIN["code"])
    dlg.find()
    try:
        wait_until(lambda: dlg.join_btn.isEnabled(), 15, "room found")
    except AssertionError:
        record("join dialog", "lookup failed: " + dlg.status.text())
        return 0
    dlg.key.setText("13579")
    dlg.name.setText("Member Mo")
    dlg.join()
    try:
        wait_until(lambda: dlg.result_data is not None, 15, "joined in dialog")
    except AssertionError:
        record("join dialog", "join failed: " + dlg.status.text())
        return 0
    return 1


JOIN = {"code": ""}
IN_ROOM_ONLY = ("_on_room_entered", "_refresh_room", "_fill_participants", "_fill_pending")


def main() -> int:
    summary = {}

    # 1. Not in a room: every home-page action, every dialog it opens (cancelled).
    print("== state: not in a room")
    c0 = new_controller("home")
    dock0 = MainDock(c0, c0.iface)
    summary["home_skipped"] = exercise(dock0, "home dock", exclude=IN_ROOM_ONLY)

    # 2. Create a room and join it through the real dialogs, as a user would.
    print("== create + join through the dialogs")
    DRIVERS["CreateRoomDialog"] = drive_create
    DRIVERS["JoinRoomDialog"] = drive_join
    host = new_controller("host", real_settings=True)
    host_dock = MainDock(host, host.iface)
    CONTEXT["where"] = "host dock.open_create() (filled in)"
    host_dock.open_create()
    member = None
    try:
        wait_until(lambda: host.room is not None and host.connected, 15, "host in room")
    except AssertionError as exc:
        record("create via dialog", str(exc))
    if host.room is not None:
        JOIN["code"] = host.room.room_code
        member = new_controller("member", "EPSG:4326")
        member_dock = MainDock(member, member.iface)
        CONTEXT["where"] = "member dock.open_join() (filled in)"
        member_dock.open_join()
        try:
            wait_until(lambda: member.room is not None and member.connected, 15, "member in room")
        except AssertionError as exc:
            record("join via dialog", str(exc))
    DRIVERS.clear()

    if host.room is not None:
        _seed(host)

        # 3. Member, then host: every dock action with one annotation selected.
        if member is not None and member.room is not None:
            print("== state: member")
            _select_first(member)
            summary["member_skipped"] = exercise(member_dock, "member dock")
        # 3b. Handlers that need arguments, called the way their signals call them.
        print("== signal handlers with arguments")
        from qgis_collab.services.api_client import ApiResult

        fid = next(iter(host.sync.features), None)
        current = {"id": fid, "version": 9, "updated_by_name": "Teammate", "updated_at": "2026-12-10T08:00:00Z",
                   "deleted_at": None}
        conflict = ApiResult(409, None, "version_conflict", "changed", details={"current": current})
        sq = {"type": "Polygon", "coordinates": [[[0, 0], [10, 0], [10, 10], [0, 10], [0, 0]]]}
        calls = [
            ("_on_conflict", (fid or "x", sq, conflict)),
            ("_offer_draft", ({"vertices": [[0, 0], [5, 5]], "class_id": host.active_class_id,
                               "drawing_id": "d1"},)),
            ("_picked_for_delete", (fid or "x",)),
            ("_on_host_offer", ({"transfer_id": "00000000-0000-0000-0000-000000000000",
                                 "from_display_name": "Someone"},)),
            ("_class_selected", (0,)),
            ("_on_tool", ("draw",)), ("_on_tool", ("edit",)), ("_on_tool", ("delete",)), ("_on_tool", ("none",)),
            ("_on_state", ("connected", "")), ("_on_state", ("reconnecting", "attempt 2")),
            ("show_message", ("hello", "success")),
            ("_toggle_qgis_tools", (True,)), ("_toggle_qgis_tools", (False,)),
            ("_on_native_editing", (True,)), ("_on_native_editing", (False,)),
        ]
        for name, args in calls:
            CONTEXT["where"] = f"host dock.{name}{tuple(type(a).__name__ for a in args)}"
            before = len(OPENED)
            try:
                getattr(host_dock, name)(*args)
            except Exception:
                record("exception", traceback.format_exc())
            pump(0.3)
            for dlg in OPENED[before:]:
                if not isinstance(dlg, QMessageBox):
                    exercise(dlg, f"host dock.{name} -> {type(dlg).__name__}", 1)

        # 3c. Export to GeoJSON and GeoPackage through the dialog, then import the file back.
        print("== export + import through the dialogs")
        _seed(host)
        _export_import(host)

        print("== state: host")
        _seed(host, dx=0.01)
        _select_first(host)
        summary["host_skipped"] = exercise(host_dock, "host dock")

    # 4. The Join dialog with a remembered room code (the crash reported from Windows).
    print("== join dialog with remembered room")
    c0.settings.set_last_room("12345")
    CONTEXT["where"] = "JoinRoomDialog(last room)"
    try:
        from qgis_collab.ui.join_room import JoinRoomDialog

        jd = JoinRoomDialog(c0, dock0)
        assert jd.code.text() == "12345", jd.code.text()
        jd.deleteLater()
    except Exception:
        record("exception", traceback.format_exc())

    for c in [x for x in (c0, host, member) if x is not None]:
        try:
            c.shutdown()
        except Exception:
            record("shutdown", traceback.format_exc())
    pump(0.3)
    from collections import Counter
    print("dialogs:", dict(Counter(type(d).__name__ for d in OPENED)))
    print(json.dumps({"errors": len(ERRORS), "dialogs_opened": len(OPENED),
                      "skipped_methods_with_args": summary}, indent=1))
    for e in ERRORS:
        print("\n----", e["where"], "|", e["kind"])
        print(e["detail"])
    return 1 if ERRORS else 0


def _seed(host, dx=0.0):
    CONTEXT["where"] = "seed feature"
    # The dialog creates the room in the project CRS, or EPSG:4326 when there is none.
    x, y, d = (73.85 + dx, 18.52, 0.001) if host.room.project_crs == "EPSG:4326" else (1000.0 + dx * 1e5, 1000.0, 100.0)
    sq = [[x, y], [x + d, y], [x + d, y + d], [x, y + d], [x, y]]
    try:
        res = call(host.sync.create_feature, host.active_class_id, {"type": "Polygon", "coordinates": [sq]})
        if not getattr(res, "ok", True):
            record("seed feature", f"{res.status} {res.error_code} {res.message}")
    except Exception:
        record("seed feature", traceback.format_exc())
    pump(0.5)


def _export_import(host):
    from qgis_collab.ui.export_dialog import EXTENSIONS, ExportDialog
    from qgis_collab.ui.import_dialog import ImportDialog

    for fmt in ("geojson", "gpkg", "shp", "shp+geojson"):
        CONTEXT["where"] = f"ExportDialog ({fmt})"
        dlg = ExportDialog(host)
        dlg.fmt.setCurrentIndex(dlg.fmt.findData(fmt))
        path = os.path.join(TMP, f"export_{fmt.replace('+', '_')}{EXTENSIONS[fmt]}")
        dlg.file.setFilePath(path)
        dlg.export()
        try:
            wait_until(lambda: "Exported" in dlg.status.text() or dlg.go.isEnabled() and "Exporting" not in
                       dlg.status.text(), 15, "export")
            if "Exported " not in dlg.status.text() or not os.path.exists(path):
                record("export", f"{fmt}: {dlg.status.text()}")
            if fmt == "shp+geojson" and not os.path.exists(path[:-4] + ".geojson"):
                record("export", f"{fmt}: GeoJSON copy missing")
        except AssertionError as exc:
            record("export", str(exc))
        dlg.deleteLater()

        CONTEXT["where"] = f"ImportDialog ({fmt})"
        imp = ImportDialog(host)
        imp.file.setFilePath(path)
        imp._file_changed(path)
        imp.crs_ok.setChecked(True)
        imp.skip_dup.setChecked(False)
        imp.run(True)
        try:
            wait_until(lambda: imp.preview_btn.isEnabled(), 15, "import preview")
            if not imp.import_btn.isEnabled():
                record("import preview", imp.status.text() + " | " + imp.report.toPlainText())
            else:
                before = len(host.sync.features)
                imp.run(False)
                wait_until(lambda: "Imported" in imp.status.text() or "warning" in imp.status.styleSheet(), 15,
                           "import")
                if "Imported " not in imp.status.text():
                    record("import", imp.status.text() + " | " + imp.report.toPlainText())
                wait_until(lambda: len(host.sync.features) > before, 10, "imported annotation synced")
        except AssertionError as exc:
            record("import", f"{exc}: {imp.status.text()} | {imp.report.toPlainText()}")
        imp.done(0)
        imp.deleteLater()


def _select_first(ctrl):
    try:
        wait_until(lambda: any(layer.featureCount() for layer in ctrl.layers.layers.values()), 10,
                   "annotation in layer")
        for layer in ctrl.layers.layers.values():
            ids = [f.id() for f in layer.getFeatures()]
            if ids:
                layer.selectByIds(ids[:1])
                ctrl.iface.activeLayer.return_value = layer
                break
        assert len(ctrl.selected_ids()) == 1, ctrl.selected_ids()
    except Exception:
        record("select", traceback.format_exc())


if __name__ == "__main__":
    code = main()
    APP.exitQgis()
    sys.exit(code)
