"""Application configuration.

All settings come from environment variables (prefix ``COLLAB_``).  Any
setting may alternatively be supplied through a file by setting
``COLLAB_<NAME>_FILE`` to a path (Docker secrets convention); the file
content (stripped) is used as the value.  Secrets are never hard-coded.
"""
from __future__ import annotations

import os
from functools import lru_cache
from typing import List, Optional

from pydantic import Field, field_validator
from pydantic_settings import BaseSettings, SettingsConfigDict

APP_NAME = "QGIS Collab Server"
APP_VERSION = "1.0.0"
PROTOCOL_VERSION = 1


def _load_file_secrets(prefix: str = "COLLAB_") -> None:
    """Expand ``COLLAB_X_FILE`` variables into ``COLLAB_X``."""
    for key, value in list(os.environ.items()):
        if key.startswith(prefix) and key.endswith("_FILE"):
            target = key[: -len("_FILE")]
            if os.environ.get(target):
                continue
            try:
                with open(value, "r", encoding="utf-8") as fh:
                    os.environ[target] = fh.read().strip()
            except OSError as exc:  # pragma: no cover - configuration error
                raise RuntimeError(f"Cannot read secret file for {target}: {exc}") from exc


class Settings(BaseSettings):
    model_config = SettingsConfigDict(env_prefix="COLLAB_", extra="ignore")

    # --- database -------------------------------------------------------
    database_url: Optional[str] = None
    db_host: str = "db"
    db_port: int = 5432
    db_name: str = "collab"
    db_user: str = "collab"
    db_password: str = ""
    db_pool_size: int = 10
    db_max_overflow: int = 10

    # --- security -------------------------------------------------------
    # Server-side pepper mixed into every room-key hash.  Required in production.
    secret_pepper: str = ""
    environment: str = Field(default="production")
    session_ttl_seconds: int = 12 * 3600
    session_max_lifetime_seconds: int = 7 * 24 * 3600
    lock_ttl_seconds: int = 60
    lock_max_renewals_seconds: int = 4 * 3600
    host_transfer_ttl_seconds: int = 300

    # Failed key attempt tracking / temporary restrictions
    failed_attempts_per_ip: int = 5
    failed_attempts_window_seconds: int = 15 * 60
    failed_attempts_per_room: int = 20
    room_lockout_window_seconds: int = 60 * 60
    lockout_seconds: int = 15 * 60

    # Request rate limits (per client IP, per minute)
    rate_create_per_minute: int = 5
    rate_lookup_per_minute: int = 20
    rate_join_per_minute: int = 10
    rate_api_per_minute: int = 600

    # --- rooms ----------------------------------------------------------
    max_participants_limit: int = 10
    default_max_participants: int = 5
    default_project_crs: str = "EPSG:4326"

    # --- realtime -------------------------------------------------------
    ws_auth_timeout_seconds: float = 10.0
    ws_idle_timeout_seconds: float = 45.0
    ws_max_message_bytes: int = 256 * 1024
    ws_outbound_queue_size: int = 1000
    ws_messages_per_second: int = 60
    drawing_expiry_seconds: int = 120
    cursor_stale_seconds: int = 15
    event_retention_days: int = 30
    event_retention_max_per_room: int = 50000
    max_feature_vertices: int = 20000
    max_import_features: int = 20000

    # --- misc -----------------------------------------------------------
    cors_origins: List[str] = Field(default_factory=list)
    log_level: str = "INFO"
    maintenance_interval_seconds: float = 5.0

    @field_validator("cors_origins", mode="before")
    @classmethod
    def _split_origins(cls, v):
        if isinstance(v, str):
            return [o.strip() for o in v.split(",") if o.strip()]
        return v

    @property
    def is_production(self) -> bool:
        return self.environment.lower() == "production"

    @property
    def sqlalchemy_url(self) -> str:
        if self.database_url:
            url = self.database_url
            if url.startswith("postgresql://"):
                url = "postgresql+asyncpg://" + url[len("postgresql://"):]
            return url
        from urllib.parse import quote_plus

        return (
            f"postgresql+asyncpg://{quote_plus(self.db_user)}:{quote_plus(self.db_password)}"
            f"@{self.db_host}:{self.db_port}/{self.db_name}"
        )

    def validate_for_startup(self) -> None:
        if self.is_production:
            if len(self.secret_pepper) < 32:
                raise RuntimeError(
                    "COLLAB_SECRET_PEPPER (or COLLAB_SECRET_PEPPER_FILE) must be set to at "
                    "least 32 random characters in production."
                )


@lru_cache()
def get_settings() -> Settings:
    _load_file_secrets()
    return Settings()
