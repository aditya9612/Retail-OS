import hashlib
import hmac
import time

from app.core.config import get_settings


settings = get_settings()


def create_public_invoice_token(invoice_id: int, tenant_id: int, lifetime_seconds: int = 604800) -> str:
    expires_at = int(time.time()) + lifetime_seconds
    payload = f"{tenant_id}:{invoice_id}:{expires_at}"
    signature = hmac.new(
        settings.SECRET_KEY.encode("utf-8"),
        payload.encode("utf-8"),
        hashlib.sha256,
    ).hexdigest()
    return f"{payload}:{signature}"


def verify_public_invoice_token(token: str, invoice_id: int, tenant_id: int) -> bool:
    try:
        payload_tenant, payload_invoice, expires_at, signature = token.rsplit(":", 3)
        if int(payload_tenant) != tenant_id or int(payload_invoice) != invoice_id:
            return False
        if int(expires_at) < int(time.time()):
            return False
        payload = f"{payload_tenant}:{payload_invoice}:{expires_at}"
        expected = hmac.new(
            settings.SECRET_KEY.encode("utf-8"),
            payload.encode("utf-8"),
            hashlib.sha256,
        ).hexdigest()
        return hmac.compare_digest(signature, expected)
    except (TypeError, ValueError):
        return False


def create_public_document_token(document_type: str, document_id: int, tenant_id: int, lifetime_seconds: int = 604800) -> str:
    expires_at = int(time.time()) + lifetime_seconds
    payload = f"{document_type}:{tenant_id}:{document_id}:{expires_at}"
    signature = hmac.new(
        settings.SECRET_KEY.encode("utf-8"),
        payload.encode("utf-8"),
        hashlib.sha256,
    ).hexdigest()
    return f"{payload}:{signature}"


def verify_public_document_token(token: str, document_type: str, document_id: int, tenant_id: int) -> bool:
    try:
        payload_type, payload_tenant, payload_id, expires_at, signature = token.rsplit(":", 4)
        if payload_type != document_type:
            return False
        if int(payload_tenant) != tenant_id or int(payload_id) != document_id:
            return False
        if int(expires_at) < int(time.time()):
            return False
        payload = f"{payload_type}:{payload_tenant}:{payload_id}:{expires_at}"
        expected = hmac.new(
            settings.SECRET_KEY.encode("utf-8"),
            payload.encode("utf-8"),
            hashlib.sha256,
        ).hexdigest()
        return hmac.compare_digest(signature, expected)
    except (TypeError, ValueError):
        return False
