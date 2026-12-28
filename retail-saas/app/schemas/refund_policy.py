from decimal import Decimal
from typing import Literal, Optional

from pydantic import BaseModel, ConfigDict, Field, field_validator


RefundMethodType = Literal["cash", "upi", "store_credit"]


class RefundPolicyBase(BaseModel):
    model_config = ConfigDict(extra="forbid")

    allowed_refund_methods: list[RefundMethodType] = Field(
        default=["cash", "upi", "store_credit"],
        min_length=1,
        description="Allowed refund methods for this tenant or store",
    )
    prefer_original_payment_method: bool = Field(
        default=True,
        description="Prefer refunding through the original payment method",
    )
    allow_alternative_methods: bool = Field(
        default=True,
        description="Whether alternative refund methods may be used when policy & consent allow",
    )
    allow_cash_for_upi_orders: bool = Field(
        default=False,
        description="Allow cash refunds when original order was paid via UPI/bank",
    )
    allow_cash_for_card_orders: bool = Field(
        default=False,
        description="Allow cash refunds when original order was paid via card",
    )
    allow_cash_for_store_credit_orders: bool = Field(
        default=False,
        description="Allow cashing out purchases originally paid via Store Credit / Customer Wallet",
    )
    allow_upi_for_store_credit_orders: bool = Field(
        default=False,
        description="Allow UPI/bank payout for purchases originally paid via Store Credit / Customer Wallet",
    )
    allow_store_credit_for_upi_orders: bool = Field(
        default=True,
        description="Allow store credit when original order was paid via UPI/bank",
    )
    allow_upi_for_cash_orders: bool = Field(
        default=False,
        description="Allow UPI/bank refunds when original order was paid via cash",
    )
    max_cash_refund_amount: Optional[Decimal] = Field(
        default=None,
        gt=0,
        le=Decimal("999999.99"),
        description="Optional per-refund / cumulative cash refund cap",
    )
    require_approval: bool = Field(
        default=True,
        description="Whether refunds require manager approval before settlement",
    )
    auto_approve_below_amount: Optional[Decimal] = Field(
        default=None,
        ge=0,
        le=Decimal("999999.99"),
        description="Optional threshold below which cash/store_credit refunds auto-approve for authorized actors",
    )
    require_customer_consent_for_store_credit: bool = Field(
        default=True,
        description="Require explicit customer consent before issuing redeemable Store Credit",
    )
    require_customer_consent_for_alternative_method: bool = Field(
        default=True,
        description="Require explicit customer consent when refunding via a different method than paid",
    )
    store_credit_validity_days: Optional[int] = Field(
        default=90,
        ge=1,
        le=3650,
        description="Optional validity period in days for newly issued Store Credit wallet credits",
    )

    @field_validator("allowed_refund_methods", mode="after")
    @classmethod
    def deduplicate_methods(cls, value: list[RefundMethodType]) -> list[RefundMethodType]:
        deduped = list(dict.fromkeys(value))
        if not deduped:
            raise ValueError("allowed_refund_methods must contain at least one method")
        return deduped


class RefundPolicyUpdate(RefundPolicyBase):
    store_id: Optional[int] = Field(
        default=None,
        gt=0,
        description="Optional store ID for store-level policy overrides (omit for tenant default)",
    )


class RefundPolicyResponse(RefundPolicyBase):
    store_id: Optional[int] = None
    statutory_gst_credit_note_enforced: bool = Field(
        default=True,
        description="Always True: statutory GST Credit Notes cannot be disabled by tenant policy",
    )
