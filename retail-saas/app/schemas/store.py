
import re
from datetime import date, datetime
from decimal import Decimal
from typing import Any, Optional

from email_validator import (
    validate_email as email_validator,
    EmailNotValidError,
)
from pydantic import BaseModel, Field, ConfigDict, field_validator, model_validator, EmailStr
from app.schemas._decimal import QuantityDecimal
from app.utils.location_verifier import (
    validate_store_name,
    validate_complete_store_address,
    validate_store_city,
    verify_address_city_match,
)
from app.utils.india_districts import validate_state_district_match
from app.utils.validators import validate_email_address, validate_gstin_number

INDIAN_STATES_AND_UTS = {
    "Andhra Pradesh",
    "Arunachal Pradesh",
    "Assam",
    "Bihar",
    "Chhattisgarh",
    "Goa",
    "Gujarat",
    "Haryana",

    "Himachal Pradesh",
    "Jharkhand",
    "Karnataka",
    "Kerala",
    "Madhya Pradesh",
    "Maharashtra",
    "Manipur",
    "Meghalaya",
    "Mizoram",
    "Nagaland",
    "Odisha",
    "Punjab",
    "Rajasthan",
    "Sikkim",
    "Tamil Nadu",
    "Telangana",
    "Tripura",
    "Uttar Pradesh",
    "Uttarakhand",
    "West Bengal",
    "Andaman and Nicobar Islands",
    "Chandigarh",
    "Dadra and Nagar Haveli and Daman and Diu",
    "Delhi",
    "Jammu and Kashmir",
    "Ladakh",
    "Lakshadweep",
    "Puducherry",
}
NON_CITY_LOCATION_NAMES = {
    "india",
    "japan",
    "china",
    "nepal",
    "bhutan",
    "bangladesh",
    "pakistan",
    "sri lanka",
    "afghanistan",
    "united states",
    "united kingdom",
    "canada",
    "australia",
    "germany",
    "france",
    "italy",
    "spain",
    "russia",
    "singapore",
    "malaysia",
    "thailand",
}

NON_CITY_LOCATION_NAMES.update(
    {state.lower() for state in INDIAN_STATES_AND_UTS}
)


STORE_UPI_PATTERN = re.compile(
    r"^[A-Za-z0-9][A-Za-z0-9._-]{1,100}@[A-Za-z0-9][A-Za-z0-9.-]{1,100}$"
)


def validate_store_upi_id(value: Optional[str]) -> Optional[str]:
    if value is None:
        return None
    if isinstance(value, bool) or not isinstance(value, str):
        raise ValueError("UPI ID must be a text value.")
    value = value.strip()
    if not value or value.lower() == "string":
        return None
    if not STORE_UPI_PATTERN.fullmatch(value):
        raise ValueError("Invalid UPI ID format (expected format like store@upi)")
    return value


def validate_reference_number(value: Optional[str]) -> Optional[str]:
    if value is None:
        return None

    if isinstance(value, bool) or not isinstance(value, str):
        raise ValueError("Reference number must be a text value.")

    value = value.strip()

    if not value:
        return None

    if value.lower() == "string":
        raise ValueError("Reference number cannot be the placeholder 'string'.")

    if len(value) < 3:
        raise ValueError("Reference number must contain at least 3 characters.")

    if len(value) > 100:
        raise ValueError("Reference number cannot exceed 100 characters.")

    if not re.search(r"[A-Za-z]", value):
        raise ValueError("Reference number must contain at least one letter.")

    if not re.fullmatch(r"[A-Za-z0-9]+(?:[-/_][A-Za-z0-9]+)*", value):
        raise ValueError(
            "Reference number can contain only letters, numbers, hyphens, underscores, and slashes."
        )

    return value

class StoreCreate(BaseModel):
    name: str = Field(..., min_length=2, max_length=100)
    code: Optional[str] = Field(default=None, max_length=20)
    address: Optional[str] = Field(default=None, max_length=255)
    city: Optional[str] = Field(default=None, max_length=50)
    district: Optional[str] = Field(default=None, max_length=100)
    state: Optional[str] = Field(default=None, max_length=50)
    pincode: Optional[str] = Field(default=None, min_length=6, max_length=6, pattern=r"^[1-9][0-9]{5}$")
    phone: Optional[str] = Field(default=None, min_length=10, max_length=15, pattern=r"^(?:\+91|91|0)?[6-9]\d{9}$")
    email: Optional[EmailStr] = None
    is_main: bool = False
    gstin: Optional[str] = Field(default=None, min_length=15, max_length=15, pattern=r"^[0-9]{2}[A-Z]{5}[0-9]{4}[A-Z]{1}[1-9A-Z]{1}Z[0-9A-Z]{1}$")
    is_warehouse: Optional[bool] = None
    reference_number: Optional[str] = Field(default=None, max_length=100)
    upi_id: Optional[str] = Field(default=None, max_length=120, description="Store UPI VPA ID (e.g. store@okaxis)")
    upi_payee_name: Optional[str] = Field(default=None, max_length=150, description="Payee display name for store UPI QR")

    @field_validator("upi_id", mode="before")
    @classmethod
    def validate_upi_id_create(cls, value):
        return validate_store_upi_id(value)

    @field_validator("upi_payee_name", mode="before")
    @classmethod
    def validate_upi_payee_name_create(cls, value):
        if value is None:
            return None
        cleaned = str(value).strip()
        return cleaned or None

    @field_validator("reference_number", mode="before")
    @classmethod
    def validate_reference_number_create(cls, value):
        return validate_reference_number(value)

    @field_validator("name")
    @classmethod
    def validate_name(cls, value):
        return validate_store_name(value)
    @field_validator("code")
    @classmethod
    def validate_code(cls, value):
        if value is None:
            return None

        value = value.strip().upper()

        if not value:
            raise ValueError("Store code is required")

        if len(value) < 2:
            raise ValueError("Store code must contain at least 2 characters")

        if len(value) > 20:
            raise ValueError("Store code must not exceed 20 characters")

        # Must start with a letter
        if not re.fullmatch(r"[A-Z][A-Z0-9_-]*", value):
            raise ValueError(
                "Store code must start with a letter and contain only "
                "letters, numbers, hyphens and underscores"
            )

        return value
    @field_validator("address")
    @classmethod
    def validate_address(cls, value):
        return validate_complete_store_address(value)
    @field_validator("city")
    @classmethod
    def validate_city(cls, value):
        return validate_store_city(value)
    @field_validator("state")
    @classmethod
    def validate_state(cls, value):
        if value is None:
            return None

        value = value.strip()

        if not value:
            raise ValueError("State is required")

        # Case-insensitive matching
        matched_state = next(
            (
                state
                for state in INDIAN_STATES_AND_UTS
                if state.lower() == value.lower()
            ),
            None,
        )

        if not matched_state:
            raise ValueError(
                "Invalid Indian state or union territory"
            )

        # Return standard name
        return matched_state

    @field_validator("pincode")
    @classmethod
    def validate_pincode(cls, value):
        if value is None:
            return None
        value = value.strip()
        # Exactly 6 digits
        if not re.fullmatch(r"\d{6}", value):
            raise ValueError("Pincode must be exactly 6 digits")
        # Reject all same digits
        if len(set(value)) == 1:
            raise ValueError("Invalid pincode")
        # Reject obvious sequential test values
        if value in {"123456", "654321"}:
            raise ValueError("Invalid pincode")

        # Indian PIN cannot start with 0
        if value.startswith("0"):
            raise ValueError("Invalid Indian pincode")

        return value
    @field_validator("phone")
    @classmethod
    def validate_phone(cls, v: str) -> str:
        if v is None:
            return None

        clean_phone = v.strip()

        if not clean_phone.isdigit() or len(clean_phone) != 10:
            raise ValueError("Phone number must be exactly 10 digits")

        if clean_phone[0] not in "6789":
            raise ValueError("Phone number must start with 6, 7, 8, or 9")

        if len(set(clean_phone)) == 1:
            raise ValueError("Please enter a valid phone number")
        return clean_phone
    @field_validator("email")
    @classmethod
    def validate_email(cls, value):
        if value is None:
            return None

        cleaned = validate_email_address(
            value,
            field_name="Store email",
            required=False,
        )
        if cleaned is None:
            return None

        try:
            validated = email_validator(
                cleaned,
                check_deliverability=False,
                allow_display_name=False,
            )
        except EmailNotValidError as exc:
            raise ValueError("Please enter a valid email address") from exc

        local_part = validated.local_part

        if len(local_part) > 64:
            raise ValueError("Email username must not exceed 64 characters")

        if local_part.startswith("-") or local_part.endswith("-"):
            raise ValueError(
                "Email username cannot start or end with a hyphen"
            )

        return validated.normalized.lower()
    @field_validator("gstin")
    @classmethod
    def validate_gstin(cls, v: Optional[str]) -> Optional[str]:
        if not v or not v.strip():
            return None
        return validate_gstin_number(v, field_name="GSTIN", required=False)


    @model_validator(mode="after")
    def validate_store_create_location_consistency(self) -> "StoreCreate":
        if self.address and self.city:
            verify_address_city_match(self.address, self.city, pincode=self.pincode)
        if self.district:
            self.district = validate_state_district_match(self.state, self.district)
        return self


class StoreUpdate(BaseModel):
    name: Optional[str] = None
    address: Optional[str] = None
    city: Optional[str] = None
    district: Optional[str] = Field(default=None, max_length=100)
    state: Optional[str] = None
    pincode: Optional[str] = Field(default=None, min_length=6, max_length=6, pattern=r"^[1-9][0-9]{5}$")
    phone: Optional[str] = Field(default=None, min_length=10, max_length=15, pattern=r"^(?:\+91|91|0)?[6-9]\d{9}$")
    email: Optional[EmailStr] = None
    is_main: Optional[bool] = None
    gstin: Optional[str] = Field(default=None, min_length=15, max_length=15, pattern=r"^[0-9]{2}[A-Z]{5}[0-9]{4}[A-Z]{1}[1-9A-Z]{1}Z[0-9A-Z]{1}$")
    is_active: Optional[bool] = None
    is_warehouse: Optional[bool] = None
    reference_number: Optional[str] = Field(default=None, max_length=100)
    upi_id: Optional[str] = Field(default=None, max_length=120, description="Store UPI VPA ID (e.g. store@okaxis)")
    upi_payee_name: Optional[str] = Field(default=None, max_length=150, description="Payee display name for store UPI QR")

    @field_validator("upi_id", mode="before")
    @classmethod
    def validate_upi_id_update(cls, value):
        return validate_store_upi_id(value)

    @field_validator("upi_payee_name", mode="before")
    @classmethod
    def validate_upi_payee_name_update(cls, value):
        if value is None:
            return None
        cleaned = str(value).strip()
        return cleaned or None

    @field_validator("reference_number", mode="before")
    @classmethod
    def validate_reference_number_update(cls, value):
        return validate_reference_number(value)

    @field_validator("name")
    @classmethod
    def validate_name(cls, value):
        if value is None:
            return None
        return validate_store_name(value)

    @field_validator("address")
    @classmethod
    def validate_address(cls, value):
        if value is None:
            return None
        return validate_complete_store_address(value)

    @field_validator("city")
    @classmethod
    def validate_city(cls, value):
        if value is None:
            return None
        return validate_store_city(value)

    @field_validator("state")
    @classmethod
    def validate_state(cls, value):
        if value is None:
            return None
        value = value.strip()

        if not value:
            raise ValueError("State is required")

        # Case-insensitive matching
        matched_state = next(
            (
                state
                for state in INDIAN_STATES_AND_UTS
                if state.lower() == value.lower()
            ),
            None,
        )

        if not matched_state:
            raise ValueError(
                "Invalid Indian state or union territory"
            )

        # Return standard name
        return matched_state

    @field_validator("pincode")
    @classmethod
    def validate_pincode(cls, value):
        if value is None:
            return None
        value = value.strip()

        # Exactly 6 digits
        if not re.fullmatch(r"\d{6}", value):
            raise ValueError("Pincode must be exactly 6 digits")

        # Reject all same digits
        if len(set(value)) == 1:
            raise ValueError("Invalid pincode")

        # Reject obvious sequential test values
        if value in {"123456", "654321"}:
            raise ValueError("Invalid pincode")

        # Indian PIN cannot start with 0
        if value.startswith("0"):
            raise ValueError("Invalid Indian pincode")

        return value

    @field_validator("phone")
    @classmethod
    def validate_phone(cls, v: str) -> str:
        if v is None:
            return None
        clean_phone = v.strip()

        if not clean_phone.isdigit() or len(clean_phone) != 10:
            raise ValueError("Phone number must be exactly 10 digits")

        if clean_phone[0] not in "6789":
            raise ValueError("Phone number must start with 6, 7, 8, or 9")

        if len(set(clean_phone)) == 1:
            raise ValueError("Please enter a valid phone number")

        return clean_phone
    @field_validator("email")
    @classmethod
    def validate_email(cls, value):
        if value is None:
            return None

        cleaned = validate_email_address(
            value,
            field_name="Store email",
            required=False,
        )
        if cleaned is None:
            return None

        try:
            validated = email_validator(
                cleaned,
                check_deliverability=False,
                allow_display_name=False,
            )
        except EmailNotValidError as exc:
            raise ValueError("Please enter a valid email address") from exc

        local_part = validated.local_part

        if len(local_part) > 64:
            raise ValueError("Email username must not exceed 64 characters")

        if local_part.startswith("-") or local_part.endswith("-"):
            raise ValueError(
                "Email username cannot start or end with a hyphen"
            )

        return validated.normalized.lower()

    @field_validator("gstin")
    @classmethod
    def validate_gstin(cls, v: Optional[str]) -> Optional[str]:
        if not v or not v.strip():
            return None
        return validate_gstin_number(v, field_name="GSTIN", required=False)

    @model_validator(mode="after")
    def validate_store_update_location_consistency(self) -> "StoreUpdate":
        if self.address and self.city:
            verify_address_city_match(self.address, self.city, pincode=self.pincode)
        if self.state and self.district:
            self.district = validate_state_district_match(self.state, self.district)
        return self


class StoreResponse(BaseModel):
    id: int = Field(..., description="Unique Store ID", examples=[2])
    tenant_id: int = Field(..., description="Organization / Tenant ID", examples=[1])

    name: str = Field(..., description="Store Name", examples=["Main Retail Store"])
    code: str | None = Field(None, description="Store Code", examples=["STR-MUM-01"])
    address: str | None = Field(None, description="Street Address", examples=["Shop 12, Phoenix Marketcity"])
    city: str | None = Field(None, description="City", examples=["Mumbai"])
    district: str | None = Field(None, description="District", examples=["Nashik"])
    state: str | None = Field(None, description="State", examples=["Maharashtra"])

    pincode: str | None = Field(None, description="Postal PIN Code", examples=["400001"])
    phone: str | None = Field(None, description="Contact Phone Number", examples=["9876543210"])
    email: EmailStr | None = Field(None, description="Store Email Address", examples=["store.mumbai@example.com"])

    is_main: bool = Field(False, description="Whether this is the primary / main store", examples=[True])
    gstin: str | None = Field(None, description="GSTIN Number", examples=["27AAPFU0939F1ZV"])
    is_active: bool = Field(True, description="Active status of the store", examples=[True])
    is_warehouse: bool = Field(False, description="Whether this is a warehouse location", examples=[False])
    reference_number: str | None = Field(None, description="Store reference number", examples=["REF-STR-01"])
    upi_id: str | None = Field(None, description="Store UPI VPA ID", examples=["mainstore@okicici"])
    upi_payee_name: str | None = Field(None, description="Store UPI Payee Display Name", examples=["Main Retail Store"])

    model_config = ConfigDict(from_attributes=True)

    @field_validator("is_warehouse", "is_main", "is_active", mode="before")
    @classmethod
    def coerce_booleans(cls, v: Any, info) -> bool:
        if v is None:
            if info.field_name == "is_active":
                return True
            return False
        return bool(v)

    @field_validator("pincode", "phone", mode="before")
    @classmethod
    def coerce_to_str(cls, v: Any) -> str | None:
        if v is None:
            return None
        return str(v).strip()


class StoreDeleteResponse(BaseModel):
    success: bool = Field(default=True, examples=[True])
    message: str = Field(default="Store deleted successfully", examples=["Store deleted successfully"])
    store_id: int = Field(..., examples=[2])
    permanent: bool = Field(default=False, examples=[False])


class StoreStatusResponse(BaseModel):
    success: bool = Field(default=True, examples=[True])
    message: str = Field(..., examples=["Store activated successfully"])
    store_id: int = Field(..., examples=[2])
    is_active: bool = Field(..., examples=[True])


class StoreSetMainResponse(BaseModel):
    success: bool = Field(default=True, examples=[True])
    message: str = Field(default="Store designated as main store successfully", examples=["Store designated as main store successfully"])
    store_id: int = Field(..., examples=[2])
    previous_main_store_id: int | None = Field(None, examples=[1])
    is_main: bool = Field(default=True, examples=[True])


class StoreStaffMember(BaseModel):
    id: int = Field(..., examples=[10])
    full_name: str = Field(..., examples=["Rahul Sharma"])
    email: str = Field(..., examples=["rahul@example.com"])
    phone: str | None = Field(None, examples=["9876543210"])
    role: str = Field(..., examples=["cashier"])
    is_active: bool = Field(..., examples=[True])

    model_config = ConfigDict(from_attributes=True)


class StoreCounts(BaseModel):
    """Store outlet summary counts for list view display."""

    total: int = 0
    active: int = 0
    inactive: int = 0
    retail_outlets: int = 0
    warehouses: int = 0


class StoreStaffListResponse(BaseModel):
    store_id: int = Field(..., examples=[2])
    store_name: str = Field(..., examples=["Main Retail Store"])
    total_staff: int = Field(..., examples=[5])
    staff: list[StoreStaffMember] = Field(default_factory=list)


class StoreSummaryResponse(BaseModel):
    store_id: int = Field(..., examples=[2])
    store_name: str = Field(..., examples=["Main Retail Store"])
    code: str | None = Field(None, examples=["STR-MUM-01"])
    is_main: bool = Field(..., examples=[True])
    is_active: bool = Field(..., examples=[True])
    is_warehouse: bool = Field(..., examples=[False])

    today_sales_amount: Decimal = Field(default=Decimal("0.00"), examples=[Decimal("12500.50")])
    today_orders_count: int = Field(default=0, examples=[24])
    total_orders_count: int = Field(default=0, examples=[1420])

    total_staff_count: int = Field(default=0, examples=[5])
    active_pos_shifts_count: int = Field(default=0, examples=[2])

    total_inventory_items: int = Field(default=0, examples=[150])
    low_stock_items_count: int = Field(default=0, examples=[8])
    out_of_stock_items_count: int = Field(default=0, examples=[3])

    @field_validator("is_warehouse", "is_main", "is_active", mode="before")
    @classmethod
    def coerce_summary_booleans(cls, v: Any, info) -> bool:
        if v is None:
            if info.field_name == "is_active":
                return True
            return False
        return bool(v)


class StoreInventorySummaryResponse(BaseModel):
    store_id: int = Field(..., examples=[2])
    store_name: str = Field(..., examples=["Main Retail Store"])
    total_skus: int = Field(default=0, examples=[150])
    total_stock_quantity: QuantityDecimal = Field(default=Decimal("0.00"), examples=[Decimal("1250.00")])
    total_stock_value: Decimal = Field(default=Decimal("0.00"), examples=[Decimal("450000.00")])
    in_stock_skus: int = Field(default=0, examples=[139])
    low_stock_skus: int = Field(default=0, examples=[8])
    out_of_stock_skus: int = Field(default=0, examples=[3])


class StoreShareLinkResponse(BaseModel):
    store_id: int
    store_name: str
    store_code: str | None = None
    store_slug: str
    catalogue_path: str
    api_catalogue_path: str
    api_products_path: str
    is_online: bool = True
    guest_checkout: bool = True
    upi_id: str | None = None
    upi_configured: bool = False


class StoreEODCloseRequest(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)

    business_date: Optional[str] = Field(
        default=None,
        description="YYYY-MM-DD business date (defaults to today UTC)",
    )
    counted_cash: Optional[Decimal] = Field(default=None, ge=0, le=Decimal("99999999.99"))
    safe_deposit_amount: Decimal = Field(default=Decimal("0.00"), ge=0, le=Decimal("99999999.99"))
    bank_deposit_ref: Optional[str] = Field(default=None, max_length=100)
    notes: Optional[str] = Field(default=None, max_length=1000)


class StoreEODReportResponse(BaseModel):
    id: int
    tenant_id: int
    store_id: int
    business_date: date
    closed_by_user_id: int
    closed_at: datetime
    closed_shifts_count: int
    total_sales: Decimal
    cash_sales: Decimal
    upi_sales: Decimal
    card_sales: Decimal
    other_sales: Decimal
    refunds_total: Decimal
    expenses_total: Decimal
    expected_cash: Decimal
    counted_cash: Decimal
    cash_variance: Decimal
    safe_deposit_amount: Decimal
    bank_deposit_ref: Optional[str] = None
    notes: Optional[str] = None

    model_config = ConfigDict(from_attributes=True)


class StoreEODReportListResponse(BaseModel):
    items: list[StoreEODReportResponse]
    total: int
    page: int
    page_size: int
    total_pages: int = 0
