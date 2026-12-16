
from typing import Any, Optional
from pydantic import BaseModel, ConfigDict, EmailStr, Field, field_validator, model_validator
import re

from app.schemas.category import CategoryTemplateType
from app.utils.phone import normalize_phone_number
from app.utils.validators import validate_email_address
from typing import Any, Optional, Literal

EMAIL_PATTERN = re.compile(
    r"^[A-Za-z0-9.!#$%&'*+/=?^_`{|}~-]+@[A-Za-z0-9-]+(?:\.[A-Za-z0-9-]+)+$"
)


def normalize_email(value: str) -> str:
    return validate_email_address(value, field_name="Email address", required=True)


def validate_password_value(value: str) -> str:
    if not value:
        raise ValueError("Password is required")
    if len(value) < 6:
        raise ValueError("Password must be at least 6 characters")
    if len(value) > 128:
        raise ValueError("Password must not exceed 128 characters")
    return value


class RegisterRequest(BaseModel):
    model_config = ConfigDict(str_strip_whitespace=True, populate_by_name=True)

    tenant_name: str = Field(..., min_length=2, max_length=255, description="Tenant/Store name")
    domain: str = Field(..., min_length=2, max_length=255, description="Tenant unique domain identifier")
    email: EmailStr = Field(..., description="Administrator/Owner email address")
    admin_name: str = Field(..., min_length=2, max_length=255, description="Administrator/Owner full name")
    password: str = Field(..., min_length=6, max_length=128, description="Administrator/Owner password")
    phone: str | None = Field(default=None, min_length=10, max_length=15, pattern=r"^(?:\+91|91|0)?[6-9]\d{9}$", description="Administrator/Owner phone number")
    plan_id: int | None = Field(default=None, description="Optional subscription plan ID")
    plan_code: str | None = Field(default=None, max_length=50, description="Optional subscription plan code")
    seed_default_categories: bool = Field(
        default=True,
        description="Automatically seed default retail categories and subcategories for the new tenant",
    )
    category_templates: Optional[list[CategoryTemplateType]] = Field(
        default=None,
        description="Optional default category templates to seed (defaults to all templates when omitted)",
    )

    # Store Owner aliases
    store_name: Optional[str] = Field(default=None, max_length=255)
    owner_name: Optional[str] = Field(default=None, max_length=255)
    owner_email: Optional[EmailStr] = None
    owner_phone: Optional[str] = Field(default=None, min_length=10, max_length=15, pattern=r"^(?:\+91|91|0)?[6-9]\d{9}$")

    @model_validator(mode="before")
    @classmethod
    def populate_store_owner_aliases(cls, data: Any) -> Any:
        if isinstance(data, dict):
            if not data.get("tenant_name") and data.get("store_name"):
                data["tenant_name"] = data["store_name"]
            if not data.get("admin_name") and data.get("owner_name"):
                data["admin_name"] = data["owner_name"]
            if not data.get("email") and data.get("owner_email"):
                data["email"] = data["owner_email"]
            if not data.get("phone") and data.get("owner_phone"):
                data["phone"] = data["owner_phone"]
        return data

    @field_validator("email")
    @classmethod
    def validate_email(cls, value: str) -> str:
        return normalize_email(value)

    @field_validator("password")
    @classmethod
    def validate_password(cls, value: str) -> str:
        return validate_password_value(value)

    @field_validator("domain")
    @classmethod
    def validate_domain(cls, value: str) -> str:
        val = value.strip().lower()
        if not re.match(r"^[a-z0-9-]+$", val):
            raise ValueError("Domain must contain only lowercase alphanumeric characters and hyphens")
        return val

    @field_validator("phone")
    @classmethod
    def validate_phone(cls, value: Optional[str]) -> Optional[str]:
        if value is None:
            return None
        value = str(value).strip()
        if not value:
            return None
        return normalize_phone_number(value)

    @field_validator("owner_phone")
    @classmethod
    def validate_owner_phone(cls, value: Optional[str]) -> Optional[str]:
        if value is None:
            return None
        value = str(value).strip()
        if not value:
            return None
        return normalize_phone_number(value)


class RegisterResponse(BaseModel):
    message: str = "Tenant registered"
    user_id: int
    tenant_id: int


class LoginRequest(BaseModel):
    model_config = ConfigDict(str_strip_whitespace=True)

    email: EmailStr
    password: str = Field(..., min_length=1, max_length=128)

    @field_validator("email")
    @classmethod
    def validate_email(cls, value: str) -> str:
        return normalize_email(value)

    @field_validator("password")
    @classmethod
    def validate_password(cls, value: str) -> str:
        return validate_password_value(value)


class RefreshRequest(BaseModel):
    model_config = ConfigDict(str_strip_whitespace=True)

    refresh_token: str

    @field_validator("refresh_token")
    @classmethod
    def validate_refresh_token(cls, value: str) -> str:
        value = value.strip()
        if not value:
            raise ValueError("Refresh token is required")
        return value


class TokenResponse(BaseModel):
    model_config = ConfigDict(str_strip_whitespace=True)

    access_token: str = Field(..., description="JWT access token", examples=["eyJhbGciOiJIUzI1NiIsInR5cCI6IkpXVCJ9..."])
    refresh_token: str = Field(..., description="JWT refresh token", examples=["eyJhbGciOiJIUzI1NiIsInR5cCI6IkpXVCJ9..."])
    token_type: str = Field("bearer", description="Authorization scheme", examples=["bearer"])


class AuthMessageResponse(BaseModel):
    model_config = ConfigDict(str_strip_whitespace=True)

    success: bool = Field(default=True, description="Whether the operation succeeded", examples=[True])
    message: str = Field(..., description="Status message", examples=["Operation completed successfully."])


class OTPRequestResponse(BaseModel):
    model_config = ConfigDict(str_strip_whitespace=True)

    success: bool = Field(default=True, description="Whether the request was processed", examples=[True])
    message: str = Field(..., description="Status message", examples=["If the account exists, an OTP has been sent."])
    expires_in: int = Field(default=300, description="OTP validity lifetime in seconds", examples=[300])


class OTPVerifyResponse(BaseModel):
    model_config = ConfigDict(str_strip_whitespace=True)

    success: bool = Field(default=True, description="Whether OTP verification succeeded", examples=[True])
    message: str = Field(..., description="Status message", examples=["OTP verified successfully."])
    reset_token: str = Field(..., description="Single-use reset authorization token", examples=["vN8pZk2xL9mQ4w_SampleToken123"])
    expires_in: int = Field(default=600, description="Token validity lifetime in seconds", examples=[600])


PINResetVerifyResponse = OTPVerifyResponse


class PasswordResetOTPVerifiedResponse(BaseModel):

    model_config = ConfigDict(str_strip_whitespace=True)

    success: bool = True
    message: str
    expires_in: int = Field(default=600, description="Reset authorization lifetime in seconds")


class ForgotPasswordRequest(BaseModel):
    model_config = ConfigDict(str_strip_whitespace=True)

    email: EmailStr = Field(..., description="Registered account email", examples=["owner@example.com"])

    @field_validator("email")
    @classmethod
    def validate_email(cls, value: str) -> str:
        return normalize_email(value)


class VerifyOTPRequest(BaseModel):
    model_config = ConfigDict(str_strip_whitespace=True)

    email: EmailStr = Field(..., description="Registered account email", examples=["owner@example.com"])
    otp: str = Field(..., min_length=6, max_length=6, description="6-digit OTP code", examples=["123456"])

    @field_validator("email")
    @classmethod
    def validate_email(cls, value: str) -> str:
        return normalize_email(value)

    @field_validator("otp")
    @classmethod
    def validate_otp(cls, value: str) -> str:
        if not value.isdigit():
            raise ValueError("OTP must contain only digits")
        return value


class ResetPasswordRequest(BaseModel):
    model_config = ConfigDict(str_strip_whitespace=True, extra="forbid")

    new_password: str = Field(..., description="New account password (min 6 chars)", examples=["NewSecurePass@123"])
    confirm_password: str = Field(
        ...,
        description="Must match the new account password",
        examples=["NewSecurePass@123"],
    )

    @field_validator("new_password")
    @classmethod
    def validate_new_password(cls, value: str) -> str:
        return validate_password_value(value)

    @field_validator("confirm_password")
    @classmethod
    def validate_confirm_password(cls, value: str) -> str:
        return validate_password_value(value)

    @model_validator(mode="after")
    def passwords_must_match(self):
        if self.new_password != self.confirm_password:
            raise ValueError("New password and confirm password must match")
        return self


class ChangePasswordRequest(BaseModel):
    model_config = ConfigDict(str_strip_whitespace=True)

    old_password: str = Field(..., description="Current account password", examples=["CurrentPass@123"])
    new_password: str = Field(..., description="New account password", examples=["NewSecurePass@123"])
    confirm_password: str = Field(..., description="Confirm new account password", examples=["NewSecurePass@123"])

    @field_validator("old_password")
    @classmethod
    def validate_old_password(cls, value: str) -> str:
        if not value:
            raise ValueError("Current password is required")
        return value

    @field_validator("new_password")
    @classmethod
    def validate_new_password(cls, value: str) -> str:
        return validate_password_value(value)

    @field_validator("confirm_password")
    @classmethod
    def validate_confirm_password(cls, value: str) -> str:
        if not value:
            raise ValueError("Confirm password is required")
        return value


class MobileOTPRequestSchema(BaseModel):

    model_config = ConfigDict(str_strip_whitespace=True)

    phone: str = Field(..., min_length=10, max_length=15, pattern=r"^(?:\+91|91|0)?[6-9]\d{9}$", description="Mobile phone number (Indian 10-digit format)", examples=["9876543210"])

    @field_validator("phone")
    @classmethod
    def validate_phone(cls, value: str) -> str:
        value = value.strip()
        if not value:
            raise ValueError("Phone number is required")
        return normalize_phone_number(value)


class MobileOTPVerifySchema(BaseModel):

    model_config = ConfigDict(str_strip_whitespace=True)

    phone: str = Field(..., min_length=10, max_length=15, pattern=r"^(?:\+91|91|0)?[6-9]\d{9}$", description="Mobile phone number (Indian 10-digit format)", examples=["9876543210"])
    otp: str = Field(..., min_length=6, max_length=6, description="6-digit OTP code", examples=["123456"])

    @field_validator("phone")
    @classmethod
    def validate_phone(cls, value: str) -> str:
        value = value.strip()
        if not value:
            raise ValueError("Phone number is required")
        return normalize_phone_number(value)

    @field_validator("otp")
    @classmethod
    def validate_otp(cls, value: str) -> str:
        if not value.isdigit():
            raise ValueError("OTP must contain only digits")
        return value


class MobilePINLoginRequest(BaseModel):

    model_config = ConfigDict(str_strip_whitespace=True)

    phone: str = Field(..., min_length=10, max_length=15, pattern=r"^(?:\+91|91|0)?[6-9]\d{9}$", description="Mobile phone number (Indian 10-digit format)", examples=["9876543210"])
    pin: str = Field(..., min_length=4, max_length=4, description="4-digit security PIN", examples=["1234"])

    @field_validator("phone")
    @classmethod
    def validate_phone(cls, value: str) -> str:
        value = value.strip()
        if not value:
            raise ValueError("Phone number is required")
        return normalize_phone_number(value)

    @field_validator("pin")
    @classmethod
    def validate_pin(cls, value: str) -> str:
        val = str(value).strip()
        if len(val) != 4 or not val.isdigit():
            raise ValueError("PIN must be exactly 4 digits")
        return val


MobilePinLoginRequest = MobilePINLoginRequest


class PINSetupRequest(BaseModel):
    

    model_config = ConfigDict(str_strip_whitespace=True)

    pin: str = Field(..., min_length=4, max_length=4, description="4-digit security PIN", examples=["1234"])

    @field_validator("pin")
    @classmethod
    def validate_pin(cls, value: str) -> str:
        val = str(value).strip()
        if len(val) != 4 or not val.isdigit():
            raise ValueError("PIN must be exactly 4 digits")
        return val


class PINChangeRequest(BaseModel):
    

    model_config = ConfigDict(str_strip_whitespace=True)

    current_pin: str = Field(..., min_length=4, max_length=4, description="Current 4-digit security PIN", examples=["1234"])
    new_pin: str = Field(..., min_length=4, max_length=4, description="New 4-digit security PIN", examples=["5678"])

    @field_validator("current_pin")
    @classmethod
    def validate_current_pin(cls, value: str) -> str:
        val = str(value).strip()
        if len(val) != 4 or not val.isdigit():
            raise ValueError("Current PIN must be exactly 4 digits")
        return val

    @field_validator("new_pin")
    @classmethod
    def validate_new_pin(cls, value: str) -> str:
        val = str(value).strip()
        if len(val) != 4 or not val.isdigit():
            raise ValueError("New PIN must be exactly 4 digits")
        return val


class PINResetRequestSchema(BaseModel):
   

    model_config = ConfigDict(str_strip_whitespace=True)

    phone: str = Field(..., min_length=10, max_length=15, pattern=r"^(?:\+91|91|0)?[6-9]\d{9}$", description="Mobile phone number (Indian 10-digit format)", examples=["9876543210"])

    @field_validator("phone")
    @classmethod
    def validate_phone(cls, value: str) -> str:
        value = value.strip()
        if not value:
            raise ValueError("Phone number is required")
        return normalize_phone_number(value)


class PINResetVerifySchema(BaseModel):
    

    model_config = ConfigDict(str_strip_whitespace=True)

    phone: str = Field(..., min_length=10, max_length=15, pattern=r"^(?:\+91|91|0)?[6-9]\d{9}$", description="Mobile phone number (Indian 10-digit format)", examples=["9876543210"])
    otp: str = Field(..., min_length=6, max_length=6, description="6-digit OTP code", examples=["123456"])

    @field_validator("phone")
    @classmethod
    def validate_phone(cls, value: str) -> str:
        value = value.strip()
        if not value:
            raise ValueError("Phone number is required")
        return normalize_phone_number(value)

    @field_validator("otp")
    @classmethod
    def validate_otp(cls, value: str) -> str:
        if not value.isdigit():
            raise ValueError("OTP must contain only digits")
        return value


class ResetPINRequest(BaseModel):
  

    model_config = ConfigDict(str_strip_whitespace=True)

    token: str = Field(..., min_length=1, description="Reset authorization token", examples=["reset_token_xyz123"])
    new_pin: str = Field(..., min_length=4, max_length=4, description="New 4-digit security PIN", examples=["5678"])

    @field_validator("token")
    @classmethod
    def validate_token(cls, value: str) -> str:
        val = value.strip()
        if not val:
            raise ValueError("Reset token is required")
        return val

    @field_validator("new_pin")
    @classmethod
    def validate_new_pin(cls, value: str) -> str:
        val = str(value).strip()
        if len(val) != 4 or not val.isdigit():
            raise ValueError("New PIN must be exactly 4 digits")
        return val

class SupervisorPINVerifyRequest(BaseModel):
   

    model_config = ConfigDict(str_strip_whitespace=True, extra="forbid")

    supervisor_pin: str = Field(
        ...,
        min_length=4,
        max_length=4,
        description="Supervisor's 4-digit security PIN",
    )
    action: Literal["price_override", "sale_void", "discount"] = Field(
        ...,
        description="Operation requiring supervisor approval",
    )
    resource_id: int = Field(
        ...,
        gt=0,
        description="Sale ID for sale_void; product ID for other actions",
    )

    @field_validator("supervisor_pin")
    @classmethod
    def validate_supervisor_pin(cls, value: str) -> str:
        value = str(value).strip()
        if len(value) != 4 or not value.isdigit():
            raise ValueError("Supervisor PIN must be exactly 4 digits")
        return value


class SupervisorPINVerifyResponse(BaseModel):
    success: bool = True
    message: str
    override_token: str
    expires_in: int = 300

