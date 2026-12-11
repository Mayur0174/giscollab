"""Run the headless QGIS plugin suite (``qgis_plugin_suite.py``) against a
freshly started backend.

The suite must run in a Python interpreter that has the QGIS bindings, which
is usually not the interpreter running pytest.  Set ``QGIS_PYTHON`` to that
interpreter (default: the first of ``python3.12``/``python3`` that can import
``qgis.core``).  The test is skipped when no such interpreter exists.
"""
from __future__ import annotations

import json
import os
import shutil
import subprocess
from pathlib import Path

import pytest

SUITE = Path(__file__).with_name("qgis_plugin_suite.py")


def _qgis_python():
    candidates = [os.environ.get("QGIS_PYTHON"), "/usr/bin/python3.12", shutil.which("python3")]
    for c in candidates:
        if not c or not os.path.exists(c):
            continue
        try:
            ok = subprocess.run([c, "-c", "import qgis.core"], capture_output=True, timeout=60).returncode == 0
        except (OSError, subprocess.TimeoutExpired):
            ok = False
        if ok:
            return c
    return None


def test_qgis_plugin_end_to_end(server):
    py = _qgis_python()
    if py is None:
        pytest.skip("No Python interpreter with QGIS bindings found (set QGIS_PYTHON)")
    env = dict(os.environ, QT_QPA_PLATFORM="offscreen")
    proc = subprocess.run([py, str(SUITE), server.url], capture_output=True, text=True, timeout=600, env=env)
    out = proc.stdout + "\n" + proc.stderr
    summary = None
    for line in reversed(proc.stdout.splitlines()):
        if line.startswith("{") and '"passed"' in line:
            summary = json.loads(line)
            break
    assert summary is not None, f"plugin suite produced no summary:\n{out[-4000:]}"
    assert summary["failed"] == 0 and proc.returncode == 0, f"plugin suite failures: {summary}\n{out[-6000:]}"
    assert summary["passed"] >= 20


UI_EXERCISE = Path(__file__).with_name("qgis_ui_exercise.py")


def test_qgis_ui_click_through(server):
    """Open every dialog and press every dock action (not in a room, as member, as host)."""
    py = _qgis_python()
    if py is None:
        pytest.skip("No Python interpreter with QGIS bindings found (set QGIS_PYTHON)")
    env = dict(os.environ, QT_QPA_PLATFORM="offscreen")
    proc = subprocess.run([py, "-X", "faulthandler", str(UI_EXERCISE), server.url], capture_output=True, text=True,
                          timeout=600, env=env)
    out = proc.stdout + "\n" + proc.stderr
    assert proc.returncode == 0, f"UI click-through reported errors or crashed (exit {proc.returncode}):\n{out[-8000:]}"
    assert '"errors": 0' in proc.stdout, out[-8000:]


TLS_PARITY = Path(__file__).with_name("qgis_tls_parity.py")


def _make_test_ca(folder: Path):
    """A private CA and a server certificate for localhost (test-only, never trusted system-wide)."""
    openssl = shutil.which("openssl")
    if openssl is None:
        pytest.skip("openssl not available")

    def run(*args):
        subprocess.run([openssl, *args], check=True, capture_output=True, cwd=str(folder))

    (folder / "ext.cnf").write_text("subjectAltName=DNS:localhost,IP:127.0.0.1\nbasicConstraints=CA:FALSE\n"
                                    "keyUsage=digitalSignature,keyEncipherment\nextendedKeyUsage=serverAuth\n")
    run("req", "-x509", "-newkey", "rsa:2048", "-nodes", "-keyout", "ca.key", "-out", "ca.crt", "-days", "2",
        "-subj", "/CN=QGIS Collab test CA")
    run("req", "-newkey", "rsa:2048", "-nodes", "-keyout", "srv.key", "-out", "srv.csr", "-subj", "/CN=localhost")
    run("x509", "-req", "-in", "srv.csr", "-CA", "ca.crt", "-CAkey", "ca.key", "-CAcreateserial", "-out", "srv.crt",
        "-days", "2", "-extfile", "ext.cnf")
    return folder / "srv.crt", folder / "srv.key", folder / "ca.crt"


def test_qgis_tls_and_connection_diagnostics(migrated_db, tmp_path):
    """HTTPS + WSS with a private CA: the live channel trusts exactly what QGIS trusts, and Test connection
    checks (and explains) the live connection."""
    from conftest import ServerProcess

    py = _qgis_python()
    if py is None:
        pytest.skip("No Python interpreter with QGIS bindings found (set QGIS_PYTHON)")
    crt, key, ca = _make_test_ca(tmp_path)
    ss = tmp_path / "self-signed"
    ss.mkdir()
    subprocess.run(["openssl", "req", "-x509", "-newkey", "rsa:2048", "-nodes", "-keyout", "k.pem", "-out", "c.pem",
                    "-days", "2", "-subj", "/CN=localhost", "-addext", "subjectAltName=DNS:localhost,IP:127.0.0.1"],
                   check=True, capture_output=True, cwd=str(ss))
    srv = ServerProcess(tls=(str(crt), str(key), str(ca)))
    srv_ss = ServerProcess(tls=(str(ss / "c.pem"), str(ss / "k.pem"), str(ss / "c.pem")))
    srv.start()
    srv_ss.start()
    try:
        env = dict(os.environ, QT_QPA_PLATFORM="offscreen")
        proc = subprocess.run([py, str(TLS_PARITY), srv.url, str(ca), srv_ss.url, str(ss / "c.pem")],
                              capture_output=True, text=True, timeout=300, env=env)
    finally:
        srv.stop()
        srv_ss.stop()
    out = proc.stdout + "\n" + proc.stderr
    print(proc.stdout)  # the scenario lines, visible with pytest -s
    assert proc.returncode == 0, out[-6000:]
    assert '"failed": 0' in proc.stdout, out[-6000:]
