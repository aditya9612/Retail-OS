import sys
from pathlib import Path

PROJECT_ROOT = Path(__file__).resolve().parents[1]
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

from sqlalchemy import text

from app.core.config import get_settings
from app.core.database import engine


def configured(value: str) -> bool:
    return bool(value and not value.strip().startswith("change-me"))


def main() -> int:
    settings = get_settings()

    checks = {
        "WhatsApp API token": configured(settings.WHATSAPP_API_TOKEN),
        "WhatsApp Phone Number ID": configured(settings.WHATSAPP_PHONE_NUMBER_ID),
        "WhatsApp App Secret": configured(settings.WHATSAPP_APP_SECRET),
        "Webhook verify token": configured(settings.WHATSAPP_WEBHOOK_VERIFY_TOKEN),
        "Public APP_BASE_URL": configured(settings.APP_BASE_URL) and settings.APP_BASE_URL.startswith("https://"),
        "Gemini API key": configured(settings.GEMINI_API_KEY),
        "Celery broker": configured(settings.CELERY_BROKER_URL),
        "Celery result backend": configured(settings.CELERY_RESULT_BACKEND),
    }

    with engine.connect() as connection:
        tables = {
            "whatsapp_settings": connection.execute(
                text("SELECT COUNT(*) FROM information_schema.tables WHERE table_schema = DATABASE() AND table_name = 'whatsapp_settings'")
            ).scalar(),
            "whatsapp_logs": connection.execute(
                text("SELECT COUNT(*) FROM information_schema.tables WHERE table_schema = DATABASE() AND table_name = 'whatsapp_logs'")
            ).scalar(),
            "khata_followups": connection.execute(
                text("SELECT COUNT(*) FROM information_schema.tables WHERE table_schema = DATABASE() AND table_name = 'khata_followups'")
            ).scalar(),
        }
        configured_settings = connection.execute(
            text(
                "SELECT COUNT(*) FROM whatsapp_settings "
                "WHERE phone_number_id IS NOT NULL "
                "AND access_token IS NOT NULL "
            )
        ).scalar()

    print("WhatsApp setup check")
    print("====================")
    for name, passed in checks.items():
        print(f"[{'PASS' if passed else 'FAIL'}] {name}")

    for name, count in tables.items():
        print(f"[{'PASS' if count else 'FAIL'}] Database table: {name}")

    print(f"[{'PASS' if configured_settings else 'FAIL'}] Tenant/store WhatsApp credentials configured: {configured_settings}")

    missing = [name for name, passed in checks.items() if not passed]
    if missing or not all(tables.values()) or not configured_settings:
        print("\nComplete the external/setup items marked FAIL before production testing.")
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
