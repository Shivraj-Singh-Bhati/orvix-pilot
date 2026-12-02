"""Security primitives: Fernet camera URL encryption, PBKDF2 passwords, HMAC session cookies."""

from __future__ import annotations

import base64
import hashlib
import hmac
import json
import os
import threading
import time
from typing import Any
from urllib.parse import urlparse

from cryptography.fernet import Fernet

from orvix.config import FERNET_KEY_PATH, SESSION_SECRET, SESSION_TTL_S, ensure_data_dirs

_KEY_LOCK = threading.Lock()
_FERNET_INSTANCE: Fernet | None = None
_SESSION_KEY: bytes | None = None

PBKDF2_ITERATIONS = 260_000


def _load_or_create_key() -> bytes:
    ensure_data_dirs()
    if FERNET_KEY_PATH.exists():
        key = FERNET_KEY_PATH.read_bytes().strip()
        if key:
            return key
    key = Fernet.generate_key()
    FERNET_KEY_PATH.write_bytes(key)
    try:
        os.chmod(FERNET_KEY_PATH, 0o600)
    except OSError:
        pass
    return key


def get_fernet() -> Fernet:
    global _FERNET_INSTANCE
    with _KEY_LOCK:
        if _FERNET_INSTANCE is None:
            _FERNET_INSTANCE = Fernet(_load_or_create_key())
        return _FERNET_INSTANCE


def _get_session_key() -> bytes:
    global _SESSION_KEY
    with _KEY_LOCK:
        if _SESSION_KEY is not None:
            return _SESSION_KEY
        if SESSION_SECRET:
            _SESSION_KEY = hashlib.sha256(SESSION_SECRET.encode("utf-8")).digest()
        else:
            fernet_key = _load_or_create_key()
            _SESSION_KEY = hashlib.sha256(b"orvix-session-v1:" + fernet_key).digest()
        return _SESSION_KEY


def encrypt_url(plain_url: str) -> str:
    return get_fernet().encrypt(plain_url.encode("utf-8")).decode("ascii")


def decrypt_url(token: str) -> str:
    return get_fernet().decrypt(token.encode("ascii")).decode("utf-8")


def mask_url(plain_url: str) -> str:
    """Return a non-secret display hint for a camera URL (never exposes credentials)."""
    raw = plain_url.strip()
    if "://" not in raw:
        return os.path.basename(raw) or raw
    parsed = urlparse(raw)
    host = parsed.hostname or ""
    port = f":{parsed.port}" if parsed.port else ""
    auth = "***@" if (parsed.username or parsed.password) else ""
    path = parsed.path or ""
    if len(path) > 28:
        path = path[:12] + "..." + path[-12:]
    return f"{parsed.scheme}://{auth}{host}{port}{path}"


def hash_password(password: str) -> str:
    salt = os.urandom(16)
    dk = hashlib.pbkdf2_hmac("sha256", password.encode("utf-8"), salt, PBKDF2_ITERATIONS)
    salt_b64 = base64.urlsafe_b64encode(salt).decode("ascii")
    dk_b64 = base64.urlsafe_b64encode(dk).decode("ascii")
    return f"pbkdf2_sha256${PBKDF2_ITERATIONS}${salt_b64}${dk_b64}"


def verify_password(password: str, stored_hash: str) -> bool:
    try:
        algo, iter_str, salt_b64, dk_b64 = stored_hash.split("$", 3)
        if algo != "pbkdf2_sha256":
            return False
        iterations = int(iter_str)
        salt = base64.urlsafe_b64decode(salt_b64.encode("ascii"))
        expected = base64.urlsafe_b64decode(dk_b64.encode("ascii"))
    except Exception:
        return False
    candidate = hashlib.pbkdf2_hmac("sha256", password.encode("utf-8"), salt, iterations)
    return hmac.compare_digest(candidate, expected)


def _b64url_encode(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).rstrip(b"=").decode("ascii")


def _b64url_decode(text: str) -> bytes:
    padding = "=" * ((4 - len(text) % 4) % 4)
    return base64.urlsafe_b64decode((text + padding).encode("ascii"))


def create_session_token(user_id: int, username: str, role: str, ttl_s: int = SESSION_TTL_S) -> str:
    payload = {
        "uid": user_id,
        "sub": username,
        "role": role,
        "exp": int(time.time()) + ttl_s,
    }
    payload_b64 = _b64url_encode(json.dumps(payload, separators=(",", ":")).encode("utf-8"))
    sig = hmac.new(_get_session_key(), payload_b64.encode("ascii"), hashlib.sha256).digest()
    return f"{payload_b64}.{_b64url_encode(sig)}"


def verify_session_token(token: str) -> dict[str, Any] | None:
    if not token or "." not in token:
        return None
    try:
        payload_b64, sig_b64 = token.split(".", 1)
        expected_sig = hmac.new(
            _get_session_key(), payload_b64.encode("ascii"), hashlib.sha256
        ).digest()
        provided_sig = _b64url_decode(sig_b64)
        if not hmac.compare_digest(expected_sig, provided_sig):
            return None
        payload = json.loads(_b64url_decode(payload_b64).decode("utf-8"))
        if int(payload.get("exp", 0)) < int(time.time()):
            return None
        return payload
    except Exception:
        return None
