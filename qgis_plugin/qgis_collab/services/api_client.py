"""Asynchronous REST client built on QGIS's own network stack.

Uses :class:`QgsNetworkAccessManager`, so QGIS proxy, SSL and certificate
settings apply and no third-party Python package is needed.  All requests
are asynchronous: the GUI thread is never blocked.  Results are delivered
through callbacks invoked on the GUI thread.
"""
from __future__ import annotations

import json
from typing import Any, Callable, Dict, Optional
from urllib.parse import urlencode

from qgis.core import QgsNetworkAccessManager
from qgis.PyQt.QtCore import QByteArray, QObject, QTimer, QUrl
from qgis.PyQt.QtNetwork import QNetworkReply, QNetworkRequest

from ..utils import logging as log
from ..utils.compat import qt_enum
from .websocket_client import remember_accepted_certificate

USER_AGENT = "QGIS-Collab-Plugin/1.0"

_ContentTypeHeader = qt_enum(QNetworkRequest, "KnownHeaders.ContentTypeHeader", "ContentTypeHeader")
_UserAgentHeader = qt_enum(QNetworkRequest, "KnownHeaders.UserAgentHeader", "UserAgentHeader")
_StatusAttr = qt_enum(QNetworkRequest, "Attribute.HttpStatusCodeAttribute", "HttpStatusCodeAttribute")
_NoError = qt_enum(QNetworkReply, "NetworkError.NoError", "NoError")
_OperationCanceled = qt_enum(QNetworkReply, "NetworkError.OperationCanceledError", "OperationCanceledError")
_RedirectPolicyAttr = qt_enum(QNetworkRequest, "Attribute.RedirectPolicyAttribute", "RedirectPolicyAttribute")
_NoLessSafeRedirect = qt_enum(QNetworkRequest, "RedirectPolicy.NoLessSafeRedirectPolicy", "NoLessSafeRedirectPolicy")


class ApiResult:
    """Outcome of an API call.

    ``status`` is the HTTP status (0 for network failures/timeouts).
    """

    def __init__(self, status: int, data: Any = None, error_code: str = "", message: str = "",
                 network_error: bool = False, timed_out: bool = False, details: Optional[Dict[str, Any]] = None):
        self.status = status
        self.data = data
        self.error_code = error_code
        self.message = message
        self.network_error = network_error
        self.timed_out = timed_out
        self.details = details or {}

    @property
    def ok(self) -> bool:
        return 200 <= self.status < 300 and not self.network_error

    @property
    def retryable(self) -> bool:
        """Transient failures that are safe to retry with the same operation ID."""
        return self.network_error or self.timed_out or self.status in (0, 429, 500, 502, 503, 504)

    def user_message(self) -> str:
        if self.timed_out:
            return "The server did not respond in time. Check your connection; the operation will be retried."
        if self.network_error:
            return f"Cannot reach the collaboration server ({self.message or 'network error'})."
        return self.message or f"Unexpected server response (HTTP {self.status})."

    def __repr__(self) -> str:  # pragma: no cover
        return f"ApiResult(status={self.status}, code={self.error_code!r})"


Callback = Callable[[ApiResult], None]


class ApiClient(QObject):
    DEFAULT_TIMEOUT_MS = 20000

    def __init__(self, base_url: str = "", parent: Optional[QObject] = None) -> None:
        super().__init__(parent)
        self.base_url = base_url.rstrip("/")
        self.token: Optional[str] = None
        self._nam = QgsNetworkAccessManager.instance()
        self._pending: Dict[int, Any] = {}
        self._closed = False

    def set_base_url(self, url: str) -> None:
        self.base_url = (url or "").rstrip("/")

    # ---------------------------------------------------------------- core
    def request(
        self,
        method: str,
        path: str,
        body: Optional[Any] = None,
        callback: Optional[Callback] = None,
        params: Optional[Dict[str, Any]] = None,
        timeout_ms: int = DEFAULT_TIMEOUT_MS,
        auth: bool = True,
        raw: bool = False,
    ) -> None:
        if self._closed:
            return
        url = self.base_url + path
        if params:
            clean = {k: v for k, v in params.items() if v is not None}
            if clean:
                url += "?" + urlencode(clean)
        req = QNetworkRequest(QUrl(url))
        req.setHeader(_UserAgentHeader, USER_AGENT)
        req.setRawHeader(b"Accept", b"application/json")
        try:
            req.setAttribute(_RedirectPolicyAttr, _NoLessSafeRedirect)
        except Exception:  # pragma: no cover - older Qt
            pass
        if auth and self.token:
            req.setRawHeader(b"Authorization", ("Bearer " + self.token).encode("ascii"))
        payload = QByteArray()
        if body is not None:
            req.setHeader(_ContentTypeHeader, "application/json")
            payload = QByteArray(json.dumps(body, separators=(",", ":")).encode("utf-8"))

        m = method.upper()
        if m == "GET":
            reply = self._nam.get(req)
        elif m == "POST":
            reply = self._nam.post(req, payload)
        elif m == "PUT":
            reply = self._nam.put(req, payload)
        else:
            reply = self._nam.sendCustomRequest(req, m.encode("ascii"), payload)

        timer = QTimer(self)
        timer.setSingleShot(True)
        state = {"timed_out": False}

        def on_timeout():
            state["timed_out"] = True
            if reply.isRunning():
                reply.abort()

        timer.timeout.connect(on_timeout)
        timer.start(timeout_ms)
        key = id(reply)
        self._pending[key] = (reply, timer)

        def on_finished():
            timer.stop()
            self._pending.pop(key, None)
            u = reply.url()
            if u.scheme() == "https" and reply.attribute(_StatusAttr) is not None:
                # QGIS accepted this server's certificate (an HTTP response came back): the WebSocket may too.
                remember_accepted_certificate(u.host(), u.port(443), reply.sslConfiguration().peerCertificate())
            result = self._parse(reply, state["timed_out"], raw)
            reply.deleteLater()
            timer.deleteLater()
            if self._closed or callback is None:
                return
            try:
                callback(result)
            except Exception as exc:  # never let a callback error escape into Qt
                log.error(f"API callback failed for {method} {path}: {exc!r}")
                import traceback

                log.error(traceback.format_exc())

        reply.finished.connect(on_finished)

    def _parse(self, reply: QNetworkReply, timed_out: bool, raw: bool) -> ApiResult:
        status = reply.attribute(_StatusAttr)
        status = int(status) if status is not None else 0
        err = reply.error()
        # an aborted reply is closed: reading it only produces Qt warnings
        data_bytes = b"" if err == _OperationCanceled else bytes(reply.readAll())
        if timed_out:
            return ApiResult(0, None, "timeout", "Request timed out", network_error=True, timed_out=True)
        if status == 0 or (err != _NoError and status == 0):
            if err == _OperationCanceled:
                return ApiResult(0, None, "cancelled", "Request cancelled", network_error=True)
            return ApiResult(0, None, "network_error", reply.errorString(), network_error=True)
        data: Any = None
        if data_bytes:
            if raw:
                data = data_bytes
            else:
                try:
                    data = json.loads(data_bytes.decode("utf-8"))
                except (ValueError, UnicodeDecodeError):
                    data = {"raw": data_bytes[:500].decode("utf-8", "replace")}
        if 200 <= status < 300:
            return ApiResult(status, data)
        code, message, details = "http_error", f"HTTP {status}", {}
        if isinstance(data, dict) and isinstance(data.get("error"), dict):
            code = data["error"].get("code", code)
            message = data["error"].get("message", message)
            details = data["error"].get("details") or {}
        elif status in (502, 503, 504):
            code, message = "server_unavailable", "The collaboration server is temporarily unavailable."
        return ApiResult(status, data, code, message, details=details)

    def abort_all(self) -> None:
        for reply, timer in list(self._pending.values()):
            timer.stop()
            if reply.isRunning():
                reply.abort()
        self._pending.clear()

    def close(self) -> None:
        self._closed = True
        self.abort_all()

    # ------------------------------------------------------------- helpers
    def server_info(self, cb: Callback) -> None:
        self.request("GET", "/api/v1/info", callback=cb, auth=False, timeout_ms=8000)

    def health(self, cb: Callback) -> None:
        self.request("GET", "/health/ready", callback=cb, auth=False, timeout_ms=8000)

    def create_room(self, body: Dict[str, Any], cb: Callback) -> None:
        self.request("POST", "/api/v1/rooms", body, cb, auth=False)

    def lookup_room(self, code: str, cb: Callback) -> None:
        self.request("POST", "/api/v1/rooms/lookup", {"room_code": code}, cb, auth=False)

    def join_room(self, body: Dict[str, Any], cb: Callback) -> None:
        self.request("POST", "/api/v1/rooms/join", body, cb, auth=False)

    def leave_room(self, code: str, cb: Optional[Callback] = None) -> None:
        self.request("POST", f"/api/v1/rooms/{code}/leave", None, cb, timeout_ms=5000)

    def refresh_session(self, cb: Callback) -> None:
        self.request("POST", "/api/v1/sessions/refresh", None, cb)

    def get_room(self, code: str, cb: Callback) -> None:
        self.request("GET", f"/api/v1/rooms/{code}", callback=cb)

    def update_room(self, code: str, body: Dict[str, Any], cb: Callback) -> None:
        self.request("PATCH", f"/api/v1/rooms/{code}", body, cb)

    def list_features(self, code: str, cb: Callback, cursor: Optional[str] = None, limit: int = 5000,
                      bbox: Optional[str] = None) -> None:
        self.request("GET", f"/api/v1/rooms/{code}/features", callback=cb,
                     params={"cursor": cursor, "limit": limit, "bbox": bbox}, timeout_ms=60000)

    def events_after(self, code: str, after: int, cb: Callback) -> None:
        self.request("GET", f"/api/v1/rooms/{code}/events", callback=cb, params={"after": after, "limit": 5000},
                     timeout_ms=60000)
