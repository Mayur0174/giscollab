"""Structured, secret-safe logging."""
from __future__ import annotations

import json
import logging
import re
import sys
from datetime import datetime, timezone

_SECRET_PATTERNS = [
    re.compile(r'("?(?:secret_key|new_secret_key|token|host_token|lock_token|password)"?\s*[:=]\s*)"?[^",\s}]+"?', re.I),
    re.compile(r"(Bearer\s+)[A-Za-z0-9_\-\.]+", re.I),
]


def redact(text: str) -> str:
    for pat in _SECRET_PATTERNS:
        text = pat.sub(lambda m: m.group(1) + "***", text)
    return text


class JsonFormatter(logging.Formatter):
    def format(self, record: logging.LogRecord) -> str:
        payload = {
            "ts": datetime.now(timezone.utc).isoformat(),
            "level": record.levelname,
            "logger": record.name,
            "message": redact(record.getMessage()),
        }
        if record.exc_info:
            payload["exc"] = redact(self.formatException(record.exc_info))
        return json.dumps(payload)


def configure_logging(level: str = "INFO") -> None:
    root = logging.getLogger()
    root.setLevel(level.upper())
    for h in list(root.handlers):
        if getattr(h, "_collab", False):
            root.removeHandler(h)
    handler = logging.StreamHandler(sys.stdout)
    handler.setFormatter(JsonFormatter())
    handler._collab = True  # type: ignore[attr-defined]
    root.addHandler(handler)
    # Access logs contain only method/path/status (no bodies, no tokens).
    logging.getLogger("uvicorn.access").setLevel(logging.WARNING)
