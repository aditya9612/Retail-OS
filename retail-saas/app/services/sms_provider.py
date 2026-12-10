"""SMS provider abstraction with mock and Twilio implementations.

The authentication SMS provider and invoice SMS provider are configured
independently so invoice testing does not change OTP delivery behavior.
"""

from abc import ABC, abstractmethod
import re
from typing import List, Tuple
from urllib.parse import quote

import httpx

from app.core.config import get_settings


class SMSProviderError(Exception):
    """A permanent provider rejection or configuration error."""


class SMSRetryableError(SMSProviderError):
    """A transient provider or network failure that may be retried."""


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

    def __init__(self) -> None:
        self.settings = get_settings()

    def _required_settings(self) -> tuple[str, str, str]:
        account_sid = self.settings.TWILIO_ACCOUNT_SID.strip()
        auth_token = self.settings.TWILIO_AUTH_TOKEN.strip()
        from_number = self.settings.TWILIO_FROM_NUMBER.strip()
        messaging_service_sid = self.settings.TWILIO_MESSAGING_SERVICE_SID.strip()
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
        value = phone_number.strip()
        digits = re.sub(r"\D", "", value)
        if value.startswith("+") and 8 <= len(digits) <= 15:
            return f"+{digits}"
        if len(digits) == 10 and digits[0] in "6789":
            return f"+91{digits}"
        if len(digits) == 12 and digits.startswith("91"):
            return f"+{digits}"
        if len(digits) == 11 and digits.startswith("0"):
            return f"+91{digits[1:]}"
        raise SMSProviderError(
            "Recipient phone number must be E.164 or a valid Indian mobile number"
        )

    def send_otp(self, phone_number: str, otp: str, purpose: str) -> None:
        self.send_message(
            phone_number,
            f"Your Retail-OS verification code is {otp}.",
        )

    def send_message(
        self,
        phone_number: str,
        message: str,
    ) -> dict[str, str]:
        account_sid, auth_token, sender = self._required_settings()
        endpoint = (
            "https://api.twilio.com/2010-04-01/Accounts/"
            f"{quote(account_sid, safe='')}/Messages.json"
        )
        payload = {"To": self._normalize_phone(phone_number), "Body": message}
        if self.settings.TWILIO_MESSAGING_SERVICE_SID.strip():
            payload["MessagingServiceSid"] = sender
        else:
            payload["From"] = sender

        callback_token = self.settings.SMS_STATUS_CALLBACK_TOKEN.strip()
        if callback_token:
            if len(callback_token) < 16:
                raise SMSProviderError(
                    "SMS status callback token must contain at least 16 characters"
                )
            callback_base_url = (
                self.settings.SMS_PUBLIC_API_URL.strip()
                or self.settings.APP_BASE_URL.strip()
            )
            callback_url = (
                f"{callback_base_url.rstrip('/')}"
                f"{self.settings.API_V1_PREFIX}/sms/twilio/status"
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


def get_sms_provider(provider_name: str | None = None) -> SMSProvider:
    """Factory that returns the configured SMS provider.

    ``provider_name`` can override ``SMS_PROVIDER`` for independent invoice
    SMS configuration.
    """
    settings = get_settings()
    selected_provider = (provider_name or settings.SMS_PROVIDER).lower()
    if selected_provider == "mock":
        return MockSMSProvider()
    if selected_provider == "twilio":
        return TwilioSMSProvider()
    raise SMSProviderError(
        f"SMS provider '{selected_provider}' is not implemented"
    )
