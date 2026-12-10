"""Plugin logging to the QGIS message log, with secret redaction."""
from __future__ import annotations

import re

from qgis.core import QgsMessageLog

from .compat import MSG_CRITICAL, MSG_INFO, MSG_WARNING

TAG = "QGIS Collab"

_PATTERNS = [
    re.compile(r'("?(?:secret_key|new_secret_key|token|host_token|lock_token|password)"?\s*[:=]\s*)"?[^",\s}]+"?', re.I),
    re.compile(r"(Bearer\s+)[A-Za-z0-9_\-\.]+", re.I),
]

_debug = False


def set_debug(enabled: bool) -> None:
    global _debug
    _debug = bool(enabled)


def redact(text: str) -> str:
    text = str(text)
    for p in _PATTERNS:
        text = p.sub(lambda m: m.group(1) + "***", text)
    return text


def debug(msg: str) -> None:
    if _debug:
        QgsMessageLog.logMessage(redact(msg), TAG, MSG_INFO)


def info(msg: str) -> None:
    QgsMessageLog.logMessage(redact(msg), TAG, MSG_INFO)


def warning(msg: str) -> None:
    QgsMessageLog.logMessage(redact(msg), TAG, MSG_WARNING)


def error(msg: str) -> None:
    QgsMessageLog.logMessage(redact(msg), TAG, MSG_CRITICAL)
