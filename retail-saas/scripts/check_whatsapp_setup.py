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

    env_meta_ok = bool(
        configured(settings.WHATSAPP_API_TOKEN)
        and configured(settings.WHATSAPP_PHONE_NUMBER_ID)
    )
    app_secret_ok = configured(settings.WHATSAPP_APP_SECRET)
    verify_token_env_ok = configured(settings.WHATSAPP_WEBHOOK_VERIFY_TOKEN)
    public_url_ok = configured(settings.APP_BASE_URL) and settings.APP_BASE_URL.startswith("https://")

    redis_ok = False
    try:
        redis_ok = bool(get_redis().ping())
    except Exception:
        redis_ok = False

    inspector = inspect(engine)
    existing_tables = set(inspector.get_table_names())
    has_settings = "whatsapp_settings" in existing_tables
    has_logs = "whatsapp_logs" in existing_tables
    has_followups = "khata_followups" in existing_tables

    configured_db_rows = 0
    encrypted_db_tokens = 0
    plaintext_db_tokens = 0
    db_verify_tokens = 0
    if has_settings:
        with engine.connect() as connection:
            configured_db_rows = int(
                connection.execute(
                    text(
                        "SELECT COUNT(*) FROM whatsapp_settings "
                        "WHERE is_enabled IS TRUE "
                        "AND phone_number_id IS NOT NULL AND phone_number_id <> '' "
                        "AND access_token IS NOT NULL AND access_token <> ''"
                    )
                ).scalar()
                or 0
            )
            encrypted_db_tokens = int(
                connection.execute(
                    text(
                        "SELECT COUNT(*) FROM whatsapp_settings "
                        "WHERE access_token IS NOT NULL AND access_token LIKE 'enc:v1:%'"
                    )
                ).scalar()
                or 0
            )
            plaintext_db_tokens = int(
                connection.execute(
                    text(
                        "SELECT COUNT(*) FROM whatsapp_settings "
                        "WHERE access_token IS NOT NULL AND access_token <> '' "
                        "AND access_token NOT LIKE 'enc:v1:%'"
                    )
                ).scalar()
                or 0
            )
            db_verify_tokens = int(
                connection.execute(
                    text(
                        "SELECT COUNT(*) FROM whatsapp_settings "
                        "WHERE is_enabled IS TRUE "
                        "AND webhook_verify_token IS NOT NULL AND webhook_verify_token <> ''"
                    )
                ).scalar()
                or 0
            )

    provider_live = env_meta_ok or configured_db_rows > 0
    verify_token_ok = verify_token_env_ok or db_verify_tokens > 0

    checks = {
        "Non-default SECRET_KEY": configured(settings.SECRET_KEY),
        "Meta Cloud API credentials configured (Env or DB)": provider_live,
        "WhatsApp App Secret (HMAC signature check)": app_secret_ok,
        "Webhook verify token configured (Env or DB)": verify_token_ok,
        "Public HTTPS APP_BASE_URL for webhooks & PDF links": public_url_ok,
        "No unencrypted active DB access tokens": plaintext_db_tokens == 0,
        "Redis reachable (Celery queue & rate limits)": redis_ok,
        "Celery broker configured": configured(settings.CELERY_BROKER_URL),
        "Celery result backend configured": configured(settings.CELERY_RESULT_BACKEND),
        "Database table: whatsapp_settings": has_settings,
        "Database table: whatsapp_logs": has_logs,
        "Database table: khata_followups": has_followups,
    }

    print("WhatsApp setup check")
    print("====================")
    print(
        f"Env Meta keys: {env_meta_ok} | Active DB rows: {configured_db_rows} | "
        f"Encrypted tokens: {encrypted_db_tokens} | Plaintext tokens: {plaintext_db_tokens} | "
        f"Optional Gemini AI OCR: {configured(settings.GEMINI_API_KEY)}"
    )
    for name, passed in checks.items():
        print(f"[{'PASS' if passed else 'FAIL'}] {name}")

    if not all(checks.values()):
        print("\nComplete the items marked FAIL before live production WhatsApp traffic.")
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
