"""Latest-value throttle for high-frequency outgoing events (cursors, previews).

At most one value is pending at any time (bounded memory, no queue growth);
newer values overwrite older ones, and sending happens at most ``rate_hz``
times per second.
"""
from __future__ import annotations

import time
from typing import Any, Callable, Optional

from qgis.PyQt.QtCore import QObject, QTimer


class Throttle(QObject):
    def __init__(self, sender: Callable[[Any], None], rate_hz: float = 15.0, parent: Optional[QObject] = None) -> None:
        super().__init__(parent)
        self._send = sender
        self._interval = 1.0 / max(1.0, rate_hz)
        self._last = 0.0
        self._pending: Any = None
        self._has_pending = False
        self._timer = QTimer(self)
        self._timer.setSingleShot(True)
        self._timer.timeout.connect(self._flush)

    def set_rate(self, rate_hz: float) -> None:
        self._interval = 1.0 / max(1.0, float(rate_hz))

    def push(self, value: Any) -> None:
        now = time.monotonic()
        if now - self._last >= self._interval and not self._timer.isActive():
            self._last = now
            self._has_pending = False
            self._send(value)
            return
        self._pending = value
        self._has_pending = True
        if not self._timer.isActive():
            delay = max(0.0, self._interval - (now - self._last))
            self._timer.start(int(delay * 1000))

    def _flush(self) -> None:
        if self._has_pending:
            self._has_pending = False
            self._last = time.monotonic()
            value, self._pending = self._pending, None
            self._send(value)

    def cancel(self) -> None:
        self._timer.stop()
        self._has_pending = False
        self._pending = None
