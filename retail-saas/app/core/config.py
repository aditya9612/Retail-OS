from functools import lru_cache
from typing import List

from pydantic import field_validator
from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    model_config = SettingsConfigDict(
        env_file=".env",
        env_file_encoding="utf-8",
        extra="ignore",
    )

    APP_NAME: str = "Retail SaaS"
    APP_ENV: str = "development"
    DEBUG: bool = True
    SECRET_KEY: str = "change-me-generate-a-long-random-string"
    JWT_ALGORITHM: str = "HS256"
    ACCESS_TOKEN_EXPIRE_MINUTES: int = 30
    REFRESH_TOKEN_EXPIRE_DAYS: int = 7
    API_V1_PREFIX: str = "/api/v1"

    DATABASE_URL: str

    REDIS_URL: str = "redis://localhost:6379/0"
    CELERY_BROKER_URL: str = "redis://localhost:6379/1"
    CELERY_RESULT_BACKEND: str = "redis://localhost:6379/2"

    AWS_ACCESS_KEY_ID: str = ""
    AWS_SECRET_ACCESS_KEY: str = ""
    AWS_REGION: str = "ap-south-1"
    AWS_S3_BUCKET: str = "retail-saas-files"

    WHATSAPP_API_URL: str = "https://graph.facebook.com/v19.0"
    WHATSAPP_API_TOKEN: str = ""
    WHATSAPP_PHONE_NUMBER_ID: str = ""
    WHATSAPP_BUSINESS_ACCOUNT_ID: str = ""
    WHATSAPP_WEBHOOK_VERIFY_TOKEN: str = "retail_os_webhook_verify_token"
    WHATSAPP_APP_SECRET: str = ""
    APP_BASE_URL: str = "https://testing.myretailos.com"

    # Gemini GenAI configuration
    GEMINI_API_KEY: str = ""
    GEMINI_MODEL: str = "gemini-1.5-flash"
    GEMINI_API_URL: str = "https://generativelanguage.googleapis.com/v1beta"

    CORS_ORIGINS: List[str] = [
        "https://testing.myretailos.com",
        "https://retail-os.netlify.app",
        "http://localhost:3000",
        "http://localhost:5173",
        "http://localhost:5174",
    ]

    AUTH_LOGIN_MAX_ATTEMPTS: int = 5
    AUTH_LOGIN_RATE_LIMIT_SECONDS: int = 900

    AUTH_FORGOT_PASSWORD_MAX_REQUESTS: int = 3
    AUTH_FORGOT_PASSWORD_RATE_LIMIT_SECONDS: int = 900

    AUTH_OTP_MAX_ATTEMPTS: int = 5
    AUTH_OTP_TTL_SECONDS: int = 300

    AUTH_RESET_TOKEN_TTL_SECONDS: int = 600

    AUTH_EXPOSE_OTP_IN_DEVELOPMENT: bool = True
    # Development feature: fixed OTP for deterministic testing
    AUTH_FIXED_OTP_ENABLED: bool = False
    AUTH_FIXED_OTP: str = "123456"
    
    # SMS provider configuration (development defaults to mock; supports mock | twilio | exotel)
    SMS_PROVIDER: str = "mock"
    INVOICE_SMS_PROVIDER: str = "mock"
    TWILIO_ACCOUNT_SID: str = ""
    TWILIO_AUTH_TOKEN: str = ""
    TWILIO_FROM_NUMBER: str = ""
    TWILIO_MESSAGING_SERVICE_SID: str = ""
    SMS_API_KEY: str = ""
    SMS_API_SECRET: str = ""
    SMS_ACCOUNT_SID: str = ""
    SMS_SENDER_ID: str = ""
    SMS_BASE_URL: str = "https://api.in.exotel.com"
    SMS_DLT_ENTITY_ID: str = ""
    SMS_DLT_TEMPLATE_ID: str = ""
    SMS_OTP_DLT_TEMPLATE_ID: str = ""
    SMS_GENERAL_DLT_TEMPLATE_ID: str = ""
    SMS_ORDER_DLT_TEMPLATE_ID: str = ""
    SMS_PAYMENT_DLT_TEMPLATE_ID: str = ""
    SMS_DELIVERY_DLT_TEMPLATE_ID: str = ""
    SMS_RETURN_DLT_TEMPLATE_ID: str = ""
    SMS_KHATA_DLT_TEMPLATE_ID: str = ""
    SMS_PUBLIC_API_URL: str = ""
    SMS_STATUS_CALLBACK_TOKEN: str = ""
    SMS_AUTO_SEND_INVOICES: bool = False

    SAAS_UPI_VPA: str = "retailos@icici"
    SAAS_UPI_PAYEE_NAME: str = "RetailOS"
    SAAS_UPI_CHECKOUT_REUSE_WINDOW_SECONDS: int = 900

    # Razorpay Payment Gateway configuration
    RAZORPAY_KEY_ID: str = ""
    RAZORPAY_KEY_SECRET: str = ""
    RAZORPAY_WEBHOOK_SECRET: str = ""
    SAAS_SUBSCRIPTION_GRACE_PERIOD_DAYS: int = 7
    SAAS_INVOICE_ADVANCE_DAYS: int = 7

    # Initial Root Super Admin bootstrap configuration (loaded from .env / environment)
    SUPER_ADMIN_EMAIL: str = ""
    SUPER_ADMIN_NAME: str = "Platform Admin"
    SUPER_ADMIN_PHONE: str = ""
    SUPER_ADMIN_PIN: str = ""
    SUPER_ADMIN_PASSWORD: str = ""

    @field_validator("CORS_ORIGINS", mode="before")
    @classmethod
    def parse_cors(cls, v):
        if isinstance(v, str):
            import json

            try:
                return json.loads(v)
            except json.JSONDecodeError:
                return [
                    origin.strip()
                    for origin in v.split(",")
                ]

        return v


@lru_cache
def get_settings() -> Settings:
    return Settings()
