"""Room key hashing, token generation and token hashing.

* Room keys (5 digits) are hashed with scrypt, a per-room random salt and a
  server-side pepper.  Because the key space is tiny (100 000 values), the
  real protection comes from rate limiting and lockouts; the strong KDF and
  the pepper (kept outside the database) make offline brute force of a
  leaked database dump considerably more expensive.
* Session, host and lock tokens are 256-bit random values.  Only their
  SHA-256 digests are stored.
"""
from __future__ import annotations

import base64
import hashlib
import hmac
import re
import secrets

from app.config import get_settings

KEY_PATTERN = re.compile(r"^[0-9]{5}$")
ROOM_CODE_PATTERN = re.compile(r"^[0-9]{5}$")

_SCRYPT_N = 2 ** 14
_SCRYPT_R = 8
_SCRYPT_P = 1
_SCRYPT_DKLEN = 32


def _pepper() -> bytes:
    return get_settings().secret_pepper.encode("utf-8")


def is_valid_room_key(value: str) -> bool:
    return isinstance(value, str) and bool(KEY_PATTERN.match(value))


def is_valid_room_code(value: str) -> bool:
    return isinstance(value, str) and bool(ROOM_CODE_PATTERN.match(value))


def hash_room_key(key: str) -> str:
    if not is_valid_room_key(key):
        raise ValueError("Room key must be exactly five digits")
    salt = secrets.token_bytes(16)
    digest = hashlib.scrypt(
        key.encode("utf-8") + b"\x00" + _pepper(),
        salt=salt,
        n=_SCRYPT_N,
        r=_SCRYPT_R,
        p=_SCRYPT_P,
        dklen=_SCRYPT_DKLEN,
    )
    return "scrypt${}${}${}${}${}".format(
        _SCRYPT_N,
        _SCRYPT_R,
        _SCRYPT_P,
        base64.b64encode(salt).decode(),
        base64.b64encode(digest).decode(),
    )


def verify_room_key(key: str, stored: str) -> bool:
    if not is_valid_room_key(key):
        return False
    try:
        algo, n, r, p, salt_b64, digest_b64 = stored.split("$")
        if algo != "scrypt":
            return False
        salt = base64.b64decode(salt_b64)
        expected = base64.b64decode(digest_b64)
        digest = hashlib.scrypt(
            key.encode("utf-8") + b"\x00" + _pepper(),
            salt=salt,
            n=int(n),
            r=int(r),
            p=int(p),
            dklen=len(expected),
        )
    except (ValueError, TypeError):
        return False
    return hmac.compare_digest(digest, expected)


def new_token() -> str:
    """Return a URL-safe random token with 256 bits of entropy."""
    return secrets.token_urlsafe(32)


def hash_token(token: str) -> str:
    """Hash a high-entropy token for storage (keyed with the pepper)."""
    return hmac.new(_pepper() or b"collab", token.encode("utf-8"), hashlib.sha256).hexdigest()


def tokens_equal(token: str, stored_hash: str) -> bool:
    return hmac.compare_digest(hash_token(token), stored_hash)


def client_fingerprint(ip: str) -> str:
    """Pseudonymise a client IP for failure tracking (no raw IPs stored)."""
    return hmac.new(_pepper() or b"collab", ("ip:" + ip).encode(), hashlib.sha256).hexdigest()[:40]
