"""Client side of server-authoritative feature locks (editing leases)."""
from __future__ import annotations

from typing import Callable, Dict, Optional

from qgis.PyQt.QtCore import QObject, QTimer, pyqtSignal

from ..utils import logging as log
from .api_client import ApiClient, ApiResult

RENEW_INTERVAL_MS = 20000


class LockManager(QObject):
    lockLost = pyqtSignal(str, str)  # feature id, message

    def __init__(self, api: ApiClient, parent: Optional[QObject] = None) -> None:
        super().__init__(parent)
        self.api = api
        self._held: Dict[str, str] = {}  # feature id -> lock token
        self._timer = QTimer(self)
        self._timer.setInterval(RENEW_INTERVAL_MS)
        self._timer.timeout.connect(self._renew_all)

    def token(self, feature_id: str) -> Optional[str]:
        return self._held.get(feature_id)

    def holds(self, feature_id: str) -> bool:
        return feature_id in self._held

    def acquire(self, feature_id: str, callback: Callable[[ApiResult], None]) -> None:
        def done(res: ApiResult) -> None:
            if res.ok:
                self._held[feature_id] = res.data["lock_token"]
                if not self._timer.isActive():
                    self._timer.start()
            callback(res)

        self.api.request("POST", f"/api/v1/features/{feature_id}/locks", None, done)

    def release(self, feature_id: str, callback: Optional[Callable[[ApiResult], None]] = None) -> None:
        token = self._held.pop(feature_id, None)
        self._stop_if_idle()
        if token is None:
            if callback:
                callback(ApiResult(204))
            return
        self.api.request("DELETE", f"/api/v1/features/{feature_id}/locks", {"lock_token": token}, callback,
                         timeout_ms=8000)

    def forget(self, feature_id: str) -> None:
        """Drop a lock the server already released (e.g. on commit)."""
        self._held.pop(feature_id, None)
        self._stop_if_idle()

    def release_all(self) -> None:
        for fid in list(self._held):
            self.release(fid)

    def clear(self) -> None:
        self._held.clear()
        self._timer.stop()

    def _stop_if_idle(self) -> None:
        if not self._held:
            self._timer.stop()

    def _renew_all(self) -> None:
        for fid, token in list(self._held.items()):
            def done(res: ApiResult, f=fid) -> None:
                if res.ok or f not in self._held:
                    return
                if res.retryable:
                    log.warning(f"Lock renewal for {f} failed temporarily: {res.user_message()}")
                    return
                self._held.pop(f, None)
                self._stop_if_idle()
                self.lockLost.emit(f, res.message or "Your editing lock expired.")

            self.api.request("POST", f"/api/v1/features/{fid}/locks/renew", {"lock_token": token}, done,
                             timeout_ms=10000)
