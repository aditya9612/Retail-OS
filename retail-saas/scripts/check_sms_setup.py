import sys
from pathlib import Path

PROJECT_ROOT = Path(__file__).resolve().parents[1]
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

from sqlalchemy import inspect, text

from app.core.config import get_settings
from app.core.database import engine
from app.core.redis_client import get_redis


def configured(value: str) -> bool:
    return bool(value and not value.strip().startswith("change-me"))


def main() -> int:
    settings = get_settings()
    callback_url = (settings.SMS_PUBLIC_API_URL or settings.APP_BASE_URL or "").strip()
    active_provider = (settings.INVOICE_SMS_PROVIDER or settings.SMS_PROVIDER or "mock").strip().lower()

    twilio_env_ok = bool(
        configured(settings.TWILIO_ACCOUNT_SID)
        and configured(settings.TWILIO_AUTH_TOKEN)
        and (configured(settings.TWILIO_FROM_NUMBER) or configured(settings.TWILIO_MESSAGING_SERVICE_SID))
    )
    exotel_env_ok = bool(
        configured(settings.SMS_API_KEY)
        and configured(settings.SMS_API_SECRET)
        and configured(settings.SMS_ACCOUNT_SID)
        and configured(settings.SMS_SENDER_ID)
    )

    redis_ok = False
    try:
        redis_ok = bool(get_redis().ping())
    except Exception:
        redis_ok = False

    inspector = inspect(engine)
    existing_tables = set(inspector.get_table_names())
    has_sms_messages = "sms_messages" in existing_tables
    has_sms_settings = "sms_settings" in existing_tables

    configured_db_rows = 0
    if has_sms_settings:
        with engine.connect() as connection:
            configured_db_rows = int(
                connection.execute(
                    text(
                        "SELECT COUNT(*) FROM sms_settings "
                        "WHERE is_enabled IS TRUE "
                        "AND ((twilio_account_sid IS NOT NULL AND twilio_auth_token IS NOT NULL) "
                        "OR (exotel_api_key IS NOT NULL AND exotel_api_secret IS NOT NULL AND exotel_account_sid IS NOT NULL))"
                    )
                ).scalar()
                or 0
            )

    provider_live = (
        active_provider in {"twilio", "exotel"}
        or twilio_env_ok
        or exotel_env_ok
        or configured_db_rows > 0
    )

    checks = {
        "Non-default SECRET_KEY": configured(settings.SECRET_KEY),
        "SMS_STATUS_CALLBACK_TOKEN (>=16 chars)": len((settings.SMS_STATUS_CALLBACK_TOKEN or "").strip()) >= 16,
        "Public HTTPS callback base URL": bool(callback_url.startswith("https://")),
        "Redis reachable": redis_ok,
        "Celery broker configured": configured(settings.CELERY_BROKER_URL),
        "Celery result backend configured": configured(settings.CELERY_RESULT_BACKEND),
        "Database table: sms_messages": has_sms_messages,
        "Database table: sms_settings": has_sms_settings,
        "Live SMS provider configured (Env or DB)": provider_live,
    }

    print("SMS setup check")
    print("===============")
    print(f"Active ENV provider: {active_provider} | Configured DB settings: {configured_db_rows}")
    for name, passed in checks.items():
        print(f"[{'PASS' if passed else 'FAIL'}] {name}")

    if not all(checks.values()):
        print("\nComplete the items marked FAIL before live production SMS traffic.")
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
