"""Structured API errors.

Every error response has the shape::

    {"error": {"code": "room_full", "message": "...", "details": {...}}}

so the plugin can show a precise, user-friendly message.
"""
from __future__ import annotations

from typing import Any, Dict, Optional


class AppError(Exception):
    def __init__(
        self,
        status_code: int,
        code: str,
        message: str,
        details: Optional[Dict[str, Any]] = None,
        headers: Optional[Dict[str, str]] = None,
    ) -> None:
        super().__init__(message)
        self.status_code = status_code
        self.code = code
        self.message = message
        self.details = details or {}
        self.headers = headers or {}

    def to_dict(self) -> Dict[str, Any]:
        return {"error": {"code": self.code, "message": self.message, "details": self.details}}


def bad_request(code: str, message: str, **details: Any) -> AppError:
    return AppError(400, code, message, details)


def unauthorized(message: str = "Authentication required.", code: str = "unauthorized") -> AppError:
    return AppError(401, code, message, headers={"WWW-Authenticate": "Bearer"})


def forbidden(message: str, code: str = "forbidden", **details: Any) -> AppError:
    return AppError(403, code, message, details)


def not_found(message: str, code: str = "not_found") -> AppError:
    return AppError(404, code, message)


def conflict(code: str, message: str, **details: Any) -> AppError:
    return AppError(409, code, message, details)


def gone(code: str, message: str, **details: Any) -> AppError:
    return AppError(410, code, message, details)


def unprocessable(code: str, message: str, **details: Any) -> AppError:
    return AppError(422, code, message, details)


def too_many(message: str, retry_after: int, code: str = "rate_limited") -> AppError:
    retry_after = max(1, int(retry_after))
    return AppError(
        429, code, message, {"retry_after": retry_after}, headers={"Retry-After": str(retry_after)}
    )
