import sys
from pathlib import Path

PROJECT_ROOT = Path(__file__).resolve().parents[1]
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

from sqlalchemy import inspect, text

from app.core.config import get_settings
from app.core.database import engine
from app.core.redis_client import get_redis


def configured(value: str | None) -> bool:
    return bool(value and not str(value).strip().startswith("change-me"))


def main() -> int:
    settings = get_settings()
    callback_url = (settings.APP_BASE_URL or "").strip()

    razorpay_env_ok = bool(
        configured(settings.RAZORPAY_KEY_ID)
        and configured(settings.RAZORPAY_KEY_SECRET)
        and configured(settings.RAZORPAY_WEBHOOK_SECRET)
    )

    redis_ok = False
    try:
        redis_ok = bool(get_redis().ping())
    except Exception:
        redis_ok = False

    inspector = inspect(engine)
    existing_tables = set(inspector.get_table_names())
    has_payments = "payments" in existing_tables
    has_gateways = "payment_gateways" in existing_tables
    has_webhook_logs = "payment_webhook_logs" in existing_tables
    has_refunds = "refunds" in existing_tables

    active_db_gateways = 0
    encrypted_db_secrets = 0
    plaintext_db_secrets = 0
    if has_gateways:
        with engine.connect() as connection:
            active_db_gateways = int(
                connection.execute(
                    text("SELECT COUNT(*) FROM payment_gateways WHERE is_active IS TRUE")
                ).scalar()
                or 0
            )
            encrypted_db_secrets = int(
                connection.execute(
                    text(
                        "SELECT COUNT(*) FROM payment_gateways "
                        "WHERE is_active IS TRUE "
                        "AND ((api_secret IS NOT NULL AND api_secret LIKE 'enc:v1:%') "
                        "OR (webhook_secret IS NOT NULL AND webhook_secret LIKE 'enc:v1:%'))"
                    )
                ).scalar()
                or 0
            )
            plaintext_db_secrets = int(
                connection.execute(
                    text(
                        "SELECT COUNT(*) FROM payment_gateways "
                        "WHERE is_active IS TRUE "
                        "AND ((api_secret IS NOT NULL AND api_secret <> '' AND api_secret NOT LIKE 'enc:v1:%') "
                        "OR (webhook_secret IS NOT NULL AND webhook_secret <> '' AND webhook_secret NOT LIKE 'enc:v1:%'))"
                    )
                ).scalar()
                or 0
            )

    gateway_configured = razorpay_env_ok or active_db_gateways > 0

    checks = {
        "Non-default SECRET_KEY": configured(settings.SECRET_KEY),
        "Public HTTPS APP_BASE_URL for gateway webhooks": bool(callback_url.startswith("https://")),
        "Database table: payments": has_payments,
        "Database table: payment_gateways": has_gateways,
        "Database table: payment_webhook_logs": has_webhook_logs,
        "Database table: refunds": has_refunds,
        "Live payment gateway configured (Razorpay .env or active DB gateway)": gateway_configured,
        "No unencrypted active DB gateway secrets": plaintext_db_secrets == 0,
        "Redis reachable (rate limits & background notifications)": redis_ok,
    }

    print("Payments setup check")
    print("====================")
    print(
        f"Razorpay .env keys set: {razorpay_env_ok} | "
        f"Active DB gateways: {active_db_gateways} | "
        f"Encrypted secret rows: {encrypted_db_secrets} | "
        f"Plaintext secret rows: {plaintext_db_secrets}"
    )
    for name, passed in checks.items():
        print(f"[{'PASS' if passed else 'FAIL'}] {name}")

    if not all(checks.values()):
        print("\nComplete the items marked FAIL before live production payment traffic.")
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
