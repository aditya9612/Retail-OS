import base64
import hashlib
from typing import Optional

from cryptography.fernet import Fernet, InvalidToken

from app.core.config import get_settings


_ENC_PREFIX = "enc:v1:"


def _get_fernet() -> Fernet:
    secret = (get_settings().SECRET_KEY or "retail-saas-default-secret").encode("utf-8")
    key_bytes = base64.urlsafe_b64encode(hashlib.sha256(secret).digest())
    return Fernet(key_bytes)


def encrypt_secret(value: Optional[str]) -> Optional[str]:
    """Encrypt a sensitive credential string for storage at rest."""
    if value is None:
        return None
    cleaned = str(value).strip()
    if not cleaned:
        return None
    if cleaned.startswith(_ENC_PREFIX):
        return cleaned
    token = _get_fernet().encrypt(cleaned.encode("utf-8")).decode("ascii")
    return f"{_ENC_PREFIX}{token}"


def decrypt_secret(value: Optional[str]) -> Optional[str]:
    """Decrypt a stored credential string, falling back cleanly for legacy plaintext values."""
    if value is None:
        return None
    cleaned = str(value).strip()
    if not cleaned:
        return None
    if not cleaned.startswith(_ENC_PREFIX):
        return cleaned
    raw_token = cleaned[len(_ENC_PREFIX):]
    try:
        return _get_fernet().decrypt(raw_token.encode("ascii")).decode("utf-8")
    except InvalidToken:
        return None
