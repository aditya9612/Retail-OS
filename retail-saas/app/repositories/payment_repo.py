from sqlalchemy.orm import Session

from app.core.secrets import decrypt_secret, encrypt_secret
from app.models.payment import (
    Payment,
    PaymentGateway,
    PaymentSplit,
)
from app.schemas.payment import (
    PaymentGatewayCreate,
    PaymentGatewayUpdate,
)


def resolve_gateway_credentials(gateway: PaymentGateway | None) -> dict:
    """Return decrypted gateway credentials and resolved config values."""
    if gateway is None:
        return {
            "provider": None,
            "merchant_id": "",
            "api_key": "",
            "api_secret": "",
            "webhook_secret": "",
            "environment": "PRODUCTION",
            "config": {},
        }

    cfg = dict(gateway.config or {}) if isinstance(gateway.config, dict) else {}
    resolved_api_key = str(cfg.get("api_key") or gateway.api_key or "").strip()
    return {
        "provider": (gateway.provider or "razorpay").strip().lower(),
        "merchant_id": str(gateway.api_key or "").strip(),
        "api_key": resolved_api_key,
        "api_secret": (decrypt_secret(gateway.api_secret) or "").strip(),
        "webhook_secret": (decrypt_secret(gateway.webhook_secret) or "").strip(),
        "environment": str(cfg.get("environment") or gateway.environment or "PRODUCTION").strip().upper(),
        "config": cfg,
    }


def get_payment_by_transaction_id(
    db: Session,
    tenant_id: int,
    transaction_id: str,
    *,
    exclude_payment_id: int | None = None,
    for_update: bool = False,
):
    from sqlalchemy import or_
    query = (
        db.query(Payment)
        .filter(
            Payment.tenant_id == tenant_id,
            or_(
                Payment.transaction_id == transaction_id,
                Payment.gateway_transaction_id == transaction_id,
            ),
        )
    )
    if exclude_payment_id is not None:
        query = query.filter(Payment.id != exclude_payment_id)
    if for_update:
        query = query.with_for_update()
    return query.first()


def verify_payment(
    db: Session,
    tenant_id: int,
    payment_id: int,
    verify_data,
    commit: bool = True,
):
    payment = (
        db.query(Payment)
        .filter(
            Payment.id == payment_id,
            Payment.tenant_id == tenant_id,
        )
        .first()
    )

    if payment is None:
        return None

    payment.transaction_id = verify_data.transaction_id
    payment.status = verify_data.status
    payment.gateway_response = verify_data.gateway_response

    if commit:
        db.commit()
        db.refresh(payment)
    else:
        db.flush()

    return payment


def gateway_name_exists(
    db: Session,
    tenant_id: int,
    gateway_name: str,
    exclude_id: int | None = None,
) -> bool:
    query = db.query(PaymentGateway).filter(
        PaymentGateway.tenant_id == tenant_id,
        PaymentGateway.gateway_name == gateway_name,
    )

    if exclude_id is not None:
        query = query.filter(
            PaymentGateway.id != exclude_id
        )

    return query.first() is not None


def merchant_id_exists(
    db: Session,
    tenant_id: int,
    merchant_id: str,
    exclude_id: int | None = None,
) -> bool:
    query = db.query(PaymentGateway).filter(
        PaymentGateway.tenant_id == tenant_id,
        PaymentGateway.merchant_id == merchant_id,
    )

    if exclude_id is not None:
        query = query.filter(
            PaymentGateway.id != exclude_id
        )

    return query.first() is not None


def create_gateway(
    db: Session,
    tenant_id: int,
    data: PaymentGatewayCreate,
    store_id: int | None = None,
):
    encrypted_secret = encrypt_secret(data.secret_key) if data.secret_key else data.secret_key
    encrypted_webhook_secret = (
        encrypt_secret(data.webhook_secret)
        if data.webhook_secret
        else data.webhook_secret
    )
    gateway = PaymentGateway(
        tenant_id=tenant_id,
        store_id=store_id if store_id is not None else getattr(data, "store_id", None),
        gateway_name=data.gateway_name,
        provider=getattr(data, "provider", None),
        merchant_id=data.merchant_id,
        api_key=data.api_key,
        secret_key=encrypted_secret,
        webhook_secret=encrypted_webhook_secret,
        environment=data.environment,
        status=data.status,
    )

    db.add(gateway)
    db.commit()
    db.refresh(gateway)

    return gateway


def get_gateway(
    db: Session,
    tenant_id: int,
    gateway_id: int,
):
    return (
        db.query(PaymentGateway)
        .filter(
            PaymentGateway.id == gateway_id,
            PaymentGateway.tenant_id == tenant_id,
        )
        .first()
    )


def list_gateways(
    db: Session,
    tenant_id: int,
    store_id: int | None = None,
):
    query = db.query(PaymentGateway).filter(
        PaymentGateway.tenant_id == tenant_id,
    )
    if store_id is not None:
        query = query.filter(PaymentGateway.store_id == store_id)
    return query.order_by(PaymentGateway.id.desc()).all()


def update_gateway(
    db: Session,
    tenant_id: int,
    gateway_id: int,
    data: PaymentGatewayUpdate,
):
    gateway = get_gateway(
        db,
        tenant_id,
        gateway_id,
    )

    if gateway is None:
        return None

    update_data = data.model_dump(
        exclude_unset=True,
        exclude_none=True,
    )

    if "secret_key" in update_data:
        update_data["api_secret"] = encrypt_secret(update_data.pop("secret_key"))
    elif "api_secret" in update_data:
        update_data["api_secret"] = encrypt_secret(update_data["api_secret"])

    if "webhook_secret" in update_data:
        update_data["webhook_secret"] = encrypt_secret(update_data["webhook_secret"])

    cfg = dict(gateway.config or {}) if isinstance(gateway.config, dict) else {}
    cfg_changed = False

    if "environment" in update_data:
        cfg["environment"] = str(update_data.pop("environment")).strip().upper()
        cfg_changed = True

    if "merchant_id" in update_data:
        m_id = update_data.pop("merchant_id")
        if "api_key" in update_data and update_data["api_key"] != m_id:
            cfg["api_key"] = update_data.pop("api_key")
            cfg_changed = True
        gateway.api_key = m_id
    elif "api_key" in update_data:
        new_api_key = update_data.pop("api_key")
        if gateway.api_key and new_api_key != gateway.api_key:
            cfg["api_key"] = new_api_key
            cfg_changed = True
        else:
            gateway.api_key = new_api_key

    if cfg_changed:
        gateway.config = cfg

    for key, value in update_data.items():
        setattr(gateway, key, value)

    db.commit()
    db.refresh(gateway)

    return gateway


def delete_gateway(
    db: Session,
    tenant_id: int,
    gateway_id: int,
):
    gateway = get_gateway(
        db,
        tenant_id,
        gateway_id,
    )

    if gateway is None:
        return None

    from app.models.payment import Settlement
    has_payments = db.query(Payment).filter(Payment.gateway_id == gateway_id, Payment.tenant_id == tenant_id).first()
    has_settlements = db.query(Settlement).filter(Settlement.gateway_id == gateway_id, Settlement.tenant_id == tenant_id).first()

    if has_payments or has_settlements:
        gateway.is_active = False
        db.commit()
        db.refresh(gateway)
        return gateway

    db.delete(gateway)
    db.commit()

    return gateway


def get_payment_for_split(
    db: Session,
    tenant_id: int,
    payment_id: int,
):
    return (
        db.query(Payment)
        .filter(
            Payment.id == payment_id,
            Payment.tenant_id == tenant_id,
        )
        .first()
    )


def create_payment_split(
    db: Session,
    tenant_id: int,
    data,
):
    payment = get_payment_for_split(
        db,
        tenant_id,
        data.transaction_id,
    )

    if payment is None:
        return None

    split = PaymentSplit(
        transaction_id=payment.id,
        payment_method=data.payment_method,
        amount=data.amount,
    )

    db.add(split)
    db.commit()
    db.refresh(split)

    return split


def list_payment_splits(
    db: Session,
    tenant_id: int,
):
    return (
        db.query(PaymentSplit)
        .join(
            Payment,
            Payment.id == PaymentSplit.payment_id,
        )
        .filter(
            Payment.tenant_id == tenant_id,
        )
        .order_by(PaymentSplit.id.desc())
        .all()
    )


def get_payment_split(
    db: Session,
    tenant_id: int,
    split_id: int,
):
    return (
        db.query(PaymentSplit)
        .join(
            Payment,
            Payment.id == PaymentSplit.payment_id,
        )
        .filter(
            PaymentSplit.id == split_id,
            Payment.tenant_id == tenant_id,
        )
        .first()
    )