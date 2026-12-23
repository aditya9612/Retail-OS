"""SMS provider abstraction with mock, Twilio, and Exotel (Indian DLT) implementations.

The authentication SMS provider and invoice/transactional SMS provider are
configured independently so invoice testing does not change OTP delivery behavior.
"""

from abc import ABC, abstractmethod
import base64
import hashlib
import hmac
import re
from typing import Any, List, Optional, Tuple
from urllib.parse import quote

import httpx

from app.core.config import get_settings


class SMSProviderError(Exception):
    """A permanent provider rejection or configuration error."""


class SMSRetryableError(SMSProviderError):
    """A transient provider or network failure that may be retried."""


def normalize_sms_phone(phone_number: str) -> str:
    """Normalize a phone number to E.164 (defaulting 10-digit Indian mobile numbers to +91)."""
    value = (phone_number or "").strip()
    digits = re.sub(r"\D", "", value)
    if value.startswith("+") and 8 <= len(digits) <= 15:
        return f"+{digits}"
    if len(digits) == 10 and digits[0] in "6789":
        return f"+91{digits}"
    if len(digits) == 12 and digits.startswith("91"):
        return f"+{digits}"
    if len(digits) == 11 and digits.startswith("0") and digits[1] in "6789":
        return f"+91{digits[1:]}"
    raise SMSProviderError(
        "Recipient phone number must be E.164 or a valid Indian mobile number"
    )


def verify_twilio_signature(
    url: str,
    params: dict[str, str],
    signature: str,
    auth_token: str,
) -> bool:
    """Validate Twilio's X-Twilio-Signature header using HMAC-SHA1."""
    if not url or not signature or not auth_token:
        return False
    payload = url + "".join(f"{k}{params[k]}" for k in sorted(params.keys()))
    digest = hmac.new(
        auth_token.encode("utf-8"),
        payload.encode("utf-8"),
        hashlib.sha1,
    ).digest()
    expected = base64.b64encode(digest).decode("ascii")
    return hmac.compare_digest(expected, signature.strip())


class SMSProvider(ABC):
    """Abstract base class for SMS providers.

    Implementations must provide a :meth:`send_otp` method that delivers a
    plain‑text OTP to the given phone number for the specified purpose.
    The method should raise an exception on any failure (network error,
    invalid credentials, rate‑limit, etc.).
    """

    @abstractmethod
    def send_otp(self, phone_number: str, otp: str, purpose: str) -> None:
        """Send an OTP.

        Args:
            phone_number: Canonical phone number (e.g., ``"9876543210"``).
            otp: The plain‑text OTP that will be sent to the user.
            purpose: Logical purpose of the OTP (e.g., ``"mobile_login"``).
        """
        raise NotImplementedError

    @abstractmethod
    def send_message(
        self,
        phone_number: str,
        message: str,
        dlt_template_id: Optional[str] = None,
    ) -> dict[str, str]:
        """Send a text message and return provider message metadata."""
        raise NotImplementedError


class MockSMSProvider(SMSProvider):
    """In‑memory mock provider used for tests and development.

    It records each call in a class‑level list so that tests can inspect the
    sent messages without performing any external network activity.
    """

    # Stored as ``List[Tuple[phone_number, otp, purpose]]``
    _sent_messages: List[Tuple[str, str, str]] = []
    _sent_text_messages: List[Tuple[str, str]] = []

    def send_otp(self, phone_number: str, otp: str, purpose: str) -> None:
        # Record the call – no external side effects.
        self.__class__._sent_messages.append((phone_number, otp, purpose))

    def send_message(
        self,
        phone_number: str,
        message: str,
        dlt_template_id: Optional[str] = None,
    ) -> dict[str, str]:
        self.__class__._sent_text_messages.append((phone_number, message))
        return {
            "provider_message_id": f"mock-{len(self._sent_text_messages)}",
            "status": "queued",
        }

    @classmethod
    def get_sent_messages(cls) -> List[Tuple[str, str, str]]:
        """Return a copy of the recorded messages.

        Tests can clear the list via ``cls._sent_messages.clear()``.
        """
        return list(cls._sent_messages)

    @classmethod
    def clear_sent_messages(cls) -> None:
        cls._sent_messages.clear()
        cls._sent_text_messages.clear()

    @classmethod
    def get_sent_text_messages(cls) -> List[Tuple[str, str]]:
        return list(cls._sent_text_messages)


class TwilioSMSProvider(SMSProvider):
    """Twilio Programmable Messaging API client."""

    def __init__(self, config_overrides: Optional[dict[str, Any]] = None) -> None:
        self.settings = get_settings()
        self.overrides = config_overrides or {}

    def _cfg(self, key: str, default: str = "") -> str:
        val = self.overrides.get(key)
        if val is not None and str(val).strip():
            return str(val).strip()
        return str(getattr(self.settings, key, default) or default).strip()

    def _required_settings(self) -> tuple[str, str, str]:
        account_sid = self._cfg("TWILIO_ACCOUNT_SID")
        auth_token = self._cfg("TWILIO_AUTH_TOKEN")
        from_number = self._cfg("TWILIO_FROM_NUMBER")
        messaging_service_sid = self._cfg("TWILIO_MESSAGING_SERVICE_SID")
        if not account_sid or not auth_token:
            raise SMSProviderError(
                "Twilio SMS requires an account SID and auth token"
            )
        if not from_number and not messaging_service_sid:
            raise SMSProviderError(
                "Twilio SMS requires a sender phone number or messaging service SID"
            )
        return account_sid, auth_token, from_number or messaging_service_sid

    @staticmethod
    def _normalize_phone(phone_number: str) -> str:
        return normalize_sms_phone(phone_number)

    def send_otp(self, phone_number: str, otp: str, purpose: str) -> None:
        self.send_message(
            phone_number,
            f"Your Retail-OS verification code is {otp}.",
        )

    def send_message(
        self,
        phone_number: str,
        message: str,
        dlt_template_id: Optional[str] = None,
    ) -> dict[str, str]:
        account_sid, auth_token, _ = self._required_settings()
        from_number = self._cfg("TWILIO_FROM_NUMBER")
        messaging_service_sid = self._cfg("TWILIO_MESSAGING_SERVICE_SID")
        if messaging_service_sid and not messaging_service_sid.startswith("MG"):
            raise SMSProviderError(
                "TWILIO_MESSAGING_SERVICE_SID must start with 'MG' "
                "(SIDs starting with 'SK' are API Key SIDs, not Messaging Service SIDs)"
            )

        endpoint = (
            "https://api.twilio.com/2010-04-01/Accounts/"
            f"{quote(account_sid, safe='')}/Messages.json"
        )
        payload = {"To": self._normalize_phone(phone_number), "Body": message}
        if messaging_service_sid:
            payload["MessagingServiceSid"] = messaging_service_sid
        else:
            payload["From"] = from_number

        callback_token = self._cfg("SMS_STATUS_CALLBACK_TOKEN")
        if callback_token:
            if len(callback_token) < 16:
                raise SMSProviderError(
                    "SMS status callback token must contain at least 16 characters"
                )
            callback_base_url = (
                self._cfg("SMS_PUBLIC_API_URL")
                or self._cfg("APP_BASE_URL")
            ).strip()
            lower_cb = callback_base_url.lower()
            is_local_callback = (
                not callback_base_url
                or lower_cb.startswith("http://127.0.0.1")
                or lower_cb.startswith("http://localhost")
                or lower_cb.startswith("https://127.0.0.1")
                or lower_cb.startswith("https://localhost")
            )
            if not is_local_callback:
                api_prefix = self._cfg("API_V1_PREFIX", "/api/v1")
                callback_url = (
                    f"{callback_base_url.rstrip('/')}"
                    f"{api_prefix}/sms/twilio/status"
                    f"?token={quote(callback_token, safe='')}"
                )
                payload["StatusCallback"] = callback_url

        try:
            response = httpx.post(
                endpoint,
                data=payload,
                auth=(account_sid, auth_token),
                timeout=15,
            )
        except httpx.TimeoutException as exc:
            raise SMSRetryableError("Twilio SMS request timed out") from exc
        except httpx.RequestError as exc:
            raise SMSRetryableError("Could not connect to Twilio SMS API") from exc

        if response.status_code == 429 or response.status_code >= 500:
            raise SMSRetryableError(
                f"Twilio SMS temporary error (HTTP {response.status_code})"
            )
        if response.status_code >= 400:
            try:
                details = response.json().get("message")
            except (ValueError, AttributeError):
                details = None
            raise SMSProviderError(
                details or f"Twilio rejected the SMS request (HTTP {response.status_code})"
            )

        try:
            sms_message = response.json()
            message_id = sms_message["sid"]
            provider_status = str(sms_message.get("status", "queued")).lower()
        except (ValueError, KeyError, TypeError) as exc:
            raise SMSRetryableError("Twilio returned an invalid SMS response") from exc
        if provider_status not in {
            "accepted",
            "queued",
            "sending",
            "sent",
            "delivered",
            "failed",
            "undelivered",
            "canceled",
        }:
            raise SMSProviderError(
                f"Twilio returned an unsupported SMS status: {provider_status}"
            )

        return {
            "provider_message_id": str(message_id),
            "status": provider_status,
        }


class ExotelSMSProvider(SMSProvider):
    """Exotel SMS API client with Indian DLT (Entity ID & Template ID) support."""

    def __init__(self, config_overrides: Optional[dict[str, Any]] = None) -> None:
        self.settings = get_settings()
        self.overrides = config_overrides or {}

    def _cfg(self, key: str, default: str = "") -> str:
        val = self.overrides.get(key)
        if val is not None and str(val).strip():
            return str(val).strip()
        return str(getattr(self.settings, key, default) or default).strip()

    def _required_settings(self) -> tuple[str, str, str, str, str]:
        api_key = self._cfg("SMS_API_KEY")
        api_secret = self._cfg("SMS_API_SECRET")
        account_sid = self._cfg("SMS_ACCOUNT_SID")
        sender_id = self._cfg("SMS_SENDER_ID")
        base_url = self._cfg("SMS_BASE_URL", "https://api.in.exotel.com").rstrip("/")
        if not api_key or not api_secret or not account_sid:
            raise SMSProviderError(
                "Exotel SMS requires SMS_API_KEY, SMS_API_SECRET, and SMS_ACCOUNT_SID"
            )
        if not sender_id:
            raise SMSProviderError("Exotel SMS requires a registered SMS_SENDER_ID")
        return api_key, api_secret, account_sid, sender_id, base_url

    def send_otp(self, phone_number: str, otp: str, purpose: str) -> None:
        otp_template = self._cfg("SMS_OTP_DLT_TEMPLATE_ID") or None
        self.send_message(
            phone_number,
            f"Your Retail-OS verification code is {otp}.",
            dlt_template_id=otp_template,
        )

    def send_message(
        self,
        phone_number: str,
        message: str,
        dlt_template_id: Optional[str] = None,
    ) -> dict[str, str]:
        api_key, api_secret, account_sid, sender_id, base_url = self._required_settings()
        endpoint = f"{base_url}/v1/Accounts/{quote(account_sid, safe='')}/Sms/send.json"

        payload: dict[str, str] = {
            "From": sender_id,
            "To": normalize_sms_phone(phone_number),
            "Body": message,
        }

        entity_id = self._cfg("SMS_DLT_ENTITY_ID")
        template_id = (dlt_template_id or "").strip() or self._cfg("SMS_DLT_TEMPLATE_ID")
        if entity_id:
            payload["DltEntityId"] = entity_id
        if template_id:
            payload["DltTemplateId"] = template_id

        callback_token = self._cfg("SMS_STATUS_CALLBACK_TOKEN")
        if callback_token:
            if len(callback_token) < 16:
                raise SMSProviderError(
                    "SMS status callback token must contain at least 16 characters"
                )
            callback_base_url = (
                self._cfg("SMS_PUBLIC_API_URL")
                or self._cfg("APP_BASE_URL")
            )
            api_prefix = self._cfg("API_V1_PREFIX", "/api/v1")
            payload["StatusCallback"] = (
                f"{callback_base_url.rstrip('/')}"
                f"{api_prefix}/sms/exotel/status"
                f"?token={quote(callback_token, safe='')}"
            )

        try:
            response = httpx.post(
                endpoint,
                data=payload,
                auth=(api_key, api_secret),
                timeout=15,
            )
        except httpx.TimeoutException as exc:
            raise SMSRetryableError("Exotel SMS request timed out") from exc
        except httpx.RequestError as exc:
            raise SMSRetryableError("Could not connect to Exotel SMS API") from exc

        if response.status_code == 429 or response.status_code >= 500:
            raise SMSRetryableError(
                f"Exotel SMS temporary error (HTTP {response.status_code})"
            )
        if response.status_code >= 400:
            details = None
            try:
                body = response.json()
                details = (body.get("RestException") or {}).get("Message") or body.get("message")
            except (ValueError, AttributeError):
                details = None
            raise SMSProviderError(
                details or f"Exotel rejected the SMS request (HTTP {response.status_code})"
            )

        try:
            data = response.json()
            sms_obj = data.get("SMSMessage") or data
            message_id = sms_obj["Sid"]
            raw_status = str(sms_obj.get("Status", "queued")).lower()
        except (ValueError, KeyError, TypeError) as exc:
            raise SMSRetryableError("Exotel returned an invalid SMS response") from exc

        status_map = {
            "queued": "queued",
            "submitted": "queued",
            "sending": "sending",
            "sent": "sent",
            "delivered": "delivered",
            "failed": "failed",
            "failed-dnd": "failed",
            "dnd": "failed",
        }
        mapped_status = status_map.get(raw_status, "queued")
        return {
            "provider_message_id": str(message_id),
            "status": mapped_status,
        }


def get_sms_provider(
    provider_name: str | None = None,
    config_overrides: Optional[dict[str, Any]] = None,
) -> SMSProvider:
    """Factory that returns the configured SMS provider.

    ``provider_name`` can override ``SMS_PROVIDER`` for independent invoice
    SMS configuration.
    """
    settings = get_settings()
    selected_provider = (provider_name or settings.SMS_PROVIDER).lower()
    if selected_provider == "mock":
        return MockSMSProvider()
    if selected_provider == "twilio":
        return TwilioSMSProvider(config_overrides=config_overrides)
    if selected_provider == "exotel":
        return ExotelSMSProvider(config_overrides=config_overrides)
    raise SMSProviderError(
        f"SMS provider '{selected_provider}' is not implemented"
    )
