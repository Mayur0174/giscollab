"""WebSocket client for the collaboration channel.

Two implementations share one interface:

* :class:`QtWebSocketTransport` - uses ``QtWebSockets.QWebSocket`` when
  the QGIS build ships it;
* :class:`Rfc6455Transport` - a compact RFC 6455 client implemented on
  ``QSslSocket``/``QTcpSocket``, which are always part of QtNetwork.  It
  supports TLS (wss://), masking, fragmentation, ping/pong and close frames.

Both run entirely on the Qt event loop of the GUI thread; socket I/O is
non-blocking, so QGIS stays responsive.
"""
from __future__ import annotations

import base64
import hashlib
import os
import struct
from typing import Dict, Optional
from urllib.parse import urlparse

from qgis.PyQt.QtCore import QObject, QTimer, QUrl, pyqtSignal
from qgis.PyQt.QtNetwork import QAbstractSocket, QNetworkProxy, QNetworkProxyQuery, QSslSocket, QTcpSocket

from ..utils import logging as log
from ..utils.compat import qt_enum

_UNCONNECTED = qt_enum(QAbstractSocket, "SocketState.UnconnectedState", "UnconnectedState")
_HTTP_PROXY = qt_enum(QNetworkProxy, "ProxyType.HttpProxy", "HttpProxy")
_SOCKS5_PROXY = qt_enum(QNetworkProxy, "ProxyType.Socks5Proxy", "Socks5Proxy")
_NO_PROXY = qt_enum(QNetworkProxy, "ProxyType.NoProxy", "NoProxy")

try:  # pragma: no cover - depends on the QGIS build
    from qgis.PyQt.QtWebSockets import QWebSocket  # type: ignore

    HAVE_QTWEBSOCKETS = True
except Exception:  # pragma: no cover
    QWebSocket = None  # type: ignore
    HAVE_QTWEBSOCKETS = False

_GUID = b"258EAFA5-E914-47DA-95CA-C5AB0DC85B11"
MAX_FRAME_BYTES = 8 * 1024 * 1024


class BaseTransport(QObject):
    connected = pyqtSignal()
    disconnected = pyqtSignal(int, str)  # close code, reason
    textReceived = pyqtSignal(str)
    errorOccurred = pyqtSignal(str)

    def open(self, url: str, headers: Optional[dict] = None) -> None:  # pragma: no cover - interface
        raise NotImplementedError

    def send_text(self, text: str) -> bool:  # pragma: no cover - interface
        raise NotImplementedError

    def close(self, code: int = 1000, reason: str = "") -> None:  # pragma: no cover - interface
        raise NotImplementedError

    def abort(self) -> None:  # pragma: no cover - interface
        raise NotImplementedError

    def is_open(self) -> bool:  # pragma: no cover - interface
        raise NotImplementedError


class QtWebSocketTransport(BaseTransport):  # pragma: no cover - exercised only where QtWebSockets exists
    def __init__(self, parent: Optional[QObject] = None) -> None:
        super().__init__(parent)
        self._ws = QWebSocket()
        self._ws.connected.connect(self.connected.emit)
        self._ws.disconnected.connect(self._on_disconnected)
        self._ws.textMessageReceived.connect(self.textReceived.emit)
        try:
            self._ws.errorOccurred.connect(lambda _e: self.errorOccurred.emit(self._ws.errorString()))
        except AttributeError:
            self._ws.error.connect(lambda _e: self.errorOccurred.emit(self._ws.errorString()))
        self._open = False
        self._ws.connected.connect(lambda: setattr(self, "_open", True))

    def _on_disconnected(self) -> None:
        self._open = False
        code = int(self._ws.closeCode()) if self._ws.closeCode() is not None else 1006
        self.disconnected.emit(code, self._ws.closeReason() or "")

    def open(self, url: str, headers: Optional[dict] = None) -> None:
        from qgis.PyQt.QtNetwork import QNetworkRequest

        req = QNetworkRequest(QUrl(url))
        for k, v in (headers or {}).items():
            req.setRawHeader(k.encode(), v.encode())
        self._ws.open(req)

    def send_text(self, text: str) -> bool:
        if not self._open:
            return False
        return self._ws.sendTextMessage(text) >= 0

    def close(self, code: int = 1000, reason: str = "") -> None:
        from qgis.PyQt.QtWebSockets import QWebSocketProtocol  # type: ignore

        try:
            self._ws.close(QWebSocketProtocol.CloseCode(code), reason)
        except Exception:
            self._ws.close()

    def abort(self) -> None:
        self._ws.abort()

    def is_open(self) -> bool:
        return self._open


class Rfc6455Transport(BaseTransport):
    """Minimal, standards-compliant WebSocket client over QTcpSocket/QSslSocket."""

    CONNECTING, OPEN, CLOSING, CLOSED = range(4)

    def __init__(self, parent: Optional[QObject] = None) -> None:
        super().__init__(parent)
        self._sock: Optional[QTcpSocket] = None
        self._state = self.CLOSED
        self._buf = bytearray()
        self._key = b""
        self._fragments = bytearray()
        self._frag_opcode = 0
        self._close_code = 1006
        self._close_reason = ""
        self._handshake_timer = QTimer(self)
        self._handshake_timer.setSingleShot(True)
        self._handshake_timer.timeout.connect(self._on_handshake_timeout)
        self._close_timer = QTimer(self)
        self._close_timer.setSingleShot(True)
        self._close_timer.timeout.connect(self.abort)
        self._emitted_close = False

    # ---------------------------------------------------------------- public
    def open(self, url: str, headers: Optional[dict] = None) -> None:
        u = urlparse(url)
        if u.scheme not in ("ws", "wss"):
            raise ValueError("WebSocket URL must start with ws:// or wss://")
        secure = u.scheme == "wss"
        self._host = u.hostname or ""
        self._port = u.port or (443 if secure else 80)
        self._path = (u.path or "/") + (("?" + u.query) if u.query else "")
        self._headers = headers or {}
        self._secure = secure
        self._buf = bytearray()
        self._fragments = bytearray()
        self._emitted_close = False
        self._close_code, self._close_reason = 1006, ""
        self._state = self.CONNECTING
        sock = QSslSocket(self) if secure else QTcpSocket(self)
        self._sock = sock
        # Use the same proxy and trusted CAs as QGIS uses for the REST requests (QgsNetworkAccessManager),
        # so that the live channel works wherever the rest of the plugin does.
        proxy = qgis_proxy_for(url)
        if proxy is not None:
            sock.setProxy(proxy)
        if secure:
            apply_qgis_ca_certificates(sock)
        sock.readyRead.connect(self._on_ready_read)
        sock.disconnected.connect(self._on_socket_disconnected)
        try:
            sock.errorOccurred.connect(self._on_socket_error)
        except AttributeError:  # Qt < 5.15
            sock.error.connect(self._on_socket_error)
        if secure:
            sock.encrypted.connect(self._send_handshake)
            sock.sslErrors.connect(self._on_ssl_errors)
            sock.connectToHostEncrypted(self._host, self._port)
        else:
            sock.connected.connect(self._send_handshake)
            sock.connectToHost(self._host, self._port)
        self._handshake_timer.start(15000)

    def send_text(self, text: str) -> bool:
        if self._state != self.OPEN or self._sock is None:
            return False
        self._send_frame(0x1, text.encode("utf-8"))
        return True

    def close(self, code: int = 1000, reason: str = "") -> None:
        if self._state == self.OPEN and self._sock is not None:
            self._state = self.CLOSING
            payload = struct.pack("!H", code) + reason.encode("utf-8")[:120]
            self._send_frame(0x8, payload)
            self._close_code, self._close_reason = code, reason
            self._close_timer.start(3000)
        elif self._state == self.CONNECTING:
            self.abort()

    def abort(self) -> None:
        self._handshake_timer.stop()
        self._close_timer.stop()
        if self._sock is not None:
            sock = self._sock
            self._sock = None
            try:
                sock.abort()
            except RuntimeError:
                pass
            sock.deleteLater()
        self._finish_close()

    def is_open(self) -> bool:
        return self._state == self.OPEN

    # -------------------------------------------------------------- internals
    def _send_handshake(self) -> None:
        self._key = base64.b64encode(os.urandom(16))
        host_hdr = self._host if self._port in (80, 443) else f"{self._host}:{self._port}"
        lines = [
            f"GET {self._path} HTTP/1.1",
            f"Host: {host_hdr}",
            "Upgrade: websocket",
            "Connection: Upgrade",
            f"Sec-WebSocket-Key: {self._key.decode()}",
            "Sec-WebSocket-Version: 13",
            "User-Agent: QGIS-Collab-Plugin/1.0",
        ]
        for k, v in self._headers.items():
            lines.append(f"{k}: {v}")
        self._sock.write(("\r\n".join(lines) + "\r\n\r\n").encode("ascii"))

    def _on_handshake_timeout(self) -> None:
        if self._state == self.CONNECTING:
            self.errorOccurred.emit("WebSocket handshake timed out")
            self.abort()

    def _on_ssl_errors(self, errors) -> None:
        msgs = "; ".join(e.errorString() for e in errors)
        if self._sock is not None and accepted_by_qgis(self._host, self._port, self._sock.peerCertificate()):
            # QGIS already accepted this exact certificate for this server (its certificate prompt, a saved
            # SSL server exception, or a trusted CA), e.g. a self-signed one: trust it here too.
            log.info(f"Using the certificate QGIS accepted for {self._host}:{self._port} ({msgs})")
            self._sock.ignoreSslErrors(errors)
            return
        log.warning(f"TLS error connecting to collaboration server: {msgs}")
        self.errorOccurred.emit(f"TLS certificate error: {msgs}. QGIS has not accepted this server's certificate: "
                                "use Server settings → Test connection and accept it when QGIS asks, or add it in "
                                "Settings → Options → Authentication")

    def _on_socket_error(self, _err) -> None:
        if self._sock is not None:
            msg = self._sock.errorString()
            if self._state != self.CLOSED:
                self.errorOccurred.emit(msg)
            if self._sock.state() == _UNCONNECTED:
                self._finish_close()

    def _on_socket_disconnected(self) -> None:
        self._finish_close()

    def _finish_close(self) -> None:
        self._handshake_timer.stop()
        self._close_timer.stop()
        was_open = self._state in (self.OPEN, self.CLOSING, self.CONNECTING)
        self._state = self.CLOSED
        if was_open and not self._emitted_close:
            self._emitted_close = True
            self.disconnected.emit(self._close_code, self._close_reason)

    def _send_frame(self, opcode: int, payload: bytes) -> None:
        header = bytearray([0x80 | opcode])
        n = len(payload)
        if n < 126:
            header.append(0x80 | n)
        elif n < 65536:
            header.append(0x80 | 126)
            header += struct.pack("!H", n)
        else:
            header.append(0x80 | 127)
            header += struct.pack("!Q", n)
        mask = os.urandom(4)
        header += mask
        masked = bytes(b ^ mask[i % 4] for i, b in enumerate(payload)) if n < 4096 else _mask_fast(payload, mask)
        if self._sock is not None:
            self._sock.write(bytes(header) + masked)

    def _on_ready_read(self) -> None:
        if self._sock is None:
            return
        self._buf += bytes(self._sock.readAll())
        if self._state == self.CONNECTING:
            end = self._buf.find(b"\r\n\r\n")
            if end < 0:
                if len(self._buf) > 16384:
                    self.errorOccurred.emit("Invalid handshake response")
                    self.abort()
                return
            head = bytes(self._buf[:end]).decode("latin-1")
            del self._buf[: end + 4]
            if not self._check_handshake(head):
                return
            self._handshake_timer.stop()
            self._state = self.OPEN
            self.connected.emit()
        self._parse_frames()

    def _check_handshake(self, head: str) -> bool:
        lines = head.split("\r\n")
        status = lines[0].split(" ", 2)
        if len(status) < 2 or status[1] != "101":
            self.errorOccurred.emit(f"Server refused WebSocket upgrade: {lines[0]}")
            self.abort()
            return False
        headers = {}
        for line in lines[1:]:
            if ":" in line:
                k, v = line.split(":", 1)
                headers[k.strip().lower()] = v.strip()
        expected = base64.b64encode(hashlib.sha1(self._key + _GUID).digest()).decode()
        if headers.get("sec-websocket-accept") != expected:
            self.errorOccurred.emit("Invalid Sec-WebSocket-Accept from server")
            self.abort()
            return False
        return True

    def _parse_frames(self) -> None:
        while self._state in (self.OPEN, self.CLOSING) and len(self._buf) >= 2:
            b0, b1 = self._buf[0], self._buf[1]
            fin = b0 & 0x80
            opcode = b0 & 0x0F
            masked = b1 & 0x80
            n = b1 & 0x7F
            pos = 2
            if n == 126:
                if len(self._buf) < 4:
                    return
                n = struct.unpack("!H", self._buf[2:4])[0]
                pos = 4
            elif n == 127:
                if len(self._buf) < 10:
                    return
                n = struct.unpack("!Q", self._buf[2:10])[0]
                pos = 10
            if n > MAX_FRAME_BYTES:
                self.errorOccurred.emit("Incoming WebSocket frame too large")
                self.abort()
                return
            mask = b""
            if masked:  # servers must not mask, but tolerate it
                if len(self._buf) < pos + 4:
                    return
                mask = bytes(self._buf[pos:pos + 4])
                pos += 4
            if len(self._buf) < pos + n:
                return
            payload = bytes(self._buf[pos:pos + n])
            del self._buf[: pos + n]
            if mask:
                payload = _mask_fast(payload, mask)
            self._handle_frame(fin, opcode, payload)

    def _handle_frame(self, fin: int, opcode: int, payload: bytes) -> None:
        if opcode == 0x9:  # ping
            self._send_frame(0xA, payload)
            return
        if opcode == 0xA:  # pong
            return
        if opcode == 0x8:  # close
            code, reason = 1005, ""
            if len(payload) >= 2:
                code = struct.unpack("!H", payload[:2])[0]
                reason = payload[2:].decode("utf-8", "replace")
            self._close_code, self._close_reason = code, reason
            if self._state == self.OPEN:
                self._state = self.CLOSING
                self._send_frame(0x8, payload[:2])
            if self._sock is not None:
                self._sock.disconnectFromHost()
            self._close_timer.start(2000)
            return
        if opcode in (0x1, 0x2):
            if fin:
                if opcode == 0x1:
                    self.textReceived.emit(payload.decode("utf-8", "replace"))
                return
            self._frag_opcode = opcode
            self._fragments = bytearray(payload)
            return
        if opcode == 0x0:  # continuation
            self._fragments += payload
            if len(self._fragments) > MAX_FRAME_BYTES:
                self.errorOccurred.emit("Fragmented message too large")
                self.abort()
                return
            if fin:
                data = bytes(self._fragments)
                self._fragments = bytearray()
                if self._frag_opcode == 0x1:
                    self.textReceived.emit(data.decode("utf-8", "replace"))


def _mask_fast(payload: bytes, mask: bytes) -> bytes:
    n = len(payload)
    if n == 0:
        return b""
    reps = (n + 3) // 4
    key = int.from_bytes((mask * reps)[:n], "big")
    data = int.from_bytes(payload, "big")
    return (data ^ key).to_bytes(n, "big")


_ACCEPTED_CERTS: Dict[str, bytes] = {}  # "host:port" -> DER of the certificate QGIS accepted for a REST request


def remember_accepted_certificate(host: str, port: int, cert) -> None:
    """Record the certificate of a server that QGIS's network manager connected to successfully."""
    der = bytes(cert.toDer()) if cert is not None and not cert.isNull() else b""
    if host and der:
        _ACCEPTED_CERTS[f"{host.lower()}:{port}"] = der


def accepted_by_qgis(host: str, port: int, cert) -> bool:
    """True if QGIS accepted exactly this certificate for this host and port (never a different certificate)."""
    der = bytes(cert.toDer()) if cert is not None and not cert.isNull() else b""
    return bool(der) and _ACCEPTED_CERTS.get(f"{host.lower()}:{port}") == der


def apply_qgis_ca_certificates(sock: QSslSocket) -> None:
    """Trust what QGIS trusts.

    QGIS applies its own CA list (system roots plus certificates from the QGIS authentication database) to
    every request made with QgsNetworkAccessManager. A raw QSslSocket only gets Qt's default configuration,
    which on Windows may lack roots that QGIS knows about, so the REST calls would succeed while the
    WebSocket handshake fails with a certificate error. This adds QGIS's trusted CAs; it never disables
    verification.
    """
    try:
        from qgis.core import QgsApplication

        am = QgsApplication.authManager()
        extra = list(am.trustedCaCertsCache()) if am is not None and not am.isDisabled() else []
    except Exception:  # pragma: no cover - auth system unavailable
        extra = []
    if not extra:
        return
    cfg = sock.sslConfiguration()
    have = {bytes(c.toDer()) for c in cfg.caCertificates()}
    merged = list(cfg.caCertificates()) + [c for c in extra if bytes(c.toDer()) not in have]
    cfg.setCaCertificates(merged)
    sock.setSslConfiguration(cfg)


def qgis_proxy_for(ws_url: str) -> Optional[QNetworkProxy]:
    """Return the proxy QGIS would use for the equivalent http(s) URL, if one is configured.

    Only proxies that can tunnel a raw connection (HTTP CONNECT or SOCKS5) are returned; ``None`` means
    "keep Qt's default", which is what happens when QGIS has no proxy configured.
    """
    try:
        from qgis.core import QgsNetworkAccessManager

        nam = QgsNetworkAccessManager.instance()
        http_url = "https://" + ws_url[len("wss://"):] if ws_url.startswith("wss://") else (
            "http://" + ws_url[len("ws://"):] if ws_url.startswith("ws://") else ws_url)
        candidates = []
        factory = nam.proxyFactory()
        if factory is not None:
            candidates = list(factory.queryProxy(QNetworkProxyQuery(QUrl(http_url))))
        if not candidates:
            candidates = [nam.proxy()]
    except Exception:  # pragma: no cover
        return None
    for p in candidates:
        if p.type() in (_HTTP_PROXY, _SOCKS5_PROXY, _NO_PROXY):
            return p
    return None


def create_transport(parent: Optional[QObject] = None, prefer_native: bool = True) -> BaseTransport:
    if prefer_native and HAVE_QTWEBSOCKETS and os.environ.get("QGIS_COLLAB_FORCE_RFC6455") != "1":
        return QtWebSocketTransport(parent)  # pragma: no cover
    return Rfc6455Transport(parent)


def http_to_ws(url: str) -> str:
    if url.startswith("https://"):
        return "wss://" + url[len("https://"):]
    if url.startswith("http://"):
        return "ws://" + url[len("http://"):]
    return url
