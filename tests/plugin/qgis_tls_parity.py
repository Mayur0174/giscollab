"""The live (WebSocket) channel must trust exactly what QGIS trusts for its REST requests.

Scenario: the server's certificate is issued by a CA that is *not* in the operating system's store but is
known to QGIS (added under Settings → Options → Authentication → Certificate Manager, or delivered by an
organisation). The live channel must trust it too, using the CAs QGIS trusts at the moment of connecting,
and "Test connection" must check the live channel, not only the REST API.

Run with the QGIS Python::

    python3 qgis_tls_parity.py https://localhost:8443 /path/to/ca.crt

Checks, in order:
1. without the CA anywhere, both REST and the live channel are refused (no verification is skipped);
2. with the CA added to the QGIS authentication database, the live channel trusts it, the plugin creates a
   room over HTTPS, goes live, and "Server settings → Test connection" reports the live connection as OK;
3. a server that does not speak WebSocket is reported by Test connection with the reason.
"""
from __future__ import annotations

import http.server
import json
import os
import sys
import tempfile
import threading
import uuid
from urllib.parse import urlparse

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from qgis_plugin_suite import APP, IsolatedSettings, call, make_iface, wait_until  # noqa: E402

from qgis.core import QgsApplication  # noqa: E402
from qgis.PyQt.QtNetwork import QSslCertificate, QSslSocket  # noqa: E402

from qgis_collab.controller import CollabController  # noqa: E402
from qgis_collab.services.websocket_client import create_transport, http_to_ws  # noqa: E402

SERVER, CA = sys.argv[1], sys.argv[2]
SELF_SIGNED = sys.argv[3] if len(sys.argv) > 3 else ""  # optional: a server with a self-signed certificate
SELF_SIGNED_CERT = sys.argv[4] if len(sys.argv) > 4 else ""
RESULTS = []


def check(name, cond, detail=""):
    RESULTS.append((name, bool(cond), detail))
    print(("PASS  " if cond else "FAIL  ") + name + (f" – {detail}" if detail and not cond else ""), flush=True)


def ws_probe(url):
    """Return (ok, error) for a WebSocket handshake to the server."""
    t = create_transport()
    box = {}
    t.connected.connect(lambda: box.setdefault("ok", True))
    t.errorOccurred.connect(lambda m: box.setdefault("err", m))
    t.disconnected.connect(lambda c, r: box.setdefault("closed", (c, r)))
    t.open(http_to_ws(url) + "/ws/v1/rooms/00000")
    try:
        wait_until(lambda: "ok" in box or "closed" in box, 20, "ws probe")
    except AssertionError:
        pass
    t.abort()
    return box.get("ok", False), box.get("err", "")


def controller(name):
    tmp = tempfile.mkdtemp(prefix="collab-tls-")
    return CollabController(make_iface("EPSG:3857"), recovery_path=os.path.join(tmp, f"{name}.sqlite"),
                            settings=IsolatedSettings(f"tls-{name}-" + uuid.uuid4().hex[:8], SERVER))


def main():
    am = QgsApplication.authManager()
    if not am.masterPasswordIsSet():
        am.setMasterPassword("collab-test-master", True)
    c = controller("a")

    # 1. Unknown CA: refused on both channels.
    res = call(c.test_connection, SERVER)
    check("REST refused without the CA", not res.ok, res.message)
    ok, err = ws_probe(SERVER)
    check("live channel refused without the CA", not ok and "certificate" in err.lower(), err)

    # 2. CA known to QGIS only.
    certs = QSslCertificate.fromPath(CA)
    assert certs, "CA file not readable"
    for cert in certs:
        assert am.storeCertAuthority(cert), "could not store CA"
    am.rebuildCaCertsCache()
    am.rebuildTrustedCaCertsCache()
    # The live channel picks up QGIS's trusted CAs as they are now...
    ok, err = ws_probe(SERVER)
    check("live channel trusts a CA added to QGIS while it runs", ok, err)
    # ...while REST uses Qt's default configuration, which QGIS fills from the same cache at start-up.
    from qgis.PyQt.QtNetwork import QSslConfiguration

    cfg = QSslConfiguration.defaultConfiguration()
    cfg.setCaCertificates(am.trustedCaCertsCache())
    QSslConfiguration.setDefaultConfiguration(cfg)
    from qgis.core import QgsNetworkAccessManager

    QgsNetworkAccessManager.instance().clearConnectionCache()  # forget the refused handshake from step 1
    res = call(c.test_connection, SERVER)
    check("REST works once QGIS trusts the CA", res.ok, res.message)

    classes = [{"name": "Building", "color": "#e31a1c"}]
    res, _stored, _msg = call(c.create_room, "TLS parity", "Tess", "24680", 5, "EPSG:3857", classes, "single")
    check("room created over HTTPS", res.ok, res.message)
    if res.ok:
        c.enter_room(res.data["room"], res.data["session"])
        try:
            wait_until(lambda: c.connected, 20, "live connection")
            check("plugin goes live (not Reconnecting)", True)
        except AssertionError:
            check("plugin goes live (not Reconnecting)", False, c.sync.last_error)

    from qgis_collab.ui.server_settings import ServerSettingsDialog

    dlg = ServerSettingsDialog(c)
    dlg.url.setText(SERVER)
    dlg.test()
    try:
        wait_until(lambda: "Live connection" in dlg.status.text(), 25, "test connection")
    except AssertionError:
        pass
    check("Test connection reports the live connection OK", "Live connection: OK" in dlg.status.text(),
          dlg.status.text())

    # 3. A server without WebSocket support: Test connection explains why.
    class Handler(http.server.BaseHTTPRequestHandler):
        def do_GET(self):  # noqa: N802
            if self.path.startswith("/api/v1/info"):
                body = json.dumps({"name": "fake", "version": "0", "protocol_version": 1}).encode()
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)
            else:
                self.send_response(404)
                self.send_header("Content-Length", "0")
                self.end_headers()

        def log_message(self, *a):
            pass

    srv = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    fake = f"http://127.0.0.1:{srv.server_address[1]}"
    dlg.url.setText(fake)
    dlg.insecure.setChecked(True)
    dlg.test()
    try:
        wait_until(lambda: "Live connection" in dlg.status.text(), 25, "test connection (fake)")
    except AssertionError:
        pass
    txt = dlg.status.text()
    check("Test connection explains a refused upgrade", "Live connection FAILED" in txt and "404" in txt, txt)
    srv.shutdown()

    # 4. A self-signed certificate: the live channel accepts it once QGIS has accepted it, and only that one.
    if SELF_SIGNED:
        from qgis.core import QgsAuthConfigSslServer
        from qgis.PyQt.QtNetwork import QSslError

        from qgis_collab.services.websocket_client import accepted_by_qgis

        ok, err = ws_probe(SELF_SIGNED)
        check("self-signed: live channel refused before QGIS accepts it", not ok and "certificate" in err.lower(),
              err)
        res = call(c.test_connection, SELF_SIGNED)
        check("self-signed: REST refused before QGIS accepts it", not res.ok, res.message)
        # What QGIS stores when the user accepts the certificate in its prompt and saves the exception.
        u = urlparse(SELF_SIGNED)
        peer = QSslCertificate.fromPath(SELF_SIGNED_CERT)[0]
        cfg = QgsAuthConfigSslServer()
        cfg.setSslCertificate(peer)
        cfg.setSslHostPort(f"{u.hostname}:{u.port}")
        cfg.setSslIgnoredErrorEnums([QSslError.SelfSignedCertificate, QSslError.HostNameMismatch])
        cfg.setSslPeerVerifyMode(QSslSocket.VerifyNone)
        assert am.storeSslCertCustomConfig(cfg), "could not store the SSL server exception"
        QgsNetworkAccessManager.instance().clearConnectionCache()
        res = call(c.test_connection, SELF_SIGNED)
        check("self-signed: REST works once QGIS accepted the certificate", res.ok, res.message)
        ok, err = ws_probe(SELF_SIGNED)
        check("self-signed: live channel uses the certificate QGIS accepted", ok, err)
        other = QSslCertificate.fromPath(CA)[0]
        check("self-signed: a different certificate for the same server is still refused",
              not accepted_by_qgis(u.hostname, u.port, other) and accepted_by_qgis(u.hostname, u.port, peer))

    c.shutdown()
    failed = [r for r in RESULTS if not r[1]]
    print(json.dumps({"passed": len(RESULTS) - len(failed), "failed": len(failed)}))
    return 1 if failed else 0


if __name__ == "__main__":
    code = main()
    APP.exitQgis()
    sys.exit(code)
