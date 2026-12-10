"""Persistent plugin settings and secure host-capability storage.

* Server URL, display name and an install-specific client ID are stored in
  ``QgsSettings`` (no secrets).
* The host capability token is stored in the QGIS authentication database
  (``QgsAuthManager``), which is encrypted with the QGIS master password;
  QGIS can keep that master password in the operating system keychain
  (Settings > Options > Authentication).  Room keys and session tokens are
  never written to disk.
"""
from __future__ import annotations

import uuid
from typing import Optional, Tuple
from urllib.parse import urlparse

from qgis.core import QgsApplication, QgsAuthMethodConfig, QgsSettings

from ..utils import logging as log

PREFIX = "qgis_collab/"


def normalize_server_url(url: str) -> str:
    url = (url or "").strip().rstrip("/")
    if url and "://" not in url:
        url = "https://" + url
    return url


def validate_server_url(url: str, allow_insecure: bool) -> Tuple[bool, str]:
    u = urlparse(url)
    if u.scheme not in ("http", "https") or not u.hostname:
        return False, "Enter a URL such as https://collab.example.com"
    if u.scheme == "http":
        local = u.hostname in ("localhost", "127.0.0.1", "::1")
        if not local and not allow_insecure:
            return False, ("Plain HTTP is insecure: room keys and annotations would be sent unencrypted. "
                           "Use https:// or enable 'Allow insecure HTTP' for testing.")
    return True, ""


class SessionManager:
    def __init__(self) -> None:
        self.settings = QgsSettings()

    # ------------------------------------------------------------- settings
    def _get(self, key: str, default=None):
        return self.settings.value(PREFIX + key, default)

    def _set(self, key: str, value) -> None:
        self.settings.setValue(PREFIX + key, value)

    @property
    def server_url(self) -> str:
        return str(self._get("server_url", "") or "")

    @server_url.setter
    def server_url(self, url: str) -> None:
        self._set("server_url", normalize_server_url(url))

    @property
    def allow_insecure(self) -> bool:
        return str(self._get("allow_insecure", "false")).lower() == "true"

    @allow_insecure.setter
    def allow_insecure(self, v: bool) -> None:
        self._set("allow_insecure", "true" if v else "false")

    @property
    def display_name(self) -> str:
        return str(self._get("display_name", "") or "")

    @display_name.setter
    def display_name(self, v: str) -> None:
        self._set("display_name", v)

    @property
    def client_id(self) -> str:
        cid = str(self._get("client_id", "") or "")
        if not cid:
            cid = str(uuid.uuid4())
            self._set("client_id", cid)
        return cid

    @property
    def debug_logging(self) -> bool:
        return str(self._get("debug_logging", "false")).lower() == "true"

    @debug_logging.setter
    def debug_logging(self, v: bool) -> None:
        self._set("debug_logging", "true" if v else "false")

    @property
    def last_room(self) -> str:
        return str(self._get("last_room", "") or "")

    def set_last_room(self, code: str) -> None:
        self._set("last_room", code)

    def layer_mode_override(self, room_code: str) -> str:
        return str(self._get(f"layer_mode/{room_code}", "") or "")

    def set_layer_mode_override(self, room_code: str, mode: str) -> None:
        self._set(f"layer_mode/{room_code}", mode)

    # ------------------------------------------------------- host capability
    @staticmethod
    def _host_key(server: str, room_code: str) -> str:
        host = urlparse(server).netloc.replace("/", "_").replace(":", "_")
        return f"host_auth/{host}/{room_code}"

    def auth_available(self) -> bool:
        am = QgsApplication.authManager()
        return am is not None and not am.isDisabled()

    def store_host_token(self, server: str, room_code: str, token: str) -> Tuple[bool, str]:
        """Store the host token in the encrypted QGIS auth database.

        Returns (stored, message).  If the auth database is unavailable or
        the user declines to set a master password, nothing is written and
        the caller must show the token for the user to keep safely.
        """
        am = QgsApplication.authManager()
        if am is None or am.isDisabled():
            return False, "The QGIS authentication database is disabled."
        try:
            if not am.masterPasswordIsSet():
                if not am.setMasterPassword(True):
                    return False, "A QGIS master password is required to store the host capability securely."
            cfg = QgsAuthMethodConfig("Basic")
            cfg.setName(f"QGIS Collab host – room {room_code} @ {urlparse(server).netloc}")
            cfg.setConfig("username", f"collab-host-{room_code}")
            cfg.setConfig("password", token)
            cfg.setConfig("realm", server)
            existing = str(self._get(self._host_key(server, room_code), "") or "")
            if existing:
                cfg.setId(existing)
                ok = am.updateAuthenticationConfig(cfg)
            else:
                ok = am.storeAuthenticationConfig(cfg)
                if isinstance(ok, tuple):  # some bindings return (ok, cfg)
                    ok, cfg = ok[0], ok[1] if len(ok) > 1 else cfg
            if not ok or not cfg.id():
                return False, "QGIS could not save the host capability."
            self._set(self._host_key(server, room_code), cfg.id())
            return True, "Host capability stored in the encrypted QGIS authentication database."
        except Exception as exc:  # pragma: no cover - depends on environment
            log.warning(f"Could not store host capability: {exc!r}")
            return False, "QGIS could not save the host capability."

    def load_host_token(self, server: str, room_code: str) -> Optional[str]:
        cfg_id = str(self._get(self._host_key(server, room_code), "") or "")
        if not cfg_id:
            return None
        am = QgsApplication.authManager()
        if am is None or am.isDisabled():
            return None
        try:
            if not am.masterPasswordIsSet() and not am.setMasterPassword(True):
                return None
            cfg = QgsAuthMethodConfig()
            res = am.loadAuthenticationConfig(cfg_id, cfg, True)
            if isinstance(res, tuple):
                ok, cfg = res[0], res[1] if len(res) > 1 else cfg
            else:
                ok = res
            if not ok:
                return None
            token = cfg.config("password")
            return token or None
        except Exception as exc:  # pragma: no cover
            log.warning(f"Could not load host capability: {exc!r}")
            return None

    def has_host_token(self, server: str, room_code: str) -> bool:
        return bool(self._get(self._host_key(server, room_code), ""))

    def forget_host_token(self, server: str, room_code: str) -> None:
        cfg_id = str(self._get(self._host_key(server, room_code), "") or "")
        if cfg_id:
            am = QgsApplication.authManager()
            try:
                if am is not None and not am.isDisabled():
                    am.removeAuthenticationConfig(cfg_id)
            except Exception:  # pragma: no cover
                pass
            self.settings.remove(PREFIX + self._host_key(server, room_code))
